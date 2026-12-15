import re

from adapters.coop_parsing import Posting
from engine.fit import FitChecker, FitResult, check_blocklist, score_fit


class FakeLLM:
    name = "fake"

    def __init__(self, reply: str) -> None:
        self.reply = reply
        self.calls = 0

    def query(self, system_prompt: str, user_input: str, timeout: float = 60) -> str:
        self.calls += 1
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
