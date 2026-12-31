"""Selector overrides for the uOttawa Experiential Learning / IndEX portals.

Every step tries the override here first (when non-empty), then built-in role/label/text
fallbacks, so most keys default to "". Calibrate with `python coop.py inspect` and set
keys in data/coop_selectors.json (see the template next to it).
"""

import json
from dataclasses import dataclass, fields, replace
from pathlib import Path

from core.errors import ConfigError


def _text_starts(tag: str, words: str, end: str = "") -> str:
    """CSS for a tag whose whole text starts with words, whether plain or nested in child elements.

    :text-matches only hits the innermost matching element, so nested text needs :has(). The :not()
    pair keeps the start anchor on the tag itself: "Do not <b>apply</b>" must not match.
    """
    starts = rf':text-matches("^\\s*({words}){end}", "i")'
    elsewhere = rf':text-matches("^(?!\\s*({words}){end})[^]*({words})", "i")'
    return f"{tag}{starts}, {tag}:has({starts}):not({elsewhere}):not(:has({elsewhere}))"


_APPLY_WORDS = "apply|continue to application|proceed to application"


@dataclass(frozen=True)
class CoopSelectors:
    # Experiential Learning dashboard
    index_card: str = ""
    # IndEX login view
    index_user_type: str = ""
    index_username: str = ""
    index_login_button: str = ""
    index_login_error_regex: str = r"invalid|incorrect|failed|not recognized|erreur"
    # IndEX job board
    board_ready_regex: str = r"filter\s*by"
    filter_button: str = ""
    hide_applied_checkbox: str = ""
    # Posting -> application form
    apply_button: str = (
        f"{_text_starts('button', _APPLY_WORDS)}, {_text_starts('a', _APPLY_WORDS)}, "
        'input[type="submit"][value^="Apply" i], input[type="button"][value^="Apply" i]'
    )
    # Empty = auto-detect: the <form> holding the most inputs on the page.
    application_form: str = ""
    next_step_button: str = (
        _text_starts("button", "next|continue", end=r"\\s*$")
        + ', input[type="submit"][value^="Next" i], input[type="submit"][value^="Continue" i]'
        ', input[type="button"][value^="Next" i], input[type="button"][value^="Continue" i]'
    )
    submit_button: str = (
        _text_starts("button", "submit|soumettre")
        + ', input[type="submit"][value^="Submit" i], input[type="button"][value^="Submit" i]'
    )
    already_applied_regex: str = r"already applied|application (was )?submitted|vous avez déjà postulé"
    # Text that proves the portal accepted a Submit; without it the result is submit_unconfirmed.
    submitted_regex: str = (
        r"thank you|application (has been |was )?(submitted|received)|successfully (submitted|applied)"
        r"|already applied|merci|candidature (a été )?(soumise|reçue|envoyée)|vous avez déjà postulé"
    )
    # Hosts that mean the session bounced back to SSO.
    login_hosts: tuple[str, ...] = ("login.microsoftonline.com", "login.live.com")


def load_selectors(path: Path) -> CoopSelectors:
    defaults = CoopSelectors()
    if not path.exists():
        return defaults
    with open(path, encoding="utf-8") as f:
        overrides = json.load(f)
    known = {f.name for f in fields(CoopSelectors)}
    unknown = set(overrides) - known - {"_comment"}
    if unknown:
        raise ConfigError(f"Unknown selector keys in {path}: {', '.join(sorted(unknown))}")
    overrides.pop("_comment", None)
    if "login_hosts" in overrides:
        overrides["login_hosts"] = tuple(overrides["login_hosts"])
    return replace(defaults, **overrides)
