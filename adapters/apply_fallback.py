"""LLM-assisted Apply-button fallback used only when fixed selector rules find nothing.

Extracts a compact list of visible clickable controls (never raw HTML), asks the
configured LLM for the index of the control that starts the application, strictly
validates the pick before clicking, and classifies the post-click page state.
"""

import json
import logging
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

import requests
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Frame, Page

from adapters.coop_parsing import split_url
from engine.llm import LLMClient, extract_json

logger = logging.getLogger(__name__)

MAX_CLICKABLE_ELEMENTS = 50
FALLBACK_POST_CLICK_WAIT_MS = 3500
SIGNIN_REASON = "sign-in required after clicking Apply"

APPLY_SYSTEM_PROMPT = (
    "You are given a JSON array of visible clickable elements from a job posting page. "
    "Pick the single element that starts the job application (for example 'Apply', 'Apply now', "
    "'Continue to application', or 'Postuler'). "
    "Ignore 'Add to cart', 'Save', 'Share', cookie banners, sign-in links, and navigation links. "
    "Only pick an element with in_posting_container=true. "
    'Reply with ONLY a JSON object: {"index": <int or null>, "reason": "<short string>"}. '
    "Use null if no element starts the application."
)

_APPLY_TEXT = re.compile(
    r"^(?:(?:quick|easy)\s+)?(?:"
    r"apply(?:\s+(?:now|here|today|online|externally"
    r"|for\s+(?:this\s+)?(?:job|role|position|posting|internship)"
    r"|on\s+company\s+site))?"
    r"|start(?:\s+your)?\s+application"
    r"|continue\s+to\s+application"
    r"|proceed\s+to\s+application"
    r"|postuler(?:\s+maintenant)?"
    r")$",
    re.IGNORECASE,
)

_REJECT_TEXT = re.compile(
    r"\b(?:add\s+to\s+cart|cart|save(?:\s+job)?|saved|share|bookmark|favorite|follow"
    r"|view\s+all|all\s+jobs|back\s+to|similar\s+jobs|home|locations|professions|programs"
    r"|life\s+at|hiring\s+tips|join\s+talent|sign\s+in|log\s+in|privacy|cookie|manage\s+cookies"
    r"|filters?)\b",
    re.IGNORECASE,
)

_NAV_ROLES = frozenset({"menuitem", "tab", "navigation"})
_NAV_PATH_SEGMENTS = frozenset(
    {
        "home",
        "about",
        "locations",
        "careers",
        "jobs",
        "job-board",
        "search",
        "privacy",
        "terms",
        "help",
        "support",
        "contact",
        "login",
        "signin",
        "sign-in",
        "professions",
        "programs",
    }
)
_APPLY_QUERY_KEYS = frozenset({"apply", "job", "jobid", "job_id", "posting", "postingid", "pid", "id"})

_SIGNIN_PATH = re.compile(
    r"/(?:sign[-_]?in|log[-_]?in|oauth2?|authorize|sso|auth)(?:[/?.;]|$)",
    re.IGNORECASE,
)
_SIGNIN_HOST = re.compile(r"^(?:sign-?in|log-?in|logon|oauth2?|auth|sso|idp|identity|accounts?|id)\.")
_SIGNIN_HEADING = re.compile(
    r"^(?:please\s+)?(?:(?:sign|log)[\s-]?in(?:\s+(?:to|with|or)\b.*)?"
    r"|connexion|connectez-vous\b.*|se\s+connecter\b.*)[\s.:!]*$",
    re.IGNORECASE,
)
_SIGNIN_TEXT = re.compile(
    r"\b(?:sign\s+in\s+(?:to\s+(?:apply|continue|your\s+account)|with)"
    r"|log\s+in\s+to\s+(?:apply|continue|your\s+account)"
    r"|create\s+an?\s+account\s+to\s+apply"
    r"|sign\s+in\s+or\s+create\s+an?\s+account)\b",
    re.IGNORECASE,
)

# Sign-in evidence outside the page header/footer. An email-only prompt is a page whose single
# fillable field is an email/username next to a Continue-style button; searches and language pickers
# don't count as fields, while file inputs count even when a styled button hides them.
SIGNIN_SIGNALS_JS = r"""
() => {
  const clean = s => (s || '').replace(/\s+/g, ' ').trim();
  const visible = el => el.getClientRects().length > 0 && getComputedStyle(el).visibility !== 'hidden';
  const inChrome = el => {
    const chrome = el.closest(
      'nav, header, footer, [role="navigation"], [role="banner"], [role="contentinfo"]');
    return !!chrome && !chrome.closest('main, [role="main"], article, section, form');
  };
  const names = el => [el.name, el.id, el.autocomplete, el.placeholder, el.getAttribute('aria-label'),
    ...Array.from(el.labels || []).map(l => l.innerText)].join(' ');
  const fields = Array.from(document.querySelectorAll('input, textarea, select')).filter(el =>
    !['hidden', 'submit', 'button', 'image', 'reset', 'checkbox', 'search'].includes(el.type)
    && (visible(el) || el.type === 'file') && !inChrome(el)
    && !/(?<!re)search|keyword/i.test(names(el))
    && !(el.tagName === 'SELECT' && /lang|locale/i.test(names(el))));
  const [only] = fields;
  const isIdentity = fields.length === 1 && only.tagName === 'INPUT' && ['email', 'text'].includes(only.type)
    && (only.type === 'email' || /e-?mail|courriel|user\s*_?name|login/i.test(names(only)));
  const buttons = isIdentity
    ? Array.from((only.form || document).querySelectorAll(
        'button, input[type="submit"], input[type="button"], [role="button"]'))
    : [];
  const heading = Array.from(document.querySelectorAll('h1, h2')).find(h => visible(h) && !inChrome(h));
  return {
    password: fields.some(el => el.type === 'password'),
    emailOnly: buttons.some(b => visible(b) && !inChrome(b)
      && /^(continue|next|sign ?in|log ?in|send ?code|continuer|suivant|connexion|se connecter)\b/i.test(
        clean(b.innerText || b.value || b.getAttribute('aria-label')))),
    heading: heading ? clean(heading.innerText) : '',
  };
}
"""

# Collect every visible clickable control in one frame and tag each with data-coop-apply-idx.
COLLECT_CLICKABLES_JS = r"""
({startIdx, inIframe}) => {
  document.querySelectorAll('[data-coop-apply-idx]').forEach(e => e.removeAttribute('data-coop-apply-idx'));
  const clean = s => (s || '').replace(/\s+/g, ' ').trim();
  const navChrome = 'nav, header, footer, [role="navigation"], [role="banner"], [role="contentinfo"]';
  const landmark = document.querySelector(
    'main, [role="main"], article, #main, .main, #content, ' +
    '[class*="job-detail" i], [class*="position-detail" i], [class*="posting" i]'
  );
  const h1 = document.querySelector('h1');
  const h1Container = h1 && !h1.closest(navChrome) ? h1.closest('section, article, main, div') : null;
  const inPosting = el => {
    if (el.closest(navChrome)) return false;
    if (landmark) {
      if (landmark.contains(el)) return true;
      if (h1Container && !landmark.contains(h1) && h1Container.contains(el)) return true;
      return false;
    }
    return true;
  };
  const selector = [
    'a', 'button', 'input[type="submit"]', 'input[type="button"]',
    '[role="button"]', '[role="link"]', '[onclick]', '[tabindex="0"]'
  ].join(', ');
  const out = [];
  let idx = startIdx;
  for (const el of document.querySelectorAll(selector)) {
    if (el.disabled || el.getAttribute('aria-disabled') === 'true') continue;
    const style = window.getComputedStyle(el);
    if (style.display === 'none' || style.visibility === 'hidden' || parseFloat(style.opacity || '1') <= 0) {
      continue;
    }
    const rect = el.getBoundingClientRect();
    if (rect.width <= 0 || rect.height <= 0) continue;
    const text = clean(
      el.innerText || el.value || el.getAttribute('aria-label') || el.getAttribute('title') || ''
    ).slice(0, 120);
    if (!text) continue;
    el.setAttribute('data-coop-apply-idx', String(idx));
    out.push({
      index: idx,
      tag: el.tagName.toLowerCase(),
      role: (el.getAttribute('role') || '').trim().toLowerCase(),
      text,
      href: (el.getAttribute('href') || '').trim().slice(0, 200),
      in_posting_container: inPosting(el),
      in_iframe: !!inIframe,
    });
    idx++;
  }
  return out;
}
"""


def _require_int(value: object, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"Expected int for {name}, got {value!r}")
    return value


@dataclass(frozen=True)
class ClickableElement:
    index: int
    tag: str
    role: str
    text: str
    href: str
    in_posting_container: bool
    in_iframe: bool

    def to_dict(self) -> dict[str, object]:
        return {
            "index": self.index,
            "tag": self.tag,
            "role": self.role,
            "text": self.text,
            "href": self.href,
            "in_posting_container": self.in_posting_container,
            "in_iframe": self.in_iframe,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "ClickableElement":
        return cls(
            index=_require_int(raw["index"], "index"),
            tag=str(raw.get("tag", "")).strip().lower(),
            role=str(raw.get("role", "")).strip().lower(),
            text=str(raw.get("text", "")).strip(),
            href=str(raw.get("href", "")).strip(),
            in_posting_container=bool(raw.get("in_posting_container", False)),
            in_iframe=bool(raw.get("in_iframe", False)),
        )


@dataclass(frozen=True)
class ApplyPickResult:
    element: ClickableElement | None
    reason: str = ""
    error: str = ""


def _normalize_host(url: str) -> str:
    parts = split_url(url)
    host = parts.netloc.split("@")[-1].split(":")[0].lower() if parts else ""
    return host[4:] if host.startswith("www.") else host


def _is_navigation_link(element: ClickableElement) -> bool:
    if element.role in _NAV_ROLES:
        return True
    if element.tag != "a" or not element.href:
        return False
    lowered = element.href.lower()
    if lowered.startswith(("mailto:", "tel:")):
        return True
    if lowered.startswith(("#", "javascript:")):
        return False
    parts = split_url(element.href)
    if parts is None:
        return True
    query_keys = {k.lower() for k, _ in parse_qsl(parts.query, keep_blank_values=True)}
    if query_keys & _APPLY_QUERY_KEYS:
        return False
    segments = [seg.lower() for seg in parts.path.split("/") if seg]
    if not segments:
        return parts.path == "/" or bool(parts.netloc)
    return segments[-1] in _NAV_PATH_SEGMENTS


def validate_apply_pick(
    raw_index: object, elements: Sequence[ClickableElement]
) -> tuple[ClickableElement | None, str]:
    """Validate an LLM-selected index against safety rules before clicking."""
    if raw_index is None:
        return None, "no matching apply control"
    if isinstance(raw_index, bool) or not isinstance(raw_index, int):
        return None, f"invalid index {raw_index!r}"
    by_index = {el.index: el for el in elements}
    element = by_index.get(raw_index)
    if element is None:
        return None, f"index {raw_index} out of range"
    if not element.in_posting_container:
        return None, f"element {element.index} ({element.text!r}) is outside the posting container"
    if _REJECT_TEXT.search(element.text):
        return None, f"element {element.index} ({element.text!r}) matches rejected control text"
    if _is_navigation_link(element):
        return None, f"element {element.index} ({element.text!r}) is a navigation link"
    if not _APPLY_TEXT.search(element.text):
        return None, f"element {element.index} ({element.text!r}) does not match an apply pattern"
    return element, ""


def pick_apply_element(
    llm: LLMClient | None,
    elements: Sequence[ClickableElement],
    *,
    timeout: float = 60,
) -> ApplyPickResult:
    """Ask the LLM to choose an apply control from the compact element list, then validate it."""
    if llm is None:
        return ApplyPickResult(None, reason="no LLM configured")
    if not elements:
        return ApplyPickResult(None, reason="no visible clickable elements found")

    user_input = json.dumps([el.to_dict() for el in elements], ensure_ascii=False)
    try:
        raw = llm.query(APPLY_SYSTEM_PROMPT, user_input, timeout=timeout)
    except (TimeoutError, requests.RequestException, OSError, RuntimeError, ValueError) as exc:
        msg = f"Apply-button LLM fallback failed ({type(exc).__name__}: {exc})"
        logger.warning(msg)
        return ApplyPickResult(None, error=msg)

    if not raw or not raw.strip():
        msg = "Apply-button LLM fallback returned an empty response"
        logger.warning(msg)
        return ApplyPickResult(None, error=msg)

    data = extract_json(raw)
    if data is None or "index" not in data:
        msg = "Apply-button LLM fallback returned invalid JSON"
        logger.warning("%s: %s", msg, raw[:200])
        return ApplyPickResult(None, error=msg)

    picked, rejection = validate_apply_pick(data["index"], elements)
    if picked is None:
        logger.warning("Rejected apply-button fallback pick: %s", rejection)
        return ApplyPickResult(None, reason=rejection)
    return ApplyPickResult(picked, reason=str(data.get("reason") or ""))


def collect_clickable_elements(
    page: Page, *, limit: int = MAX_CLICKABLE_ELEMENTS
) -> tuple[list[ClickableElement], dict[int, Frame]]:
    """Collect visible clickable controls across the page and iframes, likeliest Apply controls first.

    Ranked before capping so long navigation menus can't push the Apply button out. Indices keep the
    values tagged in the DOM, so they are unique but not contiguous.
    """
    elements: list[ClickableElement] = []
    frame_by_idx: dict[int, Frame] = {}
    for frame in page.frames:
        try:
            raw_items = frame.evaluate(
                COLLECT_CLICKABLES_JS,
                {"startIdx": len(elements), "inIframe": frame != page.main_frame},
            )
        except PlaywrightError as exc:
            logger.warning("Skipped frame while collecting clickable elements: %s", str(exc).splitlines()[0])
            continue
        for item in raw_items:
            element = ClickableElement.from_dict(item)
            elements.append(element)
            frame_by_idx[element.index] = frame
    elements.sort(key=lambda e: (not e.in_posting_container, not _APPLY_TEXT.search(e.text)))
    kept = elements[:limit]
    return kept, {e.index: frame_by_idx[e.index] for e in kept}


def save_elements_json(path: Path, elements: Sequence[ClickableElement]) -> Path:
    """Save the diagnostic element list next to a no_application_form screenshot."""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = [el.to_dict() for el in elements]
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    return path


@dataclass(frozen=True)
class SigninSignals:
    has_password_input: bool
    has_email_only_prompt: bool
    heading: str


def read_signin_signals(page: Page) -> SigninSignals:
    raw = page.evaluate(SIGNIN_SIGNALS_JS)
    return SigninSignals(raw["password"], raw["emailOnly"], raw["heading"])


def is_signin_page(
    *,
    url: str,
    is_sso: bool,
    has_password_input: bool,
    has_email_only_prompt: bool,
    is_application_page: bool,
    heading: str,
    body_text: str,
    has_apply_control: bool = False,
) -> bool:
    """True when a page asks to sign in. Weak evidence never overrides a form or Apply control."""
    parts = split_url(url) or urlsplit("")
    if (
        is_sso
        or has_password_input
        or (has_email_only_prompt and not has_apply_control)
        or _SIGNIN_PATH.search(parts.path)
        or _SIGNIN_PATH.search(parts.fragment)
    ):
        return True
    return not is_application_page and bool(
        _SIGNIN_HOST.search(parts.hostname or "")
        or _SIGNIN_HEADING.search(heading)
        or _SIGNIN_TEXT.search((body_text or "")[:2000])
    )


def classify_post_click(
    *,
    before_url: str,
    after_url: str,
    is_sso: bool,
    has_password_input: bool,
    has_form: bool,
    body_text: str,
    has_email_only_prompt: bool = False,
    heading: str = "",
) -> tuple[str, str]:
    """Classify the page after clicking a fallback apply control: form, needs_you, or no_application_form."""
    if is_signin_page(
        url=after_url,
        is_sso=is_sso,
        has_password_input=has_password_input,
        has_email_only_prompt=has_email_only_prompt,
        is_application_page=has_form,
        heading=heading,
        body_text=body_text,
    ):
        return "needs_you", SIGNIN_REASON
    if has_form:
        return "form", ""
    after = split_url(after_url)
    if (
        after
        and after.scheme.lower() in ("http", "https")
        and _normalize_host(before_url) != _normalize_host(after_url)
    ):
        return "needs_you", f"external application page opened ({after_url})"
    return "no_application_form", ""
