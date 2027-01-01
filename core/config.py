"""Environment-driven settings. Secrets and personal URLs resolve from .env only."""

import json
import logging
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

from core.errors import ConfigError

logger = logging.getLogger(__name__)
BASE_DIR = Path(__file__).resolve().parent.parent
EDUCATION_LEVELS: tuple[str, ...] = ("undergraduate", "masters", "phd")
DEFAULT_EDUCATION_LEVEL = "undergraduate"
_YEAR_SEASON = re.compile(r"^\d{4}\s*,\s*[A-Za-z]+$")
DEFAULT_SKIP_KEYWORDS_PATTERN = (
    r"\b(?:sales|marketing|retail|merchandising|customer\s+service|account\s+executive"
    r"|business\s+development|human\s+resources|recruiter|accounting|bookkeeping"
    r"|electrical\s+engineer(?:ing)?|electronics\s+engineer(?:ing)?"
    r"|mechanical\s+engineer(?:ing)?|aerospace\s+engineer(?:ing)?"
    r"|civil\s+engineer(?:ing)?|chemical\s+engineer(?:ing)?"
    r"|biomedical\s+engineer(?:ing)?|structural\s+engineer(?:ing)?|mechanical)\b"
)
DEFAULT_SKIP_KEYWORDS = re.compile(DEFAULT_SKIP_KEYWORDS_PATTERN, re.IGNORECASE)


def _env_str(name: str, default: str = "") -> str:
    return os.getenv(name, default).strip()


def _env_path(name: str, default: Path | None) -> Path | None:
    raw = _env_str(name)
    if not raw:
        return default
    path = Path(raw)
    return path if path.is_absolute() else BASE_DIR / path


def _env_number(name: str, default: float, cast: type = float) -> float:
    raw = _env_str(name)
    if not raw:
        return default
    try:
        return cast(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be a number, got {raw!r}") from exc


def _env_bool(name: str, default: bool) -> bool:
    raw = _env_str(name).lower()
    if not raw:
        return default
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    raise ConfigError(f"{name} must be true/false, got {raw!r}")


def _env_regex(name: str, default: str) -> re.Pattern[str]:
    raw = _env_str(name) or default
    try:
        return re.compile(raw, re.IGNORECASE)
    except re.error as exc:
        raise ConfigError(f"{name} is not a valid regular expression: {exc}") from exc


def _env_optional_regex(name: str) -> re.Pattern[str] | None:
    raw = _env_str(name)
    if not raw:
        return None
    try:
        return re.compile(raw, re.IGNORECASE)
    except re.error as exc:
        raise ConfigError(f"{name} is not a valid regular expression: {exc}") from exc


def _env_csv(name: str) -> tuple[str, ...]:
    raw = _env_str(name)
    if not raw:
        return ()
    return tuple(item.strip() for item in raw.split(",") if item.strip())


def _parse_terms(raw: str) -> tuple[str, ...]:
    """Parse semicolon- or comma-separated terms, preserving 'YYYY, Season' labels."""
    raw = raw.strip()
    if not raw:
        return ()
    if ";" in raw:
        return tuple(part.strip() for part in raw.split(";") if part.strip())
    if _YEAR_SEASON.fullmatch(raw):
        return (raw,)
    return tuple(part.strip() for part in raw.split(",") if part.strip())


def _env_skip_keywords() -> re.Pattern[str] | None:
    raw = _env_str("COOP_SKIP_KEYWORDS")
    if not raw:
        return DEFAULT_SKIP_KEYWORDS
    if raw.lower() in ("none", "off", "false"):
        return None
    try:
        return re.compile(raw, re.IGNORECASE)
    except re.error as exc:
        raise ConfigError(f"COOP_SKIP_KEYWORDS is not a valid regular expression: {exc}") from exc


def _https(name: str, url: str) -> str:
    if not url.startswith("https://"):
        raise ConfigError(f"{name} must be an https:// URL, got {url[:40]!r}.")
    return url.rstrip("/")


@dataclass(frozen=True)
class CoopSettings:
    base_url: str
    dashboard_url: str
    email: str
    index_username: str
    password: str = field(repr=False)
    auth_path: Path
    profile_path: Path
    resume_candidates: tuple[Path, ...]
    resume_path: Path | None
    transcript_path: Path | None
    resume_doc_name: str
    transcript_doc_name: str
    cover_letter_doc_name: str
    selectors_path: Path
    log_dir: Path
    applied_log_path: Path
    term: str
    faculty: str
    program: str
    hide_applied: bool
    local_regex: re.Pattern[str]
    max_applications: int
    min_delay: float
    max_delay: float
    seconds_between_applications: float
    headless: bool
    llm_endpoint: str
    llm_model: str
    llm_answer_timeout: float
    min_fit: int = 60
    allow_companies: tuple[str, ...] = ()
    block_companies: tuple[str, ...] = ()
    block_keywords: re.Pattern[str] | None = None
    approval_timeout_min: float = 30.0
    terms: tuple[str, ...] = ()
    skip_keywords: re.Pattern[str] | None = DEFAULT_SKIP_KEYWORDS

    @property
    def active_terms(self) -> tuple[str, ...]:
        return self.terms or ((self.term,) if self.term else ())


def load_coop_settings(env_file: Path | None = None) -> CoopSettings:
    load_dotenv(env_file or BASE_DIR / ".env")

    raw_base = _env_str("COOP_BASE_URL")
    if not raw_base:
        raise ConfigError("COOP_BASE_URL is not set. Copy .env.example to .env and fill it in.")
    base_url = _https("COOP_BASE_URL", raw_base)
    dashboard_url = _https("COOP_DASHBOARD_URL", _env_str("COOP_DASHBOARD_URL") or f"{base_url}/dashboard")

    email = _env_str("UOTTAWA_EMAIL")
    if email and not email.lower().endswith("@uottawa.ca"):
        raise ConfigError("UOTTAWA_EMAIL must be your @uottawa.ca address.")

    min_delay = _env_number("COOP_MIN_DELAY", 0.8)
    max_delay = _env_number("COOP_MAX_DELAY", 2.5)
    if min_delay < 0 or max_delay < min_delay:
        raise ConfigError("Require 0 <= COOP_MIN_DELAY <= COOP_MAX_DELAY.")

    min_fit = int(_env_number("COOP_MIN_FIT", 60, int))
    if not 0 <= min_fit <= 100:
        raise ConfigError("COOP_MIN_FIT must be between 0 and 100.")

    approval_timeout_min = _env_number("APPROVAL_TIMEOUT_MIN", 30.0)
    if approval_timeout_min <= 0:
        raise ConfigError("APPROVAL_TIMEOUT_MIN must be greater than 0.")

    resume_override = _env_path("COOP_RESUME_PATH", None)
    resume_candidates = tuple(
        p
        for p in (
            resume_override,
            BASE_DIR / "assets" / "resume.pdf",
            BASE_DIR / "data" / "resume.pdf",
            BASE_DIR / "resume.pdf",
            BASE_DIR / "assets" / "resume.txt",
            BASE_DIR / "data" / "resume.txt",
            BASE_DIR / "resume.txt",
        )
        if p
    )
    resume_path = next((p for p in resume_candidates if p.is_file() and p.suffix == ".pdf"), None)

    raw_terms = _env_str("COOP_TERMS")
    if raw_terms:
        terms = _parse_terms(raw_terms)
        if not terms:
            raise ConfigError("COOP_TERMS must contain at least one term.")
    else:
        terms = _parse_terms(_env_str("COOP_TERM", "2027, Winter")) or ("2027, Winter",)

    return CoopSettings(
        base_url=base_url,
        dashboard_url=dashboard_url,
        email=email,
        index_username=_env_str("INDEX_USERNAME") or email,
        password=os.getenv("UOTTAWA_PASSWORD", ""),
        auth_path=_env_path("COOP_AUTH_STATE", BASE_DIR / "data" / "coop_auth.json"),
        profile_path=_env_path("PROFILE_PATH", BASE_DIR / "data" / "profile.json"),
        resume_candidates=resume_candidates,
        resume_path=resume_path,
        transcript_path=_env_path("COOP_TRANSCRIPT_PATH", None),
        resume_doc_name=_env_str("COOP_RESUME_DOC_NAME"),
        transcript_doc_name=_env_str("COOP_TRANSCRIPT_DOC_NAME"),
        cover_letter_doc_name=_env_str("COOP_COVER_LETTER_DOC_NAME"),
        selectors_path=_env_path("COOP_SELECTORS_PATH", BASE_DIR / "data" / "coop_selectors.json"),
        log_dir=_env_path("COOP_LOG_DIR", BASE_DIR / "logs" / "coop"),
        applied_log_path=_env_path("COOP_APPLIED_LOG", BASE_DIR / "data" / "coop_applied.json"),
        term=terms[0],
        faculty=_env_str("COOP_FACULTY", "Engineering"),
        program=_env_str("COOP_PROGRAM", "Computer Science"),
        hide_applied=_env_bool("COOP_HIDE_APPLIED", True),
        local_regex=_env_regex("COOP_LOCAL_REGEX", r"\bottawa\b"),
        max_applications=int(_env_number("COOP_MAX_APPLICATIONS", 5, int)),
        min_delay=min_delay,
        max_delay=max_delay,
        seconds_between_applications=_env_number("COOP_SECONDS_BETWEEN_APPLICATIONS", 90),
        headless=_env_bool("COOP_HEADLESS", False),
        llm_endpoint=_env_str("LLM_ENDPOINT", "http://localhost:1234/api/v1/chat"),
        llm_model=_env_str("LLM_MODEL", "qwen2.5-coder-7b-instruct"),
        llm_answer_timeout=_env_number("LLM_ANSWER_TIMEOUT", 120),
        min_fit=min_fit,
        allow_companies=_env_csv("COOP_ALLOW_COMPANIES"),
        block_companies=_env_csv("COOP_BLOCK_COMPANIES"),
        block_keywords=_env_optional_regex("COOP_BLOCK_KEYWORDS"),
        approval_timeout_min=approval_timeout_min,
        terms=terms,
        skip_keywords=_env_skip_keywords(),
    )


def load_profile(path: Path) -> dict[str, object]:
    if not path.exists():
        raise ConfigError(f"{path} not found. Copy data/profile.template.json to data/profile.json.")
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        raise ConfigError(f"{path} must contain a JSON object.")
    raw_level = data.get("education_level")
    if raw_level is None or (isinstance(raw_level, str) and not raw_level.strip()):
        logger.warning(
            "Profile %s is missing 'education_level'; treating it as %r.",
            path,
            DEFAULT_EDUCATION_LEVEL,
        )
        data["education_level"] = DEFAULT_EDUCATION_LEVEL
    elif not isinstance(raw_level, str) or raw_level.strip().lower() not in EDUCATION_LEVELS:
        raise ConfigError(
            f"education_level in {path} must be one of {', '.join(EDUCATION_LEVELS)}, got {raw_level!r}."
        )
    else:
        data["education_level"] = raw_level.strip().lower()
    return data


@dataclass(frozen=True)
class CvSettings:
    master_path: Path
    out_dir: Path
    provider: str  # "local", "gemini" or "none"
    llm_endpoint: str
    writing_model: str
    gemini_api_key: str = field(repr=False)
    gemini_model: str
    max_projects: int
    style: str = "classic"  # one of CV_STYLES


CV_PROVIDERS = ("local", "gemini", "none")
CV_STYLES = ("classic", "modern")


def load_cv_settings(env_file: Path | None = None) -> CvSettings:
    load_dotenv(env_file or BASE_DIR / ".env")
    provider = (_env_str("CV_PROVIDER") or "local").lower()
    if provider not in CV_PROVIDERS:
        raise ConfigError(f"CV_PROVIDER must be one of {', '.join(CV_PROVIDERS)}, got {provider!r}.")
    api_key = _env_str("GEMINI_API_KEY")
    if provider == "gemini" and not api_key:
        raise ConfigError("CV_PROVIDER=gemini needs GEMINI_API_KEY (free key at aistudio.google.com).")
    style = (_env_str("CV_STYLE") or "classic").lower()
    if style not in CV_STYLES:
        raise ConfigError(f"CV_STYLE must be one of {', '.join(CV_STYLES)}, got {style!r}.")
    return CvSettings(
        master_path=_env_path("MASTER_RESUME_PATH", BASE_DIR / "data" / "master_resume.yaml"),
        out_dir=_env_path("CV_OUTPUT_DIR", BASE_DIR / "output" / "cvs"),
        provider=provider,
        llm_endpoint=_env_str("LLM_ENDPOINT", "http://localhost:1234/api/v1/chat"),
        writing_model=_env_str("LLM_WRITING_MODEL") or _env_str("LLM_MODEL", "qwen2.5-coder-7b-instruct"),
        gemini_api_key=api_key,
        gemini_model=_env_str("GEMINI_MODEL", "gemini-3.5-flash-lite"),
        max_projects=int(_env_number("CV_MAX_PROJECTS", 3, int)),
        style=style,
    )
