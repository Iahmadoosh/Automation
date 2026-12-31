"""Workday and external employer ATS adapter: prefill multi-page forms, then wait for one tap.

Rules enforced here:
- Never submits without explicit human approval (Telegram Approve button or terminal prompt).
- Never automates MFA, CAPTCHAs, email verification, or account creation.
- Never stores third-party passwords; saves per-site browser session state under
  data/browser_profiles/<host>/ (git-ignored) so later applications to the same host skip sign-in.
- Legal attestations and self-identification (work authorization, sponsorship, citizenship, EEO)
  are filled ONLY from explicit values in data/profile.json; anything missing becomes "needs you".
"""

import json
import os
import re
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlparse

from playwright.sync_api import BrowserContext, Locator, Page
from playwright.sync_api import Error as PlaywrightError

from adapters.apply_fallback import read_signin_signals
from adapters.browser_utils import first_visible, settle
from adapters.coop_parsing import (
    DocumentPrefs,
    FieldAction,
    FieldPlan,
    FormField,
    Posting,
    RadioGroup,
    group_radios,
    is_legal_or_eeo_question,
    plan_field,
    profile_attestation_value,
)
from adapters.coop_selectors import CoopSelectors, text_starts
from core.config import CoopSettings
from core.throttle import Throttle
from engine.screening import JobContext, ScreeningAnswerer, ScreeningQuestion

if TYPE_CHECKING:
    from adapters.uottawa_coop import ApplicationResult, Approval

MAX_WORKDAY_STEPS = 12
MAX_FILL_PASSES = 3

_WORKDAY_HOST = re.compile(r"(?:^|\.)(?:myworkdayjobs|myworkdaysite|myworkday|workday)\.com$", re.IGNORECASE)
_CAPTCHA_RE = re.compile(
    r"\b(?:captcha|verify you are human|not a robot|just a moment|"
    r"checking your browser|recaptcha|hcaptcha|turnstile)\b",
    re.IGNORECASE,
)
# Legal footer of sites running invisible reCAPTCHA: nothing to solve, so not a challenge.
_RECAPTCHA_NOTICE_RE = re.compile(r"\b(?:protected\s+by|protégée?\s+par)\s+recaptcha\b", re.IGNORECASE)
_EMAIL_VERIFY_RE = re.compile(
    r"\b(?:verify your email|email verification|verification code|enter the code sent|one-time passcode)\b",
    re.IGNORECASE,
)
_SIGN_IN_RE = re.compile(
    r"\b(?:sign in|log in|create account|create an account|sign in to apply|already have an account)\b",
    re.IGNORECASE,
)
# Explicit sign-in/account-creation gate copy that never appears in an application progress bar.
_STRONG_SIGN_IN_RE = re.compile(
    r"\b(?:"
    r"(?:sign|log)[\s-]+in\s+(?:to\s+(?:apply|continue|your\s+account)"
    r"|with\s+(?:google|apple|microsoft|linkedin|sso|okta|github|facebook|single\s+sign[- ]?on)\b)"
    r"|create\s+(?:an?\s+)?account\s+to\s+(?:apply|continue)"
    r"|(?:sign|log)[\s-]+in\s+or\s+create\s+(?:an?\s+)?account"
    r")\b",
    re.IGNORECASE,
)
_SIGN_IN_HEADING_RE = re.compile(
    r"^(?:please\s+)?(?:"
    r"(?:sign|log)[\s-]?in(?:\s+(?:to\s+(?:apply|continue|your\s+account)|with\b.*|or\b.*))?"
    r"|create\s+(?:(?:an?|your|my)\s+)?(?:\w+\s+){0,2}account"
    r"(?:\s*(?:/\s*sign[\s-]?in|\s+(?:to\s+(?:apply|continue)|or\b.*)))?"
    r"|register(?:\s+(?:to\s+apply|now))?|sign[\s-]+up(?:\s+(?:to\s+apply|now))?"
    r"|new\s+user\s+registration"
    r"|connexion|connectez-vous\b.*|se\s+connecter\b.*"
    r"|cr[eé]er\s+un\s+compte\b.*"
    r")[\s.:!-]*$",
    re.IGNORECASE,
)
# Workday wizard progress bar step (harmless when form controls exist).
_HARMLESS_FORM_AUTH_RE = re.compile(r"\bcreate\s+account\s*/\s*sign\s+in\b", re.IGNORECASE)
_SESSION_EXPIRED_RE = re.compile(
    r"\b(?:session (?:has )?expired|session timed out|you have been signed out)\b",
    re.IGNORECASE,
)


_END = r"\\s*$"
_NEXT_BUTTON_TEXT = re.compile(
    r"^(?:save\s*(?:and|&)\s*continue|next|continue|suivant|continuer|enregistrer\s+et\s+continuer)$",
    re.IGNORECASE,
)
_NEGATION_RE = re.compile(
    r"(?:\b(?:not|no|never|don't|do\s+not|prefer\s+not|decline|none|without|neither)\b|n't\b|\bnon[-\s])",
    re.IGNORECASE,
)
_PLACEHOLDER_OPTION_RE = re.compile(r"^(?:no\s+selection|none\s+selected|select\b|-+)", re.IGNORECASE)
_ATOMIC_CLICK_NEXT_JS = r"""
(el, pattern) => {
  if (!el || !el.isConnected) return 'stale';
  if (el.disabled || el.getAttribute('aria-disabled') === 'true') return 'disabled';
  const style = window.getComputedStyle(el);
  if (style.display === 'none' || style.visibility === 'hidden' || el.getClientRects().length === 0) {
    return 'hidden';
  }
  const text = (el.innerText || el.value || el.getAttribute('aria-label') || '')
    .replace(/\s+/g, ' ').trim();
  if (!new RegExp(pattern, 'i').test(text)) return 'not_next';
  el.click();
  return 'clicked';
}
"""

_PAGE_CONTROLS_JS = r"""
() => {
  const clean = s => (s || '').replace(/\s+/g, ' ').trim();
  const visible = el => el.getClientRects().length > 0 && getComputedStyle(el).visibility !== 'hidden';
  const inChrome = el => {
    const chrome = el.closest(
      'nav, header, footer, [role="navigation"], [role="banner"], [role="contentinfo"]');
    return !!chrome && !chrome.closest('main, [role="main"], article, section, form');
  };
  const inProgress = el => !!el.closest('[role="progressbar"], [aria-label*="progress" i]');
  const names = el => [el.name, el.id, el.autocomplete, el.placeholder, el.getAttribute('aria-label'),
    ...Array.from(el.labels || []).map(l => l.innerText)].join(' ');
  const appFields = Array.from(
    document.querySelectorAll('input, textarea, select, [contenteditable="true"]')
  );
  const appField = appFields.some(
    el => !['hidden', 'submit', 'button', 'image', 'reset', 'search', 'password'].includes(el.type)
      && (visible(el) || el.type === 'file') && !inChrome(el)
      && !(el.type === 'checkbox' && /remember\s+me|keep\s+me\s+signed\s+in/i.test(names(el)))
      && !/(?<!re)search|keyword/i.test(names(el))
      && !(el.tagName === 'SELECT' && /lang|locale/i.test(names(el))));
  const signinBtnRe = new RegExp(
    '^(?:(?:sign|log)[\\s-]?in(?:\\s+with\\b.*)?|create\\s+(?:(?:an?|my|your)\\s+)?account'
    + '|register|sign\\s+up|connexion|se\\s+connecter|cr[e\\u00e9]er\\s+un\\s+compte)$',
    'i'
  );
  const signinOauthRe = /^(?:sign|log)[\s-]?in\s+with\b/i;
  const signinButton = Array.from(document.querySelectorAll(
    'button, input[type="submit"], input[type="button"], [role="button"], a'
  )).some(el => {
    if (!visible(el) || inChrome(el) || inProgress(el)) return false;
    const text = clean(el.innerText || el.value || el.getAttribute('aria-label'));
    return el.tagName === 'A' ? signinOauthRe.test(text) : signinBtnRe.test(text);
  });
  const headings = Array.from(document.querySelectorAll('h1, h2, h3, h4, h5, h6, [role="heading"]'))
    .filter(el => visible(el) && !inChrome(el) && !inProgress(el))
    .map(el => clean(el.innerText))
    .filter(Boolean);
  return { appField, signinButton, headings };
}
"""


def _button_text(locator: Locator) -> str:
    try:
        raw = (
            locator.inner_text()
            or locator.get_attribute("value")
            or locator.get_attribute("aria-label")
            or ""
        )
    except PlaywrightError:
        return ""
    return re.sub(r"\s+", " ", raw).strip()


@dataclass(frozen=True)
class WorkdaySelectors:
    apply_button: str = (
        '[data-automation-id="adventureButton"], [data-automation-id="applyButton"], '
        f"{text_starts('button', 'apply', _END)}, {text_starts('a', 'apply', _END)}"
    )
    apply_manually: str = (
        '[data-automation-id="applyManually"], '
        f"{text_starts('button', 'apply manually', _END)}, {text_starts('a', 'apply manually', _END)}"
    )
    next_button: str = (
        '[data-automation-id="bottom-navigation-next-button"], '
        '[data-automation-id="pageFooterNextButton"], '
        f"{text_starts('button', 'save and continue|next|continue', _END)}, "
        'input[type="submit"][value^="Save and Continue" i]'
    )
    submit_button: str = (
        '[data-automation-id="bottom-navigation-submit-button"], '
        f"{text_starts('button', 'submit|soumettre')}, "
        'input[type="submit"][value^="Submit" i], '
        'input[type="submit"][value^="Soumettre" i]'
    )
    sign_in_button: str = (
        '[data-automation-id="signInSubmitButton"], [data-automation-id="createAccountSubmitButton"]'
    )
    # A g-recaptcha <button> is Google's invisible mode; its challenge, if any, opens in a bframe iframe.
    captcha_widget: str = (
        'iframe[src*="recaptcha" i][src*="bframe" i], iframe[title*="recaptcha challenge" i], '
        'iframe[src*="recaptcha" i][src*="anchor" i]:not([src*="size=invisible" i]), '
        'iframe[src*="hcaptcha" i], iframe[src*="challenges.cloudflare.com" i], '
        '[class*="g-recaptcha"]:not([data-size="invisible"], button, input), '
        '[class*="h-captcha"], [class*="cf-turnstile"]'
    )


def is_external_host(url: str, portal_hosts: Sequence[str], login_hosts: Sequence[str] = ()) -> bool:
    """True when `url` is an http(s) page outside the IndEX portal and Microsoft SSO hosts."""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False
    host = parsed.hostname.lower()
    if any(host == p.lower() or host.endswith(f".{p.lower()}") for p in portal_hosts if p):
        return False
    return not any(host.endswith(h.lower()) for h in login_hosts if h)


def is_workday_url(url: str) -> bool:
    host = urlparse(url).hostname or ""
    return bool(_WORKDAY_HOST.search(host))


def _is_sign_in_heading(text: str) -> bool:
    cleaned = re.sub(r"\s+", " ", text or "").strip()
    if not cleaned:
        return False
    primary = re.split(r"\s+[-|–—:]\s+", cleaned, maxsplit=1)[0].strip()
    return bool(_SIGN_IN_HEADING_RE.match(cleaned) or _SIGN_IN_HEADING_RE.match(primary))


def detect_workday_blocker(
    title: str,
    text: str,
    *,
    has_password_input: bool = False,
    has_sign_in_control: bool = False,
    has_application_controls: bool = False,
    has_captcha_widget: bool = False,
    heading: str = "",
    has_sign_in_heading: bool = False,
) -> str | None:
    """Classify a blocking external ATS page before trying to fill it."""
    sample = f"{title}\n{text[:2500]}"
    if has_captcha_widget or _CAPTCHA_RE.search(_RECAPTCHA_NOTICE_RE.sub("", sample)):
        return "captcha"
    if _EMAIL_VERIFY_RE.search(sample):
        return "email_verification"
    if _SESSION_EXPIRED_RE.search(sample):
        return "session_expired"
    if (
        has_password_input
        or has_sign_in_control
        or has_sign_in_heading
        or _is_sign_in_heading(heading)
        or _is_sign_in_heading(title)
        or _STRONG_SIGN_IN_RE.search(sample)
    ):
        return "sign_in"
    if len(text.strip()) < 1200:
        check_text = _HARMLESS_FORM_AUTH_RE.sub("", sample) if has_application_controls else sample
        if _SIGN_IN_RE.search(check_text):
            return "sign_in"
    return None


def site_profile_dir(profiles_root: Path, host: str) -> Path:
    safe_host = re.sub(r"[^A-Za-z0-9.-]+", "_", host.lower()).strip("._") or "external"
    return profiles_root / safe_host


def _cookie_matches_host(domain: str, host: str) -> bool:
    clean_domain = domain.lstrip(".").lower()
    clean_host = host.lower()
    return clean_host == clean_domain or clean_host.endswith(f".{clean_domain}")


def _match_choice(
    options: Sequence[tuple[str, str]], target: str, *, require_nonempty_value: bool = False
) -> tuple[str, str] | None:
    wanted = target.replace("\u2019", "'").strip().lower()
    if not wanted:
        return None
    candidates = [
        (value, text)
        for value, text in options
        if text.strip() and (not require_nonempty_value or value.strip())
    ]
    for value, text in candidates:
        norm_text = text.replace("\u2019", "'").strip().lower()
        if norm_text == wanted and not _PLACEHOLDER_OPTION_RE.match(norm_text):
            return value, text
    if wanted in ("yes", "no"):
        prefix = re.compile(rf"^{re.escape(wanted)}\s*[,:;\-\u2013\u2014(\[]", re.IGNORECASE)
        matches = [
            (value, text)
            for value, text in candidates
            if prefix.match(text.replace("\u2019", "'").strip())
            and not _PLACEHOLDER_OPTION_RE.match(text.replace("\u2019", "'").strip())
        ]
        return matches[0] if len(matches) == 1 else None
    # "Male" must not match "Female", nor "No" match "I do not know": whole words, one candidate only.
    whole = re.compile(rf"(?<!\w){re.escape(wanted)}(?!\w)", re.IGNORECASE)
    wanted_negative = bool(_NEGATION_RE.search(wanted))
    partial = [
        (value, text)
        for value, text in candidates
        if whole.search(text.replace("\u2019", "'"))
        and (wanted_negative or not _NEGATION_RE.search(text.replace("\u2019", "'")))
    ]
    return partial[0] if len(partial) == 1 else None


class WorkdayApplier:
    """Prefills Workday and other external application sites, stopping before Submit for approval."""

    def __init__(
        self,
        context: BrowserContext,
        settings: CoopSettings,
        selectors: CoopSelectors,
        profile: dict,
        answerer: ScreeningAnswerer,
        documents_for: Callable[["ApplicationResult"], DocumentPrefs],
        throttle: Throttle,
        confirm: Callable[[str], bool],
        capture_failure: Callable[[Page, str], str],
        screenshot_fn: Callable[[Page, Posting, str], str],
        enumerate_fields: Callable[[Page], list[FormField]],
        approver: Callable[["ApplicationResult"], "Approval"] | None = None,
        profiles_dir: Path | None = None,
        wd_selectors: WorkdaySelectors | None = None,
        *,
        probe_timeout_ms: int = 500,
        nav_timeout_ms: int = 2000,
        spa_settle_s: float = 3.0,
        disabled_wait_s: float = 15.0,
    ) -> None:
        self.context = context
        self.settings = settings
        self.selectors = selectors
        self.profile = profile
        self.answerer = answerer
        self.documents_for = documents_for
        self.throttle = throttle
        self.confirm = confirm
        self.capture_failure = capture_failure
        self.screenshot_fn = screenshot_fn
        self.enumerate_fields = enumerate_fields
        self.approver = approver
        self.profiles_dir = profiles_dir or (settings.auth_path.parent / "browser_profiles")
        self.wd = wd_selectors or WorkdaySelectors()
        self.probe_timeout_ms = probe_timeout_ms
        self.nav_timeout_ms = nav_timeout_ms
        self.spa_settle_s = spa_settle_s
        self.disabled_wait_s = disabled_wait_s

    # ------------------------------------------------------------------ per-site profile

    def _profile_state_path(self, host: str) -> Path:
        return site_profile_dir(self.profiles_dir, host) / "storage_state.json"

    def _load_site_profile(self, host: str) -> bool:
        path = self._profile_state_path(host)
        if not path.is_file():
            return False
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return False
            raw_cookies = data.get("cookies", [])
            cookies = [
                c
                for c in (raw_cookies if isinstance(raw_cookies, list) else [])
                if isinstance(c, dict) and _cookie_matches_host(str(c.get("domain", "")), host)
            ]
            if cookies:
                self.context.add_cookies(cookies)
                return True
        except (OSError, ValueError, TypeError, PlaywrightError) as exc:
            print(f"  Could not load saved profile for {host}: {str(exc).splitlines()[0]}")
        return False

    def _save_site_profile(self, host: str) -> None:
        """Save only this host's cookies/origins (never third-party passwords or uOttawa cookies)."""
        path = self._profile_state_path(host)
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            full = self.context.storage_state()
        except PlaywrightError as exc:
            print(f"  Could not save profile for {host}: {str(exc).splitlines()[0]}")
            return
        scoped = {
            "cookies": [
                c for c in full.get("cookies", []) if _cookie_matches_host(c.get("domain", ""), host)
            ],
            "origins": [
                o
                for o in full.get("origins", [])
                if _cookie_matches_host(urlparse(o.get("origin", "")).hostname or "", host)
            ],
        }
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(scoped, indent=2), encoding="utf-8")
        os.replace(tmp, path)

    # ------------------------------------------------------------------ alerts + prompts

    def _alert(self, message: str, screenshot: str = "") -> None:
        alert_fn = getattr(self.approver, "alert", None)
        if callable(alert_fn):
            alert_fn(message, screenshot)

    def _wait_for_sign_in(self, employer: str, host: str) -> bool:
        label = employer or host
        message = f"Sign in to {label} Workday in the browser window, then tap Continue"
        print(f"  {message}")
        wait_fn = getattr(self.approver, "wait_for_continue", None)
        if callable(wait_fn):
            return bool(wait_fn(message))
        # The auto policy means nobody is at the terminal to sign in.
        return self.approver is None and self.confirm(f"  {message} [y/N]: ")

    # ------------------------------------------------------------------ form filling

    def _type_into(self, locator: Locator, value: str) -> bool:
        locator.scroll_into_view_if_needed()
        tag = locator.evaluate("el => el.tagName.toLowerCase()")
        if tag != "textarea":
            # Never send newlines into single-line <input>: press_sequentially would press Enter and submit.
            value = re.sub(r"[\r\n]+", " ", value).strip()
        locator.fill(value)
        if locator.input_value() != value:
            locator.fill("")
            locator.press_sequentially(value, delay=15)
        return locator.input_value() == value

    def _fill_legal_or_eeo_field(
        self, page: Page, form_field: FormField, result: "ApplicationResult"
    ) -> bool:
        """Handle legal/self-ID fields strictly from explicit profile.json values; never guess."""
        from adapters.uottawa_coop import ManualItem

        name = form_field.display_name
        if not is_legal_or_eeo_question(name):
            return False
        explicit = profile_attestation_value(name, self.profile)
        locator = page.locator(f'[data-coop-idx="{form_field.idx}"]')
        if explicit is None:
            result.manual.append(
                ManualItem(
                    name,
                    "legal/self-identification - add explicit value to profile.json",
                    form_field.required,
                )
            )
            return True
        if form_field.tag == "select":
            match = _match_choice(form_field.options, explicit, require_nonempty_value=True)
            if match is None:
                result.manual.append(
                    ManualItem(name, f"no option matching profile value {explicit!r}", form_field.required)
                )
                return True
            locator.select_option(value=match[0])
            result.entered_values[name] = match[1]
            return True
        if form_field.type == "checkbox":
            # Match checkbox label only (never value attribute) so value="yes" cannot tick a "No, ..." option.
            if _match_choice([("", form_field.label)], explicit) is not None:
                locator.check()
                result.entered_values[name] = form_field.label or "Checked"
            else:
                result.manual.append(
                    ManualItem(
                        name,
                        "legal/self-identification checkbox - confirm yourself",
                        form_field.required,
                    )
                )
            return True
        if not self._type_into(locator, explicit):
            result.manual.append(ManualItem(name, "value did not stick", form_field.required))
        else:
            result.entered_values[name] = explicit
        return True

    def _execute_plan(
        self, page: Page, plan: FieldPlan, job: JobContext, result: "ApplicationResult"
    ) -> None:
        from adapters.uottawa_coop import ManualItem

        field_ = plan.field
        name = field_.display_name
        locator = page.locator(f'[data-coop-idx="{field_.idx}"]')

        if plan.action in (FieldAction.SKIP, FieldAction.CHOICE):
            return
        if self._fill_legal_or_eeo_field(page, field_, result):
            self.throttle.pause()
            return
        if plan.action is FieldAction.MANUAL:
            result.manual.append(ManualItem(name, plan.note, field_.required))
            return
        if plan.action is FieldAction.SELECT:
            locator.select_option(value=plan.value)
            result.entered_values[name] = plan.note
            print(f"    [select] {name} -> {plan.note}")
        elif plan.action is FieldAction.UPLOAD:
            locator.set_input_files(plan.value)
            filename = Path(plan.value).name
            result.entered_values[name] = filename
            print(f"    [upload] {name} -> {filename}")
        elif plan.action is FieldAction.PROFILE:
            if not self._type_into(locator, plan.value):
                result.manual.append(ManualItem(name, "value did not stick", field_.required))
            else:
                result.entered_values[name] = plan.value
            print(f"    [profile] {name}")
        elif plan.action is FieldAction.LLM:
            question = ScreeningQuestion(name, plan.max_words, plan.max_chars)
            print(f"    [llm] {name[:70]}")
            answer = self.answerer.answer(job, question)
            if not answer:
                result.manual.append(ManualItem(name, "model returned no answer", field_.required))
                return
            if not self._type_into(locator, answer):
                result.manual.append(ManualItem(name, "rich-text field rejected input", field_.required))
            else:
                result.answers[name] = answer
                result.entered_values[name] = answer
        self.throttle.pause()

    def _answer_radio(
        self, page: Page, group: RadioGroup, job: JobContext, result: "ApplicationResult"
    ) -> None:
        from adapters.uottawa_coop import ManualItem

        if group.answered:
            return
        options = [(o.value, o.label or o.value) for o in group.options]
        if is_legal_or_eeo_question(group.question):
            explicit = profile_attestation_value(group.question, self.profile)
            if explicit is None:
                result.manual.append(
                    ManualItem(
                        group.question,
                        "legal/self-identification - add explicit value to profile.json",
                        group.required,
                    )
                )
                return
            match = _match_choice(options, explicit)
            if match is None:
                result.manual.append(
                    ManualItem(group.question, f"no option matching {explicit!r}", group.required)
                )
                return
            chosen_idx = next(i for i, opt in enumerate(options) if opt == match)
            page.locator(f'[data-coop-idx="{group.options[chosen_idx].idx}"]').check()
            result.answers[group.question] = match[1]
            result.entered_values[group.question] = match[1]
            self.throttle.pause()
            return

        labels = [text for _, text in options]
        choice = self.answerer.choose(job, group.question, labels)
        if choice is None:
            result.manual.append(ManualItem(group.question, "model unsure - choose yourself", group.required))
            return
        page.locator(f'[data-coop-idx="{group.options[choice].idx}"]').check()
        result.answers[group.question] = labels[choice]
        result.entered_values[group.question] = labels[choice]
        self.throttle.pause()

    def fill_step(self, page: Page, job: JobContext, result: "ApplicationResult", handled: set) -> int:
        """Fill fields not yet in `handled`; returns how many were seen."""
        docs = self.documents_for(result)
        seen_count = 0
        for _ in range(MAX_FILL_PASSES):
            fields = self.enumerate_fields(page)
            pending = [f for f in fields if f.key not in handled]
            if not pending:
                break
            seen_count += len(pending)
            for form_field in pending:
                handled.add(form_field.key)
                self._execute_plan(page, plan_field(form_field, self.profile, docs), job, result)
            for group in group_radios(pending):
                self._answer_radio(page, group, job, result)
        return seen_count

    # ------------------------------------------------------------------ approval + submit

    def request_approval(self, result: "ApplicationResult") -> "Approval":
        """External applications NEVER auto-submit; require explicit Telegram or terminal approval."""
        from adapters.coop_approval import TelegramApprover
        from adapters.uottawa_coop import Approval, now_iso

        if isinstance(self.approver, TelegramApprover):
            return self.approver(result)
        if self.approver is not None:
            # Non-interactive auto policy is explicitly forbidden from auto-submitting external sites.
            return Approval(
                False,
                "external",
                now_iso(),
                "external application requires explicit Approve tap (use --approve phone or terminal)",
                needs_review=True,
            )
        print(f"\n  Ready to submit external application: {result.title} @ {result.company}")
        for k, v in result.entered_values.items():
            print(f"    {k[:60]} -> {v[:120]}")
        for item in result.manual:
            flag = "REQUIRED" if item.required else "optional"
            print(f"    [needs you, {flag}] {item.label[:80]} - {item.note}")
        approved = self.confirm("  Submit this application? [y/N]: ")
        return Approval(approved, "terminal", now_iso(), "" if approved else "skipped at terminal")

    def _fail_with_alert(
        self,
        page: Page,
        posting: Posting,
        result: "ApplicationResult",
        status,
        reason: str,
        alert_prefix: str,
    ) -> "ApplicationResult":
        result.status = status
        result.reason = reason
        result.screenshot = self.capture_failure(page, posting.title or "external")
        self._alert(
            f"{alert_prefix}: {posting.title} @ {posting.company or '?'}\n{reason}",
            result.screenshot,
        )
        return result

    def _visible(self, page: Page, selector: str, timeout_ms: int = 500) -> Locator | None:
        return first_visible(
            [page.locator(selector).filter(visible=True)], min(timeout_ms, self.probe_timeout_ms)
        )

    def _click_and_settle(self, page: Page, button: Locator) -> None:
        clicked = False
        try:
            with page.expect_navigation(wait_until="load", timeout=self.nav_timeout_ms):
                button.click()
                clicked = True
        except PlaywrightError:
            if not clicked:
                raise
        settle(page)
        self.throttle.pause()

    def _wait_if_next_disabled(self, page: Page) -> None:
        """Wait while a Save & Continue / Next button is disabled during an in-flight SPA save."""
        deadline = time.monotonic() + self.disabled_wait_s
        while time.monotonic() < deadline:
            if self._visible(page, self.wd.submit_button, 100) is not None:
                return
            btn = self._visible(page, self.wd.next_button, 100)
            if btn is None:
                return
            try:
                disabled = btn.evaluate("el => !!el.disabled || el.getAttribute('aria-disabled') === 'true'")
            except PlaywrightError:
                return
            if not disabled:
                return
            page.wait_for_timeout(200)

    def _click_next_atomically(self, page: Page, button: Locator) -> bool:
        """Atomically verify label + enabled state in JS and click Next so a relabel to Submit cannot race."""
        self._wait_if_next_disabled(page)
        before_url = page.url
        before_body = page.inner_text("body")[:2000]
        outcome = ""
        try:
            with page.expect_navigation(wait_until="load", timeout=self.nav_timeout_ms):
                outcome = button.evaluate(_ATOMIC_CLICK_NEXT_JS, _NEXT_BUTTON_TEXT.pattern)
        except PlaywrightError:
            if not outcome:
                return False
        if outcome != "clicked":
            return False
        settle(page)
        if page.url == before_url:
            self._wait_if_next_disabled(page)
            deadline = time.monotonic() + self.spa_settle_s
            while time.monotonic() < deadline:
                if (
                    page.url != before_url
                    or self._visible(page, self.wd.submit_button, 100) is not None
                    or page.inner_text("body")[:2000] != before_body
                ):
                    break
                page.wait_for_timeout(150)
        self.throttle.pause()
        return True

    def _visible_next(self, page: Page) -> Locator | None:
        # Workday tenants often reuse pageFooterNextButton / bottom-navigation-next-button for Submit.
        # Never treat a button as Next unless its visible label is on the explicit Next allowlist.
        button = self._visible(page, self.wd.next_button)
        return button if button is not None and _NEXT_BUTTON_TEXT.match(_button_text(button)) else None

    def _page_controls(self, page: Page) -> tuple[bool, bool, list[str]]:
        try:
            raw = page.evaluate(_PAGE_CONTROLS_JS)
        except PlaywrightError:
            return False, False, []
        headings = raw.get("headings") if isinstance(raw, dict) else []
        return (
            bool(raw.get("appField")),
            bool(raw.get("signinButton")),
            [str(h) for h in headings] if isinstance(headings, list) else [],
        )

    # ------------------------------------------------------------------ main flow

    def apply(
        self, page: Page, posting: Posting, result: "ApplicationResult", *, dry_run: bool
    ) -> "ApplicationResult":
        from adapters.uottawa_coop import ApplicationStatus

        host = urlparse(page.url).hostname or ""
        result.external_url = page.url
        if host and self._load_site_profile(host):
            try:
                page.reload(wait_until="domcontentloaded", timeout=30000)
                settle(page)
            except PlaywrightError:
                pass

        job = JobContext(posting.title, posting.company, posting.description)
        signed_in_once = False
        form_started = False

        for _ in range(MAX_WORKDAY_STEPS):
            title = page.title()
            body = page.inner_text("body")
            # Read before the sign-in evidence, so a login form that renders late still stops the run.
            has_app_field, has_signin_btn, headings = self._page_controls(page)
            has_controls = (
                has_app_field
                or self._visible(page, self.wd.submit_button) is not None
                or self._visible_next(page) is not None
            )
            signals = read_signin_signals(page)
            has_pw = page.locator('input[type="password"]').filter(visible=True).count() > 0
            # On long job-description landing pages, ignore incidental nav/talent-community buttons.
            signin_btn_active = has_signin_btn and (has_controls or len(body.strip()) < 1200)
            # An email-only or sign-in/create-account step must never be typed into: sign-in stays manual.
            has_signin_control = (
                signals.has_email_only_prompt
                or signin_btn_active
                or self._visible(page, self.wd.sign_in_button, 300) is not None
            )
            has_signin_heading = any(_is_sign_in_heading(h) for h in headings)
            blocker = detect_workday_blocker(
                title,
                body,
                has_password_input=has_pw,
                has_sign_in_control=has_signin_control,
                has_application_controls=has_controls,
                has_captcha_widget=page.locator(self.wd.captcha_widget).filter(visible=True).count() > 0,
                heading=signals.heading,
                has_sign_in_heading=has_signin_heading,
            )
            if blocker == "captcha":
                return self._fail_with_alert(
                    page,
                    posting,
                    result,
                    ApplicationStatus.NEEDS_YOU,
                    "CAPTCHA detected on external application page",
                    "External application paused (CAPTCHA)",
                )
            if blocker == "email_verification":
                return self._fail_with_alert(
                    page,
                    posting,
                    result,
                    ApplicationStatus.NEEDS_YOU,
                    "email verification required on external application page",
                    "External application paused (email verification)",
                )
            if blocker == "session_expired":
                return self._fail_with_alert(
                    page,
                    posting,
                    result,
                    ApplicationStatus.ERROR,
                    "session expired on external application site",
                    "External application error",
                )
            if blocker == "sign_in":
                if signed_in_once:
                    return self._fail_with_alert(
                        page,
                        posting,
                        result,
                        ApplicationStatus.NEEDS_YOU,
                        "still on sign-in page after Continue",
                        "External application needs you",
                    )
                continued = self._wait_for_sign_in(posting.company, host)
                if not continued and not hasattr(self.approver, "wait_for_continue"):
                    return self._fail_with_alert(
                        page,
                        posting,
                        result,
                        ApplicationStatus.NEEDS_YOU,
                        "sign-in required on external application site",
                        "External application needs you",
                    )
                if not continued:
                    return self._fail_with_alert(
                        page,
                        posting,
                        result,
                        ApplicationStatus.SKIPPED_TIMEOUT,
                        "timed out waiting for sign-in Continue tap",
                        "External application timed out",
                    )
                signed_in_once = True
                settle(page)
                if host:
                    self._save_site_profile(host)
                continue

            # Landing / "Apply Manually" step before the form starts.
            manual_btn = self._visible(page, self.wd.apply_manually, 400)
            if manual_btn is not None:
                self._click_and_settle(page, manual_btn)
                form_started = True
                continue

            fields_seen = self.fill_step(page, job, result, set())
            if fields_seen > 0:
                form_started = True
            required_missing = [m for m in result.manual if m.required]
            if required_missing:
                labels = ", ".join(m.label[:50] for m in required_missing[:4])
                return self._fail_with_alert(
                    page,
                    posting,
                    result,
                    ApplicationStatus.NEEDS_YOU,
                    f"unknown required field(s): {labels}",
                    "External application needs you",
                )

            submit = self._visible(page, self.wd.submit_button)
            next_btn = self._visible_next(page)

            if submit is not None and next_btn is None:
                # Stop before final Submit. Never click without explicit approval.
                result.screenshot = self.screenshot_fn(page, posting, "pre-submit")
                if dry_run:
                    result.status = ApplicationStatus.DRY_RUN
                    result.reason = "stopped before Submit (dry run)"
                    return result

                result.approval = self.request_approval(result)
                if not result.approval.approved:
                    if result.approval.by == "timeout":
                        result.status = ApplicationStatus.SKIPPED_TIMEOUT
                    elif result.approval.by.startswith("telegram:") or result.approval.by == "terminal":
                        result.status = ApplicationStatus.SKIPPED_BY_USER
                    elif result.approval.needs_review:
                        result.status = ApplicationStatus.NEEDS_YOU
                    else:
                        result.status = ApplicationStatus.ERROR
                    result.reason = result.approval.reason or "not approved"
                    return result

                clicked = False
                try:
                    with page.expect_navigation(wait_until="load", timeout=5000):
                        submit.click()
                        clicked = True
                except PlaywrightError:
                    if not clicked:
                        raise
                settle(page)
                self.throttle.pause(2)
                if self._visible(page, self.wd.submit_button) is not None:
                    # A validation error can keep the page open next to a stray "thank you".
                    return self._fail_with_alert(
                        page,
                        posting,
                        result,
                        ApplicationStatus.ERROR,
                        "form still open after Submit (validation error?); check the screenshot",
                        "External submit failed",
                    )
                if not re.search(self.selectors.submitted_regex, page.inner_text("body"), re.IGNORECASE):
                    return self._fail_with_alert(
                        page,
                        posting,
                        result,
                        ApplicationStatus.SUBMIT_UNCONFIRMED,
                        "no confirmation text on the page after Submit",
                        "External submit unconfirmed",
                    )
                result.status = ApplicationStatus.SUBMITTED
                result.screenshot = self.screenshot_fn(page, posting, "submitted")
                return result

            if next_btn is not None:
                if self._click_next_atomically(page, next_btn):
                    form_started = True
                continue

            if not form_started and fields_seen == 0:
                apply_btn = self._visible(page, self.wd.apply_button)
                if apply_btn is not None:
                    self._click_and_settle(page, apply_btn)
                    form_started = True
                    continue

            return self._fail_with_alert(
                page,
                posting,
                result,
                ApplicationStatus.ERROR,
                "unexpected page on external application site",
                "External application error",
            )

        return self._fail_with_alert(
            page,
            posting,
            result,
            ApplicationStatus.ERROR,
            f"external application exceeded {MAX_WORKDAY_STEPS} steps",
            "External application error",
        )
