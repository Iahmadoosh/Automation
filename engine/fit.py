"""Pure fit scoring for co-op postings against the student's resume and profile.

Uses the configured LLM (parsed with extract_json) when available, and falls back to a
deterministic keyword overlap scorer when the LLM is off or returns nothing usable.
Allow/block lists run before the LLM so blocked postings never waste an inference call.
"""

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Protocol

from core.config import DEFAULT_SKIP_KEYWORDS
from engine.llm import LLMClient, extract_json

_TOKEN = re.compile(r"[a-z0-9][a-z0-9+#.-]*[a-z0-9+#]|[a-z]{2,}")
_TECH_TOKEN = re.compile(r"(?<![\w.])(?:\.?[A-Za-z][\w+#.-]*[\w+#])(?![\w])")
_STOP = frozenset(
    "a an and are as at be by for from has have in into is it of on or our the to we will with you your "
    "this that their they who what us all any can may must should able work team role job intern internship "
    "co op coop student position opportunity company organization Canada Ontario Ottawa hybrid remote onsite "
    "months weeks winter fall summer spring term experience skills knowledge strong good excellent ability "
    "working using build building develop developing support help assist join looking seeking candidate "
    "ideal preferred required requirements qualifications responsibilities duties about description "
    "university college degree program year study".lower().split()
)
_KNOWN_TECH = frozenset(
    {
        "python",
        "java",
        "javascript",
        "typescript",
        "c",
        "c++",
        "c#",
        "go",
        "golang",
        "rust",
        "ruby",
        "php",
        "swift",
        "kotlin",
        "scala",
        "sql",
        "postgres",
        "postgresql",
        "mysql",
        "mongodb",
        "redis",
        "sqlite",
        "html",
        "css",
        "react",
        "vue",
        "angular",
        "nextjs",
        "node",
        "nodejs",
        "express",
        "django",
        "flask",
        "fastapi",
        "spring",
        "dotnet",
        ".net",
        "docker",
        "kubernetes",
        "aws",
        "azure",
        "gcp",
        "linux",
        "unix",
        "bash",
        "git",
        "github",
        "ci",
        "cd",
        "graphql",
        "rest",
        "api",
        "apis",
        "playwright",
        "selenium",
        "pytest",
        "junit",
        "tensorflow",
        "pytorch",
        "pandas",
        "numpy",
        "scikit",
        "spark",
        "hadoop",
        "terraform",
        "ansible",
        "embedded",
        "firmware",
        "verilog",
        "vhdl",
        "fpga",
        "matlab",
        "r",
        "excel",
        "powerbi",
        "tableau",
        "salesforce",
        "sap",
        "autocad",
        "solidworks",
    }
)
_CS_TITLE_PATTERN = re.compile(
    r"\b(?:software|front[- ]?end|back[- ]?end|full[- ]?stack|web\s+dev(?:elop\w*)?"
    r"|web\s+engineer|mobile\s+dev(?:elop\w*)?|developer|programmer|computer\s+science"
    r"|cyber\s?security|devops|cloud\s+engineer|data\s+(?:engineer|scien\w*)"
    r"|machine\s+learning|\bai\b|\bml\b|qa\s+engineer|test\s+automation)\b",
    re.IGNORECASE,
)

_HARD_BLOCKER_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"\b(?:top\s+secret|secret\s+clearance|reliability\s+status|enhanced\s+reliability"
            r"|security\s+clearance|nato\s+secret)\b",
            re.IGNORECASE,
        ),
        "security clearance required",
    ),
    (
        re.compile(r"\b(?:controlled\s+goods|cgp\s+clearance|itar)\b", re.IGNORECASE),
        "controlled goods requirement",
    ),
    (
        re.compile(r"\b(?:[5-9]|\d{2})\+?\s*years?\s+(?:of\s+)?experience\b", re.IGNORECASE),
        "5+ years of experience required",
    ),
)

_RED_FLAG_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\b(?:senior|staff|principal|lead)\b", re.IGNORECASE), "Seniority mismatch"),
    (
        re.compile(r"\b(?:[3-9]|\d{2})\+?\s*years?\s+of\s+experience\b", re.IGNORECASE),
        "High experience required",
    ),
    (
        re.compile(
            r"\b(?:top\s+secret|secret\s+clearance|reliability\s+status|security\s+clearance)\b", re.I
        ),
        "Security clearance mentioned",
    ),
    (
        re.compile(
            r"\b(?:bilingual\s+required|fluent\s+in\s+french|french\s+required|bilinguisme\s+requis)\b", re.I
        ),
        "French/bilingual requirement",
    ),
)

FIT_SYSTEM_PROMPT = (
    "You evaluate how well a university co-op job posting fits a Computer Science student's resume and "
    "profile. The candidate is looking for any internship in computing.\n"
    'Reply with ONLY a JSON object: {"score": <int 0-100>, "cs_related": <bool>, '
    '"reasons": [<short strings>], "red_flags": [<short strings>]}.\n'
    "Role relevance rules:\n"
    "- CS-related roles ALWAYS include: software engineering/development, front-end, back-end, "
    "full-stack, web development, mobile development, UI/web engineering, AI/ML, data "
    "science/engineering/analytics, cybersecurity, cloud, DevOps/SRE, IT/systems administration, "
    "and software QA/testing. Never mark web, front-end, back-end, or full-stack development as "
    "not CS-related. For CS-related roles, set cs_related=true and score 0-100 on skill and "
    "eligibility fit:\n"
    "  * 80-100: strong alignment with the student's skills, program, and projects.\n"
    "  * 60-79: reasonable fit; most core skills match or are transferable.\n"
    "  * 40-59: weak fit; significant missing domain/stack or tangential discipline.\n"
    "  * 0-39: poor fit; hard disqualifier or major mismatch.\n"
    "- Not CS-related roles (sales, marketing, retail, business analysis without a software focus, "
    "electrical/electronics/mechanical/aerospace engineering): set cs_related=false, score=0, and "
    'include "not computer-science related" in red_flags.\n'
    "- Hard blockers (security clearance, controlled goods, an explicit requirement for a degree the "
    "student doesn't have, or 5+ years of experience): set score=0 and name the blocker in red_flags.\n"
    "Keep reasons and red_flags concise (at most 4 items each). No markdown or commentary outside JSON."
)


class PostingLike(Protocol):
    title: str
    company: str
    description: str


@dataclass(frozen=True)
class FitResult:
    score: int
    reasons: tuple[str, ...] = ()
    red_flags: tuple[str, ...] = ()
    source: str = "llm"  # "llm", "keywords", or "blocked"
    blocked_by: str = ""


def _clamp_score(value: int | float) -> int:
    return max(0, min(100, round(value)))


def _clean_list(raw: object, limit: int = 5) -> tuple[str, ...]:
    if not isinstance(raw, list):
        return ()
    out: list[str] = []
    for item in raw:
        text = str(item).strip()
        if text:
            out.append(text[:200])
        if len(out) >= limit:
            break
    return tuple(out)


def check_blocklist(
    posting: PostingLike,
    *,
    allow_companies: Sequence[str] = (),
    block_companies: Sequence[str] = (),
    block_keywords: re.Pattern[str] | None = None,
    skip_keywords: re.Pattern[str] | None = None,
) -> str | None:
    """Return a block reason before calling the LLM, or None if the posting is allowed."""
    company = (posting.company or "").strip()
    company_lower = company.lower()
    allowed = any(entry.lower() in company_lower for entry in allow_companies if entry.strip())
    if not allowed:
        for entry in block_companies:
            cleaned = entry.strip()
            if cleaned and cleaned.lower() in company_lower:
                return f"blocked company ({cleaned})"
    blob = "\n".join(filter(None, (posting.title, posting.company, posting.description)))
    if block_keywords is not None:
        match = block_keywords.search(blob)
        if match:
            return f"blocked keyword ({match.group(0)!r})"
    if (
        skip_keywords is not None
        and skip_keywords.search(posting.title or "")
        and not _CS_TITLE_PATTERN.search(posting.title or "")
    ):
        return "not computer-science related"
    text_for_blockers = "\n".join(filter(None, (posting.title, posting.description)))
    for pattern, label in _HARD_BLOCKER_PATTERNS:
        if pattern.search(text_for_blockers):
            return label
    return None


def _candidate_blob(resume_text: str, profile: Mapping) -> str:
    parts: list[str] = [resume_text]
    for key in ("program", "year"):
        if profile.get(key):
            parts.append(str(profile[key]))
    for key in ("skills", "coursework"):
        val = profile.get(key)
        if isinstance(val, list):
            parts.extend(str(item) for item in val)
    projects = profile.get("projects")
    if isinstance(projects, list):
        for proj in projects:
            if isinstance(proj, Mapping):
                parts.append(str(proj.get("name", "")))
                parts.append(str(proj.get("summary", "")))
    return "\n".join(filter(None, parts))


def _extract_terms(text: str) -> set[str]:
    lowered = text.lower()
    terms: set[str] = set()
    for token in _TOKEN.findall(lowered):
        cleaned = token.strip(".")
        if cleaned in _KNOWN_TECH or (len(cleaned) >= 3 and cleaned not in _STOP and not cleaned.isdigit()):
            terms.add(cleaned)
    for token in _TECH_TOKEN.findall(text):
        low = token.lower().strip(".")
        if low in _KNOWN_TECH:
            terms.add(low)
    return terms


def _keyword_fit(posting: PostingLike, resume_text: str, profile: Mapping) -> FitResult:
    """Deterministic keyword-overlap fallback when the LLM is unavailable or returns unusable text."""
    candidate_text = _candidate_blob(resume_text, profile)
    candidate_terms = _extract_terms(candidate_text)
    posting_blob = "\n".join(
        filter(
            None,
            (
                posting.title,
                getattr(posting, "programs", ""),
                posting.description,
            ),
        )
    )
    posting_terms = _extract_terms(posting_blob)
    posting_tech = posting_terms & _KNOWN_TECH
    matched_tech = sorted(posting_tech & candidate_terms)
    matched_all = sorted(posting_terms & candidate_terms)

    if posting_tech:
        tech_ratio = len(matched_tech) / len(posting_tech)
        general_ratio = len(matched_all) / max(len(posting_terms), 1)
        raw_score = 25 + 65 * tech_ratio + 15 * general_ratio
    elif posting_terms:
        general_ratio = len(matched_all) / len(posting_terms)
        raw_score = 20 + 75 * min(general_ratio * 2.0, 1.0)
    else:
        raw_score = 50

    red_flags: list[str] = []
    candidate_lower = candidate_text.lower()
    for pattern, label in _RED_FLAG_PATTERNS:
        if pattern.search(posting_blob):
            if "french" in label.lower() and ("french" in candidate_lower or "bilingual" in candidate_lower):
                continue
            red_flags.append(label)
            raw_score -= 15

    score = _clamp_score(raw_score)
    reasons: list[str] = []
    if matched_tech:
        reasons.append(f"Matched tech: {', '.join(matched_tech[:8])}")
    elif matched_all:
        reasons.append(f"Matched keywords: {', '.join(matched_all[:8])}")
    else:
        reasons.append("No overlapping technical keywords found in resume")

    missing_tech = sorted(posting_tech - candidate_terms)
    if missing_tech:
        reasons.append(f"Unmatched posting tech: {', '.join(missing_tech[:6])}")

    return FitResult(
        score=score,
        reasons=tuple(reasons),
        red_flags=tuple(red_flags),
        source="keywords",
    )


def _parse_llm_fit(raw: str, posting_title: str = "") -> FitResult | None:
    data = extract_json(raw)
    if not data or "score" not in data:
        return None
    raw_score = data["score"]
    if isinstance(raw_score, bool) or not isinstance(raw_score, int | float):
        return None
    reasons = _clean_list(data.get("reasons"))
    red_flags = _clean_list(data.get("red_flags"))
    if data.get("cs_related") is False:
        if _CS_TITLE_PATTERN.search(posting_title):
            # Guard against small local models falsely marking web/front-end/full-stack as non-CS.
            return None
        if not any("not computer-science related" in f.lower() for f in red_flags):
            red_flags = ("not computer-science related", *red_flags)
        return FitResult(
            score=0,
            reasons=reasons,
            red_flags=red_flags,
            source="llm",
            blocked_by="not computer-science related",
        )
    return FitResult(
        score=_clamp_score(raw_score),
        reasons=reasons,
        red_flags=red_flags,
        source="llm",
    )


def score_fit(
    llm: LLMClient | None,
    posting: PostingLike,
    resume_text: str,
    profile: Mapping,
    timeout: float = 60,
) -> FitResult:
    """Score how well a posting fits the student. Falls back to keyword matching on LLM failure."""
    if llm is not None:
        profile_lines = [
            f"Program: {profile.get('program', '')}",
            f"Year: {profile.get('year', '')}",
            f"Skills: {', '.join(profile.get('skills', []))}" if profile.get("skills") else "",
        ]
        user_prompt = "\n".join(
            [
                "STUDENT PROFILE:",
                *[line for line in profile_lines if line.strip() and not line.endswith(": ")],
                "",
                "RESUME:",
                resume_text[:3500],
                "",
                "JOB POSTING:",
                f"Title: {posting.title}",
                f"Company: {posting.company}",
                f"Level: {getattr(posting, 'level', '')}",
                f"Programs: {getattr(posting, 'programs', '')}",
                f"Description:\n{(posting.description or '')[:3500]}",
            ]
        )
        raw = llm.query(FIT_SYSTEM_PROMPT, user_prompt, timeout=timeout)
        parsed = _parse_llm_fit(raw, posting.title)
        if parsed is not None:
            return parsed
    return _keyword_fit(posting, resume_text, profile)


class FitChecker:
    """Evaluates postings against allow/block lists and scores fit against the candidate."""

    def __init__(
        self,
        llm: LLMClient | None,
        resume_text: str,
        profile: Mapping,
        *,
        min_fit: int = 60,
        allow_companies: Sequence[str] = (),
        block_companies: Sequence[str] = (),
        block_keywords: re.Pattern[str] | None = None,
        skip_keywords: re.Pattern[str] | None = DEFAULT_SKIP_KEYWORDS,
        timeout: float = 60,
    ) -> None:
        self.llm = llm
        self.resume_text = resume_text
        self.profile = profile
        self.min_fit = min_fit
        self.allow_companies = tuple(allow_companies)
        self.block_companies = tuple(block_companies)
        self.block_keywords = block_keywords
        self.skip_keywords = skip_keywords
        self.timeout = timeout

    def evaluate(self, posting: PostingLike) -> FitResult:
        blocked = check_blocklist(
            posting,
            allow_companies=self.allow_companies,
            block_companies=self.block_companies,
            block_keywords=self.block_keywords,
            skip_keywords=self.skip_keywords,
        )
        if blocked:
            return FitResult(
                score=0,
                reasons=(),
                red_flags=(blocked,),
                source="blocked",
                blocked_by=blocked,
            )
        return score_fit(self.llm, posting, self.resume_text, self.profile, timeout=self.timeout)
