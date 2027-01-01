"""Pure parsing and decision logic for the uOttawa co-op (IndEX) adapter.

Nothing here touches the browser, so every rule is unit-testable. The applier
feeds in raw DOM extractions and executes the plans returned from here.
"""

import hashlib
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from urllib.parse import SplitResult, parse_qsl, urlencode, urlsplit, urlunsplit

# Ordered most-specific first: the first alias contained in a label wins.
_FIELD_ALIASES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("job_id", ("job id", "posting id", "job number", "numéro de l'offre", "id de l'offre")),
    ("title", ("job title", "position title", "titre du poste", "titre")),
    ("company", ("organization", "organisation", "employer", "company", "employeur")),
    ("deadline", ("application deadline", "deadline", "date limite")),
    ("documents", ("documents required", "required documents", "application documents", "documents")),
    ("level", ("year of study", "level", "work term", "niveau", "année d'études")),
    ("programs", ("targeted program", "program", "discipline", "programme")),
    ("description", ("job description", "description", "responsibilities", "duties", "tâches")),
)

_ID_IN_URL = re.compile(r"(?:posting|job)[_-]?id=(\w+)", re.IGNORECASE)
_WORD_LIMIT = re.compile(r"(\d{2,4})\s*(?:words?|mots?)\b", re.IGNORECASE)
_CHAR_LIMIT = re.compile(r"(\d{2,5})\s*(?:characters?|chars?|caractères?)\b", re.IGNORECASE)
_SENTENCE_END = re.compile(r"[.!?](?=\s|$)")
# Query parameters that change per visit (sessions, tracking, paging) and never identify a job.
_TRANSIENT_PARAM = re.compile(
    r"^(session.*|sid|jsessionid|token|csrf.*|utm_.*|fbclid|gclid|ref|source|returnurl|back|ts"
    r"|timestamp|_|nonce|state|code|page)$",
    re.IGNORECASE,
)
_JSESSIONID = re.compile(r";jsessionid=[^/?#]*", re.IGNORECASE)

_PROFILE_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = tuple(
    (re.compile(pattern, re.IGNORECASE), key)
    for pattern, key in (
        (r"first\s*name|given\s*name|prénom", "first_name"),
        (r"last\s*name|surname|family\s*name|nom\s*de\s*famille", "last_name"),
        (r"e-?mail|courriel", "email"),
        (r"phone|téléphone|telephone|mobile", "phone"),
        (r"linkedin", "linkedin"),
        (r"github", "github"),
        (r"portfolio|personal\s*website|site\s*web", "portfolio"),
        (r"student\s*(number|id|no)|numéro\s*d.étudiant", "student_number"),
    )
)
_RESUME = re.compile(r"r[ée]sum[ée]|\bcv\b|curriculum", re.IGNORECASE)
_TRANSCRIPT = re.compile(r"transcript|relevé\s*de\s*notes", re.IGNORECASE)
_COVER_LETTER = re.compile(r"cover\s*letter|lettre\s*de\s*présentation", re.IGNORECASE)
_PLACEHOLDER = re.compile(r"^\s*$|^-+|select|choose|choisir|sélectionner", re.IGNORECASE)
_TEXT_TYPES = frozenset({"text", "textarea", "email", "tel", "url", "number", "search"})
_BLOCK_PAGE_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"\b(?:just a moment|checking your browser|verify you are human|captcha"
            r"|attention required!?\s*\|\s*cloudflare|cf-browser-verification)\b",
            re.IGNORECASE,
        ),
        "blocked by CAPTCHA / bot check",
    ),
    (
        re.compile(
            r"\b(?:access denied|403 forbidden|you do not have permission|permission denied)\b",
            re.IGNORECASE,
        ),
        "access denied",
    ),
)
_UNAVAILABLE_HEADING = re.compile(
    r"\b(?:404\b|page not found|posting not found|job not found|not available|no longer available"
    r"|posting unavailable|job unavailable)\b",
    re.IGNORECASE,
)
_UNAVAILABLE_EXPLICIT = re.compile(
    r"\b(?:404 not found|page not found|posting (?:is )?(?:not found|not available|no longer available"
    r"|unavailable|removed)|job (?:is )?(?:not found|not available|no longer available|unavailable)"
    r"|this (?:job|posting|listing|position|page) is (?:not available|no longer available|unavailable)"
    r"|no longer available)\b",
    re.IGNORECASE,
)
_UNAVAILABLE_SHORT = re.compile(r"\bnot available\b", re.IGNORECASE)
_CLOSED_POSTING_TEXT = re.compile(
    r"\b(?:this\s+(?:job|posting|position|role|listing)\s+is\s+no\s+longer\s+available"
    r"|(?:job|posting|position|role)\s+(?:is\s+)?no\s+longer\s+available)\b",
    re.IGNORECASE,
)
_JOB_ID_QUERY_KEYS = frozenset(
    {
        "id",
        "job",
        "jobid",
        "job_id",
        "posting",
        "postingid",
        "posting_id",
        "pid",
        "gh_jid",
        "reqid",
        "req",
        "jid",
    }
)
_BOARD_ROOT_SEGMENTS = frozenset(
    {
        "jobs",
        "job-board",
        "jobboard",
        "careers",
        "career",
        "openings",
        "positions",
        "opportunities",
        "search",
        "search-results",
        "open-roles",
        "open-positions",
        "vacancies",
    }
)
_BOARD_PARENT_SEGMENTS = frozenset({"job-board", "jobboard", "boards"})
_CAREER_HOST_PREFIXES = ("careers.", "jobs.", "boards.", "apply.")
_WINTER_2027_TITLE = re.compile(r"\bwinter\s+2027\b", re.IGNORECASE)
WINTER_2027_REASON = "Winter 2027 posting: outside the Summer 2027, Fall 2027 and Winter 2028 terms"
# A fragment made only of these ("job-search", "job-search-results") names the board; a longer slug
# that merely starts with one ("job/search-engineer") names a job.
_BOARD_WORD = r"(?:list|board|search|opening|posting|result|alert|categor|filter|section|opportunit)[^\W_]*"
# Fragments that name one posting ("job-123", "/job/123", "12345"), unlike "top" or "job-openings".
_JOB_FRAGMENT = re.compile(
    r"^[!/]*\d+$"
    r"|(?:^|[!/?&_-])(?:job|posting|position|role|opening|career|vacancy|req(?:uisition)?|(?:gh_)?jid)s?"
    r"(?:[-_]?id)?(?:\d|[-_/=:]+"
    rf"(?!(?:{_BOARD_WORD}(?:[-_]{_BOARD_WORD})*"
    r"|not[-_]?found|all|home|index|overview|error)(?![\w-]))\w)",
    re.IGNORECASE,
)
# Degree abbreviations stay case-sensitive: "ms", "ma" and "be" are also ordinary words.
_DOCTORAL = r"\b(?i:ph\s?ds?|doctorates?|doctoral)\b(?![\s-]+(?i:level|topics?)\b)"
_MASTERS = (
    r"\b(?:(?i:master(?:'?s\b'?|(?=\s*(?:[/&]|\b(?:degree|program|student)\b"
    r"|(?:,|\bor\b|\band\b)\s*(?:ph\s?ds?|doctorates?|doctoral)\b)))"
    r"|(?<=/)master\b|(?:or|and)\s+master\b"
    r"|masc|msc|meng|mcs"
    r"|grad(?:uate)?(?=\s*(?:[/,&]|or\b|and\b))|or\s+grad(?:uate)?)\b"
    r"|MS\b(?!\s+(?:Office|Excel|SQL)\b)|(?<!, )MA\b)"
)
_UNDERGRADUATE = (
    r"\b(?:(?i:bachelor(?:'?s)?|under-?\s?grad(?:uate)?s?|basc|bsc|beng|btech|bcs|bmath)|BSE?|BA|BE(?=/))\b"
)
_ANY_DEGREE = rf"(?:{_DOCTORAL}|{_MASTERS}|{_UNDERGRADUATE})"
_DEGREE_LEVELS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("phd", re.compile(_DOCTORAL)),
    ("masters", re.compile(_MASTERS)),
    ("undergraduate", re.compile(_UNDERGRADUATE)),
)
_STUDENTS = (
    rf"(?:[\s.,/&']{{1,4}}(?:{_ANY_DEGREE}|(?i:or|and|degree)\b)){{0,6}}[.']?\s+(?i:students?|candidates?)\b"
)
_DEGREE_ENROLMENT = re.compile(
    r"\b(?i:enrol{1,2}(?:ed|ment)|pursuing|studying|working\s+towards?)[\s,]+"
    r"(?:(?i:in|for|an?|the|your|either|one|of|or|full[\s-]?time|accredited|graduate|advanced|degree|program)\b"
    rf"[\s(:,-]*){{0,8}}{_ANY_DEGREE}"
    rf"|\b(?i:must\s+be\s+(?:an?\s+)?(?:current(?:ly)?\s+)?(?:an?\s+)?){_ANY_DEGREE}{_STUDENTS}"
)
# Wording that opens a posting to a level below a doctorate without an enrolment verb.
_LOWER_DEGREE_INVITE = re.compile(
    rf"(?:{_MASTERS}|{_UNDERGRADUATE}){_STUDENTS}"
    r"|\b(?i:undergrad(?:uate)?s)\b"
    rf"|\b(?i:or\s+(?:an?\s+)?){_UNDERGRADUATE}"
)
_LEVEL_FILLER = re.compile(r"\b(?:students?|candidates?|only|level|degree|program|studies|or|and)\b", re.I)
_OPTIONAL_WORDING = re.compile(
    r"\b(?:prefer(?:red|ably|ence)?|assets?|plus|bonus|nice[\s-]to[\s-]haves?|optional(?:ly)?"
    r"|advantage(?:ous)?|desir(?:able|ed)|ideally|beneficial|helpful|welcomed?|encouraged"
    r"|not\s+(?:\w+\s+)?(?:required|necessary|needed|mandatory))\b",
    re.IGNORECASE,
)
_ALSO_OPEN = re.compile(r"\balso\s+open\s+to\b", re.IGNORECASE)
_SECTION_HEADING = re.compile(
    r"^\W*(?:"
    r"(?:[\w'&/()-]+\s+){0,5}(?:qualifications?|requirements?|criteria|education|eligibility"
    r"|responsibilities|duties)\s*(?::|\W*$)"
    r"|(?:preferred|desired|desirable|optional|bonus|assets?|nice[\s-]to[\s-]haves?|required|minimum"
    r"|must[\s-]haves?)(?:\s+[\w'&/-]+){0,3}\s*(?::|\W*$)"
    r"|[^:]{1,60}:\W*$)",
    re.IGNORECASE,
)
_COLLEAGUES = (
    r"(?:researchers|scientists|engineers|colleagues|mentors|teammates|team\s+members|peers"
    r"|professors|faculty|staff|co-?workers)"
)
_WHO_ARE = r"(?:\s+(?:who|that|are|currently|actively|also)){0,4}\s*$"
# Text right before an enrolment phrase showing it is not a requirement on the candidate.
_NOT_CANDIDATE_PREFIX = re.compile(
    rf"\b{_COLLEAGUES}{_WHO_ARE}"
    r"|\b(?:(?:work\w*|collaborat\w+|partner\w*|interact\w*|engag\w+|learn\w*)\s+(?:\w+\s+){0,2}"
    r"(?:with|alongside|from)|alongside|mentor(?:s|ing)?|supervis\w+|support(?:s|ing)?|assist(?:s|ing)?"
    r"|help(?:s|ing)?|teach\w*|tutor\w*|includ\w+|compris\w+|consist\w*)\b"
    rf"(?:[^.;\n]{{0,120}}\b(?:students|candidates|interns|people|team|group|those|{_COLLEAGUES}){_WHO_ARE}"
    r"|(?:\s+\w+)?\s*$)"
    r"|\b(?:not|no|never|without|if|whether|unless|cannot)\b|n't\b"
    r"|\b(?:interest\w*\s+in|consider(?:ing)?|plan\w*\s+(?:on|to)|before|after|prepar\w+\s+(?:for|to))\s*$",
    re.IGNORECASE,
)
_TITLE_ABOUT_DEGREE = re.compile(
    r"\b(?:recruit\w*|admissions?|coordinator|administrat\w+|outreach)\b"
    r"|\b(?:to|with|alongside|supporting|assisting)\s+(?:(?:the|our|a|an)\s+)?(?:ph\s?ds?|doctorates?|doctoral)\b"
    r"|\b(?:ph\s?ds?|doctorates?|doctoral)\s+(?:student\s+(?:support|services|affairs|office|advisor|assistant)"
    r"|program\b|thesis|theses|dissertation|lab(?:oratory)?|research\s+project|project\b"
    r"|support|services|office|department|group|team|faculty)\b",
    re.IGNORECASE,
)
_DOTTED_DEGREE = re.compile(r"\b(ph|b|m)\.\s?(?=(?:ds?|sc?|a|eng|a\.?sc)\b)", re.IGNORECASE)
_CLAUSE_BREAK = re.compile(
    r"\n+|;\s*|[!?]\s+|\.\s+(?!(?i:students?|candidates?|degree|program)\b)(?=[\W\d]*[A-Z])"
)
DOCTORAL_ELIGIBILITY_REASON = "requires doctoral enrolment"
GRADUATE_ELIGIBILITY_REASON = "requires graduate enrolment"


def is_winter_2027_title(title: str) -> bool:
    """True when a posting title (or English half of a bilingual title) targets Winter 2027."""
    return bool(_WINTER_2027_TITLE.search(title or ""))


def _normalize_degrees(text: str) -> str:
    return _DOTTED_DEGREE.sub(r"\1", (text or "").replace("\u2019", "'"))


def _degree_levels(text: str) -> set[str]:
    return {level for level, pattern in _DEGREE_LEVELS if pattern.search(text)}


def _enrolment_levels(text: str) -> set[str]:
    """Education levels a posting's text accepts; optional, negated and colleague mentions are ignored."""
    levels: set[str] = set()
    optional_section = False
    for clause in _CLAUSE_BREAK.split(_normalize_degrees(text)):
        heading = _SECTION_HEADING.match(clause)
        if heading:
            optional_section = bool(_OPTIONAL_WORDING.search(heading.group()))
        for match in _LOWER_DEGREE_INVITE.finditer(clause):
            if not _NOT_CANDIDATE_PREFIX.search(clause[: match.start()]):
                levels |= _degree_levels(match.group()) - {"phd"}
        if any(
            not _NOT_CANDIDATE_PREFIX.search(clause[: match.start()])
            for match in _DEGREE_ENROLMENT.finditer(clause)
        ):
            found = _degree_levels(clause)
            optional = optional_section or _OPTIONAL_WORDING.search(clause)
            if optional:
                levels |= found & {"undergraduate"}
            elif _ALSO_OPEN.search(clause):
                levels |= found - {"phd"}
            else:
                levels |= found
    return levels


def _title_levels(title: str) -> set[str]:
    title = _normalize_degrees(title)
    levels = _degree_levels(title)
    if _OPTIONAL_WORDING.search(title) or _TITLE_ABOUT_DEGREE.search(title):
        levels.discard("phd")
    return levels


def _level_field_levels(level: str) -> set[str]:
    """Levels named by the posting's level field; a PhD counts only when nothing but degrees is listed."""
    level = _normalize_degrees(level)
    levels = _degree_levels(level)
    if re.search(r"\w", _LEVEL_FILLER.sub("", re.sub(_ANY_DEGREE, "", level))):
        levels.discard("phd")
    return levels


def requires_doctoral_enrolment(text: str) -> bool:
    """True when posting text requires current enrolment in a doctorate or PhD program."""
    return _enrolment_levels(text) == {"phd"}


def eligibility_skip_reason(
    title: str, description: str, education_level: str, level: str = ""
) -> str | None:
    """Reason a student at education_level cannot apply; None when eligible or the wording is ambiguous."""
    normalized_level = (education_level or "").strip().lower()
    if normalized_level == "phd":
        return None
    accepted = (
        _title_levels(title)
        | _level_field_levels(level)
        | _enrolment_levels(f"{level or ''}\n{description or ''}")
    )
    if "phd" not in accepted or "undergraduate" in accepted:
        return None
    if "masters" not in accepted:
        return DOCTORAL_ELIGIBILITY_REASON
    return GRADUATE_ELIGIBILITY_REASON if normalized_level == "undergraduate" else None


def _normalize_host(netloc: str) -> str:
    host = netloc.split("@")[-1].split(":")[0].lower()
    return host[4:] if host.startswith("www.") else host


def split_url(url: str) -> SplitResult | None:
    """urlsplit that returns None for a malformed host or port instead of raising."""
    try:
        parts = urlsplit(url)
        _ = parts.port  # urlsplit accepts a bad port; only reading it raises
    except ValueError:
        return None
    return parts


def _page_identity(url: str) -> tuple[str, str, str]:
    """Host, path and query of a URL, ignoring scheme, "www." and fragment."""
    parts = urlsplit(canonical_href(url))
    return _normalize_host(parts.netloc), parts.path or "/", parts.query


def is_job_board_root_redirect(requested_url: str, final_url: str) -> bool:
    """True when opening a posting URL redirected to a company's job-board root."""
    if not requested_url or not final_url:
        return False
    req = split_url(requested_url)
    fin = split_url(final_url)
    if req is None or fin is None or _page_identity(requested_url) == _page_identity(final_url):
        return False
    if fin.scheme.lower() not in ("http", "https"):
        return False
    fin_query_keys = {k.lower() for k, _ in parse_qsl(fin.query, keep_blank_values=True)}
    if fin_query_keys & _JOB_ID_QUERY_KEYS or _JOB_FRAGMENT.search(fin.fragment):
        return False

    fin_segments = [seg.lower() for seg in fin.path.split("/") if seg]
    req_segments = [seg.lower() for seg in req.path.split("/") if seg]
    same_host = _normalize_host(req.netloc) == _normalize_host(fin.netloc)

    if not fin_segments:
        fin_host = fin.netloc.split(":")[0].lower()
        return (same_host and bool(req_segments)) or fin_host.startswith(_CAREER_HOST_PREFIXES)

    last = fin_segments[-1]
    if last in _BOARD_ROOT_SEGMENTS:
        return True
    if (
        len(fin_segments) >= 2
        and fin_segments[-2] in _BOARD_PARENT_SEGMENTS
        and not any(ch.isdigit() for ch in last)
    ):
        return True
    return (
        same_host
        and len(fin_segments) == 1
        and len(fin_segments) < len(req_segments)
        and req_segments[:1] == fin_segments
        and not any(ch.isdigit() for ch in last)
    )


def closed_posting_reason(requested_url: str, final_url: str, body_text: str) -> str | None:
    """Short reason when an opened posting is closed or redirected to the job board; else None."""
    if _CLOSED_POSTING_TEXT.search(body_text or ""):
        return "This job is no longer available"
    if is_job_board_root_redirect(requested_url, final_url):
        return f"redirected to job board ({final_url})"
    return None


_WORK_AUTH_COUNTRY = (
    r"(?:canada|united\s+states|u\.s\.a?\.?|usa|us|united\s+kingdom|u\.k\.?|uk"
    r"|european\s+union|eu|ireland|australia|germany|france|mexico|india|china|japan)"
)
_SCHEDULE_AFTER_WORK = (
    r"(?:(?:on\s+)?(?:overtime|weekends?|shifts?|evenings?|nights?|holidays?)"
    r"|(?:night|evening|weekend|rotating)\s+shifts?|full[- ]?time|part[- ]?time|\d+\s+hours?)"
)
_AUTH_SCHEDULE_AFTER_WORK = (
    r"(?:(?:on\s+)?(?:overtime|weekends?|shifts?|evenings?|nights?|holidays?)"
    r"|(?:night|evening|weekend|rotating)\s+shifts?)"
)
_SCHEDULE_ONLY_QUESTION = re.compile(
    rf"\s*are\s+you\s+(?:authori[sz]ed\s+to\s+work\s+{_AUTH_SCHEDULE_AFTER_WORK}"
    rf"|eligible\s+to\s+work\s+{_SCHEDULE_AFTER_WORK}(?:\s+per\s+week)?)\s*[?.:*]*\s*",
    re.IGNORECASE,
)
_WITHOUT_RE = re.compile(r"\b(?:without|sans)\b", re.IGNORECASE)
_LEGAL_EEO_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"\b(?:work\s+permit|study\s+permit|permis\s+de\s+travail"
            r"|permis\s+d['\u2019][ée]tudes|(?:visa|immigration)\s+status"
            r"|statut\s+d['\u2019]immigration)\b",
            re.IGNORECASE,
        ),
        "work_permit_status",
    ),
    (
        re.compile(
            r"\b(?:legally\s+(?:authori[sz]\w*|eligib\w*|entitled|permitted|allowed|able)\s+to\s+work"
            r"|can\s+you\s+legally\s+work|authori[sz]\w*\s+to\s+work|eligib\w*\s+to\s+work"
            rf"|(?:entitled|permitted|allowed|able)\s+to\s+"
            rf"(?:legally\s+)?work(?:\s+{_SCHEDULE_AFTER_WORK})?\s+in\s+(?:the\s+)?{_WORK_AUTH_COUNTRY}"
            r"|(?:legal\s+)?right\s+to\s+work|legal\s+status(?:\s+required)?\s+to\s+work"
            r"|(?:work|employment)\s+authori[sz]\w*|autorisation\s+de\s+travail"
            r"|pouvez-vous\s+(?:l[ée]galement\s+travailler|travailler\s+l[ée]galement)"
            r"|autoris[ée](?:\(e\)|e)?s?\s+[àa]\s+travailler|droit\s+(?:l[ée]gal\s+)?de\s+travailler"
            r"|statut\s+l[ée]gal(?:\s+requis)?\s+pour\s+travailler|admissible\s+[àa]\s+travailler)(?!\w)",
            re.IGNORECASE,
        ),
        "work_authorized",
    ),
    (
        re.compile(
            r"\b(?:sponsorship|parrainage|visa\s+sponsor\w*|immigration\s+sponsor\w*|require\s+(?:a\s+)?visa)\b",
            re.IGNORECASE,
        ),
        "requires_sponsorship",
    ),
    (
        re.compile(
            r"\b(?:citizenship|citizen|permanent\s+resident"
            r"|citoyen(?:ne|net[ée])?s?|r[ée]sident(?:e|\(e\))?s?\s+permanent(?:e|\(e\))?s?)\b",
            re.IGNORECASE,
        ),
        "citizenship",
    ),
    (
        re.compile(
            r"(?:^\s*genre(?:\s*\([^)]*\))?\s*[:*?]*\s*$"
            r"|\b(?:gender|(?:identit[ée]|expression)\s+de\s+genre"
            r"|votre\s+genre(?!\s+d(?:e\b|['\u2019]))"
            r"|quel\s+genre\s+vous\s+identifi\w*"
            r"|pronouns?|sex|sexe|transgender|transgenre|non[- ]?binaire)\b)",
            re.IGNORECASE,
        ),
        "gender",
    ),
    (
        re.compile(
            r"\b(?:race|racializ\w*|personne\s+racis[ée]e|ethnic(?:ity|\s+origin)|origines?\s+[ée]thniques?"
            r"|hispanic|latino|latina|latinx|visible\s+minorit(?:y|ies)|minorit[ée]s?\s+visibles?"
            r"|indigenous|aboriginal|autochtones?|first\s+nations|premi[èe]res\s+nations|m[ée]tis|inuit)\b",
            re.IGNORECASE,
        ),
        "ethnicity",
    ),
    (
        re.compile(
            r"\b(?:veteran|v[ée]t[ée]rans?|anciens?\s+combattants?"
            r"|anciennes?\s+combattantes?|military\s+status)\b",
            re.IGNORECASE,
        ),
        "veteran_status",
    ),
    (
        re.compile(r"\b(?:disabilit(?:y|ies)|handicaps?|handicap[ée]e?s?|incapacit[ée]s?)\b", re.IGNORECASE),
        "disability_status",
    ),
    (
        re.compile(
            r"\b(?:(?:(?:self[- ]?)?identify\s+as|consider\s+yourself|are\s+you)\s+(?:a\s+)?"
            r"(?:cisgender\s+)?(?:woman|man|non[- ]?binary|female|male|two[- ]?spirit)"
            r"|[êe]tes-vous\s+une?\s+(?:femme|homme)"
            r"|(?:identifi\w*(?:-vous)?\s+comme(?:\s+[ée]tant)?|en\s+tant\s+que)\s+(?:une?\s+)?(?:femme|homme))\b",
            re.IGNORECASE,
        ),
        "specific_identity",
    ),
    (
        re.compile(
            r"\b(?:sexual\s+orientation|orientation\s+sexuelle|lgbtq\w*"
            r"|self[- ]?identif\w*|auto[- ]?identif\w*"
            r"|eeo|equal\s+employment|[ée]quit[ée]\s+en\s+mati[èe]re\s+d['\u2019]emploi)\b",
            re.IGNORECASE,
        ),
        "self_identification",
    ),
)
_WORK_AUTH_POSITIVE = re.compile(
    r"^\s*(?:are\s+you\b|do\s+you\s+have\b|can\s+you\b|i\s+(?:am|confirm)\b"
    r"|(?:work|employment)\s+authori[sz]ation\s*[:?]?\s*$"
    r"|[êe]tes-vous\b|avez-vous\s+le\s+droit\b)",
    re.IGNORECASE,
)
_WORK_AUTH_DISQUALIFIER = re.compile(
    r"(?:\b(?:need|needs|needing|require|requires|requiring|temporary|temporaire|expir\w*"
    r"|pending|revok\w*|lack\w*|restrict\w*|limit\w*|condition\w*|not|permit|permis"
    r"|visa|status|statut|type)\b|n't\b)",
    re.IGNORECASE,
)
_OTHER_COUNTRY_RE = re.compile(
    r"(?<!\w)(?:u\.s\.a?\.?|u\.k\.?)(?!\w)"
    r"|\b(?:united\s+states|[ée]tats-unis|usa|america|united\s+kingdom|royaume-uni"
    r"|european\s+union|europe|ireland|irlande|england|scotland|wales|australia|australie"
    r"|germany|allemagne|france|india|inde|china|chine|japan|japon|mexico|mexique"
    r"|singapore|netherlands|switzerland|brazil|spain|italy|poland|sweden|israel|korea)\b",
    re.IGNORECASE,
)
_OTHER_COUNTRY_CODE_RE = re.compile(r"\b(?:US|UK|EU)\b")
_NAMED_NON_CANADA_PLACE_RE = re.compile(
    r"\b(?:in|for|within|aux?|en)\s+(?:the\s+)?"
    r"(?!(?:Canada|Canadian|Canadien\w*|Ontario|Quebec|Qu[ée]bec|Ottawa|Toronto|Montreal|Montr[ée]al"
    r"|Vancouver|Alberta|British\s+Columbia|Colombie-Britannique|Manitoba|Saskatchewan|Nova\s+Scotia"
    r"|New\s+Brunswick|Newfoundland|Prince\s+Edward\s+Island)\b)"
    r"[A-ZÉÈÊ][A-Za-zÀ-ÿ.-]{1,}"
)


def is_legal_or_eeo_question(question: str) -> bool:
    """True for legal attestations (work auth, sponsorship, citizenship) or EEO/demographic questions."""
    if _SCHEDULE_ONLY_QUESTION.fullmatch(question):
        return False
    return any(pattern.search(question) for pattern, _ in _LEGAL_EEO_PATTERNS)


def _mentions_non_canada_country(question: str) -> bool:
    return bool(
        _OTHER_COUNTRY_RE.search(question)
        or _OTHER_COUNTRY_CODE_RE.search(question)
        or _NAMED_NON_CANADA_PLACE_RE.search(question)
    )


def profile_attestation_value(question: str, profile: Mapping) -> str | None:
    """Explicit value from profile.json for a legal/EEO question, or None (never guessed)."""
    if _SCHEDULE_ONLY_QUESTION.fullmatch(question):
        return None
    matched_keys = [key for pattern, key in _LEGAL_EEO_PATTERNS if pattern.search(question)]
    if len(matched_keys) > 1 and "self_identification" in matched_keys:
        matched_keys = [key for key in matched_keys if key != "self_identification"]
    if len(matched_keys) != 1:
        return None
    key = matched_keys[0]
    if key in ("work_permit_status", "specific_identity"):
        return None
    if key == "requires_sponsorship" and _WITHOUT_RE.search(question):
        return None
    if key == "work_authorized":
        norm_q = question.replace("\u2019", "'")
        if _WORK_AUTH_DISQUALIFIER.search(norm_q) or not _WORK_AUTH_POSITIVE.search(norm_q):
            return None
    if key in ("work_authorized", "requires_sponsorship") and _mentions_non_canada_country(question):
        return None
    eeo = profile.get("eeo") if isinstance(profile.get("eeo"), Mapping) else {}
    raw = profile.get(key)
    if raw is None and key in eeo:
        raw = eeo.get(key)
    if isinstance(raw, bool):
        return "Yes" if raw else "No"
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return None


def unreadable_posting_reason(http_status: int | None, title: str, text: str) -> str | None:
    """Short reason when a posting page is missing, unavailable, or blocked; None if readable."""
    if http_status is not None and http_status >= 400:
        return f"HTTP {http_status}"
    clean_title = (title or "").strip()
    clean_text = (text or "").strip()
    if not clean_text:
        return "empty page"
    sample = f"{clean_title}\n{clean_text[:1500]}"
    for pattern, label in _BLOCK_PAGE_PATTERNS:
        if pattern.search(sample):
            return label
    if _UNAVAILABLE_HEADING.search(clean_title) or _UNAVAILABLE_EXPLICIT.search(clean_text[:1500]):
        return "posting not available"
    if len(clean_text) < 600 and _UNAVAILABLE_SHORT.search(clean_text):
        return "posting not available"
    return None


@dataclass(frozen=True)
class Posting:
    job_id: str
    title: str
    company: str
    deadline: str
    documents: tuple[str, ...]
    description: str
    level: str
    programs: str
    url: str


@dataclass(frozen=True)
class JobCard:
    """One listing on the filtered IndEX job board."""

    idx: int
    title: str
    organization: str
    location: str
    mobility: str
    duration: str
    programs: str
    href: str
    resolved_href: str = ""

    @property
    def legacy_key(self) -> str:
        """The key before links were part of it; older applied logs hold these."""
        return f"{self.title}|{self.organization}|{self.location}".lower()

    @property
    def key(self) -> str:
        canonical = canonical_href(self.href)
        return f"{self.legacy_key}|{canonical}" if canonical else self.legacy_key


def canonical_href(href: str) -> str:
    """Stable form of a listing link for identity checks; "" when the link goes nowhere."""
    href = href.strip()
    if not href or href.startswith(("#", "javascript:")) or href == "about:blank":
        return ""
    parts = split_url(href)
    if parts is None:
        return ""
    path = _JSESSIONID.sub("", parts.path)
    path = path.rstrip("/") or ("/" if path else "")
    params = parse_qsl(parts.query, keep_blank_values=True)
    query = urlencode(sorted((k, v) for k, v in params if not _TRANSIENT_PARAM.match(k)))
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), path, query, ""))


@dataclass(frozen=True)
class FormField:
    idx: int
    tag: str
    type: str
    name: str
    label: str
    maxlength: int | None
    required: bool
    value: str
    checked: bool
    options: tuple[tuple[str, str], ...]
    group_label: str = ""

    @classmethod
    def from_dom(cls, raw: Mapping) -> "FormField":
        return cls(
            idx=int(raw["idx"]),
            tag=str(raw.get("tag", "")).lower(),
            type=str(raw.get("type", "")).lower(),
            name=str(raw.get("name", "")),
            label=str(raw.get("label", "")).strip(),
            maxlength=raw.get("maxlength") or None,
            required=bool(raw.get("required")),
            value=str(raw.get("value", "")),
            checked=bool(raw.get("checked")),
            options=tuple((str(o["value"]), str(o["text"])) for o in raw.get("options", [])),
            group_label=str(raw.get("group_label", "")).strip(),
        )

    @property
    def key(self) -> tuple[str, str, str]:
        """Identity that survives re-enumeration when the form re-renders."""
        return (self.name, self.label, self.type)

    @property
    def display_name(self) -> str:
        return self.label or self.name or f"field #{self.idx}"


class FieldAction(StrEnum):
    SKIP = "skip"
    PROFILE = "profile"
    LLM = "llm"
    SELECT = "select"
    UPLOAD = "upload"
    CHOICE = "choice"  # radio option: answered per group by the model
    MANUAL = "manual"


@dataclass(frozen=True)
class DocumentPrefs:
    resume_path: Path | None
    transcript_path: Path | None
    resume_doc_name: str
    transcript_doc_name: str
    cover_letter_doc_name: str = ""
    cover_letter_path: Path | None = None


@dataclass(frozen=True)
class FieldPlan:
    field: FormField
    action: FieldAction
    value: str = ""
    note: str = ""
    max_words: int | None = None
    max_chars: int | None = None


def _clean_label(label: str) -> str:
    return re.sub(r"[\s:*]+$", "", re.sub(r"\s+", " ", label)).strip().lower()


def map_posting(pairs: Sequence[Sequence[str]], url: str, heading: str = "", page_text: str = "") -> Posting:
    """Map label/value pairs scraped from a posting page onto a Posting."""
    found: dict[str, str] = {}
    for raw_label, value in pairs:
        label = _clean_label(raw_label)
        if not label or not value.strip() or len(label) > 60:
            continue
        for field, aliases in _FIELD_ALIASES:
            if any(alias in label for alias in aliases):
                found.setdefault(field, value.strip())
                break

    job_id = found.get("job_id", "")
    if not job_id:
        match = _ID_IN_URL.search(url)
        job_id = (
            match.group(1)
            if match
            else "url-" + hashlib.sha1(url.encode(), usedforsecurity=False).hexdigest()[:10]
        )

    documents = tuple(doc.strip() for doc in re.split(r"[,;\n]", found.get("documents", "")) if doc.strip())
    return Posting(
        job_id=job_id.strip(),
        title=found.get("title") or heading.strip() or "Unknown Title",
        company=found.get("company", "Unknown Company"),
        deadline=found.get("deadline", ""),
        documents=documents,
        description=found.get("description") or page_text.strip(),
        level=found.get("level", ""),
        programs=found.get("programs", ""),
        url=url,
    )


def parse_limits(label: str, maxlength: int | None = None) -> tuple[int | None, int | None]:
    """Extract (max_words, max_chars) from a question label and the field's maxlength."""
    words = _WORD_LIMIT.search(label)
    chars = _CHAR_LIMIT.search(label)
    max_words = int(words.group(1)) if words else None
    char_limits = [n for n in (int(chars.group(1)) if chars else None, maxlength) if n]
    return max_words, (min(char_limits) if char_limits else None)


def enforce_limits(text: str, max_words: int | None, max_chars: int | None) -> str:
    """Trim to the limits, preferring to end on a sentence boundary."""
    text = text.strip()
    original = text
    if max_words is not None:
        words = text.split()
        if len(words) > max_words:
            text = " ".join(words[:max_words])
    if max_chars is not None and len(text) > max_chars:
        text = text[:max_chars].rstrip()
    if text != original:
        ends = [m.end() for m in _SENTENCE_END.finditer(text)]
        if ends and ends[-1] >= len(text) * 0.6:
            text = text[: ends[-1]]
    return text


def _looks_like_question(label: str) -> bool:
    return len(label) > 60 or (label.rstrip().endswith("?") and len(label.split()) >= 6)


def _document_kind(text: str) -> str | None:
    if _COVER_LETTER.search(text):
        return "cover letter"
    if _TRANSCRIPT.search(text):
        return "transcript"
    if _RESUME.search(text):
        return "resume"
    return None


def _pick_document_option(options: Sequence[tuple[str, str]], preferred_name: str) -> tuple[str, str] | None:
    real = [(value, text) for value, text in options if value and not _PLACEHOLDER.search(text)]
    if preferred_name:
        matches = [opt for opt in real if preferred_name.lower() in opt[1].lower()]
        return matches[0] if len(matches) == 1 else None
    return real[0] if len(real) == 1 else None


def plan_field(field: FormField, profile: Mapping, docs: DocumentPrefs) -> FieldPlan:
    """Decide how to fill one form field. Anything uncertain is left for the human."""
    if field.type == "radio":
        return FieldPlan(field, FieldAction.CHOICE)
    if field.type == "checkbox":
        if field.checked:
            return FieldPlan(field, FieldAction.SKIP)
        return FieldPlan(field, FieldAction.MANUAL, note="attestation checkbox - confirm yourself")

    if field.type == "file":
        kind = _document_kind(field.label)
        path = {
            "transcript": docs.transcript_path,
            "resume": docs.resume_path,
            "cover letter": docs.cover_letter_path,
        }.get(kind or "")
        if path and path.exists():
            return FieldPlan(field, FieldAction.UPLOAD, value=str(path), note=kind)
        return FieldPlan(field, FieldAction.MANUAL, note="file upload with no matching local document")

    if field.tag == "select":
        current = dict(field.options).get(field.value, "")
        kind = _document_kind(field.label) or _document_kind(" ".join(t for _, t in field.options))
        if kind:
            preferred = {
                "transcript": docs.transcript_doc_name,
                "cover letter": docs.cover_letter_doc_name,
            }.get(kind, docs.resume_doc_name)
            choice = _pick_document_option(field.options, preferred)
            if choice:
                if choice[0] == field.value:
                    return FieldPlan(field, FieldAction.SKIP)
                return FieldPlan(field, FieldAction.SELECT, value=choice[0], note=f"{kind}: {choice[1]}")
            return FieldPlan(field, FieldAction.MANUAL, note=f"pick the right {kind} version")
        if field.value and not _PLACEHOLDER.search(current):
            return FieldPlan(field, FieldAction.SKIP)
        return FieldPlan(field, FieldAction.MANUAL, note="dropdown needs a human choice")

    field_type = "textarea" if field.tag == "textarea" else field.type or "text"
    if field_type not in _TEXT_TYPES:
        return FieldPlan(field, FieldAction.MANUAL, note=f"unsupported input type '{field_type}'")
    if field.value.strip():
        return FieldPlan(field, FieldAction.SKIP)

    label = field.display_name
    if field_type != "textarea" and len(label.split()) <= 8:
        for pattern, key in _PROFILE_PATTERNS:
            if pattern.search(label):
                value = str(profile.get(key) or "")
                if value:
                    return FieldPlan(field, FieldAction.PROFILE, value=value, note=key)
                return FieldPlan(field, FieldAction.MANUAL, note=f"add '{key}' to profile.json")

    if field_type == "textarea" or _looks_like_question(label):
        max_words, max_chars = parse_limits(label, field.maxlength)
        return FieldPlan(field, FieldAction.LLM, max_words=max_words, max_chars=max_chars)

    # Short factual inputs (GPA, availability dates, ...) are never invented by the model.
    return FieldPlan(field, FieldAction.MANUAL, note="short factual field - fill yourself")


# ---------------------------------------------------------------- radio groups


@dataclass(frozen=True)
class RadioGroup:
    name: str
    question: str
    options: tuple[FormField, ...]
    required: bool

    @property
    def answered(self) -> bool:
        return any(option.checked for option in self.options)


def group_radios(fields: Sequence[FormField]) -> list[RadioGroup]:
    """Collect radio inputs into named groups, preserving page order."""
    groups: dict[str, list[FormField]] = {}
    for f in fields:
        if f.type == "radio":
            groups.setdefault(f.name or f"__radio{f.idx}", []).append(f)
    return [
        RadioGroup(
            name=name,
            question=next((o.group_label for o in options if o.group_label), "") or name,
            options=tuple(options),
            required=any(o.required for o in options),
        )
        for name, options in groups.items()
    ]


# ---------------------------------------------------------------- job board

_CARD_FIELDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("organization", ("organization", "organisation", "employer", "company", "employeur")),
    ("location", ("location", "lieu", "city")),
    ("mobility", ("mobility", "mobilité", "work mode", "work arrangement")),
    ("duration", ("duration", "durée", "length")),
    ("programs", ("programs", "programmes", "program", "programme")),
)
CARD_LABELS: tuple[str, ...] = tuple(alias for _, aliases in _CARD_FIELDS for alias in aliases)
_INLINE_LABEL = re.compile(r"^([^\W\d][\w ]{1,30}?)\s*:\s*(.*)$")


def _card_field(label: str) -> str | None:
    label = _clean_label(label)
    for field, aliases in _CARD_FIELDS:
        if label in aliases:
            return field
    return None


def parse_card(raw: Mapping) -> JobCard:
    """Parse one job card's text ("Label: value" or a label line followed by its value line)."""
    lines = [line.strip() for line in str(raw.get("text", "")).splitlines() if line.strip()]
    found: dict[str, str] = {}
    for i, line in enumerate(lines):
        inline = _INLINE_LABEL.match(line)
        field = _card_field(inline.group(1)) if inline else _card_field(line)
        if not field or field in found:
            continue
        value = inline.group(2).strip() if inline else ""
        if not value and i + 1 < len(lines) and not _card_field(lines[i + 1].split(":")[0]):
            value = lines[i + 1]
        if value:
            found[field] = value
    title = str(raw.get("linkText", "")).strip() or (lines[0] if lines else "Unknown Title")
    return JobCard(
        idx=int(raw.get("idx", 0)),
        title=title,
        organization=found.get("organization", ""),
        location=found.get("location", ""),
        mobility=found.get("mobility", ""),
        duration=found.get("duration", ""),
        programs=found.get("programs", ""),
        href=str(raw.get("href", "")),
        resolved_href=str(raw.get("resolvedHref", "")).strip(),
    )


def group_by_location(
    cards: Sequence[JobCard], local_regex: re.Pattern[str]
) -> tuple[list[JobCard], list[JobCard]]:
    """Split into (local, everything else); remote and unknown locations count as 'else'."""
    local = [c for c in cards if local_regex.search(c.location)]
    return local, [c for c in cards if c not in local]


def _tokens(text: str) -> list[str]:
    return re.findall(r"\w+", text.lower())


def match_options(options: Sequence[tuple[str, str]], wanted: str) -> list[str]:
    """Option values for a filter choice: exact text match first, else options containing every word."""
    target = " ".join(_tokens(wanted))
    exact = [value for value, text in options if " ".join(_tokens(text)) == target]
    if exact:
        return exact
    words = set(_tokens(wanted))
    return [value for value, text in options if words and words <= set(_tokens(text))]
