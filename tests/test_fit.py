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
