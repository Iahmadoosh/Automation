"""Tailored one-page cover letters grounded strictly in the master resume and job posting.

Writes cover_letter.pdf, cover_letter.html, and cover_letter.txt next to the tailored CV and
records any dropped sentences or fallback notices in report.json. Uses GeminiLLM when
GEMINI_API_KEY is configured, falling back to a factual template letter otherwise.
"""

import json
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import date
from pathlib import Path

from core.config import CvSettings
from engine.cv import (
    _STOP,
    _TERM,
    JobPosting,
    MasterResume,
    _contact_html,
    _e,
    _master_for_prompt,
    _numbers,
    _relevance,
    _words,
)
from engine.llm import GeminiLLM, LLMClient, extract_json

MAX_SHORTEN_STEPS = 12

# Known tools, languages, and frameworks checked even when lowercase or not mentioned in the posting.
_KNOWN_TOOLS = frozenset(
    {
        "python",
        "java",
        "javascript",
        "typescript",
        "c++",
        "c#",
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
        "react",
        "vue",
        "angular",
        "nextjs",
        "next.js",
        "nodejs",
        "node.js",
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
        "bash",
        "git",
        "github",
        "gitlab",
        "jenkins",
        "terraform",
        "ansible",
        "graphql",
        "kafka",
        "spark",
        "hadoop",
        "pytorch",
        "tensorflow",
        "scikit-learn",
        "pandas",
        "numpy",
        "playwright",
        "selenium",
        "cypress",
        "pytest",
        "junit",
        "snowflake",
        "databricks",
        "elasticsearch",
        "tailwind",
        "figma",
        "matlab",
        "solidworks",
        "autocad",
        "verilog",
        "vhdl",
    }
)
_TOOL_TOKEN = re.compile(r"(?<![A-Za-z0-9_.])(?:\.?[A-Za-z][A-Za-z0-9+#.-]*[A-Za-z0-9+#])(?![A-Za-z0-9_])")
_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9])")

# Experience/project/employer attribution cues: a proper name right after these must be in the resume.
_ENTITY_CUE = re.compile(
    r"\b(?:worked\s+at|interned\s+at|employed\s+at|experience\s+at|during\s+my\s+time\s+at"
    r"|project\s+(?:called|named)|built\s+(?:the\s+)?project|developed\s+(?:the\s+)?project)\s+"
    r"([A-Z][A-Za-z0-9&.'-]*(?:\s+[A-Z][A-Za-z0-9&.'-]*){0,2})"
)
_AT_EMPLOYER_CUE = re.compile(r"\b(?:at|for)\s+([A-Z][A-Za-z0-9&.'-]*(?:\s+[A-Z][A-Za-z0-9&.'-]*){0,2})")
_PLAIN_TITLE_WORDS = frozenset(
    {
        "i",
        "my",
        "the",
        "a",
        "an",
        "in",
        "on",
        "at",
        "for",
        "with",
        "this",
        "that",
        "these",
        "those",
        "during",
        "through",
        "using",
        "while",
        "when",
        "as",
        "from",
        "to",
        "by",
        "your",
        "our",
        "their",
        "thank",
        "sincerely",
        "dear",
        "hiring",
        "manager",
        "canada",
        "ontario",
        "ottawa",
        "winter",
        "fall",
        "summer",
        "spring",
        "university",
        "co-op",
        "coop",
        "intern",
        "internship",
        "student",
        "software",
        "computer",
        "science",
        "engineering",
        "developer",
        "engineer",
        "data",
        "systems",
        "web",
        "cloud",
        "security",
        "january",
        "february",
        "march",
        "april",
        "may",
        "june",
        "july",
        "august",
        "september",
        "october",
        "november",
        "december",
    }
)

_FILLER_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bpassionate\s+(?:team\s+player|developer|student|individual|engineer)\b", re.IGNORECASE),
    re.compile(r"\bteam\s+player\b", re.IGNORECASE),
    re.compile(r"\bself[- ]starter\b", re.IGNORECASE),
    re.compile(r"\bhit\s+the\s+ground\s+running\b", re.IGNORECASE),
    re.compile(r"\bthink\s+outside\s+the\s+box\b", re.IGNORECASE),
    re.compile(r"\bfast[- ]paced\s+environment\b", re.IGNORECASE),
    re.compile(r"\bdream\s+(?:company|role|job|opportunity)\b", re.IGNORECASE),
    re.compile(r"\b(?:thrilled|ecstatic|overjoyed)\s+to\s+(?:apply|join|submit)\b", re.IGNORECASE),
    re.compile(r"\bproven\s+track\s+record\s+of\s+excellence\b", re.IGNORECASE),
    re.compile(r"\bgo[- ]getter\b", re.IGNORECASE),
    re.compile(r"\bleverage\s+my\s+passion\b", re.IGNORECASE),
)

# Phrases that make a student sound like a senior engineer; a sentence containing one is dropped.
TONE_PHRASES = (
    "I bring",
    "drives",
    "aligns with",
    "proven",
    "expert",
    "leverage",
    "passionate",
    "years of experience",
    "I am confident",
    "I would be a valuable addition",
)
_TONE_PATTERNS = tuple(re.compile(rf"\b{re.escape(p)}\b", re.IGNORECASE) for p in TONE_PHRASES)

COVER_LETTER_SYSTEM_PROMPT = (
    "You write short, one-page cover letters for a university co-op student, in the student's own "
    "voice.\n"
    'Return ONLY a JSON object: {"paragraphs": ["<p1>", "<p2>", "<p3>"]}.\n'
    "Voice: an eager, plain and honest student. Use short sentences. Describe the student as "
    '"I\'m a second-year Computer Science student" or "I\'m a co-op student". Talk about projects, '
    "coursework and what the student learned. Never claim professional experience, seniority or "
    "expertise.\n"
    "Never use these words or phrases: " + ", ".join(f'"{p}"' for p in TONE_PHRASES) + ".\n"
    "Structure (exactly 3 short paragraphs, 180 to 300 words total):\n"
    "1. Paragraph 1: the self-description, then the job title and company. Use the job title exactly "
    'once in the whole letter; after that say "this role".\n'
    "2. Paragraph 2: one concrete project from the master resume that relates to the posting: what "
    "the student built, and what they can already do because of it.\n"
    "3. Paragraph 3: what the student wants to learn in this role, grounded ONLY in details present "
    "in the job posting description. End with a short thank-you.\n"
    "Strict factual rules:\n"
    "- Every number, tool, language, framework, project, and employer named MUST appear in the master "
    "resume (except the target job title and company name).\n"
    "- Anything said about the company MUST come strictly from the posting description.\n"
    "- Never invent experience, skills, metrics, enthusiasm, or generic filler (such as 'passionate "
    "team player', 'fast-paced environment', 'hit the ground running', or 'dream company').\n"
    "- Do NOT include a header, date, 'Dear Hiring Manager,' or sign-off inside the paragraphs; those "
    "are added separately. Reply with JSON only."
)


@dataclass
class CoverLetter:
    paragraphs: list[str]
    source: str  # e.g. "gemini:gemini-2.5-flash" or "template"
    warnings: list[str] = field(default_factory=list)


@dataclass
class CoverLetterOutput:
    folder: Path
    pdf: Path | None
    html: Path
    txt: Path
    pages: int
    source: str
    warnings: list[str]
    reused: bool = False


def make_cover_letter_llm(settings: CvSettings) -> LLMClient | None:
    """Gemini client for cover letters; falls back to None (plain template) if key is missing."""
    if not settings.gemini_api_key:
        print("[Cover Letter] GEMINI_API_KEY is missing; using plain template cover letter fallback.")
        return None
    return GeminiLLM(settings.gemini_api_key, settings.gemini_model)


_FRENCH = re.compile(
    r"[àâçéèêëîïôûùüÿœ]|\b(?:stagiaire|étudiant|etudiant|développeur|developpeur|programmeur|logiciel|"
    r"informatique|analyste|adjoint|conseiller|de|des|du|en|et|la|le|les)\b",
    re.IGNORECASE,
)


def clean_title(title: str) -> str:
    """Bilingual 'French; English' postings: keep the English half, else the part before the ';'."""
    parts = [p.strip() for p in title.split(";") if p.strip()]
    return next((p for p in parts if not _FRENCH.search(p)), parts[0]) if parts else title.strip()


def build_cover_letter_request(master: MasterResume, job: JobPosting) -> tuple[str, str]:
    """Input to the model: job title, company, posting description, and master resume text only."""
    user = (
        f"Job title: {job.title}\n"
        f"Company: {job.company}\n"
        f"Posting description:\n{job.description[:6000]}\n\n"
        f"Master resume:\n{_master_for_prompt(master)}"
    )
    return COVER_LETTER_SYSTEM_PROMPT, user


# ----------------------------------------------------------------------------- fact checks


def _mask_literal(sentence: str, phrases: Sequence[str]) -> str:
    masked = sentence
    for phrase in sorted((p.strip() for p in phrases if p and p.strip()), key=len, reverse=True):
        masked = re.sub(re.escape(phrase), " ", masked, flags=re.IGNORECASE)
    return masked


def _master_entities(master: MasterResume) -> set[str]:
    names: set[str] = {master.name.lower()}
    for edu in master.education:
        for key in ("school", "degree", "location"):
            if edu.get(key):
                names.add(str(edu[key]).strip().lower())
    for item in master.all_items:
        for val in (item.heading, item.subheading, item.location):
            if val.strip():
                names.add(val.strip().lower())
    return names


def _unverified_tools(masked: str, resume_words: set[str], job_words: set[str], job_text: str) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()
    # 1. Known tools/languages/frameworks (regardless of case or whether they appear in job posting).
    for match in _TOOL_TOKEN.finditer(masked):
        token = match.group(0)
        low = token.lower().strip(".")
        if low in _KNOWN_TOOLS and low not in resume_words and low not in seen:
            found.append(token)
            seen.add(low)
    # 2. Tech-looking tokens copied from the job posting that aren't in the master resume.
    for i, match in enumerate(_TERM.finditer(masked)):
        token = match.group(0)
        low = token.lower().strip(".")
        if token == token.lower() and not any(c.isdigit() or c in "+#." for c in token):
            continue
        if (
            i == 0
            and token[:1].isupper()
            and token[1:].islower()
            and re.search(rf"\b{re.escape(low)}\b", job_text)
        ):
            continue
        if low in _STOP or len(low) < 2 or low in seen:
            continue
        if low in job_words and low not in resume_words:
            found.append(token)
            seen.add(low)
    return found


def _unverified_entities(
    sentence: str, masked: str, master: MasterResume, job: JobPosting, resume_words: set[str]
) -> list[str]:
    """Detect named employers, projects, or company claims not grounded in resume or posting."""
    resume_lower = master.full_text.lower()
    posting_lower = f"{job.title}\n{job.company}\n{job.description}".lower()
    entities = _master_entities(master)
    bad: list[str] = []
    seen: set[str] = set()

    def _in_resume(phrase: str) -> bool:
        low = phrase.lower()
        return low in entities or low in resume_lower or all(w in resume_words for w in _words(low))

    # Explicit employer/project attribution cues must come from the master resume.
    for match in _ENTITY_CUE.finditer(masked):
        name = match.group(1).strip(".,;:")
        low = name.lower()
        if low in _PLAIN_TITLE_WORDS or low in seen:
            continue
        if not _in_resume(name):
            bad.append(name)
            seen.add(low)

    # "at <Company>" / "for <Company>" when not the target company or in the resume.
    for match in _AT_EMPLOYER_CUE.finditer(masked):
        name = match.group(1).strip(".,;:")
        low = name.lower()
        if low in _PLAIN_TITLE_WORDS or low in seen or low == job.company.strip().lower():
            continue
        if not _in_resume(name) and low not in posting_lower:
            bad.append(name)
            seen.add(low)

    # Mid-sentence capitalized proper nouns not in resume AND not in posting (ungrounded company claims).
    tokens = list(re.finditer(r"\b[A-Z][a-zA-Z0-9&'-]{2,}\b", masked))
    for idx, match in enumerate(tokens):
        word = match.group(0)
        low = word.lower()
        if idx == 0 and match.start() <= 1:
            continue  # sentence-initial word
        if low in _PLAIN_TITLE_WORDS or low in _STOP or low in seen:
            continue
        if low not in resume_lower and low not in posting_lower and low not in resume_words:
            bad.append(word)
            seen.add(low)
    return bad


def check_letter_sentence(sentence: str, master: MasterResume, job: JobPosting) -> str | None:
    """Return why a cover-letter sentence fails fact/filler checks, or None if allowed."""
    for pattern in _FILLER_PATTERNS:
        match = pattern.search(sentence)
        if match:
            return f"generic filler ({match.group(0)!r})"
    for pattern in _TONE_PATTERNS:
        match = pattern.search(sentence)
        if match:
            return f"tone: sounds like an experienced engineer ({match.group(0)!r})"

    masked = _mask_literal(sentence, (job.title, job.company))
    resume_numbers = _numbers(master.full_text)
    invented_nums = _numbers(masked) - resume_numbers
    if invented_nums:
        return f"number(s) not in master resume: {', '.join(sorted(invented_nums))}"

    resume_words = _words(master.full_text)
    job_words = _words(job.description)
    bad_tools = _unverified_tools(masked, resume_words, job_words, job.description)
    if bad_tools:
        return f"tool/technology not in master resume: {', '.join(bad_tools)}"

    bad_entities = _unverified_entities(sentence, masked, master, job, resume_words)
    if bad_entities:
        return f"unverified employer/project/company claim: {', '.join(bad_entities)}"

    return None


def _split_sentences(paragraph: str) -> list[str]:
    cleaned = re.sub(r"\s+", " ", paragraph).strip()
    if not cleaned:
        return []
    return [s.strip() for s in _SENTENCE_SPLIT.split(cleaned) if s.strip()]


# ----------------------------------------------------------------------------- template fallback


def _matching_skills(master: MasterResume, job: JobPosting, limit: int = 5) -> list[str]:
    job_words = _words(f"{job.title} {job.description}")
    matched = [s for s in master.all_skills if _words(s) and _words(s) <= job_words]
    return matched[:limit]


def template_cover_letter(master: MasterResume, job: JobPosting) -> CoverLetter:
    """Factual 3-paragraph letter in a student's voice, built strictly from master resume and job."""
    edu = master.education[0] if master.education else {}
    degree = str(edu.get("degree", "")).strip()
    school = str(edu.get("school", "")).strip()
    if degree and school:
        intro = f"I'm a co-op student in the {degree} program at {school}."
    elif school:
        intro = f"I'm a co-op student at {school}."
    else:
        intro = "I'm a co-op student."
    p1 = f"{intro} I'm applying for the {job.title} position at {job.company}."

    projects = list(master.projects) or list(master.all_items)
    job_words = _words(f"{job.title} {job.description}") - _STOP
    project = max(projects, key=lambda it: _relevance(it.text, job_words)) if projects else None
    p2_parts: list[str] = []
    if project:
        p2_parts.append(f"One project I worked on is {project.heading}.")
        details = [b.strip().rstrip(".") for b in project.bullets]
        kept = [d for d in details if d and not any(t.search(d) for t in _TONE_PATTERNS)][:2]
        for lead, detail in zip(("In it, I", "I also"), kept, strict=False):
            p2_parts.append(f"{lead} {detail[0].lower() + detail[1:]}.")
    skills = _matching_skills(master, job)
    if skills:
        listed = ", ".join(skills[:-1]) + " and " + skills[-1] if len(skills) > 1 else skills[0]
        p2_parts.append(f"I can already work with {listed}.")
    p2 = " ".join(p2_parts) or "My resume lists my coursework and projects."

    p3 = (
        f"In this role, I want to learn how a team at {job.company} plans, builds and tests its work. "
        "Thank you for your time."
    )
    return CoverLetter(paragraphs=[p1, p2, p3], source="template")


def generate_cover_letter(
    master: MasterResume, job: JobPosting, llm: LLMClient | None, timeout: float = 120
) -> CoverLetter:
    """Write a fact-checked 3-paragraph cover letter via Gemini, or fall back to template."""
    job = replace(job, title=clean_title(job.title))
    fallback = template_cover_letter(master, job)
    if llm is None:
        msg = "Cover letter: Gemini unavailable or GEMINI_API_KEY missing; used plain template letter."
        print(f"  [Cover Letter] {msg}")
        fallback.warnings.append(msg)
        return fallback

    system, user = build_cover_letter_request(master, job)
    raw = llm.query(system, user, timeout=timeout)
    data = extract_json(raw) if raw else None
    raw_paragraphs = data.get("paragraphs") if isinstance(data, dict) else None
    if (
        not isinstance(raw_paragraphs, list)
        or not raw_paragraphs
        or not all(isinstance(p, str) and p.strip() for p in raw_paragraphs)
    ):
        msg = f"Cover letter: {llm.name} returned no usable answer; used plain template letter."
        print(f"  [Cover Letter] {msg}")
        fallback.warnings.append(msg)
        return fallback

    warnings: list[str] = []
    cleaned_paragraphs: list[str] = []
    # Normalize to 3 paragraphs if the model returned slightly fewer or more.
    model_paragraphs = [str(p).strip() for p in raw_paragraphs[:3]]
    while len(model_paragraphs) < 3:
        model_paragraphs.append("")

    for idx, paragraph in enumerate(model_paragraphs):
        kept: list[str] = []
        for sentence in _split_sentences(paragraph):
            problem = check_letter_sentence(sentence, master, job)
            if problem:
                warnings.append(f"Cover letter dropped sentence ({problem}): {sentence[:140]}")
            else:
                kept.append(sentence)
        if kept:
            cleaned_paragraphs.append(" ".join(kept))
        else:
            warnings.append(f"Cover letter paragraph {idx + 1} replaced with template fallback.")
            cleaned_paragraphs.append(fallback.paragraphs[idx])

    return CoverLetter(paragraphs=cleaned_paragraphs, source=llm.name, warnings=warnings)


# ----------------------------------------------------------------------------- layout + shortening


LETTER_CSS = """
@page { size: Letter; margin: 0.7in 0.8in; }
* { box-sizing: border-box; }
body { font-family: Calibri, Carlito, "Segoe UI", Arial, sans-serif; font-size: 10.5pt; color: #111;
       line-height: 1.4; margin: 0; }
h1 { font-size: 20pt; margin: 0; text-align: center; letter-spacing: .5px; }
.contact { text-align: center; font-size: 9.5pt; margin: 2px 0 10px; padding-bottom: 8px;
           border-bottom: 1px solid #333; }
.contact a { color: #111; text-decoration: none; }
.date { margin: 14px 0 12px; }
.salutation { margin: 0 0 10px; }
p.body { margin: 0 0 10pt; text-align: left; }
.signoff { margin-top: 14px; }
"""

LETTER_CSS_COMPACT = """
@page { size: Letter; margin: 0.5in 0.65in; }
* { box-sizing: border-box; }
body { font-family: Calibri, Carlito, "Segoe UI", Arial, sans-serif; font-size: 10pt; color: #111;
       line-height: 1.28; margin: 0; }
h1 { font-size: 18pt; margin: 0; text-align: center; letter-spacing: .5px; }
.contact { text-align: center; font-size: 9pt; margin: 2px 0 8px; padding-bottom: 6px;
           border-bottom: 1px solid #333; }
.contact a { color: #111; text-decoration: none; }
.date { margin: 10px 0 8px; }
.salutation { margin: 0 0 8px; }
p.body { margin: 0 0 8pt; text-align: left; }
.signoff { margin-top: 10px; }
"""


def _format_date(day: date) -> str:
    return f"{day:%B} {day.day}, {day.year}"


def render_cover_letter_html(
    master: MasterResume, letter: CoverLetter, day: date, *, compact: bool = False
) -> str:
    css = LETTER_CSS_COMPACT if compact else LETTER_CSS
    body = [
        f"<h1>{_e(master.name)}</h1>",
        f'<div class="contact">{_contact_html(master.contact, "|")}</div>',
        f'<div class="date">{_e(_format_date(day))}</div>',
        '<div class="salutation">Dear Hiring Manager,</div>',
        *(f'<p class="body">{_e(p)}</p>' for p in letter.paragraphs if p.strip()),
        f'<div class="signoff">Sincerely,<br><br>{_e(master.name)}</div>',
    ]
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        f"<title>{_e(master.name)} - Cover Letter</title><style>{css}</style></head>"
        f"<body>{''.join(body)}</body></html>"
    )


def cover_letter_text(master: MasterResume, letter: CoverLetter, day: date) -> str:
    lines = [
        master.name,
        " | ".join(master.contact),
        "",
        _format_date(day),
        "",
        "Dear Hiring Manager,",
        "",
        *sum(([p, ""] for p in letter.paragraphs if p.strip()), []),
        "Sincerely,",
        master.name,
    ]
    return "\n".join(lines).strip() + "\n"


def shorten_cover_letter(letter: CoverLetter) -> bool:
    """Drop the last sentence of the longest multi-sentence paragraph to fit one page."""
    candidates = [
        (len(p), i, _split_sentences(p))
        for i, p in enumerate(letter.paragraphs)
        if len(_split_sentences(p)) > 1
    ]
    if not candidates:
        return False
    _, idx, sentences = max(candidates)
    letter.paragraphs[idx] = " ".join(sentences[:-1])
    return True


class CoverLetterMaker:
    """Generates cover_letter.{pdf,html,txt} inside an existing CV folder and updates report.json."""

    def __init__(
        self,
        master: MasterResume,
        llm: LLMClient | None,
        render_pdf: Callable[[str, Path], int] | None = None,
    ) -> None:
        self.master = master
        self.llm = llm
        self.render_pdf = render_pdf

    def make(self, job: JobPosting, day: date, folder: Path, force: bool = False) -> CoverLetterOutput:
        folder.mkdir(parents=True, exist_ok=True)
        html_path = folder / "cover_letter.html"
        txt_path = folder / "cover_letter.txt"
        pdf_path = folder / "cover_letter.pdf" if self.render_pdf else None
        report_path = folder / "report.json"

        existing_ready = html_path.exists() and txt_path.exists() and (pdf_path is None or pdf_path.exists())
        if existing_ready and not force:
            report = json.loads(report_path.read_text(encoding="utf-8")) if report_path.exists() else {}
            return CoverLetterOutput(
                folder=folder,
                pdf=pdf_path if pdf_path and pdf_path.exists() else None,
                html=html_path,
                txt=txt_path,
                pages=report.get("cover_letter_pages", 0),
                source=report.get("cover_letter_source", ""),
                warnings=report.get("cover_letter_warnings", []),
                reused=True,
            )

        letter = generate_cover_letter(self.master, job, self.llm)
        pages = 0
        letter_html = ""
        for step in range(MAX_SHORTEN_STEPS + 1):
            letter_html = render_cover_letter_html(self.master, letter, day, compact=step > 0)
            if pdf_path is None:
                break
            pages = self.render_pdf(letter_html, pdf_path)
            if pages <= 1:
                break
            if step > 0 and not shorten_cover_letter(letter):
                break
        if pages > 1:
            letter.warnings.append(f"Cover letter is {pages} pages; trim wording to fit one page.")

        html_path.write_text(letter_html, encoding="utf-8")
        txt_path.write_text(cover_letter_text(self.master, letter, day), encoding="utf-8")

        report = json.loads(report_path.read_text(encoding="utf-8")) if report_path.exists() else {}
        report["cover_letter_source"] = letter.source
        report["cover_letter_pages"] = pages
        report["cover_letter_warnings"] = list(letter.warnings)
        existing_warnings = list(report.get("warnings", []))
        for w in letter.warnings:
            if w not in existing_warnings:
                existing_warnings.append(w)
        report["warnings"] = existing_warnings
        report_path.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")

        return CoverLetterOutput(
            folder=folder,
            pdf=pdf_path,
            html=html_path,
            txt=txt_path,
            pages=pages,
            source=letter.source,
            warnings=letter.warnings,
        )
