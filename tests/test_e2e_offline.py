"""Offline end-to-end runs: job board -> posting -> fit -> CV + cover letter -> form -> approval -> Submit.

Every page is a local fake and every component is real except the model, the PDF renderer and Telegram.
Nothing can leave the machine: unrouted requests are aborted and fail the test, the browser resolves no
hostnames (HTTP redirects skip Playwright routing), and `requests` is blocked.
"""

import json
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from itertools import count
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import Browser, Route, sync_playwright
from playwright.sync_api import Error as PlaywrightError

from adapters.coop_approval import TelegramApprover, auto_approve
from adapters.coop_selectors import CoopSelectors
from adapters.uottawa_coop import ApplicationResult, ApplicationStatus, UOttawaCoopApplier
from core.config import CoopSettings
from core.notify import TelegramNotifier
from engine import cv, screening
from engine.cover_letter import COVER_LETTER_SYSTEM_PROMPT, CoverLetterMaker
from engine.fit import FIT_SYSTEM_PROMPT, FitChecker
from tests.fake_telegram import CHAT, TOKEN, FakeTelegram
from tests.test_coop_flow import Portal
from tests.test_cover_letter import MASTER

INDEX = "https://index.test"
EMPLOYER = "https://employer.test"
WORKDAY = "https://acme.wd3.myworkdayjobs.com"
FAKE_HOSTS = re.compile(
    r"^https://(exp\.test|index\.test|employer\.test|acme\.wd3\.myworkdayjobs\.com"
    r"|login\.live\.com|login\.microsoftonline\.com)/"
)
PROFILE = {"first_name": "Jane", "email": "jane@example.com", "education_level": "undergraduate"}
QUESTION = "Why do you want this role? (100 words)"
CHOICE = "Have you completed a programming course?"
ANSWER = "I build Python tools and want to learn how a team ships them."
OVERVIEW = "Our interns build internal web tools for local customers. " * 75
QUALIFICATIONS = "Minimum Qualifications:<br>Python and Playwright<br>Comfortable reading unfamiliar code"

REPLIES = {
    FIT_SYSTEM_PROMPT: json.dumps(
        {"score": 88, "cs_related": True, "reasons": ["Python and Playwright match"], "red_flags": []}
    ),
    cv.SYSTEM_PROMPT: json.dumps(
        {
            "summary": "CS co-op student who builds web tools in Python.",
            "projects": [{"id": "bot", "bullets": ["Automated web forms with Playwright"]}],
        }
    ),
    COVER_LETTER_SYSTEM_PROMPT: json.dumps(
        {
            "paragraphs": [
                "I'm a co-op student. I'm applying for the Software Developer Intern position at Acme.",
                "In my Job Bot project, I automated forms with Playwright.",
                "In this role, I want to learn how the team builds internal web tools. Thank you.",
            ]
        }
    ),
    screening.SYSTEM_PROMPT: ANSWER,
    screening.CHOICE_SYSTEM_PROMPT: "1",
}

# Hidden Submit controls sit on every form page: matching one would skip steps or the approval gate.
DECOY = '<button hidden formaction="/submitted"><span>Submit</span></button>'
GPA_FIELD = '<label for="gpa">Cumulative GPA</label><input id="gpa" name="gpa" required>'
UPLOADS = """<label for="cv">Resume</label><input id="cv" name="cv" type="file" required>
  <label for="cl">Cover Letter</label><input id="cl" name="cl" type="file" required>"""
IDENTITY = """<label for="fn">First Name</label><input id="fn" name="fn" required>
  <label for="em">Email</label><input id="em" name="em" type="email" required>"""
STEP_1 = f"""<html><body><form method="post" action="/step2">{IDENTITY}{UPLOADS}{DECOY}
  <button type="submit"><span>Next</span></button></form></body></html>"""
STEP_2 = f"""<html><body><form method="post" action="/submitted">
  <label for="q1">{QUESTION}</label><textarea id="q1" name="q1" required></textarea>
  <fieldset><legend>{CHOICE}</legend>
    <label><input type="radio" name="course" value="yes" required> Yes</label>
    <label><input type="radio" name="course" value="no" required> No</label></fieldset>
  {{extra}}{DECOY}<button type="submit"><span>Submit Application</span></button></form></body></html>"""
WORKDAY_STEP = f"""<html><title>My Information</title><body><form method="post" action="/review">
  {IDENTITY}{UPLOADS}{{extra}}{DECOY}
  <button data-automation-id="pageFooterNextButton"><span>Save and Continue</span></button>
  </form></body></html>"""
WORKDAY_REVIEW = f"""<html><title>Review</title><body><form method="post" action="/submitted">{DECOY}
  <button data-automation-id="pageFooterNextButton"><span>Submit</span></button></form></body></html>"""
EMAIL_WALL = """<html><body><h1>Acme Careers</h1><form method="post" action="/submitted">
  <input type="email" name="em"><button><span>Next</span></button></form></body></html>"""


def _posting(control: str) -> str:
    return f"""<html><body><main><h1>Posting</h1><table>
      <tr><th>Job ID</th><td>J-1</td></tr><tr><th>Application Deadline</th><td>2027-01-15</td></tr>
      <tr><th>Job Description</th><td>{OVERVIEW}<br>{QUALIFICATIONS}</td></tr></table>
      {control}</main></body></html>"""


def _apply_button(action: str) -> str:
    return f'<button onclick="{action}"><span>Apply now</span></button>'


def _apply_link(url: str) -> str:
    return f'<a href="{url}"><span>Apply now</span></a>'


class ScriptedLLM:
    """Answers the five known prompts; the Apply-button fallback prompt is not one of them."""

    name = "scripted"

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def query(self, system_prompt: str, user_input: str, timeout: float = 60) -> str:
        self.calls.append((system_prompt, user_input))
        return REPLIES[system_prompt]


class OfflinePortal(Portal):
    """The fake IndEX portal plus fake employer, Workday and sign-in pages, looked up by exact URL."""

    def __init__(self) -> None:
        super().__init__()
        self.pages: dict[str, str] = {}
        self.posts: list[tuple[str, str]] = []

    def handle(self, route: Route) -> None:
        request = route.request
        if request.method == "POST":
            self.posts.append((urlsplit(request.url).path, request.post_data or ""))
        if request.url in self.pages:
            return route.fulfill(body=self.pages[request.url], content_type="text/html")
        return super().handle(route)

    def list_jobs(self, *cards: dict[str, object]) -> None:
        self.cards_by_term = {"w27": [{"org": "Acme", "loc": "Ottawa, ON", **card} for card in cards]}

    def serve_index_form(self, extra: str = "") -> None:
        self.list_jobs({"id": 1, "title": "Software Developer Intern"})
        self.pages[f"{INDEX}/job/1"] = _posting(_apply_button("window.open('/job/1/apply', '_blank')"))
        self.pages[f"{INDEX}/job/1/apply"] = STEP_1
        self.pages[f"{INDEX}/step2"] = STEP_2.format(extra=extra)

    def serve_workday_form(self, extra: str = "") -> None:
        self.list_jobs({"id": 1, "title": "Software Developer Intern"})
        self.pages[f"{INDEX}/job/1"] = _posting(_apply_link(f"{WORKDAY}/apply"))
        self.pages[f"{WORKDAY}/apply"] = WORKDAY_STEP.format(extra=extra)
        self.pages[f"{WORKDAY}/review"] = WORKDAY_REVIEW


@dataclass
class Offline:
    bot: UOttawaCoopApplier
    portal: OfflinePortal
    llm: ScriptedLLM
    blocked: list[str]
    cv_dir: Path

    def run(self, *, dry_run: bool = False) -> list[ApplicationResult]:
        return self.bot.run(dry_run=dry_run, max_applications=10, expand="no")

    def use_phone(
        self, answer: str | None, on_prompt: Callable[[str, str], None] | None = None
    ) -> FakeTelegram:
        telegram = FakeTelegram(answer=answer, on_prompt=on_prompt)
        ticks = count(step=60)  # each clock read is one minute later
        notifier = TelegramNotifier(TOKEN, CHAT, post=telegram.post, get=telegram.get)
        self.bot.approver = TelegramApprover(notifier, timeout_min=5, clock=lambda: next(ticks))
        return telegram

    def assert_nothing_submitted(self) -> None:
        assert self.portal.submitted == []
        assert "/submitted" not in [path for path, _ in self.portal.posts]
        assert not self.bot.settings.applied_log_path.exists()


def _fake_pdf(html: str, path: Path) -> int:
    path.write_bytes(b"%PDF-1.4 " + html.encode())
    return 1


@pytest.fixture(scope="module")
def browser() -> Iterator[Browser]:
    with sync_playwright() as playwright:
        chromium = playwright.chromium.launch(args=["--host-resolver-rules=MAP * ~NOTFOUND"])
        yield chromium
        chromium.close()


@pytest.fixture
def offline(browser: Browser, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Offline]:
    monkeypatch.setattr(
        "requests.sessions.Session.request", lambda *_, **__: pytest.fail("real HTTP request attempted")
    )
    settings = CoopSettings(
        base_url="https://exp.test", dashboard_url="https://exp.test/dashboard",
        email="jane@example.com", index_username="jane@example.com", password="pw-123",
        auth_path=tmp_path / "auth.json", profile_path=tmp_path / "p.json", resume_candidates=(),
        resume_path=None, transcript_path=None, resume_doc_name="", transcript_doc_name="",
        cover_letter_doc_name="", selectors_path=tmp_path / "s.json", log_dir=tmp_path / "logs",
        applied_log_path=tmp_path / "applied.json", term="2027, Winter", faculty="Engineering",
        program="Computer Science", hide_applied=True, local_regex=re.compile(r"\bottawa\b", re.I),
        max_applications=10, min_delay=0, max_delay=0, seconds_between_applications=0,
        headless=True, llm_endpoint="", llm_model="", llm_answer_timeout=1,
    )  # fmt: skip
    portal, llm, blocked = OfflinePortal(), ScriptedLLM(), []
    cv_dir = tmp_path / "cvs"

    def block(route: Route) -> None:
        blocked.append(route.request.url)
        route.abort()

    context = browser.new_context()
    context.route("**/*", block)  # the last matching route wins, so the fake hosts below override this
    context.route(FAKE_HOSTS, portal.handle)
    letters = CoverLetterMaker(MASTER, llm, _fake_pdf)
    bot = UOttawaCoopApplier(
        context,
        context.new_page(),
        settings,
        CoopSelectors(),
        PROFILE,
        screening.ScreeningAnswerer(llm, "Python student", PROFILE),
        confirm=lambda prompt: pytest.fail(f"unexpected terminal prompt: {prompt}"),
        interactive=False,
        cv_maker=cv.CvMaker(MASTER, llm, cv_dir, _fake_pdf, cover_letter_maker=letters),
        fit_checker=FitChecker(llm, "Python student", PROFILE, min_fit=60),
    )
    yield Offline(bot, portal, llm, blocked, cv_dir)
    context.close()
    assert blocked == [], "a page requested an address that is not faked"


def test_unknown_hosts_and_redirects_never_reach_the_network(offline: Offline) -> None:
    page = offline.bot.page
    page.goto("https://exp.test/dashboard")
    assert "IndEX Jobs" in page.inner_text("body")

    with pytest.raises(PlaywrightError, match="ERR_FAILED"):
        page.goto("https://unknown.test/")
    assert offline.blocked == ["https://unknown.test/"]
    offline.blocked.clear()

    offline.portal.after_submit = "sso"  # a 302, whose target Playwright never routes
    with pytest.raises(PlaywrightError, match="ERR_NAME_NOT_RESOLVED"):
        page.goto(f"{INDEX}/submitted")


def test_happy_path_uploads_both_documents_and_submits_only_after_approval(offline: Offline) -> None:
    offline.portal.serve_index_form()
    at_prompt: list[tuple[list[str], list[str], list[str]]] = []

    def record(choice: str, text: str) -> None:
        tabs = [page.url for page in offline.bot.context.pages]
        at_prompt.append((list(telegram.documents), list(offline.portal.submitted), tabs))

    telegram = offline.use_phone("approve", on_prompt=record)

    [result] = offline.run()

    assert result.status is ApplicationStatus.SUBMITTED, result.reason
    assert result.approval.by == f"telegram:user{CHAT}"
    assert result.manual == []

    assert (result.fit_score, result.fit_source) == (88, "llm")
    assert result.fit_reasons == ["Python and Playwright match"]
    [fit_prompt] = [user for system, user in offline.llm.calls if system == FIT_SYSTEM_PROMPT]
    assert "Education level: undergraduate" in fit_prompt
    assert "\n...\n" in fit_prompt  # the long overview was cut, the qualifications after it were not
    assert "Minimum Qualifications:\nPython and Playwright\nComfortable reading" in fit_prompt

    cv_pdf, letter_pdf = Path(result.cv_path), Path(result.cover_letter_path)
    assert (cv_pdf.name, letter_pdf.name) == ("cv.pdf", "cover_letter.pdf")
    assert b"builds web tools in Python" in cv_pdf.read_bytes()
    assert b"Software Developer Intern position at Acme" in letter_pdf.read_bytes()
    report = json.loads((cv_pdf.parent / "report.json").read_text(encoding="utf-8"))
    assert (report["source"], report["cover_letter_source"], report["warnings"]) == ("scripted",) * 2 + ([],)

    [(documents, submitted, tabs)] = at_prompt
    assert documents[:2] == ["cv.pdf", "cover_letter.pdf"]
    assert len(documents) == 3 and "pre-submit" in documents[2]
    assert submitted == []
    assert {f"{INDEX}/job/1", f"{INDEX}/step2"} <= set(tabs)  # the form opened in its own tab
    prompt = telegram.texts()[0]
    assert "Software Developer Intern @ Acme" in prompt and "Fit: 88/100 (llm, minimum 60)" in prompt
    assert f"Q: {QUESTION}\nA: {ANSWER}" in prompt and f"Q: {CHOICE}\nA: Yes" in prompt

    [step_1] = [body for path, body in offline.portal.posts if path == "/step2"]
    assert parse_qs(step_1) == {
        "fn": ["Jane"],
        "em": ["jane@example.com"],
        "cv": ["cv.pdf"],
        "cl": ["cover_letter.pdf"],
    }
    [final] = offline.portal.submitted
    assert parse_qs(final) == {"q1": [ANSWER], "course": ["yes"]}
    applied = json.loads(offline.bot.settings.applied_log_path.read_text(encoding="utf-8"))
    assert applied == ["software developer intern|acme|ottawa, on|/job/1"]


def test_sign_in_walls_need_you_and_the_run_continues(offline: Offline) -> None:
    portal = offline.portal
    portal.serve_index_form()
    walls = {
        "Email Wall Intern": f"{EMPLOYER}/email",
        "Live Wall Intern": "https://login.live.com/oauth20",
        "Entra Wall Intern": "https://login.microsoftonline.com/common",
    }
    portal.list_jobs(
        *({"id": 10 + i, "title": title} for i, title in enumerate(walls)),
        {"id": 1, "title": "Healthy Intern"},
    )
    for i, wall in enumerate(walls.values()):
        portal.pages[f"{INDEX}/job/{10 + i}"] = _posting(_apply_link(f"{EMPLOYER}/job/{i}"))
        portal.pages[f"{EMPLOYER}/job/{i}"] = _posting(_apply_button(f"location.href='{wall}'"))
        portal.pages[wall] = "<html><body>Sign in</body></html>"
    portal.pages[f"{EMPLOYER}/email"] = EMAIL_WALL
    telegram = offline.use_phone("skip")

    *blocked, healthy = offline.run()

    assert [result.title for result in blocked] == list(walls)
    for result in blocked:
        assert result.status is ApplicationStatus.NEEDS_YOU, (result.title, result.reason)
        assert "sign-in" in result.reason and Path(result.screenshot).is_file()
        assert result.approval is None
    assert healthy.status is ApplicationStatus.DECLINED, healthy.reason
    assert telegram.methods().count("sendMessage") == 1  # only the healthy posting reached approval
    assert {system for system, _ in offline.llm.calls} <= set(REPLIES)  # fixed rules clicked Apply
    offline.assert_nothing_submitted()


def test_closed_postings_skip_scoring_and_documents(offline: Offline) -> None:
    portal = offline.portal
    portal.list_jobs(
        {"id": 1, "title": "Toast Intern"},
        {"id": 2, "title": "Board Intern", "href": f"{EMPLOYER}/jobs/2"},
    )
    form = _apply_link(f"{INDEX}/job/1/apply")
    portal.pages = {
        f"{INDEX}/job/1": _posting(f'<div class="toast">This job is no longer available</div>{form}'),
        f"{EMPLOYER}/jobs/2": f"<script>location.replace('{EMPLOYER}/job-board/acme')</script>",
        f"{EMPLOYER}/job-board/acme": _posting(form),
    }

    toast, board = offline.run()

    assert toast.status is board.status is ApplicationStatus.POSTING_CLOSED
    assert "no longer available" in toast.reason and "redirected to job board" in board.reason
    assert offline.llm.calls == [] and not offline.cv_dir.exists()
    offline.assert_nothing_submitted()


@pytest.mark.parametrize(
    ("site", "status"),
    [("index", ApplicationStatus.SKIPPED_NEEDS_REVIEW), ("workday", ApplicationStatus.NEEDS_YOU)],
)
def test_missing_required_answer_is_never_offered_for_approval(
    offline: Offline, site: str, status: ApplicationStatus
) -> None:
    getattr(offline.portal, f"serve_{site}_form")(extra=GPA_FIELD)
    telegram = offline.use_phone("approve")

    [result] = offline.run()

    assert result.status is status, result.reason
    assert [(item.label, item.required) for item in result.manual] == [("Cumulative GPA", True)]
    assert "Cumulative GPA" in result.reason
    assert not any("reply_markup" in payload for _, payload in telegram.calls)
    offline.assert_nothing_submitted()


@pytest.mark.parametrize(
    ("site", "refusal", "status", "decided_by"),
    [
        ("index", "dry-run", ApplicationStatus.DRY_RUN, None),
        ("index", "terminal-no", ApplicationStatus.DECLINED, "terminal"),
        ("index", "phone-skip", ApplicationStatus.DECLINED, f"telegram:user{CHAT}"),
        ("index", "phone-timeout", ApplicationStatus.DECLINED, "timeout"),
        ("index", "auto-policy", ApplicationStatus.SKIPPED_NEEDS_REVIEW, "auto"),
        ("workday", "dry-run", ApplicationStatus.DRY_RUN, None),
        ("workday", "terminal-no", ApplicationStatus.SKIPPED_BY_USER, "terminal"),
        ("workday", "phone-skip", ApplicationStatus.SKIPPED_BY_USER, f"telegram:user{CHAT}"),
        ("workday", "phone-timeout", ApplicationStatus.SKIPPED_TIMEOUT, "timeout"),
    ],
)
def test_nothing_is_submitted_without_approval(
    offline: Offline, site: str, refusal: str, status: ApplicationStatus, decided_by: str | None
) -> None:
    """Complete forms with a hidden Submit decoy; Workday's Submit also reuses the Next button's id."""
    getattr(offline.portal, f"serve_{site}_form")()
    prompts: list[str] = []
    if refusal == "terminal-no":
        offline.bot.confirm = lambda prompt: bool(prompts.append(prompt))
    elif refusal.startswith("phone"):
        offline.use_phone("skip" if refusal == "phone-skip" else None)
    elif refusal == "auto-policy":
        offline.bot.approver = auto_approve

    [result] = offline.run(dry_run=refusal == "dry-run")

    assert result.status is status, result.reason
    assert (result.approval and result.approval.by) == decided_by
    assert len(prompts) == (refusal == "terminal-no")
    # The form was complete and stopped at the final step, so only the missing approval held it back.
    assert result.manual == [] and Path(result.screenshot).is_file()
    assert offline.portal.posts[-1][0] == ("/step2" if site == "index" else "/review")
    offline.assert_nothing_submitted()


@pytest.mark.parametrize("site", ["index", "workday"])
def test_unconfirmed_submit_is_not_recorded(offline: Offline, site: str) -> None:
    getattr(offline.portal, f"serve_{site}_form")()
    offline.portal.after_submit = "<html><body><p>Loading your dashboard</p></body></html>"
    offline.use_phone("approve")

    [result] = offline.run()

    assert len(offline.portal.submitted) == 1  # the approved click did reach the site
    assert result.status is ApplicationStatus.SUBMIT_UNCONFIRMED, result.reason
    assert result.reason == "no confirmation text on the page after Submit"
    assert Path(result.screenshot).is_file()
    assert not offline.bot.settings.applied_log_path.exists()
