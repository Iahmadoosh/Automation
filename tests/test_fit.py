import re

import pytest

from adapters.coop_parsing import Posting
from engine.fit import (
    FIT_SYSTEM_PROMPT,
    FitChecker,
    FitResult,
    _truncate_description,
    check_blocklist,
    score_fit,
)


class FakeLLM:
    name = "fake"

    def __init__(self, reply: str) -> None:
        self.reply = reply
        self.calls = 0
        self.prompt = ""

    def query(self, system_prompt: str, user_input: str, timeout: float = 60) -> str:
        self.calls += 1
        self.prompt = user_input
        return self.reply


def _posting(
    title: str = "Software Developer Intern",
    company: str = "Acme",
    description: str = "Build backend APIs in Python and SQL with Git and Docker.",
    programs: str = "Computer Science",
) -> Posting:
    return Posting(
        job_id="J-1",
        title=title,
        company=company,
        deadline="2027-01-15",
        documents=(),
        description=description,
        level="Junior",
        programs=programs,
        url="https://index.test/job/1",
    )


PROFILE = {
    "program": "BSc Computer Science",
    "year": "2nd year",
    "skills": ["Python", "SQL", "Git", "Docker", "Playwright"],
}
RESUME = "BSc Computer Science student. Experience with Python, SQL, Git, Docker, FastAPI, Linux."


def test_score_fit_parses_llm_json_and_clamps():
    llm = FakeLLM(
        "<think>analyzing</think>```json\n"
        '{"score": 108, "reasons": ["Strong Python/SQL match", "Relevant CS program"], '
        '"red_flags": ["None notable"]}\n```'
    )
    res = score_fit(llm, _posting(), RESUME, PROFILE)
    assert res == FitResult(
        score=100,
        reasons=("Strong Python/SQL match", "Relevant CS program"),
        red_flags=("None notable",),
        source="llm",
    )
    assert llm.calls == 1


def test_score_fit_falls_back_to_keywords_on_bad_llm_reply():
    for bad in ("", "not json at all", '{"reasons": ["no score"]}', '{"score": true}'):
        llm = FakeLLM(bad)
        res = score_fit(llm, _posting(), RESUME, PROFILE)
        assert res.source == "keywords"
        assert res.score >= 70
        assert any("python" in r.lower() for r in res.reasons)


def test_keyword_fallback_scores_unrelated_job_low_and_flags_red_flags():
    unrelated = _posting(
        title="Senior Mechanical Engineer",
        description="5+ years of experience with SolidWorks, AutoCAD, and Secret clearance required.",
        programs="Mechanical Engineering",
    )
    res = score_fit(None, unrelated, RESUME, PROFILE)
    assert res.source == "keywords"
    assert res.score < 40
    assert any("senior" in f.lower() for f in res.red_flags)
    assert any("clearance" in f.lower() for f in res.red_flags)


def test_blocklist_runs_before_llm_and_allow_overrides_company_block():
    llm = FakeLLM('{"score": 95, "reasons": ["Great"], "red_flags": []}')

    checker = FitChecker(
        llm,
        RESUME,
        PROFILE,
        min_fit=60,
        allow_companies=("Acme Cloud",),
        block_companies=("Acme",),
        block_keywords=re.compile(r"\bunpaid\b|\bwordpress\b", re.I),
    )

    blocked_co = checker.evaluate(_posting(company="Acme Corp"))
    assert blocked_co.source == "blocked"
    assert blocked_co.score == 0
    assert "Acme" in blocked_co.blocked_by
    assert llm.calls == 0

    blocked_kw = checker.evaluate(_posting(company="Acme Cloud", description="Maintain WordPress sites."))
    assert blocked_kw.source == "blocked"
    assert "keyword" in blocked_kw.blocked_by
    assert llm.calls == 0

    allowed = checker.evaluate(_posting(company="Acme Cloud"))
    assert allowed.source == "llm"
    assert allowed.score == 95
    assert llm.calls == 1


def test_check_blocklist_none_when_clean():
    assert check_blocklist(_posting(), block_companies=("BadCo",), block_keywords=re.compile("cobol")) is None


def test_non_cs_titles_skipped_before_llm():
    for title in (
        "Sales Representative Intern",
        "Electrical Engineering Co-op",
        "Mechanical Engineer Intern",
    ):
        llm = FakeLLM('{"score": 95, "cs_related": true, "reasons": [], "red_flags": []}')
        checker = FitChecker(llm, RESUME, PROFILE, min_fit=60)
        res = checker.evaluate(_posting(title=title, description="Great co-op opportunity."))
        assert res.source == "blocked"
        assert res.score == 0
        assert res.blocked_by == "not computer-science related"
        assert llm.calls == 0


def test_cs_roles_pass_to_llm_scoring():
    for title, desc in (
        ("Software Developer Intern", "Build Python services and collaborate with sales teams."),
        ("AI / Machine Learning Intern", "Train PyTorch models and run evaluations."),
        ("Cybersecurity Analyst Co-op", "Monitor cloud logs, SIEM alerts, and Linux endpoints."),
    ):
        llm = FakeLLM('{"score": 84, "cs_related": true, "reasons": ["Relevant CS role"], "red_flags": []}')
        checker = FitChecker(llm, RESUME, PROFILE, min_fit=60)
        res = checker.evaluate(_posting(title=title, description=desc))
        assert res.source == "llm"
        assert res.score == 84
        assert res.blocked_by == ""
        assert llm.calls == 1


def test_borderline_non_cs_rejected_by_llm_and_hard_blockers_still_block():
    llm = FakeLLM(
        '{"score": 40, "cs_related": false, "reasons": [], "red_flags": ["pure business operations"]}'
    )
    checker = FitChecker(llm, RESUME, PROFILE, min_fit=60)
    borderline = checker.evaluate(_posting(title="Business Analyst Intern", description="Excel budgets."))
    assert borderline.score == 0
    assert borderline.blocked_by == "not computer-science related"
    assert llm.calls == 1

    llm2 = FakeLLM('{"score": 90, "cs_related": true, "reasons": [], "red_flags": []}')
    checker2 = FitChecker(llm2, RESUME, PROFILE, min_fit=60)
    cleared = checker2.evaluate(
        _posting(
            title="Software Developer Intern",
            description="Build Python tools. Must hold Secret clearance.",
        )
    )
    assert cleared.source == "blocked"
    assert cleared.score == 0
    assert "clearance" in cleared.blocked_by
    assert llm2.calls == 0


def test_truncate_description_keeps_short_text_unchanged():
    text = "Intro.\nQualifications:\nPython."
    assert _truncate_description(text) == text
    assert _truncate_description("x" * 3500) == "x" * 3500


@pytest.mark.parametrize(
    "heading",
    [
        "Qualifications",
        "REQUIRED QUALIFICATIONS:",
        "Minimum Qualifications",
        "Basic Qualifications:",
        "Preferred Qualifications",
        "Requirements:",
        "Qualifications and Skills",
        "Skills & Qualifications",
        "## Requirements",
        "**Qualifications**",
        "What You'll Need",
        "What You\u2019ll Need to Succeed:",
        "What You Bring",
        "What you will bring to the team",
        "Exigences",
        "Exigences du poste :",
        "Qualifications requises",
        "Qualifications: Python and SQL",
        "Your Qualifications",
        "Technical Requirements",
        "Additional Qualifications",
        "Required Skills and Qualifications",
        "Qualifications (Required)",
        "Education and Qualifications",
        "Qualifications\u00a0",
    ],
)
def test_truncate_description_keeps_overview_and_qualifications(heading):
    text = f"ROLE OVERVIEW\n{'filler line.\n' * 500}{heading}\r\nMUST_KNOW_RUST\n"
    result = _truncate_description(text)
    assert len(result) <= 3500
    assert result.startswith("ROLE OVERVIEW")
    assert "\n...\n" in result
    assert heading in result
    assert "MUST_KNOW_RUST" in result


def test_truncate_description_early_or_preferred_heading_does_not_hide_required_section():
    early_meta = (
        "About the role\nJob Requirements: 37.5 hours per week, on site in Ottawa\n"
        + "duty line.\n" * 400
        + "Minimum Qualifications\nMUST_KNOW_RUST\n"
    )
    res_meta = _truncate_description(early_meta)
    assert len(res_meta) <= 3500
    assert "Job Requirements: 37.5 hours" in res_meta
    assert "Minimum Qualifications\nMUST_KNOW_RUST" in res_meta

    duty_bullet = (
        "About the role\n"
        + "intro.\n" * 200
        + "- Requirements and design\n"
        + "duty line.\n" * 300
        + "Minimum Qualifications\nMUST_KNOW_RUST\n"
    )
    res_duty = _truncate_description(duty_bullet)
    assert len(res_duty) <= 3500
    assert "Minimum Qualifications\nMUST_KNOW_RUST" in res_duty

    preferred_first = (
        "About the role\n"
        + "intro.\n" * 250
        + "Preferred Qualifications\n"
        + "nice to have.\n" * 250
        + "Minimum Qualifications\nMUST_KNOW_RUST\n"
    )
    res_pref = _truncate_description(preferred_first)
    assert len(res_pref) <= 3500
    assert "Minimum Qualifications\nMUST_KNOW_RUST" in res_pref

    required_before_preferred = (
        "About the role\n"
        + "intro.\n" * 400
        + "Minimum Qualifications\nMUST_KNOW_RUST\n"
        + "Preferred Qualifications\nNICE_TO_KNOW_GO\n"
    )
    res_both = _truncate_description(required_before_preferred)
    assert len(res_both) <= 3500
    assert "Minimum Qualifications\nMUST_KNOW_RUST" in res_both
    assert "Preferred Qualifications\nNICE_TO_KNOW_GO" in res_both

    # Required section early in the overview must not be dropped for a later preferred section.
    early_req_late_pref = (
        "About the role\n"
        + "a" * 800
        + "\nMinimum Qualifications\n"
        + "MUST_KNOW_RUST\n"
        + "req item.\n" * 200
        + "Preferred Qualifications\nNICE_TO_KNOW_GO\n"
        + "boilerplate.\n" * 350
    )
    res_early_req = _truncate_description(early_req_late_pref)
    assert len(res_early_req) <= 3500
    assert "Minimum Qualifications\nMUST_KNOW_RUST" in res_early_req

    # Inline "Job Requirements:" past 1,166 chars must not hide a later required heading.
    mid_inline = (
        "About the role\n"
        + "intro.\n" * 200
        + "Job Requirements: 37.5 hours per week, on site in Ottawa\n"
        + "duty line.\n" * 400
        + "Minimum Qualifications\nMUST_KNOW_RUST\n"
    )
    res_mid_inline = _truncate_description(mid_inline)
    assert len(res_mid_inline) <= 3500
    assert "Minimum Qualifications\nMUST_KNOW_RUST" in res_mid_inline

    # Equal-rank bare headings: early overview heading must not hide a later qualifications section.
    bare_tie = (
        "About the role\n"
        + "a" * 300
        + "\nJob Requirements\n37.5 hours per week\n"
        + "duty line.\n" * 400
        + "Qualifications\nMUST_KNOW_RUST\n"
    )
    res_tie = _truncate_description(bare_tie)
    assert len(res_tie) <= 3500
    assert "37.5 hours per week" in res_tie
    assert "Qualifications\nMUST_KNOW_RUST" in res_tie


def test_truncate_description_short_tail_leaves_extra_room_for_overview():
    marker = "MID_OVERVIEW_MARKER"
    overview = "ROLE OVERVIEW\n" + "a" * 2000 + marker + "\n" + "b" * 2000 + "\n"
    tail = "Qualifications\nPython\n"
    res = _truncate_description(overview + tail)
    assert len(res) <= 3500
    assert marker in res
    assert "Qualifications\nPython" in res


def test_truncate_description_long_section_still_keeps_overview():
    text = "ROLE OVERVIEW\n" + "a\n" * 3000 + "Requirements\nFIRST_REQ\n" + "b\n" * 3000
    result = _truncate_description(text)
    assert len(result) == 3500
    assert result.startswith("ROLE OVERVIEW")
    assert "Requirements\nFIRST_REQ" in result


def test_truncate_description_falls_back_to_prefix():
    no_section = "Requirements gathering is part of the job.\n" + "a\n" * 3000
    assert _truncate_description(no_section) == no_section[:3500]
    early = "Intro\nQualifications\nPython\n" + "a\n" * 3000
    assert _truncate_description(early) == early[:3500]


def test_score_fit_sends_qualifications_and_education_level():
    description = "Overview.\n" + "filler.\n" * 800 + "Qualifications\nMUST_KNOW_RUST\n"
    llm = FakeLLM('{"score": 80}')
    score_fit(llm, _posting(description=description), RESUME, {**PROFILE, "education_level": "masters"})
    assert "MUST_KNOW_RUST" in llm.prompt
    assert "Education level: masters" in llm.prompt

    score_fit(llm, _posting(), RESUME, PROFILE)
    assert "Education level: undergraduate" in llm.prompt

    score_fit(llm, _posting(), RESUME, {**PROFILE, "education_level": "   "})
    assert "Education level: undergraduate" in llm.prompt


def test_system_prompt_role_rules():
    cs_rule, non_cs_rule = FIT_SYSTEM_PROMPT.split("- Not CS-related roles")
    for term in ("systems", "distributed systems", "compilers", "ML infrastructure"):
        assert term in cs_rule.split("Role relevance rules:")[1]
    for term in ("analog", "circuit", "PCB", "mechanical"):
        assert term in non_cs_rule


@pytest.mark.parametrize(
    "title",
    [
        "Systems Software Intern",
        "Distributed Systems Co-op",
        "Compiler Engineer Intern",
        "ML Infrastructure Intern",
    ],
)
def test_systems_titles_reach_llm(title):
    llm = FakeLLM('{"score": 82, "cs_related": true}')
    res = FitChecker(llm, RESUME, PROFILE).evaluate(_posting(title=title))
    assert (res.source, res.score, llm.calls) == ("llm", 82, 1)


def test_frontend_web_and_fullstack_titles_reach_scoring():
    for title in (
        "Front-End Web Development Intern",
        "Full-Stack Developer Co-op (Marketing Tools)",
        "Back-End Web Engineer Intern",
    ):
        llm = FakeLLM('{"score": 78, "cs_related": true, "reasons": ["Web dev"], "red_flags": []}')
        checker = FitChecker(llm, RESUME, PROFILE, min_fit=60)
        res = checker.evaluate(_posting(title=title, description="Build React and Python web apps."))
        assert res.source == "llm"
        assert res.score == 78
        assert res.blocked_by == ""
        assert llm.calls == 1

    # Even if a small local model mistakenly returns cs_related=false for a front-end title,
    # it falls back to keyword scoring instead of skipping as "not computer-science related".
    bad_llm = FakeLLM('{"score": 0, "cs_related": false, "reasons": [], "red_flags": ["not CS"]}')
    checker = FitChecker(bad_llm, RESUME, PROFILE, min_fit=60)
    fallback = checker.evaluate(
        _posting(title="Front-End Web Development Intern", description="Build Python and SQL dashboards.")
    )
    assert fallback.source == "keywords"
    assert fallback.blocked_by == ""
    assert fallback.score >= 60


@pytest.mark.parametrize(
    "title",
    [
        "Analog Circuit Design Intern (AI Accelerators)",
        "PCB Design Co-op, ML Hardware",
        "Mechanical AI Intern",
    ],
)
def test_hardware_titles_mentioning_ai_stay_non_cs(title):
    llm = FakeLLM('{"score": 0, "cs_related": false, "reasons": [], "red_flags": []}')
    res = FitChecker(llm, RESUME, PROFILE).evaluate(_posting(title=title))
    assert (res.score, res.blocked_by) == (0, "not computer-science related")
