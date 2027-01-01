"""uOttawa co-op applier: IndEX job board -> posting -> application form, Ottawa first."""

import base64
import json
import os
import re
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, replace
from datetime import date, datetime
from enum import StrEnum
from pathlib import Path
from urllib.parse import urljoin, urlsplit

from playwright.sync_api import BrowserContext, Dialog, Locator, Page, Request, Response
from playwright.sync_api import Error as PlaywrightError

from adapters.apply_fallback import (
    FALLBACK_POST_CLICK_WAIT_MS,
    SIGNIN_REASON,
    ClickableElement,
    classify_post_click,
    collect_clickable_elements,
    is_signin_page,
    pick_apply_element,
    read_signin_signals,
    save_elements_json,
)
from adapters.browser_utils import click_and_follow, first_visible, goto_with_backoff, settle
from adapters.coop_parsing import (
    WINTER_2027_REASON,
    DocumentPrefs,
    FieldAction,
    FieldPlan,
    FormField,
    JobCard,
    Posting,
    RadioGroup,
    canonical_href,
    closed_posting_reason,
    eligibility_skip_reason,
    group_by_location,
    group_radios,
    is_legal_or_eeo_question,
    is_winter_2027_title,
    map_posting,
    plan_field,
    profile_attestation_value,
    unreadable_posting_reason,
)
from adapters.coop_selectors import CoopSelectors
from adapters.uottawa_index import IndexNavigator
from adapters.workday import WorkdayApplier, is_external_host, is_workday_url
from core.config import DEFAULT_EDUCATION_LEVEL, CoopSettings
from core.errors import IndexLoginError, LayoutChangedError, SessionExpiredError
from core.throttle import RateLimiter, Throttle
from engine.cv import CvMaker, JobPosting
from engine.fit import FitChecker
from engine.screening import JobContext, ScreeningAnswerer, ScreeningQuestion

MAX_FORM_STEPS = 8
MAX_FILL_PASSES = 3
MAX_ADVANCE_HOPS = 4
LEGAL_NOTE = "legal/self-identification - add explicit value to profile.json"
_FREE_TEXT_TYPES = frozenset({"text", "textarea", "email", "tel", "url", "search"})
_LEGAL_NEGATION_RE = re.compile(
    r"(?:\b(?:not|no|never|don't|do\s+not|prefer\s+not|decline|none|without|neither)\b|n't\b|\bnon[-\s])",
    re.IGNORECASE,
)
_PLACEHOLDER_OPTION_RE = re.compile(
    r"^(?:no\s+(?:selection|value\s+selected|answer|response|preference)"
    r"|none\s+selected|(?:please\s+)?select\b|choose\b|-+)",
    re.IGNORECASE,
)
# Narrower than _PLACEHOLDER_OPTION_RE: "Choose not to disclose" / "No answer" are real preselected values.
_SELECT_PROMPT_RE = re.compile(
    r"^(?:--+|(?:please\s+)?select\b|choose\s+(?:one|an\s+option)\b"
    r"|no\s+(?:selection|value\s+selected)\b|none\s+selected\b)",
    re.IGNORECASE,
)
FETCH_BASE64_JS = r"""
async (url) => {
  const r = await fetch(url, {credentials: 'include'});
  if (!r.ok) throw new Error(`HTTP ${r.status}`);
  const bytes = new Uint8Array(await r.arrayBuffer());
  let bin = '';
  for (let i = 0; i < bytes.length; i += 0x8000) bin += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
  return btoa(bin);
}
"""
_PDF_POSTING = re.compile(r"DisplayPDF|\.pdf($|\?)", re.IGNORECASE)
EXPAND_PROMPT = (
    "Finished applying to all Ottawa listings. Would you like to expand your search to "
    "listings outside Ottawa? (y/n): "
)

# Label/value pairs from tables (th|td + td) and definition lists, plus page text fallbacks.
EXTRACT_POSTING_JS = r"""
() => {
  const clean = s => (s || '').replace(/\s+/g, ' ').trim();
  const pairs = [];
  document.querySelectorAll('tr').forEach(tr => {
    const cells = tr.querySelectorAll(':scope > th, :scope > td');
    if (cells.length === 2) pairs.push([clean(cells[0].innerText), cells[1].innerText.trim()]);
  });
  document.querySelectorAll('dt').forEach(dt => {
    const dd = dt.nextElementSibling;
    if (dd && dd.tagName === 'DD') pairs.push([clean(dt.innerText), dd.innerText.trim()]);
  });
  const heading = document.querySelector('h1, h2');
  const main = document.querySelector('main, #main, .main, #content') || document.body;
  return {pairs, heading: heading ? clean(heading.innerText) : '', text: main.innerText.slice(0, 20000)};
}
"""

# Tags every visible field with data-coop-idx and describes it, scoped to the form.
ENUMERATE_FIELDS_JS = r"""
(formSelector) => {
  document.querySelectorAll('[data-coop-idx]').forEach(e => e.removeAttribute('data-coop-idx'));
  let root = formSelector ? document.querySelector(formSelector) : null;
  if (!root) {
    const forms = Array.from(document.forms);
    const score = f => f.querySelectorAll('input, textarea, select').length;
    root = forms.sort((a, b) => score(b) - score(a))[0] || document;
  }
  const clean = s => (s || '').replace(/\s+/g, ' ').trim();
  const collectContexts = (el, own, type) => {
    const seen = new Set();
    const structural = [];
    const local = [];
    const add = (bucket, raw) => {
      const t = clean(typeof raw === 'string' ? raw : raw && raw.innerText);
      if (t && t !== own && !seen.has(t)) {
        seen.add(t);
        bucket.push(t.slice(0, 400));
      }
    };
    const isChoice = type === 'radio' || type === 'checkbox';
    const fs = el.closest('fieldset');
    add(structural, fs && fs.querySelector('legend'));
    const row = el.closest('.form-group, .question, .control-group');
    add(
      structural,
      row && row.querySelector(
        '.control-label, .question-text, label:not([for]):not(:has(input, select, textarea))'
      )
    );
    const box = el.closest('table, ul, .radio-group, [role=radiogroup]');
    const isChoiceBox = box && isChoice
      && !box.querySelector('textarea, select, input[type="text"], input[type="email"]');
    if (isChoiceBox) {
      add(structural, box.previousElementSibling);
      add(structural, box.getAttribute('aria-label'));
    }
    const td = el.closest('td');
    const tr = td && td.closest('tr');
    if (td && tr) {
      let cell = td.previousElementSibling;
      while (cell) {
        if (!cell.querySelector('input, textarea, select')) add(local, cell);
        cell = cell.previousElementSibling;
      }
    }
    const ownLabels = el.labels ? Array.from(el.labels) : [];
    const anchor = el.closest('label') && el.closest('label').contains(el) ? el.closest('label') : el;
    // Adds preceding text above `start`; returns false once another question's control is reached.
    const controlSel = 'input:not([type="hidden"]), textarea, select';
    // Inline text between checkboxes captions an option; block text starts a new question.
    let blockText = false;
    const walkSiblings = start => {
      for (let sib = start.previousElementSibling; sib; sib = sib.previousElementSibling) {
        if (sib.tagName === 'BR' || ownLabels.includes(sib)) continue;
        if (type === 'checkbox' && sib.control && sib.control.type === 'checkbox') {
          if (blockText) return false;
          continue;
        }
        const other = sib.matches && sib.matches(controlSel)
          ? sib
          : (sib.querySelector && sib.querySelector(controlSel));
        if (!other) {
          add(local, sib);
          if (clean(sib.innerText) && !sib.matches('span, small, em, i')) blockText = true;
          continue;
        }
        const sameList = (type === 'checkbox' && other.type === 'checkbox' && !blockText)
          || (isChoice && el.name && other.name === el.name);
        if (!sameList) return false;
      }
      return true;
    };
    let node = anchor;
    while (node && node !== root && walkSiblings(node) && !local.some(t => t.includes('?'))) {
      node = node.parentElement;
    }
    const primary = local.find(t => t.includes('?')) || structural[0] || local[0] || '';
    return { groupLabel: primary, structuralContexts: structural, siblingContexts: local };
  };
  const sectionHeading = el => {
    for (let node = el; node && node !== root; node = node.parentElement) {
      let sib = node.previousElementSibling;
      for (let n = 0; sib && n < 3; n++, sib = sib.previousElementSibling) {
        const t = clean(sib.innerText);
        if (t && t.length < 60) return t;
      }
    }
    return '';
  };
  const out = [];
  let idx = 0;
  for (const el of root.querySelectorAll('input, textarea, select')) {
    const type = (el.getAttribute('type') || (el.tagName === 'INPUT' ? 'text' : el.tagName)).toLowerCase();
    if (['hidden', 'submit', 'button', 'image', 'reset'].includes(type)) continue;
    if (el.disabled || (el.offsetParent === null && type !== 'file')) continue;
    let label = el.labels && el.labels.length ? Array.from(el.labels).map(l => l.innerText).join(' ') : '';
    if (!label) label = el.getAttribute('aria-label') || '';
    if (!label && el.getAttribute('aria-labelledby')) {
      label = el.getAttribute('aria-labelledby').split(/\s+/)
        .map(id => (document.getElementById(id) || {}).innerText || '').join(' ');
    }
    if (!label) {
      const row = el.closest('tr, .form-group, .control-group, li');
      const head = row && row.querySelector('th, label, .control-label');
      if (head && !head.contains(el) && !head.querySelector('input, select, textarea')) {
        label = head.innerText;
      }
    }
    label = clean(label);
    if (type === 'file') {
      const heading = sectionHeading(el);  // may be the input's own label
      if (!label.includes(heading)) label = clean(`${heading} ${label}`);
    }
    const ctx = collectContexts(el, label, type);
    el.setAttribute('data-coop-idx', String(idx));
    out.push({
      idx, tag: el.tagName.toLowerCase(), type, name: el.name || '', label,
      maxlength: el.maxLength > 0 ? el.maxLength : null,
      required: el.required || el.getAttribute('aria-required') === 'true',
      value: el.value || '', checked: !!el.checked,
      options: el.tagName === 'SELECT'
        ? Array.from(el.options).map(o => ({value: o.value, text: clean(o.text)})) : [],
      group_label: ctx.groupLabel,
      structural_contexts: ctx.structuralContexts,
      sibling_contexts: ctx.siblingContexts,
    });
    idx++;
  }
  return out;
}
"""


class ApplicationStatus(StrEnum):
    PREVIEW = "previewed"
    DRY_RUN = "dry_run_complete"
    SUBMITTED = "submitted"
    DECLINED = "declined_at_confirmation"
    SKIPPED_BY_USER = "skipped_by_user"
    SKIPPED_TIMEOUT = "skipped_timeout"
    ALREADY_APPLIED = "already_applied"
    NO_APPLY_BUTTON = "no_application_form"
    POSTING_CLOSED = "posting_closed"
    NEEDS_YOU = "needs_you"
    PDF_POSTING = "pdf_posting"
    SKIPPED_NEEDS_REVIEW = "skipped_needs_review"
    SKIPPED_LOW_FIT = "skipped_low_fit"
    SKIPPED_ELIGIBILITY = "skipped_eligibility"
    SUBMIT_UNCONFIRMED = "submit_unconfirmed"
    ERROR = "error"


@dataclass(frozen=True)
class ManualItem:
    label: str
    note: str
    required: bool


@dataclass(frozen=True)
class Approval:
    """Who decided a submit, and when. needs_review: refused because something is uncertain."""

    approved: bool
    by: str
    at: str
    reason: str = ""
    needs_review: bool = False


def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


@dataclass
class ApplicationResult:
    group: str
    job_id: str
    title: str
    company: str
    location: str
    status: ApplicationStatus
    deadline: str = ""
    reason: str = ""
    answers: dict[str, str] = field(default_factory=dict)
    manual: list[ManualItem] = field(default_factory=list)
    screenshot: str = ""
    cv_path: str = ""
    cover_letter_path: str = ""
    dialogs: list[str] = field(default_factory=list)
    fit_score: int | None = None
    fit_source: str = ""
    fit_reasons: list[str] = field(default_factory=list)
    fit_red_flags: list[str] = field(default_factory=list)
    min_fit: int | None = None
    approval: Approval | None = None
    term: str = ""
    entered_values: dict[str, str] = field(default_factory=dict)
    external_url: str = ""

    @classmethod
    def for_card(cls, group: str, card: JobCard, status: ApplicationStatus, **kwargs) -> "ApplicationResult":
        return cls(group, "", card.title, card.organization, card.location, status, **kwargs)

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class _RunState:
    applied: set[str]
    max_applications: int
    attempted: int = 0

    @property
    def capped(self) -> bool:
        return self.attempted >= self.max_applications


def _safe_name(text: str) -> str:
    return re.sub(r"[^\w.-]+", "_", text)[:60] or "posting"


def _site(url: str) -> str:
    """Registrable domain, so every *.uottawa.ca host (IndEX, its SSO relays) counts as one site."""
    return ".".join((urlsplit(url).hostname or "").split(".")[-2:])


def _is_main_frame(request: Request) -> bool:
    try:
        return request.frame.parent_frame is None
    except PlaywrightError:  # a popup's first navigation is requested before its frame exists
        return True


def _ask_yes_no(prompt: str) -> bool:
    try:
        return input(prompt).strip().lower() in ("y", "yes")
    except EOFError:  # no interactive terminal: always the safe answer
        print("(no interactive input available - treating as 'n')")
        return False


def _match_legal_choice(
    options: Sequence[tuple[str, str]], target: str, *, require_nonempty_value: bool = False
) -> tuple[str, str] | None:
    """Match a profile legal/EEO value against visible labels only (never raw value attributes)."""
    wanted = target.replace("\u2019", "'").strip().lower()
    if not wanted:
        return None
    candidates = [
        (value, text)
        for value, text in options
        if text.strip() and (not require_nonempty_value or value.strip())
    ]
    for value, text in candidates:
        norm = text.replace("\u2019", "'").strip().lower()
        if norm == wanted and not _PLACEHOLDER_OPTION_RE.match(norm):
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
    whole = re.compile(rf"(?<!\w){re.escape(wanted)}(?!\w)", re.IGNORECASE)
    wanted_negative = bool(_LEGAL_NEGATION_RE.search(wanted))
    partial = [
        (value, text)
        for value, text in candidates
        if whole.search(text.replace("\u2019", "'"))
        and (wanted_negative or not _LEGAL_NEGATION_RE.search(text.replace("\u2019", "'")))
    ]
    return partial[0] if len(partial) == 1 else None


def _preselected_field_value(field_: FormField) -> str:
    if field_.type == "checkbox":
        return (field_.label or field_.value or "checked") if field_.checked else ""
    if field_.tag == "select":
        if not field_.value.strip():
            return ""
        selected_text = next((text for val, text in field_.options if val == field_.value), field_.value)
        if _SELECT_PROMPT_RE.match(selected_text.strip()):
            return ""
        return selected_text
    return field_.value.strip()


def _manual_item(label: str, note: str, required: bool, preselected: str = "") -> ManualItem:
    if preselected:
        return ManualItem(label, f"portal preselected {preselected!r} - {note}", True)
    return ManualItem(label, note, required)


class UOttawaCoopApplier:
    def __init__(
        self,
        context: BrowserContext,
        page: Page,
        settings: CoopSettings,
        selectors: CoopSelectors,
        profile: dict,
        answerer: ScreeningAnswerer,
        confirm: Callable[[str], bool] | None = None,
        interactive: bool = True,
        cv_maker: CvMaker | None = None,
        approver: Callable[[ApplicationResult], Approval] | None = None,
        fit_checker: FitChecker | None = None,
    ) -> None:
        self.context = context
        self.page = page
        self.settings = settings
        self.selectors = selectors
        self.profile = profile
        self.answerer = answerer
        self.confirm = confirm or _ask_yes_no
        self.cv_maker = cv_maker
        self.approver = approver  # replaces the terminal prompt (phone)
        self.fit_checker = fit_checker
        self.throttle = Throttle(settings.min_delay, settings.max_delay)
        self.rate_limiter = RateLimiter(settings.seconds_between_applications)
        self.documents = DocumentPrefs(
            settings.resume_path,
            settings.transcript_path,
            settings.resume_doc_name,
            settings.transcript_doc_name,
            settings.cover_letter_doc_name,
        )
        self.navigator = IndexNavigator(
            context, settings, selectors, self.throttle, interactive, self.capture_failure
        )
        self.workday = WorkdayApplier(
            context=context,
            settings=settings,
            selectors=selectors,
            profile=profile,
            answerer=answerer,
            documents_for=self._documents_for,
            throttle=self.throttle,
            confirm=self.confirm,
            capture_failure=self.capture_failure,
            screenshot_fn=self._screenshot,
            enumerate_fields=self._fields,
            approver=approver,
        )
        self._board: Page | None = None
        self._board_url = ""
        self._current_term = ""
        self._last_http_status: int | None = None
        self._last_requested_url = ""
        self._dialogs: list[str] = []
        self.results: list[ApplicationResult] = []  # kept so a run that fails midway can still be reported
        self.on_progress: Callable[[], None] | None = None  # e.g. keeps the run lock fresh
        # Never let a portal confirm() submit anything on our behalf.
        context.on("page", lambda p: p.on("dialog", self._dismiss_dialog))
        page.on("dialog", self._dismiss_dialog)
        settings.log_dir.mkdir(parents=True, exist_ok=True)

    def _dismiss_dialog(self, dialog: Dialog) -> None:
        self._dialogs.append(dialog.message[:200])
        print(f"  Portal dialog dismissed: {dialog.message[:120]!r}")
        dialog.dismiss()

    # ------------------------------------------------------------------ session + board

    def _is_employer_url(self, url: str) -> bool:
        index_sites = (_site(self.settings.base_url), _site(self._board_url))
        return is_external_host(url, index_sites, self.navigator.selectors.login_hosts)

    def _is_direct_sso_href(self, base_url: str, raw_href: str) -> bool:
        try:
            return bool(raw_href) and self.navigator.is_sso_url(urljoin(base_url, raw_href))
        except ValueError:  # malformed host, e.g. http://[company-site]/apply
            return False

    @contextmanager
    def _employer_hops(self, start_url: str = "") -> Iterator[list[str]]:
        """Collect the employer URLs a navigation passes through, starting page included.

        A Microsoft sign-in reached through one is the employer's; otherwise the IndEX session expired.
        """
        hops = [start_url] if self._is_employer_url(start_url) else []

        def record(request: Request) -> None:
            if (
                request.is_navigation_request()
                and _is_main_frame(request)
                and self._is_employer_url(request.url)
            ):
                hops.append(request.url)

        self.context.on("request", record)
        try:
            yield hops
        finally:
            self.context.remove_listener("request", record)

    def save_session(self) -> None:
        self.settings.auth_path.parent.mkdir(parents=True, exist_ok=True)
        self.context.storage_state(path=str(self.settings.auth_path))

    def login(self) -> Page:
        """SSO (+MFA if needed) -> dashboard -> IndEX Jobs -> IndEX login. Returns the job board."""
        board = self.navigator.open_job_board(self.page)
        self.save_session()
        print(f"Job board ready: {board.url}")
        return board

    def _filter_board(self, term: str) -> bool:
        self._current_term = term
        if not self.navigator.apply_filters(self._board, term=term):
            return False
        self._board_url = self._board.url
        return True

    def _open_filtered_board(self, term: str | None = None) -> bool:
        self._board = self.login()
        return self._filter_board(term or self._current_term or self.settings.term)

    def _restore_board(self) -> None:
        board = self._board
        try:
            goto_with_backoff(board, self._board_url)
            settle(board)
            if not self.navigator.board_ready(board):
                self.navigator.login_index(board)
            self.navigator.apply_filters(board, term=self._current_term or self.settings.term)
        except (PlaywrightError, LayoutChangedError) as exc:
            print(f"  Board restore failed ({str(exc).splitlines()[0]}); reopening from the dashboard.")
            self._open_filtered_board(self._current_term or self.settings.term)

    def _return_to_board(self, work: Page | None) -> None:
        keep = {id(self.page), id(self._board)}
        for p in list(self.context.pages):
            if id(p) not in keep:
                p.close()
        if work is self._board or not self.navigator.board_ready(self._board):
            self._restore_board()

    def _open_card(self, card: JobCard) -> Page:
        board = self._board
        self._last_http_status = None
        self._last_requested_url = ""
        # Re-scrape so data-coop-card tags are fresh even after the board re-rendered.
        current = next((c for c in self.navigator.scrape_cards(board) if c.key == card.key), None)
        if current is None:
            raise LayoutChangedError("Listing is no longer on the filtered board.")
        with self._employer_hops() as hops:
            if canonical_href(current.href):
                work = self.context.new_page()
                self._last_requested_url = current.resolved_href or urljoin(board.url, current.href.strip())
                self._last_http_status = goto_with_backoff(work, self._last_requested_url, referer=board.url)
                settle(work)
            else:
                card_link = board.locator(f'[data-coop-card="{current.idx}"]')
                work = click_and_follow(self.context, board, card_link)
        if not hops:
            self.navigator.check_session(work)
        self.throttle.pause()
        return work

    def read_posting(self, page: Page, card: JobCard) -> Posting:
        raw = page.evaluate(EXTRACT_POSTING_JS)
        posting = map_posting(raw["pairs"], page.url, raw["heading"], raw["text"])
        return replace(
            posting,
            title=card.title or posting.title,
            company=card.organization or posting.company,
            programs=posting.programs or card.programs,
        )

    # ------------------------------------------------------------------ form filling

    def _fields(self, page: Page) -> list[FormField]:
        raw = page.evaluate(ENUMERATE_FIELDS_JS, self.selectors.application_form)
        self._field_contexts = {
            int(r["idx"]): (
                tuple(str(t) for t in r.get("structural_contexts", []) if str(t).strip()),
                tuple(str(t) for t in r.get("sibling_contexts", []) if str(t).strip()),
            )
            for r in raw
        }
        return [FormField.from_dom(r) for r in raw]

    def _has_form(self, page: Page) -> bool:
        fields = self._fields(page)
        rich = any(f.tag in ("textarea", "select") or f.type in ("file", "radio") for f in fields)
        return rich or sum(f.type in ("text", "email", "tel") for f in fields) >= 2

    def _advance_to_form(self, page: Page) -> tuple[str, Page, str]:
        """Click through intermediary pages (Apply / Continue to Application / redirect notice)."""
        clicked_any = False
        for _ in range(MAX_ADVANCE_HOPS):
            if is_workday_url(page.url) or self._has_form(page):
                return "form", page, ""
            button = first_visible(
                [page.locator(self.selectors.apply_button).filter(visible=True)], timeout_ms=4000
            )
            if button is None:
                if clicked_any and self._on_signin_page(page):
                    return "needs_you", page, SIGNIN_REASON
                return "no_application_form", page, ""
            text = (button.inner_text() or button.get_attribute("value") or "").strip()
            raw_href = (button.get_attribute("href") or "").strip()
            direct_sso = self._is_direct_sso_href(page.url, raw_href)
            print(f"  Clicking '{text[:50]}'")
            with self._employer_hops(page.url) as hops:
                page = click_and_follow(self.context, page, button)
            clicked_any = True
            if not hops and not direct_sso:
                self.navigator.check_session(page)
            if is_workday_url(page.url):  # its own flow waits for the manual sign-in
                return "form", page, ""
            if self._on_signin_page(page):
                return "needs_you", page, SIGNIN_REASON
            self.throttle.pause()
        return "form" if self._has_form(page) else "no_application_form", page, ""

    def _on_signin_page(self, page: Page) -> bool:
        signals = read_signin_signals(page)
        has_apply = page.locator(self.selectors.apply_button).filter(visible=True).first.is_visible()
        return is_signin_page(
            url=page.url,
            is_sso=self.navigator.on_sso(page),
            has_password_input=signals.has_password_input,
            has_email_only_prompt=signals.has_email_only_prompt,
            is_application_page=self._has_form(page) or has_apply,
            heading=signals.heading,
            body_text=page.inner_text("body"),
            has_apply_control=has_apply,
        )

    def _inspect_post_click(self, before_url: str, page: Page) -> tuple[str, str]:
        if is_workday_url(page.url):
            return "form", ""
        try:
            has_form = self._has_form(page)
            body_text = page.inner_text("body")
            signals = read_signin_signals(page)
        except PlaywrightError:
            return "no_application_form", ""
        return classify_post_click(
            before_url=before_url,
            after_url=page.url,
            is_sso=self.navigator.on_sso(page),
            has_password_input=signals.has_password_input,
            has_form=has_form,
            body_text=body_text,
            has_email_only_prompt=signals.has_email_only_prompt,
            heading=signals.heading,
        )

    def _click_fallback_control(self, page: Page, target: Locator) -> tuple[str, Page, str]:
        before_pages = list(self.context.pages)
        before_url = page.url
        try:
            target.click()
        except PlaywrightError as exc:
            first_line = str(exc).splitlines()[0] if str(exc) else type(exc).__name__
            print(f"  Fallback Apply click failed ({first_line}).")
            return "no_application_form", page, f"fallback Apply click failed: {first_line}"
        deadline = time.monotonic() + FALLBACK_POST_CLICK_WAIT_MS / 1000
        active = page
        while True:
            opened = [p for p in self.context.pages if p not in before_pages]
            if opened and active is page:
                active = opened[-1]
                settle(active, timeout_ms=5000)
            elif active.url != before_url:
                settle(active, timeout_ms=5000)
            outcome, detail = self._inspect_post_click(before_url, active)
            if outcome in ("form", "needs_you"):
                return outcome, active, detail
            if time.monotonic() >= deadline:
                return "no_application_form", active, detail
            active.wait_for_timeout(250)

    def _fallback_apply(self, page: Page) -> tuple[str, Page, str, list[ClickableElement]]:
        elements, frame_by_idx = collect_clickable_elements(page)
        pick = pick_apply_element(self.answerer.llm, elements, timeout=self.settings.llm_answer_timeout)
        if pick.error:
            print(f"  {pick.error}; falling back.")
            return (
                "no_application_form",
                page,
                f"no Apply button or form found ({pick.error})",
                elements,
            )
        if pick.element is None:
            if pick.reason:
                print(f"  Apply fallback skipped ({pick.reason}).")
            return "no_application_form", page, "", elements

        frame = frame_by_idx.get(pick.element.index)
        if frame is None:
            return "no_application_form", page, "", elements
        print(f"  Clicking fallback '{pick.element.text[:50]}'")
        locator = frame.locator(f'[data-coop-apply-idx="{pick.element.index}"]')
        direct_sso = self._is_direct_sso_href(page.url, pick.element.href)
        with self._employer_hops(page.url) as hops:
            outcome, after_page, detail = self._click_fallback_control(page, locator)
        if not hops and not direct_sso:
            self.navigator.check_session(after_page)
        if outcome == "no_application_form":
            return (
                outcome,
                after_page,
                detail or "clicked Apply control but no application form appeared",
                elements,
            )
        return outcome, after_page, detail, elements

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

    def _fill_legal_field(self, page: Page, field_: FormField, result: ApplicationResult) -> None:
        """Legal and EEO answers come only from explicit profile.json values, never from the model."""
        name = field_.display_name
        locator = page.locator(f'[data-coop-idx="{field_.idx}"]')
        preselected = _preselected_field_value(field_)
        explicit = profile_attestation_value(name, self.profile)
        note = ""
        entered = explicit or ""
        if explicit is None:
            note = LEGAL_NOTE
        elif field_.tag == "select":
            match = _match_legal_choice(field_.options, explicit, require_nonempty_value=True)
            if match is None:
                note = f"no option matching profile value {explicit!r}"
            else:
                locator.select_option(value=match[0])
                entered = match[1]
        elif field_.type == "checkbox":
            if _match_legal_choice([("", field_.label)], explicit) is None:
                note = "legal/self-identification checkbox - confirm yourself"
            else:
                locator.check()
                entered = field_.label
        elif field_.type not in _FREE_TEXT_TYPES:
            note = "profile value does not fit this field - fill yourself"
        else:
            try:
                filled = locator.is_editable() and self._type_into(locator, explicit)
            except PlaywrightError:
                filled = False
            if not filled:
                note = "profile value does not fit this field - fill yourself"
        if note:
            result.manual.append(_manual_item(name, note, field_.required, preselected))
            return
        print(f"    [profile] {name[:70]}")
        result.answers[name] = result.entered_values[name] = entered
        self.throttle.pause()

    def _execute(self, page: Page, plan: FieldPlan, job: JobContext, result: ApplicationResult) -> None:
        field_ = plan.field
        name = field_.display_name
        locator = page.locator(f'[data-coop-idx="{field_.idx}"]')

        if plan.action is FieldAction.CHOICE:
            return
        # Before SKIP: a preselected legal answer is the portal's default, not the profile's.
        if field_.type != "file":
            if is_legal_or_eeo_question(name):
                self._fill_legal_field(page, field_, result)
                return
            structural, sibling = getattr(self, "_field_contexts", {}).get(field_.idx, ((), ()))
            # Keep standard profile inputs (empty or prefilled, e.g. Last Name) working under an EEO banner.
            is_profile_field = plan.action is FieldAction.PROFILE or (
                plan.action is FieldAction.SKIP
                and field_.type in _FREE_TEXT_TYPES
                and bool(field_.value.strip())
                and plan_field(replace(field_, value=""), self.profile, self.documents).action
                is FieldAction.PROFILE
            )
            contexts = list(structural) if is_profile_field else [*structural, *sibling]
            if not is_profile_field and field_.group_label and field_.group_label not in contexts:
                contexts.insert(0, field_.group_label)
            legal_ctx = next(
                (
                    c
                    for c in contexts
                    if is_legal_or_eeo_question(c) or is_legal_or_eeo_question(f"{c} {name}")
                ),
                "",
            )
            if legal_ctx:
                result.manual.append(
                    _manual_item(legal_ctx, LEGAL_NOTE, field_.required, _preselected_field_value(field_))
                )
                return
            select_options = " ".join(text for _, text in field_.options)
            if select_options and is_legal_or_eeo_question(" ".join([*contexts, name, select_options])):
                result.manual.append(
                    _manual_item(name, LEGAL_NOTE, field_.required, _preselected_field_value(field_))
                )
                return
            bare_choice_checkbox = field_.type == "checkbox" and field_.label.strip().lower() in (
                "yes",
                "no",
                "oui",
                "non",
            )
            if (not field_.label.strip() or bare_choice_checkbox) and plan.action not in (
                FieldAction.PROFILE,
                FieldAction.SELECT,
                FieldAction.UPLOAD,
            ):
                result.manual.append(
                    _manual_item(
                        field_.group_label or name,
                        "question label not detected - fill yourself",
                        field_.required,
                        _preselected_field_value(field_),
                    )
                )
                return
        if plan.action is FieldAction.SKIP:
            return
        if plan.action is FieldAction.MANUAL:
            result.manual.append(ManualItem(name, plan.note, field_.required))
            return
        if plan.action is FieldAction.SELECT:
            locator.select_option(value=plan.value)
            print(f"    [select] {name} -> {plan.note}")
        elif plan.action is FieldAction.UPLOAD:
            locator.set_input_files(plan.value)
            print(f"    [upload] {name} -> {Path(plan.value).name}")
        elif plan.action is FieldAction.PROFILE:
            if not self._type_into(locator, plan.value):
                result.manual.append(ManualItem(name, "value did not stick", field_.required))
            print(f"    [profile] {name}")
        elif plan.action is FieldAction.LLM:
            question = ScreeningQuestion(name, plan.max_words, plan.max_chars)
            print(f"    [qwen] {name[:70]}")
            answer = self.answerer.answer(job, question)
            if not answer:
                result.manual.append(ManualItem(name, "model returned no answer", field_.required))
                return
            if not self._type_into(locator, answer):
                result.manual.append(ManualItem(name, "rich-text field rejected input", field_.required))
            result.answers[name] = answer
        self.throttle.pause()

    def _answer_radio(
        self, page: Page, group: RadioGroup, job: JobContext, result: ApplicationResult
    ) -> None:
        option_labels = [o.label for o in group.options if o.label]
        option_label_set = {lbl.strip().lower() for lbl in option_labels}
        preselected = next((o.label or o.value for o in group.options if o.checked), "")
        contexts: list[str] = []
        ctx_map = getattr(self, "_field_contexts", {})
        for opt in group.options:
            structural, sibling = ctx_map.get(opt.idx, ((), ()))
            for ctx in (*structural, *sibling):
                if ctx not in contexts:
                    contexts.append(ctx)
        question = group.question.strip()
        if not question or question == group.name or question.lower() in option_label_set:
            result.manual.append(
                _manual_item(
                    group.question,
                    "question label not detected - choose yourself",
                    group.required,
                    preselected,
                )
            )
            return
        if is_legal_or_eeo_question(group.question):
            self._answer_legal_radio(page, group, result)
            return
        legal_ctx = next((c for c in contexts if is_legal_or_eeo_question(c)), "")
        if legal_ctx:
            result.manual.append(_manual_item(legal_ctx, LEGAL_NOTE, group.required, preselected))
            return
        if is_legal_or_eeo_question(" ".join([group.question, *option_labels])):
            result.manual.append(_manual_item(group.question, LEGAL_NOTE, group.required, preselected))
            return
        if group.answered:
            return
        options = [o.label or o.value for o in group.options]
        print(f"    [qwen-choice] {group.question[:70]}")
        choice = self.answerer.choose(job, group.question, options)
        if choice is None:
            result.manual.append(ManualItem(group.question, "model unsure - choose yourself", group.required))
            return
        page.locator(f'[data-coop-idx="{group.options[choice].idx}"]').check()
        result.answers[group.question] = options[choice]
        self.throttle.pause()

    def _answer_legal_radio(self, page: Page, group: RadioGroup, result: ApplicationResult) -> None:
        preselected = next((o.label or o.value for o in group.options if o.checked), "")
        explicit = profile_attestation_value(group.question, self.profile)
        if explicit is None:
            result.manual.append(_manual_item(group.question, LEGAL_NOTE, group.required, preselected))
            return
        options = [(o.value, o.label) for o in group.options]
        match = _match_legal_choice(options, explicit)
        if match is None:
            note = f"no option matching profile value {explicit!r}"
            result.manual.append(_manual_item(group.question, note, group.required, preselected))
            return
        # Index the whole pair: radios without a value attribute all report "on".
        page.locator(f'[data-coop-idx="{group.options[options.index(match)].idx}"]').check()
        print(f"    [profile] {group.question[:70]}")
        result.answers[group.question] = result.entered_values[group.question] = match[1]
        self.throttle.pause()

    def _documents_for(self, result: ApplicationResult) -> DocumentPrefs:
        docs = self.documents
        if result.cv_path and Path(result.cv_path).is_file() and result.cv_path.lower().endswith(".pdf"):
            docs = replace(docs, resume_path=Path(result.cv_path))
        if (
            result.cover_letter_path
            and Path(result.cover_letter_path).is_file()
            and result.cover_letter_path.lower().endswith(".pdf")
        ):
            docs = replace(docs, cover_letter_path=Path(result.cover_letter_path))
        return docs

    def _fill_current_step(
        self, page: Page, job: JobContext, result: ApplicationResult, handled: set
    ) -> None:
        if self._is_employer_url(page.url):  # legal/EEO answers come only from profile.json there
            self.workday.fill_step(page, job, result, handled)
            return
        # Re-enumerate after each pass: selects/uploads can reveal dependent fields.
        docs = self._documents_for(result)
        for _ in range(MAX_FILL_PASSES):
            fields = self._fields(page)
            pending = [f for f in fields if f.key not in handled]
            if not pending:
                return
            for form_field in pending:
                handled.add(form_field.key)
                self._execute(page, plan_field(form_field, self.profile, docs), job, result)
            for group in group_radios(pending):
                self._answer_radio(page, group, job, result)

    def _screenshot(self, page: Page, posting: Posting, stage: str) -> str:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        path = self.settings.log_dir / f"{_safe_name(posting.job_id)}-{stage}-{stamp}.png"
        page.screenshot(path=str(path), full_page=True)
        return str(path)

    def _needs_you(
        self, page: Page, posting: Posting, result: ApplicationResult, reason: str
    ) -> ApplicationResult:
        result.status = ApplicationStatus.NEEDS_YOU
        result.reason = reason
        result.screenshot = self._screenshot(page, posting, "needs-you")
        return result

    def capture_failure(self, page: Page, label: str) -> str:
        """Screenshot + HTML for diagnosis. Typed passwords are DOM properties, not serialised."""
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        base = self.settings.log_dir / f"error-{_safe_name(label)}-{stamp}"
        try:
            page.screenshot(path=f"{base}.png", full_page=True)
            Path(f"{base}.html").write_text(page.content(), encoding="utf-8")
        except PlaywrightError:
            return ""
        return f"{base}.png"

    def _confirm_submit(self, result: ApplicationResult) -> Approval:
        print(f"\n  Ready to submit: {result.title} @ {result.company} (deadline {result.deadline or 'n/a'})")
        for label, answer in result.answers.items():
            print(f"    Q: {label[:90]}\n    A: {answer[:300]}{'...' if len(answer) > 300 else ''}")
        for item in result.manual:
            flag = "REQUIRED" if item.required else "optional"
            print(f"    [needs you, {flag}] {item.label[:80]} - {item.note}")
        if self.approver is not None:
            from adapters.coop_approval import AUTO_SUBMIT_DISABLED, TelegramApprover

            decision = self.approver(result)
            if decision.approved and not isinstance(self.approver, TelegramApprover):
                return Approval(
                    False, decision.by or "auto", now_iso(), AUTO_SUBMIT_DISABLED, needs_review=True
                )
            return decision
        if result.manual:
            print("  Fix the fields above in the browser window before confirming.")
        return Approval(self.confirm("  Submit this application? [y/N]: "), "terminal", now_iso())

    def apply(
        self, page: Page, posting: Posting, result: ApplicationResult, *, dry_run: bool, auto_confirm: bool
    ) -> ApplicationResult:
        """Fill the form, then ask before Submit. auto_confirm is accepted but never skips that question."""
        if re.search(self.selectors.already_applied_regex, page.inner_text("body"), re.IGNORECASE):
            result.status = ApplicationStatus.ALREADY_APPLIED
            return result
        self._dialogs.clear()
        # These hooks can be reassigned after construction.
        self.workday.approver, self.workday.confirm = self.approver, self.confirm
        self.workday.answerer, self.workday.profile = self.answerer, self.profile
        outcome, form_page, detail = self._advance_to_form(page)
        if outcome == "no_application_form":
            outcome, form_page, detail, elements = self._fallback_apply(form_page)
            if outcome == "no_application_form":
                result.status = ApplicationStatus.NO_APPLY_BUTTON
                result.reason = (
                    detail
                    or "no Apply button or form found (closed, external, or selectors need calibration)"
                )
                result.screenshot = self._screenshot(form_page, posting, "no-form")
                save_elements_json(Path(result.screenshot).with_suffix(".elements.json"), elements)
                return result
        if outcome == "needs_you":
            return self._needs_you(form_page, posting, result, detail)
        if is_workday_url(form_page.url):
            return self.workday.apply(form_page, posting, result, dry_run=dry_run)

        job = JobContext(posting.title, posting.company, posting.description)
        handled: set = set()
        for _ in range(MAX_FORM_STEPS):
            self._fill_current_step(form_page, job, result, handled)
            submit = form_page.locator(self.selectors.submit_button).filter(visible=True).first
            if submit.is_visible():
                break
            next_step = form_page.locator(self.selectors.next_step_button).filter(visible=True).first
            if not next_step.is_visible():
                raise LayoutChangedError("Application form shows neither a Next nor a Submit button.")
            with self._employer_hops(form_page.url) as hops:
                next_step.click()
                settle(form_page)
            if not hops:
                self.navigator.check_session(form_page)
            if self.navigator.on_sso(form_page):
                return self._needs_you(
                    form_page, posting, result, "employer sign-in required to continue the application"
                )
            if is_workday_url(form_page.url):
                return self.workday.apply(form_page, posting, result, dry_run=dry_run)
            self.throttle.pause()
        else:
            raise LayoutChangedError(f"Application form exceeded {MAX_FORM_STEPS} steps.")
        external = self._is_employer_url(form_page.url)
        if external:
            result.external_url = form_page.url
        if self._dialogs:
            result.dialogs = list(self._dialogs)
            result.reason = f"portal dialog(s) dismissed: {'; '.join(self._dialogs)}"

        if dry_run:
            result.screenshot = self._screenshot(form_page, posting, "dry-run")
            result.reason = result.reason or "stopped before Submit (dry run)"
            return result

        result.screenshot = self._screenshot(form_page, posting, "pre-submit")
        result.approval = self.workday.request_approval(result) if external else self._confirm_submit(result)
        if not result.approval.approved:
            review = result.approval.needs_review
            result.status = ApplicationStatus.SKIPPED_NEEDS_REVIEW if review else ApplicationStatus.DECLINED
            result.reason = result.approval.reason or result.reason
            return result
        sso_redirected = False

        def _watch_response(resp: Response) -> None:
            nonlocal sso_redirected
            if (
                resp.request.is_navigation_request()
                and resp.request.frame == form_page.main_frame
                and (
                    self.navigator.is_sso_url(resp.url)
                    or self.navigator.is_sso_url(resp.headers.get("location", ""))
                )
            ):
                sso_redirected = True

        form_page.on("response", _watch_response)
        clicked = False
        try:
            try:
                # Wait for the post-submit navigation (and any 302 redirect) to finish before checking.
                with form_page.expect_navigation(wait_until="load", timeout=5000):
                    submit.click()
                    clicked = True
            except PlaywrightError:
                if not clicked:
                    raise
            settle(form_page)
        finally:
            form_page.remove_listener("response", _watch_response)
        self.throttle.pause(2)
        # Unconfirmed submits are never recorded as applied, so they're retried and shown to you.
        if sso_redirected or self.navigator.on_sso(form_page):
            result.status = ApplicationStatus.SUBMIT_UNCONFIRMED
            result.reason = "session expired after Submit"
            result.screenshot = self._screenshot(form_page, posting, "submit-unconfirmed")
            return result
        if form_page.locator(self.selectors.submit_button).filter(visible=True).first.is_visible():
            # e.g. "This field is required" kept the form open: not applied, don't record it.
            result.status = ApplicationStatus.ERROR
            result.reason = "form still open after Submit (validation error?); check the screenshot"
            result.screenshot = self._screenshot(form_page, posting, "submit-failed")
            return result
        if not re.search(self.selectors.submitted_regex, form_page.inner_text("body"), re.IGNORECASE):
            result.status = ApplicationStatus.SUBMIT_UNCONFIRMED
            result.reason = "no confirmation text on the page after Submit"
            result.screenshot = self._screenshot(form_page, posting, "submit-unconfirmed")
            return result
        result.status = ApplicationStatus.SUBMITTED
        result.screenshot = self._screenshot(form_page, posting, "submitted")
        return result

    # ------------------------------------------------------------------ orchestration

    def _load_applied(self) -> set[str]:
        path = self.settings.applied_log_path
        if not path.exists():
            return set()
        return set(json.loads(path.read_text(encoding="utf-8")))

    def _save_applied(self, applied: set[str]) -> None:
        path = self.settings.applied_log_path
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(sorted(applied), indent=2), encoding="utf-8")
        os.replace(tmp, path)  # atomic: a crash mid-write never leaves a truncated log

    def _save_pdf_posting(self, card: JobCard, result: ApplicationResult) -> ApplicationResult:
        """IndEX-hosted PDF postings carry their own instructions; save them for the human."""
        result.status = ApplicationStatus.PDF_POSTING
        url = urljoin(self._board.url, card.href)
        try:
            data = self._board.evaluate(FETCH_BASE64_JS, url)  # same-origin fetch with the session
            path = self.settings.log_dir / f"posting-{_safe_name(card.title)}.pdf"
            path.write_bytes(base64.b64decode(data))
            result.reason = f"PDF posting - apply per its instructions: {path}"
        except PlaywrightError as exc:
            result.reason = f"PDF posting at {url} (download failed: {str(exc).splitlines()[0]})"
        return result

    def _make_cv(self, posting: Posting, result: ApplicationResult) -> None:
        """Tailored CV for this posting (coop.py run --cvs). A failure never stops the run."""
        if self.cv_maker is None:
            return
        try:
            out = self.cv_maker.make(
                JobPosting(posting.title, posting.company, posting.description, job_id=posting.job_id),
                date.today(),
            )
        except (OSError, PlaywrightError, ValueError) as exc:
            print(f"  CV not made: {str(exc).splitlines()[0]}")
            return
        result.cv_path = str(out.pdf or out.folder)
        if out.cover_letter_pdf:
            result.cover_letter_path = str(out.cover_letter_pdf)
        note = f" ({len(out.warnings)} warning(s) in report.json)" if out.warnings else ""
        print(f"  Tailored CV: {result.cv_path}{note}")

    def _check_fit(self, posting: Posting, result: ApplicationResult) -> bool:
        """Score posting fit before form filling. Returns False when skipped for low fit or blocklist."""
        if self.fit_checker is None:
            return True
        fit = self.fit_checker.evaluate(posting)
        result.fit_score = fit.score
        result.fit_source = fit.source
        result.fit_reasons, result.fit_red_flags = list(fit.reasons), list(fit.red_flags)
        result.min_fit = self.fit_checker.min_fit
        detail = "; ".join(fit.red_flags or fit.reasons)
        print(f"  Fit: {fit.score}/100 ({fit.source}){': ' + detail if detail else ''}")
        if fit.blocked_by:
            result.status = ApplicationStatus.SKIPPED_LOW_FIT
            result.reason = fit.blocked_by
            return False
        if fit.score < self.fit_checker.min_fit:
            result.status = ApplicationStatus.SKIPPED_LOW_FIT
            suffix = f" ({detail})" if detail else ""
            result.reason = f"fit score {fit.score} < {self.fit_checker.min_fit}{suffix}"
            return False
        return True

    def _process_card(
        self,
        group: str,
        card: JobCard,
        state: _RunState,
        *,
        term: str = "",
        dry_run: bool,
        auto_confirm: bool,
        preview: bool,
    ) -> ApplicationResult:
        if card.key in state.applied or card.legacy_key in state.applied:
            return ApplicationResult.for_card(group, card, ApplicationStatus.ALREADY_APPLIED, term=term)
        result = ApplicationResult.for_card(group, card, ApplicationStatus.DRY_RUN, term=term)
        if is_winter_2027_title(card.title):
            result.status = ApplicationStatus.SKIPPED_LOW_FIT
            result.reason = WINTER_2027_REASON
            return result
        if _PDF_POSTING.search(card.href):
            return self._save_pdf_posting(card, result)
        work = None
        interrupted = False
        try:
            work = self._open_card(card)
            if self.navigator.on_sso(work):
                reason = "employer sign-in required to open the posting"
                return self._needs_you(work, self.read_posting(work, card), result, reason)
            body_text = work.inner_text("body")
            closed = closed_posting_reason(self._last_requested_url, work.url, body_text)
            if closed:
                result.status = ApplicationStatus.POSTING_CLOSED
                result.reason = closed
                return result
            unreadable = unreadable_posting_reason(self._last_http_status, work.title(), body_text)
            if unreadable:
                result.status = ApplicationStatus.ERROR
                result.reason = f"couldn't open posting: {unreadable} ({work.url})"
                result.screenshot = self.capture_failure(work, card.title)
                return result
            posting = self.read_posting(work, card)
            result.job_id, result.deadline = posting.job_id, posting.deadline
            if is_winter_2027_title(posting.title):
                result.status = ApplicationStatus.SKIPPED_LOW_FIT
                result.reason = WINTER_2027_REASON
                return result
            education_level = (
                str(self.profile.get("education_level") or DEFAULT_EDUCATION_LEVEL).strip().lower()
            )
            skip_reason = eligibility_skip_reason(
                posting.title, posting.description, education_level, posting.level
            )
            if skip_reason:
                result.status = ApplicationStatus.SKIPPED_ELIGIBILITY
                result.reason = skip_reason
                return result
            if not self._check_fit(posting, result):
                return result
            self._make_cv(posting, result)
            if preview:
                result.status = ApplicationStatus.PREVIEW
                result.screenshot = self._screenshot(work, posting, "posting")
                return result
            self.rate_limiter.wait()
            state.attempted += 1
            self.apply(work, posting, result, dry_run=dry_run, auto_confirm=auto_confirm)
            if result.status is ApplicationStatus.SUBMITTED:
                state.applied.add(card.key)
                self._save_applied(state.applied)
        except KeyboardInterrupt:
            interrupted = True
            raise
        except (SessionExpiredError, IndexLoginError):
            raise
        except (PlaywrightError, LayoutChangedError) as exc:
            result.status = ApplicationStatus.ERROR
            first_line = str(exc).splitlines()[0]
            if work is None and isinstance(exc, PlaywrightError):
                url = self._last_requested_url
                url_note = f" ({url})" if url not in first_line else ""
                result.reason = f"couldn't open posting: {first_line}{url_note}"
            else:
                result.reason = first_line
            result.screenshot = self.capture_failure(work or self._board, card.title)
        finally:
            if not interrupted:
                self._return_to_board(work)
        return result

    def _process_group(
        self, group: str, cards: list[JobCard], state: _RunState, *, term: str = "", **mode
    ) -> None:
        prefix = f"{term} | " if term else ""
        print(f"\n=== {prefix}{group}: {len(cards)} listing(s) ===")
        for card in cards:
            if state.capped:
                print(f"Reached the cap of {state.max_applications} applications for this run (--max).")
                return
            print(
                f"\n[{prefix}{group}] {card.title} @ {card.organization or '?'} "
                f"({card.location or 'location n/a'})"
            )
            if self.on_progress is not None:
                self.on_progress()
            result = self._process_card(group, card, state, term=term, **mode)
            print(f"  -> {result.status.value}{': ' + result.reason if result.reason else ''}")
            self.results.append(result)

    def run(
        self,
        *,
        dry_run: bool,
        max_applications: int,
        auto_confirm: bool = False,
        expand: str = "ask",
        preview: bool = False,
    ) -> list[ApplicationResult]:
        self.results = []
        self._board = self.login()
        state = _RunState(self._load_applied(), max_applications)
        mode = {"dry_run": dry_run, "auto_confirm": auto_confirm, "preview": preview}
        wants_more: bool | None = {"yes": True, "no": False}.get(expand)
        any_cards = False

        for term in self.settings.active_terms:
            if state.capped:
                break
            if not self._filter_board(term):
                continue
            cards = self.navigator.scrape_cards(self._board)
            if not cards:
                print(f"No job cards found on the filtered board for term '{term}'.")
                continue
            any_cards = True
            ottawa, elsewhere = group_by_location(cards, self.settings.local_regex)
            print(
                f"\n[{term}] Found {len(cards)} listing(s): {len(ottawa)} in Ottawa, "
                f"{len(elsewhere)} elsewhere."
            )
            self._process_group("Ottawa", ottawa, state, term=term, **mode)
            if not elsewhere or state.capped:
                continue
            if wants_more is None:
                wants_more = self.confirm(EXPAND_PROMPT)
            if wants_more:
                self._process_group("Outside Ottawa", elsewhere, state, term=term, **mode)
            else:
                print(f"Skipping {len(elsewhere)} listing(s) outside Ottawa for {term}.")

        if not any_cards and not self.results:
            shot = self.capture_failure(self._board, "board-no-cards")
            print(f"No job cards found on the filtered board. Evidence: {shot}")
        return self.results
