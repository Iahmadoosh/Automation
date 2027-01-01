"""End-to-end flow against a fake two-tier portal served through Playwright routing (no network).

dashboard --(IndEX Jobs card, popup)--> IndEX login (User Type=Student) --> job board
--> filters --> cards (Ottawa first) --> posting --> intermediary page --> application form
"""

import argparse
import json
import re
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import pytest

import coop
from adapters.coop_approval import TelegramApprover, auto_approve
from adapters.coop_parsing import Posting
from adapters.coop_selectors import CoopSelectors, load_selectors
from adapters.uottawa_coop import (
    ApplicationResult,
    ApplicationStatus,
    Approval,
    ManualItem,
    UOttawaCoopApplier,
)
from core.config import CoopSettings
from core.errors import IndexLoginError, SessionExpiredError
from core.notify import TelegramNotifier
from engine.cv import CvMaker, parse_master
from engine.fit import FitChecker, FitResult
from engine.screening import ScreeningAnswerer
from tests.fake_telegram import CHAT, TOKEN, FakeTelegram

sync_api = pytest.importorskip("playwright.sync_api")

DASHBOARD = """<html><body><h1>Experiential Learning</h1>
  <div class="card" onclick="window.open('https://index.test/login', '_blank')"><h3>IndEX Jobs</h3></div>
</body></html>"""

LOGIN = """<html><body><h2>IndEX Login</h2>{error}
<form method="post" action="/board">
  <label for="ut">User Type</label>
  <select id="ut" name="UserType"><option value="">Select</option>
    <option value="employer">Employer</option><option value="student">Student</option></select>
  <label for="un">Username</label><input id="un" name="username">
  <label for="pw">Password</label><input id="pw" type="password" name="password">
  <button type="submit">Login</button>
</form></body></html>"""

CARD = """<div class="job-card"><a href="/job/{id}">{title}</a>
  <div>Organization: {org}</div><div>Location: {loc}</div><div>Mobility: Hybrid</div>
  <div>Duration: 4 months</div><div>Programs: Computer Science</div></div>"""
CARDS = [
    {"id": 3, "title": "Cloud Intern", "org": "Shopify", "loc": "Toronto, ON"},
    {"id": 1, "title": "Software Developer Intern", "org": "Acme", "loc": "Ottawa, ON"},
    {"id": 2, "title": "QA Intern", "org": "Closed Co", "loc": "Ottawa"},
]
PDF_CARD = CARD.replace("/job/{id}", "/IndEX/Home/DisplayPDF/{id}").format(
    id=46750, title="Policy Intern", org="Gov", loc="Ottawa, ON"
)


def board(filtered: bool, cards_html: str | None = None) -> str:
    if cards_html is not None:
        cards = cards_html
    else:
        cards = "".join(CARD.format(**c) for c in CARDS) + PDF_CARD if filtered else "<p>Use the filters.</p>"
    return f"""<html><body><aside><h3>Filter By</h3><form method="get" action="/board">
      <label for="term">Term</label><select id="term" name="Term" multiple>
        <option value="f26">2026, Fall</option><option value="w27">2027, Winter</option></select>
      <label for="fac">Faculties</label><select id="fac" name="Faculty">
        <option value="">All</option><option value="sci">Science</option>
        <option value="eng">Engineering</option></select>
      <label for="prog">Programs</label><select id="prog" name="Program">
        <option value="">All</option><option value="ceg">Computer Engineering</option>
        <option value="csi">Computer Science</option></select>
      <label><input type="checkbox" name="hide" value="on"> Hide Jobs Marked as Applied</label>
      <button type="submit"><span class="glyphicon">&#xe003;</span> Filter</button></form></aside>
      <main>{cards}</main></body></html>"""


def posting(job_id: int, with_apply: bool) -> str:
    apply = f'<a href="/job/{job_id}/intro">Apply</a>' if with_apply else "<p>Posting closed.</p>"
    return f"""<html><body><h1>Posting</h1><table>
      <tr><th>Job ID</th><td>J-{job_id}</td></tr>
      <tr><th>Job Description</th><td>Build Python tools.</td></tr></table>{apply}</body></html>"""


INTRO = """<html><body><p>You are leaving IndEX for the employer's application.</p>
  <button onclick="location.href='{next}'">Continue to Application</button></body></html>"""

FORM = """<html><body><form method="post" action="/submitted">
  <label for="fn">First Name</label><input id="fn" name="fn">
  <label for="q1">Why do you want this role? (100 words)</label><textarea id="q1" name="q1"></textarea>
  <fieldset><legend>Are you legally eligible to work in Canada?</legend>
    <label><input type="radio" name="elig" value="yes"> Yes</label>
    <label><input type="radio" name="elig" value="no"> No</label></fieldset>
  <label for="cv">Resume</label><select id="cv" name="cv">
    <option value="">-- Select --</option><option value="7">Resume - Software</option></select>
  <button type="submit">Submit Application</button></form></body></html>"""


class FakeLLM:
    def query(self, system_prompt: str, user_input: str, timeout: float = 30) -> str:
        if "UNSURE" in system_prompt:
            return "1"
        return "I am a 2nd-year CSI student who builds Python automation tools."


class Portal:
    def __init__(self) -> None:
        self.submitted: list[str] = []
        self.logins: list[dict] = []
        self.filters: list[dict] = []
        self.reject_submit = False  # portal re-shows the form with a validation error
        self.after_submit = "<html><body>Application submitted</body></html>"
        self.form = FORM
        self.cards_by_term: dict[str, list[dict]] | None = None
        self.posting_overrides: dict[int, tuple[int, str]] = {}

    def handle(self, route) -> None:
        req = route.request
        url = urlparse(req.url)
        html = lambda body: route.fulfill(body=body, content_type="text/html")  # noqa: E731
        if url.hostname == "exp.test":
            return html(DASHBOARD)
        if url.path == "/login":
            return html(LOGIN.format(error=""))
        if url.path == "/board" and req.method == "POST":
            form = {k: v[0] for k, v in parse_qs(req.post_data or "").items()}
            self.logins.append(form)
            ok = form.get("UserType") == "student" and form.get("password") == "pw-123"
            return html(board(False) if ok else LOGIN.format(error="<p>Invalid username or password</p>"))
        if url.path == "/board":
            query = parse_qs(url.query)
            self.filters.append(query)
            if self.cards_by_term is not None:
                base_ok = (
                    query.get("Faculty") == ["eng"]
                    and query.get("Program") == ["csi"]
                    and query.get("hide") == ["on"]
                )
                term_code = (query.get("Term") or [""])[0]
                if base_ok and term_code in self.cards_by_term:
                    rendered = "".join(
                        CARD.format(**c).replace(f"/job/{c['id']}", c.get("href", f"/job/{c['id']}"))
                        for c in self.cards_by_term[term_code]
                    )
                    return html(board(True, cards_html=rendered))
                return html(board(False))
            want = {"Term": ["w27"], "Faculty": ["eng"], "Program": ["csi"], "hide": ["on"]}
            return html(board(all(query.get(k) == v for k, v in want.items())))
        if match := re.fullmatch(r"/job/(\d+)", url.path):
            job_id = int(match[1])
            if job_id in self.posting_overrides:
                status, body = self.posting_overrides[job_id]
                return route.fulfill(status=status, body=body, content_type="text/html")
            return html(posting(job_id, with_apply=match[1] != "2"))
        if match := re.fullmatch(r"/job/(\d+)/intro", url.path):
            return html(INTRO.format(next=f"/job/{match[1]}/apply"))
        if re.fullmatch(r"/job/\d+/apply", url.path):
            return html(self.form)
        if url.path.startswith("/IndEX/Home/DisplayPDF/"):
            return route.fulfill(body=b"%PDF-1.4 fake", content_type="application/pdf")
        if url.path == "/submitted":
            if self.reject_submit:
                return html(FORM.replace("<form", "<p>This field is required</p><form"))
            self.submitted.append(req.post_data or "")
            if self.after_submit == "sso":
                return route.fulfill(
                    status=302, headers={"Location": "https://login.microsoftonline.com/oauth2"}
                )
            return html(self.after_submit)
        return route.fulfill(status=404, body="missing")


@pytest.fixture(scope="module")
def browser():
    with sync_api.sync_playwright() as p:
        try:
            # HTTP redirects skip context.route, so no hostname may resolve: routed pages don't need DNS.
            launched = p.chromium.launch(headless=True, args=["--host-resolver-rules=MAP * ~NOTFOUND"])
        except sync_api.Error as exc:
            pytest.skip(f"Chromium not installed: {exc}")
        yield launched
        launched.close()


@pytest.fixture(autouse=True)
def fast_polling(monkeypatch):
    """Same waits and conditions, polled more often; routed HTML loads nothing after `load`."""
    fast_time = SimpleNamespace(monotonic=time.monotonic, sleep=lambda s: time.sleep(min(s, 0.02)))
    monkeypatch.setattr("adapters.browser_utils.time", fast_time)
    wait_for_load_state = sync_api.Page.wait_for_load_state

    def without_quiet_period(page, state="load", **kwargs) -> None:
        wait_for_load_state(page, "load" if state == "networkidle" else state, **kwargs)

    monkeypatch.setattr(sync_api.Page, "wait_for_load_state", without_quiet_period)


@pytest.fixture
def portal(browser, tmp_path):
    fake = Portal()
    context = browser.new_context()
    try:
        context.route(re.compile(r"^https://(exp|index)\.test/.*"), fake.handle)
        settings = CoopSettings(
            base_url="https://exp.test", dashboard_url="https://exp.test/dashboard",
            email="jdoe@uottawa.ca", index_username="jdoe@uottawa.ca", password="pw-123",
            auth_path=tmp_path / "auth.json", profile_path=tmp_path / "p.json", resume_candidates=(),
            resume_path=None, transcript_path=None, resume_doc_name="Software", transcript_doc_name="",
            cover_letter_doc_name="", selectors_path=tmp_path / "s.json", log_dir=tmp_path / "logs",
            applied_log_path=tmp_path / "applied.json", term="2027, Winter", faculty="Engineering",
            program="Computer Science", hide_applied=True, local_regex=re.compile(r"\bottawa\b", re.I),
            max_applications=10, min_delay=0, max_delay=0, seconds_between_applications=0,
            headless=True, llm_endpoint="", llm_model="", llm_answer_timeout=1,
        )  # fmt: skip
        prompts: list[str] = []
        bot = UOttawaCoopApplier(
            context, context.new_page(), settings, CoopSelectors(),
            {"first_name": "Jane", "work_authorized": True},
            ScreeningAnswerer(FakeLLM(), "resume", {}), confirm=lambda q: prompts.append(q) or True,
            interactive=False,
        )  # fmt: skip
        bot.prompts = prompts
        yield bot, fake
    finally:
        context.close()


def test_dry_run_ottawa_only_fills_forms_and_never_submits(portal):
    bot, fake = portal
    results = {r.title: r for r in bot.run(dry_run=True, max_applications=10, expand="no")}

    assert fake.logins[0] == {"UserType": "student", "username": "jdoe@uottawa.ca", "password": "pw-123"}
    assert set(results) == {"Software Developer Intern", "QA Intern", "Policy Intern"}  # no Toronto
    pdf = results["Policy Intern"]
    assert pdf.status is ApplicationStatus.PDF_POSTING and pdf.reason.endswith(".pdf")
    dry = results["Software Developer Intern"]
    assert dry.status is ApplicationStatus.DRY_RUN, dry.reason
    assert dry.group == "Ottawa" and dry.job_id == "J-1"
    assert dry.answers["Are you legally eligible to work in Canada?"] == "Yes"
    assert "Why do you want this role? (100 words)" in dry.answers
    assert dry.manual == []
    assert results["QA Intern"].status is ApplicationStatus.NO_APPLY_BUTTON
    assert fake.submitted == []


def test_live_run_processes_ottawa_then_expands_and_submits(portal):
    bot, fake = portal
    results = bot.run(dry_run=False, max_applications=10, expand="yes")

    assert [(r.group, r.title, r.status) for r in results] == [
        ("Ottawa", "Software Developer Intern", ApplicationStatus.SUBMITTED),
        ("Ottawa", "QA Intern", ApplicationStatus.NO_APPLY_BUTTON),
        ("Ottawa", "Policy Intern", ApplicationStatus.PDF_POSTING),
        ("Outside Ottawa", "Cloud Intern", ApplicationStatus.SUBMITTED),
    ]
    assert len(fake.submitted) == 2
    assert all("fn=Jane" in s and "cv=7" in s and "elig=yes" in s for s in fake.submitted)
    assert len(bot._load_applied()) == 2


def test_bad_password_fails_once_without_retry(portal):
    bot, fake = portal
    bot.navigator.settings = replace(bot.settings, password="wrong")

    with pytest.raises(IndexLoginError):
        bot.run(dry_run=True, max_applications=1, expand="no")
    assert len(fake.logins) == 1


class SilentLLM:
    def query(self, system_prompt: str, user_input: str, timeout: float = 30) -> str:
        return ""


def _alerting_run(bot, notifier) -> int:
    args = argparse.Namespace(max=None, yes=False, expand="no")
    return coop._run(bot, args, bot.settings, "live", notifier)


def test_auto_approve_never_submits_uncertain_or_clean_forms(portal):
    bot, fake = portal
    bot.confirm = lambda _: pytest.fail("unattended runs must never prompt")
    bot.answerer = ScreeningAnswerer(SilentLLM(), "resume", {})
    bot.approver = auto_approve

    uncertain = bot.run(dry_run=False, max_applications=10, expand="no")[0]
    assert uncertain.status is ApplicationStatus.SKIPPED_NEEDS_REVIEW
    assert "model returned no answer" in uncertain.reason and "no fit score" in uncertain.reason
    assert uncertain.approval.by == "auto"

    bot.answerer = ScreeningAnswerer(FakeLLM(), "resume", {})

    def scored(result):  # stands in for the fit checker, which records the score before the form
        result.fit_score = 90
        return auto_approve(result)

    bot.approver = scored
    clean = bot.run(dry_run=False, max_applications=10, expand="no")[0]
    assert clean.manual == [] and clean.fit_score == 90
    assert clean.status is ApplicationStatus.SKIPPED_NEEDS_REVIEW and not clean.approval.approved
    assert "automatic submission is disabled" in clean.reason
    assert fake.submitted == [] and bot._load_applied() == set()


def test_phone_approval_end_to_end(portal):
    bot, fake = portal
    telegram = FakeTelegram(answer="approve")
    bot.approver = TelegramApprover(TelegramNotifier(TOKEN, CHAT, post=telegram.post, get=telegram.get))

    result = bot.run(dry_run=False, max_applications=10, expand="no")[0]

    assert result.status is ApplicationStatus.SUBMITTED
    assert result.approval.by == f"telegram:user{CHAT}"
    assert any(d.endswith(".png") and "pre-submit" in d for d in telegram.documents)
    assert "Software Developer Intern @ Acme" in telegram.texts()[0]
    assert len(fake.submitted) == 1
    json.dumps(result.to_dict())  # the run report can still write it


def test_session_expired_alerts_phone_and_stops_cleanly(portal):
    bot, fake = portal
    bot.navigator.selectors = replace(bot.selectors, login_hosts=("exp.test",))  # dashboard looks like SSO
    telegram = FakeTelegram()

    assert _alerting_run(bot, TelegramNotifier(TOKEN, CHAT, post=telegram.post, get=telegram.get)) == 3
    assert telegram.texts() == ["Login needed: run `python coop.py login` on your PC."]
    assert fake.logins == [] and not (bot.settings.log_dir / "run.lock").exists()


def test_crash_alerts_with_screenshot_and_reraises(portal):
    bot, _ = portal
    telegram = FakeTelegram()

    def crash(**_):
        bot.page.goto("https://exp.test/dashboard")
        raise RuntimeError("boom pw-123")

    bot.run = crash
    with pytest.raises(RuntimeError):
        _alerting_run(bot, TelegramNotifier(TOKEN, CHAT, post=telegram.post, get=telegram.get))
    assert telegram.texts() == ["Co-op run crashed: RuntimeError: boom ***"]
    assert telegram.documents and telegram.documents[0].startswith("error-crash")


def test_run_with_cvs_makes_one_tailored_cv_per_opened_posting(portal, tmp_path):
    from engine.cv import CvMaker, parse_master

    def fake_pdf(html, path):
        path.write_bytes(b"%PDF")
        return 1

    bot, _ = portal
    master = parse_master({"name": "Jane", "projects": [{"name": "Bot", "bullets": ["Built a bot"]}]})
    bot.cv_maker = CvMaker(master, None, tmp_path / "cvs", fake_pdf)
    results = {r.title: r for r in bot.run(dry_run=True, max_applications=10, expand="no")}

    assert results["Software Developer Intern"].cv_path.endswith("cv.pdf")
    assert results["QA Intern"].cv_path  # made even though the posting has no form
    assert results["Policy Intern"].cv_path == ""  # PDF postings aren't opened
    assert len(list((tmp_path / "cvs").iterdir())) == 2


def test_live_submit_kept_open_by_validation_is_error_and_not_recorded(portal):
    bot, fake = portal
    fake.reject_submit = True
    results = bot.run(dry_run=False, max_applications=1, expand="no")

    result = results[0]
    assert result.title == "Software Developer Intern"
    assert result.status is ApplicationStatus.ERROR
    assert "still open" in result.reason
    assert result.screenshot.endswith(".png")
    assert bot._load_applied() == set()


def test_live_submit_confirmed_by_page_is_recorded(portal):
    bot, fake = portal
    results = bot.run(dry_run=False, max_applications=1, expand="no")

    assert results[0].status is ApplicationStatus.SUBMITTED
    assert len(bot._load_applied()) == 1
    assert not list(bot.settings.applied_log_path.parent.glob("*.tmp"))


@pytest.mark.parametrize("answer", [False, True], ids=["declined", "accepted"])
def test_auto_confirm_never_replaces_the_prompt_on_a_complete_form(portal, answer):
    bot, fake = portal
    bot.confirm = lambda prompt: bot.prompts.append(prompt) or answer
    result = bot.run(dry_run=False, max_applications=1, expand="no", auto_confirm=True)[0]

    assert result.manual == []
    assert bot.prompts == ["  Submit this application? [y/N]: "]
    assert result.approval.by == "terminal"
    assert result.status is (ApplicationStatus.SUBMITTED if answer else ApplicationStatus.DECLINED)
    assert len(fake.submitted) == len(bot._load_applied()) == int(answer)


def test_auto_confirm_still_prompts_when_required_field_unanswered(portal):
    bot, fake = portal
    fake.form = FORM.replace(
        "<button",
        '<label for="sin">Badge number (required)</label><input id="sin" name="sin" required><button',
    )
    results = bot.run(dry_run=False, max_applications=1, expand="no", auto_confirm=True)

    assert any(item.required for item in results[0].manual)
    assert len(bot.prompts) == 1 and "Submit" in bot.prompts[0]


def test_low_fit_skips_before_form_filling_and_cv_generation(portal, tmp_path):
    from engine.cv import CvMaker, parse_master

    class LowFitLLM:
        name = "fake-low"

        def query(self, system_prompt: str, user_input: str, timeout: float = 60) -> str:
            return '{"score": 35, "reasons": ["Unrelated stack"], "red_flags": ["Senior role"]}'

    bot, fake = portal
    master = parse_master({"name": "Jane", "projects": [{"name": "Bot", "bullets": ["Built a bot"]}]})
    bot.cv_maker = CvMaker(master, None, tmp_path / "cvs", lambda html, p: p.write_bytes(b"%PDF") and 1)
    bot.fit_checker = FitChecker(LowFitLLM(), "Python student", {"skills": ["Python"]}, min_fit=60)

    results = {r.title: r for r in bot.run(dry_run=False, max_applications=10, expand="no")}
    low = results["Software Developer Intern"]
    assert low.status is ApplicationStatus.SKIPPED_LOW_FIT
    assert low.fit_score == 35 and low.fit_source == "llm"
    assert "35 < 60" in low.reason
    assert low.answers == {} and low.cv_path == ""
    assert fake.submitted == []
    assert not (tmp_path / "cvs").exists()


def test_fit_checker_populates_score_for_phone_approval_and_auto_refusal(portal):
    class HighFitLLM:
        name = "fake-high"

        def query(self, system_prompt: str, user_input: str, timeout: float = 60) -> str:
            return '{"score": 88, "reasons": ["Strong Python match"], "red_flags": []}'

    bot, fake = portal
    bot.fit_checker = FitChecker(HighFitLLM(), "Python student", {"skills": ["Python"]}, min_fit=60)
    telegram = FakeTelegram(answer="approve")
    bot.approver = TelegramApprover(TelegramNotifier(TOKEN, CHAT, post=telegram.post, get=telegram.get))

    phone_result = bot.run(dry_run=False, max_applications=1, expand="no")[0]
    assert phone_result.status is ApplicationStatus.SUBMITTED
    assert phone_result.fit_score == 88 and phone_result.fit_source == "llm"
    assert "Fit: 88/100" in telegram.texts()[0]

    # Reset applied log so the auto policy sees the same clean, really scored form.
    bot.settings.applied_log_path.unlink(missing_ok=True)
    bot.approver = auto_approve
    auto_result = bot.run(dry_run=False, max_applications=1, expand="no")[0]
    assert auto_result.status is ApplicationStatus.SKIPPED_NEEDS_REVIEW
    assert auto_result.fit_score == 88 and auto_result.approval.by == "auto"
    assert len(fake.submitted) == 1  # only the phone-approved one


def test_multi_term_scrapes_both_terms_shares_cap_and_skips_missing_term(portal, capsys):
    bot, fake = portal
    fake.cards_by_term = {
        "f26": [
            {"id": 10, "title": "Fall Backend Intern", "org": "Alpha", "loc": "Ottawa, ON"},
            {"id": 11, "title": "Fall Data Intern", "org": "Beta", "loc": "Ottawa, ON"},
        ],
        "w27": [
            {"id": 20, "title": "Winter Security Intern", "org": "Gamma", "loc": "Ottawa, ON"},
            {"id": 21, "title": "Winter Cloud Intern", "org": "Delta", "loc": "Ottawa, ON"},
        ],
    }
    bot.settings = replace(bot.settings, terms=("2026, Fall", "2028, Spring", "2027, Winter"))

    results = bot.run(dry_run=False, max_applications=3, expand="no")
    out = capsys.readouterr().out

    assert "2028, Spring" in out and "2026, Fall" in out and "2027, Winter" in out
    assert [(r.term, r.title, r.status) for r in results] == [
        ("2026, Fall", "Fall Backend Intern", ApplicationStatus.SUBMITTED),
        ("2026, Fall", "Fall Data Intern", ApplicationStatus.SUBMITTED),
        ("2027, Winter", "Winter Security Intern", ApplicationStatus.SUBMITTED),
    ]
    assert len(fake.submitted) == 3


def test_unreadable_posting_pages_error_without_calling_llm(portal):
    class SpyLLM:
        name = "spy"

        def __init__(self) -> None:
            self.calls = 0

        def query(self, system_prompt: str, user_input: str, timeout: float = 60) -> str:
            self.calls += 1
            raise AssertionError("LLM must never be called for unreadable posting pages")

    bot, fake = portal
    fake.cards_by_term = {
        "w27": [
            {"id": 30, "title": "Gone Intern", "org": "Acme", "loc": "Ottawa, ON"},
            {"id": 31, "title": "Blocked Intern", "org": "ShieldCo", "loc": "Ottawa, ON"},
        ]
    }
    fake.posting_overrides = {
        30: (200, "<html><body><h1>Posting</h1><p>This posting is not available.</p></body></html>"),
        31: (
            200,
            "<html><head><title>Just a moment...</title></head>"
            "<body><p>Checking your browser before accessing. Complete the CAPTCHA.</p></body></html>",
        ),
    }
    spy = SpyLLM()
    bot.fit_checker = FitChecker(spy, "Python student", {"skills": ["Python"]}, min_fit=60)
    bot.answerer = ScreeningAnswerer(spy, "Python student", {})

    results = {r.title: r for r in bot.run(dry_run=True, max_applications=10, expand="no")}
    for title in ("Gone Intern", "Blocked Intern"):
        res = results[title]
        assert res.status is ApplicationStatus.ERROR
        assert res.reason.startswith("couldn't open posting:")
        assert res.screenshot.endswith(".png")
    assert "not available" in results["Gone Intern"].reason
    assert "CAPTCHA" in results["Blocked Intern"].reason
    assert spy.calls == 0


def test_sign_in_redirect_after_submit_is_unconfirmed_and_not_recorded(portal):
    bot, fake = portal
    fake.after_submit = "sso"
    sso_failures: list[str | None] = []
    bot.context.on(
        "requestfailed",
        lambda r: sso_failures.append(r.failure) if "login.microsoftonline.com" in r.url else None,
    )

    result = bot.run(dry_run=False, max_applications=1, expand="no")[0]

    assert sso_failures == ["net::ERR_NAME_NOT_RESOLVED"]  # the redirect never left the machine
    assert result.status is ApplicationStatus.SUBMIT_UNCONFIRMED
    assert result.reason == "session expired after Submit"
    assert result.screenshot.endswith(".png")
    assert bot._load_applied() == set()


def test_page_without_confirmation_text_is_unconfirmed_and_not_recorded(portal):
    bot, fake = portal
    fake.after_submit = "<html><body><p>Loading your dashboard</p></body></html>"

    result = bot.run(dry_run=False, max_applications=1, expand="no")[0]

    assert result.status is ApplicationStatus.SUBMIT_UNCONFIRMED
    assert result.reason == "no confirmation text on the page after Submit"
    assert bot._load_applied() == set()


def test_confirmation_page_is_submitted_and_recorded(portal):
    bot, fake = portal
    fake.after_submit = "<html><body><h2>Thank you! Your application was received.</h2></body></html>"

    result = bot.run(dry_run=False, max_applications=1, expand="no")[0]

    assert result.status is ApplicationStatus.SUBMITTED
    assert len(bot._load_applied()) == 1


def test_on_progress_is_called_once_per_listing(portal):
    bot, _ = portal
    calls: list[int] = []
    bot.on_progress = lambda: calls.append(1)

    results = bot.run(dry_run=True, max_applications=10, expand="yes")

    assert len(calls) == len(results) == 4


def test_unattended_phone_approval_shows_fit_reasons_and_threshold(portal):
    class FitLLM:
        name = "fake-fit"

        def query(self, system_prompt: str, user_input: str, timeout: float = 60) -> str:
            return '{"score": 72, "reasons": ["Matched: Python, SQL"], "red_flags": ["Needs a car"]}'

    bot, fake = portal
    bot.confirm = lambda _: pytest.fail("unattended runs must never prompt")
    bot.fit_checker = FitChecker(FitLLM(), "Python student", {"skills": ["Python"]}, min_fit=60)
    telegram = FakeTelegram(answer="approve")
    bot.approver = TelegramApprover(TelegramNotifier(TOKEN, CHAT, post=telegram.post, get=telegram.get))

    result = bot.run(dry_run=False, max_applications=1, expand="no")[0]

    text = telegram.texts()[0]
    assert "Fit: 72/100 (llm, minimum 60)" in text
    assert "+ Matched: Python, SQL" in text and "! Needs a car" in text
    assert "Location: Ottawa, ON" in text and "Deadline:" in text
    assert result.status is ApplicationStatus.SUBMITTED and len(fake.submitted) == 1


def test_winter_2027_titles_skipped_before_fit_scoring(portal):
    class SpyFitChecker:
        min_fit = 60

        def __init__(self) -> None:
            self.seen: list[str] = []

        def evaluate(self, posting):
            from engine.fit import FitResult

            self.seen.append(posting.title)
            return FitResult(score=85, reasons=("match",), red_flags=(), source="llm")

    bot, fake = portal
    fake.cards_by_term = {
        "w27": [
            {
                "id": 40,
                "title": "Software Developer Intern (Winter 2027)",
                "org": "Acme",
                "loc": "Ottawa, ON",
            },
            {
                "id": 41,
                "title": "Développeur stagiaire (Hiver 2027) / Software Intern (Winter  2027)",
                "org": "Beta",
                "loc": "Ottawa, ON",
            },
            {
                "id": 42,
                "title": "Software Developer Intern (Winter 2028)",
                "org": "Gamma",
                "loc": "Ottawa, ON",
            },
            {
                "id": 43,
                "title": "Software Developer Intern (Summer 2027)",
                "org": "Delta",
                "loc": "Ottawa, ON",
            },
        ]
    }
    spy_fit = SpyFitChecker()
    bot.fit_checker = spy_fit

    results = {r.company: r for r in bot.run(dry_run=True, max_applications=10, expand="no")}
    expected_reason = "Winter 2027 posting: outside the Summer 2027, Fall 2027 and Winter 2028 terms"
    assert results["Acme"].status is ApplicationStatus.SKIPPED_LOW_FIT
    assert results["Acme"].reason == expected_reason
    assert results["Beta"].status is ApplicationStatus.SKIPPED_LOW_FIT
    assert results["Beta"].reason == expected_reason
    assert results["Gamma"].status is ApplicationStatus.DRY_RUN
    assert results["Delta"].status is ApplicationStatus.DRY_RUN
    assert spy_fit.seen == [
        "Software Developer Intern (Winter 2028)",
        "Software Developer Intern (Summer 2027)",
    ]


def test_doctoral_eligibility_skips_undergrad_and_allows_phd(portal, tmp_path):
    from engine.cv import CvMaker, parse_master
    from engine.fit import FitResult

    class SpyFitChecker:
        min_fit = 60

        def __init__(self) -> None:
            self.seen: list[str] = []

        def evaluate(self, posting):
            self.seen.append(posting.title)
            return FitResult(score=85, reasons=("match",), red_flags=(), source="llm")

    doctoral_html = (
        "<html><body><h1>Research Intern</h1>"
        "<main><p>Required Qualifications: Currently enrolled in a Doctorate Degree program "
        "in Computer Science or a related STEM field.</p>"
        '<a href="/job/50/intro">Apply</a></main></body></html>'
    )
    bot, fake = portal
    fake.cards_by_term = {
        "w27": [{"id": 50, "title": "Research Intern", "org": "LabCo", "loc": "Ottawa, ON"}]
    }
    fake.posting_overrides = {50: (200, doctoral_html)}

    master = parse_master({"name": "Jane", "projects": [{"name": "Bot", "bullets": ["Built a bot"]}]})
    cv_dir = tmp_path / "cvs"
    bot.cv_maker = CvMaker(master, None, cv_dir, lambda html, p: p.write_bytes(b"%PDF") and 1)
    spy_fit = SpyFitChecker()
    bot.fit_checker = spy_fit
    bot.profile = {"first_name": "Jane", "education_level": "undergraduate"}

    undergrad_results = bot.run(dry_run=True, max_applications=10, expand="no")
    assert len(undergrad_results) == 1
    assert undergrad_results[0].status is ApplicationStatus.SKIPPED_ELIGIBILITY
    assert undergrad_results[0].reason == "requires doctoral enrolment"
    assert undergrad_results[0].fit_score is None
    assert undergrad_results[0].cv_path == ""
    assert spy_fit.seen == []
    assert not cv_dir.exists()

    bot.profile = {"first_name": "Jane", "education_level": "phd"}
    phd_results = bot.run(dry_run=True, max_applications=10, expand="no")
    assert len(phd_results) == 1
    assert phd_results[0].status is ApplicationStatus.DRY_RUN
    assert phd_results[0].fit_score == 85
    assert phd_results[0].cv_path.endswith("cv.pdf")
    assert spy_fit.seen == ["Research Intern"]


def test_closed_postings_skip_fit_and_cv_for_message_and_board_redirect(portal, tmp_path):
    from engine.cv import CvMaker, parse_master
    from engine.fit import FitResult

    class SpyFitChecker:
        min_fit = 60

        def __init__(self) -> None:
            self.calls = 0

        def evaluate(self, posting):
            self.calls += 1
            return FitResult(score=90, reasons=("match",), red_flags=(), source="llm")

    bot, fake = portal
    fake.cards_by_term = {
        "w27": [
            {"id": 60, "title": "Closed Message Intern", "org": "RideCo", "loc": "Ottawa, ON"},
            {"id": 61, "title": "Redirected Board Intern", "org": "RideCo", "loc": "Ottawa, ON"},
        ]
    }
    fake.posting_overrides = {
        60: (
            200,
            "<html><body><div class='toast'>This job is no longer available</div>"
            "<h1>Join the team</h1><a href='/apply'>Apply now</a></body></html>",
        ),
        61: (
            200,
            "<html><body><script>window.location.replace("
            "'https://careers.rideco.test/job-board/rideco');</script></body></html>",
        ),
    }
    bot.context.route(
        "https://careers.rideco.test/**",
        lambda r: r.fulfill(
            status=200,
            content_type="text/html",
            body="<html><body><h1>Join the team</h1><ul><li>Accountant</li></ul></body></html>",
        ),
    )

    master = parse_master({"name": "Jane", "projects": [{"name": "Bot", "bullets": ["Built a bot"]}]})
    cv_dir = tmp_path / "cvs"
    bot.cv_maker = CvMaker(master, None, cv_dir, lambda html, p: p.write_bytes(b"%PDF") and 1)
    spy_fit = SpyFitChecker()
    bot.fit_checker = spy_fit

    results = {r.title: r for r in bot.run(dry_run=True, max_applications=10, expand="no")}
    msg_res = results["Closed Message Intern"]
    redir_res = results["Redirected Board Intern"]
    assert msg_res.status is ApplicationStatus.POSTING_CLOSED
    assert "no longer available" in msg_res.reason.lower()
    assert msg_res.fit_score is None and msg_res.cv_path == ""
    assert redir_res.status is ApplicationStatus.POSTING_CLOSED
    assert "redirected to job board" in redir_res.reason.lower()
    assert redir_res.fit_score is None and redir_res.cv_path == ""
    assert spy_fit.calls == 0
    assert not cv_dir.exists()


def test_apply_fallback_clicks_valid_pick_handles_signin_and_saves_elements_on_no_form(portal):
    from pathlib import Path

    class FallbackLLM:
        name = "mock-fallback"

        def __init__(self, mode: str) -> None:
            self.mode = mode

        def query(self, system_prompt: str, user_input: str, timeout: float = 30) -> str:
            if "visible clickable elements" in system_prompt:
                items = json.loads(user_input)
                if self.mode == "valid":
                    idx = next(i["index"] for i in items if i["text"] == "Apply now")
                    return json.dumps({"index": idx, "reason": "Starts application"})
                if self.mode == "reject":
                    idx = next(i["index"] for i in items if i["text"] == "Add to cart")
                    return json.dumps({"index": idx, "reason": "Wrong control"})
                raise TimeoutError("mock LLM timeout")
            if "UNSURE" in system_prompt:
                return "1"
            return "I am a 2nd-year CSI student who builds Python tools."

    def custom_posting(action_js: str) -> str:
        return (
            "<html><body>"
            '<header><nav><a href="/locations">Locations</a></nav></header>'
            "<main><h1>Software Intern</h1>"
            f'<div role="button" onclick="{action_js}">Apply now</div>'
            '<div role="button" onclick="window.cartClicked=true">Add to cart</div>'
            "<p>Build Python services.</p></main></body></html>"
        )

    bot, fake = portal
    fake.cards_by_term = {
        "w27": [
            {"id": 70, "title": "Custom Button Intern", "org": "Acme", "loc": "Ottawa, ON"},
            {"id": 71, "title": "SignIn Gate Intern", "org": "Beta", "loc": "Ottawa, ON"},
        ]
    }
    fake.posting_overrides = {
        70: (200, custom_posting("location.href='/job/70/apply'")),
        71: (200, custom_posting("location.href='/signin'")),
    }
    bot.context.route(
        "https://index.test/signin",
        lambda r: r.fulfill(
            status=200,
            content_type="text/html",
            body='<html><body><h2>Sign in to apply</h2><input type="password" name="pw"></body></html>',
        ),
    )

    bot.answerer = ScreeningAnswerer(FallbackLLM("valid"), "resume", {})
    results = {r.title: r for r in bot.run(dry_run=True, max_applications=10, expand="no")}
    assert results["Custom Button Intern"].status is ApplicationStatus.DRY_RUN
    assert results["SignIn Gate Intern"].status is ApplicationStatus.NEEDS_YOU
    assert "sign-in" in results["SignIn Gate Intern"].reason.lower()
    assert fake.submitted == []

    # Rejected pick ("Add to cart") -> no_application_form and .elements.json saved next to screenshot.
    fake.cards_by_term = {
        "w27": [{"id": 70, "title": "Custom Button Intern", "org": "Acme", "loc": "Ottawa, ON"}]
    }
    bot.answerer = ScreeningAnswerer(FallbackLLM("reject"), "resume", {})
    rejected = bot.run(dry_run=True, max_applications=10, expand="no")[0]
    assert rejected.status is ApplicationStatus.NO_APPLY_BUTTON
    shot = Path(rejected.screenshot)
    elements_file = shot.with_suffix(".elements.json")
    assert shot.is_file() and elements_file.is_file()
    saved = json.loads(elements_file.read_text(encoding="utf-8"))
    texts = {item["text"] for item in saved}
    assert {"Locations", "Apply now", "Add to cart"} <= texts
    by_text = {item["text"]: item for item in saved}
    assert by_text["Locations"]["in_posting_container"] is False
    assert by_text["Apply now"]["in_posting_container"] is True
    assert by_text["Apply now"]["in_iframe"] is False

    # LLM timeout -> falls back explicitly to no_application_form with error reported and elements saved.
    bot.answerer = ScreeningAnswerer(FallbackLLM("fail"), "resume", {})
    failed = bot.run(dry_run=True, max_applications=10, expand="no")[0]
    assert failed.status is ApplicationStatus.NO_APPLY_BUTTON
    assert "TimeoutError" in failed.reason
    assert Path(failed.screenshot).with_suffix(".elements.json").is_file()


def _count(page, selector: str, html: str) -> int:
    page.set_content(f"<html><body>{html}</body></html>")
    return page.locator(selector).count()


def test_apply_next_submit_selectors_match_plain_and_nested_text(portal):
    bot, _ = portal
    page, sel = bot.page, CoopSelectors()
    wrappers = (
        "<button>{}</button>",
        "<button>\n  {}\n</button>",
        "<button><span>{}</span></button>",
        "<button>\n  <span> {} </span>\n</button>",
        "<button><svg></svg><span>{}</span></button>",
        "<button><span><b>{}</b></span></button>",
    )
    labels = {
        sel.apply_button: ("Apply now", "Continue to Application", "Proceed to application"),
        sel.next_step_button: ("Next", "Continue"),
        sel.submit_button: ("Submit Application", "Soumettre"),
    }
    for selector, texts in labels.items():
        for text in texts:
            for wrapper in wrappers:
                assert _count(page, selector, wrapper.format(text)) == 1, (text, wrapper)
    for link in ('<a href="/x">Apply</a>', '<a href="/x"><span>Apply now</span></a>'):
        assert _count(page, sel.apply_button, link) == 1, link
    for selector, value in (
        (sel.apply_button, "Apply"),
        (sel.next_step_button, "Next"),
        (sel.next_step_button, "Continue"),
        (sel.submit_button, "Submit"),
    ):
        for type_ in ("submit", "button"):
            assert _count(page, selector, f'<input type="{type_}" value="{value}">') == 1, (type_, value)


def test_apply_next_submit_selectors_stay_anchored_at_start_of_text(portal):
    bot, _ = portal
    sel = CoopSelectors()
    rejected = {
        sel.apply_button: ("Do not", "apply"),
        sel.next_step_button: ("Back to", "Next"),
        sel.submit_button: ("Cancel", "Submit"),
    }
    for selector, (before, word) in rejected.items():
        for inner in (
            f"{before} {word}",
            f"<span>{before} {word}</span>",
            f"{before} <span>{word}</span>",
            f"<span>{before}</span> <span>{word}</span>",
            f"<div><span>{before}</span> <span>{word}</span></div>",
        ):
            assert _count(bot.page, selector, f"<button>{inner}</button>") == 0, inner
            assert _count(bot.page, selector, f'<a href="/x">{inner}</a>') == 0, inner
    assert _count(bot.page, sel.next_step_button, "<button><span>Next</span> <span>job</span></button>") == 0


NESTED_POSTING = """<html><body><main><h1>Posting</h1><p>Build Python tools.</p>
  <button onclick="location.href='{next}'"><svg></svg><span>Apply now</span></button></main></body></html>"""
NESTED_TWO_STEP_FORM = """<html><body><form method="post" action="/submitted">
  <label for="fn">First Name</label><input id="fn" name="fn">
  <label for="em">Email</label><input id="em" name="em" type="email">
  <button type="button" onclick="this.remove(); document.getElementById('s').hidden = false">
    <span>Next</span></button>
  <button id="s" type="submit" hidden><span>Submit Application</span></button></form></body></html>"""


def _single_card(fake: Portal, *cards: dict) -> None:
    fake.cards_by_term = {"w27": [{"org": "Acme", "loc": "Ottawa, ON", **card} for card in cards]}


def test_nested_apply_next_and_submit_buttons_complete_the_flow(portal):
    bot, fake = portal
    _single_card(fake, {"id": 80, "title": "Nested Intern"})
    fake.posting_overrides = {80: (200, NESTED_POSTING.format(next="/job/80/apply"))}
    fake.form = NESTED_TWO_STEP_FORM

    result = bot.run(dry_run=False, max_applications=10, expand="no")[0]

    assert result.status is ApplicationStatus.SUBMITTED, result.reason
    assert len(bot.prompts) == 1 and len(fake.submitted) == 1


def test_selector_overrides_replace_apply_next_and_submit_defaults(portal, tmp_path):
    bot, fake = portal
    path = tmp_path / "coop_selectors.json"
    overrides = {"apply_button": "#go", "next_step_button": "#more", "submit_button": "#send"}
    path.write_text(json.dumps(overrides), encoding="utf-8")
    bot.selectors = load_selectors(path)
    _single_card(fake, {"id": 81, "title": "Override Intern"})
    fake.posting_overrides = {
        81: (
            200,
            "<html><body><main><h1>Posting</h1><a href='/nowhere'><span>Apply now</span></a>"
            "<a id='go' href='/job/81/apply'>Candidater</a></main></body></html>",
        )
    }
    fake.form = (
        "<html><body><form><label>First Name<input name='fn'></label><label>City<input name='c'></label>"
        "<button type='button' onclick='window.wrong = true'>Next</button>"
        "<button type='button' id='more' onclick=\"document.getElementById('send').hidden = false\">"
        "Go on</button>"
        "<button type='button' id='send' hidden>Finish</button></form></body></html>"
    )

    result = bot.run(dry_run=True, max_applications=10, expand="no")[0]

    assert result.status is ApplicationStatus.DRY_RUN, result.reason
    assert "stopped before Submit" in result.reason


class NoApplyLLM(FakeLLM):
    """Fails the test when the Apply-button fallback is reached."""

    def query(self, system_prompt: str, user_input: str, timeout: float = 30) -> str:
        if "visible clickable elements" in system_prompt:
            pytest.fail("fallback LLM must not be called")
        return super().query(system_prompt, user_input, timeout)


def _serve(bot, pages: dict[str, str]) -> None:
    """Serve fake employer/SSO pages; anything else on those hosts is a blank page."""
    bot.context.route(
        re.compile(r"^https://([\w.-]*employer\.test|login\.(live|microsoftonline)\.com)/"),
        lambda r: r.fulfill(
            body=pages.get(r.request.url, "<html><body>Sign in</body></html>"), content_type="text/html"
        ),
    )


def _bounce(url: str) -> str:
    return f"<html><body><p>Redirecting</p><script>location.replace('{url}')</script></body></html>"


def _posting_with(control: str) -> str:
    return f"<html><body><main><h1>Intern</h1><p>Build Python tools.</p>{control}</main></body></html>"


@pytest.mark.parametrize("sso", ["https://login.live.com/x", "https://login.microsoftonline.com/x"])
def test_employer_apply_to_microsoft_sign_in_needs_you_and_run_continues(portal, sso):
    bot, fake = portal
    bot.answerer = ScreeningAnswerer(NoApplyLLM(), "resume", {})
    _single_card(
        fake,
        {"id": 90, "title": "External Posting", "href": "https://employer.test/job"},
        {"id": 91, "title": "External Link"},
        {"id": 92, "title": "External Popup"},
        {"id": 93, "title": "External Script"},
        {"id": 94, "title": "External Card Bounce", "href": "https://employer.test/bounce"},
        {"id": 95, "title": "External Form", "href": "https://employer.test/form"},
        {"id": 1, "title": "Healthy Intern"},
    )
    bounce = "https://employer.test/bounce"
    fake.posting_overrides = {
        91: (200, _posting_with(f'<a href="{bounce}">Apply</a>')),
        92: (200, _posting_with(f'<a href="{bounce}" target="_blank">Apply</a>')),
        93: (200, _posting_with(f"<button onclick=\"location.href='{bounce}'\">Apply</button>")),
    }
    _serve(
        bot,
        {
            "https://employer.test/job": _posting_with(f'<a href="{sso}">Apply now</a>'),
            bounce: _bounce(sso),
            "https://employer.test/form": (
                "<html><body><form><label>First Name<input name='fn'></label>"
                f"<label>City<input name='c'></label><button type='button' onclick=\"location.href='{sso}'\">"
                "Next</button></form></body></html>"
            ),
        },
    )

    results = bot.run(dry_run=True, max_applications=10, expand="no")

    assert [r.title for r in results] == [
        "External Posting",
        "External Link",
        "External Popup",
        "External Script",
        "External Card Bounce",
        "External Form",
        "Healthy Intern",
    ]
    for result in results[:-1]:
        assert result.status is ApplicationStatus.NEEDS_YOU, (result.title, result.reason)
        assert "sign-in" in result.reason and "needs-you" in result.screenshot
    assert results[-1].status is ApplicationStatus.DRY_RUN


INDEX_FORM_TO_SSO = (
    "<html><body><form><label>First Name<input name='fn'></label><label>City<input name='c'></label>"
    "<button type='button' onclick=\"location.href='/job/96/expired'\">Next</button></form></body></html>"
)


@pytest.mark.parametrize(
    "posting_html",
    [
        _bounce("https://login.microsoftonline.com/x"),
        _posting_with('<a href="/job/96/expired">Apply</a>'),
        _posting_with(
            '<a href="/job/96/expired">Apply</a><iframe src="https://employer.test/widget"></iframe>'
        ),
        _posting_with('<div role="button" onclick="location.href=\'/job/96/expired\'">Apply now</div>'),
        INDEX_FORM_TO_SSO,
    ],
    ids=["open-card", "apply-link", "apply-link-with-employer-iframe", "fallback-click", "next-step"],
)
def test_index_session_expiry_still_stops_the_run(portal, posting_html):
    class PickApply(FakeLLM):
        def query(self, system_prompt: str, user_input: str, timeout: float = 30) -> str:
            if "visible clickable elements" in system_prompt:
                index = next(i["index"] for i in json.loads(user_input) if i["text"] == "Apply now")
                return json.dumps({"index": index})
            return super().query(system_prompt, user_input, timeout)

    bot, fake = portal
    bot.answerer = ScreeningAnswerer(PickApply(), "resume", {})
    _single_card(fake, {"id": 96, "title": "Expired Intern"}, {"id": 1, "title": "Never Reached"})
    fake.posting_overrides = {96: (200, posting_html)}
    _serve(
        bot,
        {
            "https://login.microsoftonline.com/x": (
                "<html><body>Sign in<iframe src='https://employer.test/fraud-check'></iframe></body></html>"
            )
        },
    )
    bot.context.route(
        "https://index.test/job/96/expired",
        lambda r: r.fulfill(body=_bounce("https://login.microsoftonline.com/x"), content_type="text/html"),
    )

    with pytest.raises(SessionExpiredError):
        bot.run(dry_run=True, max_applications=10, expand="no")
    assert bot.results == []


def test_fixed_rule_click_on_sign_in_pages_needs_you_without_fallback_llm(portal):
    bot, fake = portal
    bot.answerer = ScreeningAnswerer(NoApplyLLM(), "resume", {})
    pages = {
        "https://employer.test/email": (
            '<html><body><h1>Acme Careers</h1><form><input type="email"><button><span>Next</span></button>'
            "</form></body></html>"
        ),
        "https://employer.test/email-lang": (
            "<html><body><select name='lang'><option>EN</option></select><h1>Welcome</h1>"
            '<input type="email" aria-label="Email"><button>Continue</button></body></html>'
        ),
        "https://employer.test/password": (
            '<html><body><form><input name="user"><input type="password"><button>Go</button></form>'
            "</body></html>"
        ),
        "https://employer.test/heading": "<html><body><h1>Sign in</h1><button>Google</button></body></html>",
        "https://signin.employer.test/start": "<html><body><button>Use Google</button></body></html>",
        "https://login.live.com/x": "<html><body>Sign in</body></html>",
    }
    _serve(bot, pages)
    urls = list(pages)
    _single_card(fake, *({"id": 100 + i, "title": url} for i, url in enumerate(urls[:-1])))
    fake.cards_by_term["w27"].append(
        {"id": 199, "title": urls[-1], "org": "A", "loc": "Ottawa", "href": "https://employer.test/ext"}
    )
    pages["https://employer.test/ext"] = _posting_with(f'<a href="{urls[-1]}">Apply</a>')
    fake.posting_overrides = {
        100 + i: (200, _posting_with(f'<a href="{url}">Apply</a>')) for i, url in enumerate(urls[:-1])
    }

    results = bot.run(dry_run=True, max_applications=10, expand="no")

    assert len(results) == len(urls)
    for result in results:
        assert result.status is ApplicationStatus.NEEDS_YOU, (result.title, result.reason)
        assert "sign-in" in result.reason and "needs-you" in result.screenshot


def test_sign_in_links_and_email_fields_do_not_block_real_applications(portal):
    bot, fake = portal
    bot.answerer = ScreeningAnswerer(NoApplyLLM(), "resume", {})
    chrome = '<header><a href="/login">Sign in</a><input type="password"></header>'
    _serve(
        bot,
        {
            "https://employer.test/posting": (
                f"<html><body>{chrome}<main><h1>Intern</h1><p>Sign in with LinkedIn to see who you know.</p>"
                '<a href="https://employer.test/apply?from=/login"><span>Apply now</span></a>'
                '<form><input type="email"><button>Subscribe</button></form></main></body></html>'
            ),
            "https://employer.test/apply?from=/login": (
                f"<html><body>{chrome}<h1>Your application</h1><p>Sign in to apply faster.</p><form>"
                "<label>First Name<input name='fn'></label><label>Email<input type='email' name='em'></label>"
                "<button>Submit</button></form></body></html>"
            ),
        },
    )
    _single_card(fake, {"id": 110, "title": "Real Form Intern"})
    fake.posting_overrides = {110: (200, _posting_with('<a href="https://employer.test/posting">Apply</a>'))}

    result = bot.run(dry_run=True, max_applications=10, expand="no")[0]

    assert result.status is ApplicationStatus.DRY_RUN, result.reason


def test_fallback_clicks_apply_hidden_behind_long_navigation(portal):
    class PickApply(FakeLLM):
        def query(self, system_prompt: str, user_input: str, timeout: float = 30) -> str:
            if "visible clickable elements" in system_prompt:
                items = json.loads(user_input)
                assert len(items) == 50
                return json.dumps({"index": next(i["index"] for i in items if i["text"] == "Apply now")})
            return super().query(system_prompt, user_input, timeout)

    bot, fake = portal
    bot.answerer = ScreeningAnswerer(PickApply(), "resume", {})
    nav = "".join(f'<a href="/n/{i}">Nav {i}</a> ' for i in range(65))
    _single_card(fake, {"id": 120, "title": "Long Nav Intern"})
    fake.posting_overrides = {
        120: (
            200,
            f"<html><body><header><nav>{nav}</nav></header><main><h1>Intern</h1>"
            '<div role="button" onclick="location.href=\'/job/120/apply\'">Apply now</div></main>'
            "</body></html>",
        )
    }

    result = bot.run(dry_run=True, max_applications=10, expand="no")[0]

    assert result.status is ApplicationStatus.DRY_RUN, result.reason


def test_hidden_nested_submit_does_not_bypass_approval_or_shadow_visible_controls(portal):
    bot, fake = portal
    fake.form = (
        '<html><body><form method="post" action="/submitted">'
        '<label for="fn">First Name</label><input id="fn" name="fn">'
        '<label for="q1">Why this role?</label><textarea id="q1" name="q1"></textarea>'
        "<button hidden><span>Submit</span></button>"
        '<button type="submit">Continue</button>'
        '<button type="submit"><span>Submit Application</span></button>'
        "</form></body></html>"
    )
    _single_card(fake, {"id": 121, "title": "Hidden Submit Guard Intern"})
    fake.posting_overrides = {
        121: (
            200,
            _posting_with(
                "<button hidden><span>Apply</span></button>"
                '<a href="/job/121/apply"><span>Apply now</span></a>'
            ),
        )
    }

    dry_res = bot.run(dry_run=True, max_applications=10, expand="no")[0]
    assert dry_res.status is ApplicationStatus.DRY_RUN, dry_res.reason
    assert fake.submitted == []

    # Live mode must prompt for approval and only submit after approval.
    bot.prompts.clear()
    live_res = bot.run(dry_run=False, max_applications=10, expand="no")[0]
    assert live_res.status is ApplicationStatus.SUBMITTED, live_res.reason
    assert len(bot.prompts) == 1
    assert len(fake.submitted) == 1


def test_direct_microsoft_apply_link_on_index_posting_returns_needs_you_and_continues(portal):
    bot, fake = portal
    _serve(
        bot,
        {
            "https://login.live.com/oauth20_authorize": "<html><body>Sign in</body></html>",
            "https://login.microsoftonline.com/common/oauth2": "<html><body>Sign in</body></html>",
        },
    )
    _single_card(
        fake,
        {"id": 122, "title": "Direct Live Link Intern"},
        {"id": 123, "title": "Direct MSFT Blank Intern"},
        {"id": 124, "title": "Normal Following Intern"},
    )
    fake.posting_overrides = {
        122: (200, _posting_with('<a href="https://login.live.com/oauth20_authorize">Apply</a>')),
        123: (
            200,
            _posting_with(
                '<a target="_blank" href="https://login.microsoftonline.com/common/oauth2">Apply</a>'
            ),
        ),
    }

    results = {r.title: r for r in bot.run(dry_run=True, max_applications=10, expand="no")}
    assert results["Direct Live Link Intern"].status is ApplicationStatus.NEEDS_YOU
    assert results["Direct MSFT Blank Intern"].status is ApplicationStatus.NEEDS_YOU
    assert results["Normal Following Intern"].status is ApplicationStatus.DRY_RUN


def test_header_signin_button_with_formless_email_alert_does_not_block_posting(portal):
    bot, fake = portal
    bot.answerer = ScreeningAnswerer(NoApplyLLM(), "resume", {})
    _serve(
        bot,
        {
            "https://employer.test/posting-alert": (
                "<html><body><header><button>Sign in</button></header><main><h1>Intern</h1>"
                '<a href="https://employer.test/apply-ok"><span>Apply now</span></a>'
                '<input type="email" placeholder="Job alerts"><button>Subscribe</button>'
                "</main></body></html>"
            ),
            "https://employer.test/apply-ok": FORM,
        },
    )
    _single_card(fake, {"id": 125, "title": "Alert Posting Intern"})
    fake.posting_overrides = {
        125: (200, _posting_with('<a href="https://employer.test/posting-alert">Apply</a>'))
    }

    result = bot.run(dry_run=True, max_applications=10, expand="no")[0]
    assert result.status is ApplicationStatus.DRY_RUN, result.reason


class SpyFitChecker:
    min_fit = 60

    def __init__(self) -> None:
        self.seen: list[str] = []

    def evaluate(self, posting: Posting) -> FitResult:
        self.seen.append(posting.title)
        return FitResult(score=85, reasons=("match",), red_flags=(), source="llm")


def _run_as(
    bot: UOttawaCoopApplier, level: str, cv_dir: Path
) -> tuple[dict[str, ApplicationResult], list[str]]:
    """Dry run at an education level; returns results by title and the titles that reached fit scoring."""
    master = parse_master({"name": "Jane", "projects": [{"name": "Bot", "bullets": ["Built a bot"]}]})
    bot.cv_maker = CvMaker(master, None, cv_dir, lambda html, p: p.write_bytes(b"%PDF") and 1)
    bot.fit_checker = spy = SpyFitChecker()
    bot.profile = {"first_name": "Jane", "education_level": level}
    results = {r.title: r for r in bot.run(dry_run=True, max_applications=10, expand="no")}
    return results, spy.seen


def _assert_ineligible(result: ApplicationResult, reason: str) -> None:
    assert result.status is ApplicationStatus.SKIPPED_ELIGIBILITY
    assert result.reason == reason
    assert result.fit_score is None and result.cv_path == ""


@pytest.mark.parametrize("level", ["undergraduate", "masters", "phd"])
def test_doctoral_title_eligibility_skips_non_phd_before_fit_and_cv(portal, tmp_path, level):
    doctoral, open_to_all = "Applied Scientist Intern, PhD (Summer 2027)", "ML Intern, BS/MS/PhD"
    bot, fake = portal
    _single_card(fake, {"id": 130, "title": doctoral}, {"id": 131, "title": open_to_all})

    results, scored = _run_as(bot, level, tmp_path / "cvs")

    assert results[open_to_all].status is ApplicationStatus.DRY_RUN, results[open_to_all].reason
    if level == "phd":
        assert results[doctoral].status is ApplicationStatus.DRY_RUN, results[doctoral].reason
        assert scored == [doctoral, open_to_all]
    else:
        _assert_ineligible(results[doctoral], "requires doctoral enrolment")
        assert scored == [open_to_all]
        assert len(list((tmp_path / "cvs").iterdir())) == 1


@pytest.mark.parametrize("level", ["undergraduate", "masters", "phd"])
def test_graduate_only_eligibility_skips_undergraduate_before_fit_and_cv(portal, tmp_path, level):
    bot, fake = portal
    _single_card(fake, {"id": 132, "title": "Research Intern"})
    fake.posting_overrides = {
        132: (
            200,
            _posting_with("<p>Enrolled in a PhD or Master's program.</p><a href='/job/132/intro'>Apply</a>"),
        )
    }

    results, scored = _run_as(bot, level, tmp_path / "cvs")

    result = results["Research Intern"]
    if level == "undergraduate":
        _assert_ineligible(result, "requires graduate enrolment")
        assert scored == [] and not (tmp_path / "cvs").exists()
    else:
        assert result.status is ApplicationStatus.DRY_RUN, result.reason
        assert scored == ["Research Intern"] and result.cv_path.endswith("cv.pdf")


@pytest.mark.parametrize(
    ("requested", "final"),
    [
        ("https://acme.test/careers/job-123", "https://acme.test/careers#job-123"),
        ("https://acme.test/careers", "https://www.acme.test/careers"),
    ],
    ids=["job-fragment", "www"],
)
def test_closed_postings_check_allows_redirect_to_the_same_posting(portal, requested, final):
    bot, fake = portal
    pages = {
        requested: _bounce(final),
        final.split("#")[0]: _posting_with('<a href="https://index.test/job/133/apply">Apply</a>'),
    }
    bot.context.route(
        re.compile(r"^https://(www\.)?acme\.test/"),
        lambda r: r.fulfill(body=pages[r.request.url.split("#")[0]], content_type="text/html"),
    )
    _single_card(fake, {"id": 133, "title": "Redirected Intern", "href": requested})

    result = bot.run(dry_run=True, max_applications=10, expand="no")[0]

    assert result.status is ApplicationStatus.DRY_RUN, result.reason
    assert "Why do you want this role? (100 words)" in result.answers


@pytest.mark.parametrize(
    "control",
    [
        '<a href="http://[company-site]/apply">Apply now</a>',
        '<div role="button" href="http://[company-site]/apply">Apply now</div>',
    ],
    ids=["apply-link", "fallback-control"],
)
def test_malformed_apply_href_does_not_abort_the_run(portal, control):
    class PickApply(FakeLLM):
        def query(self, system_prompt: str, user_input: str, timeout: float = 30) -> str:
            if "visible clickable elements" in system_prompt:
                index = next(i["index"] for i in json.loads(user_input) if i["text"] == "Apply now")
                return json.dumps({"index": index})
            return super().query(system_prompt, user_input, timeout)

    bot, fake = portal
    bot.answerer = ScreeningAnswerer(PickApply(), "resume", {})
    _single_card(fake, {"id": 134, "title": "Malformed Intern"}, {"id": 1, "title": "Healthy Intern"})
    fake.posting_overrides = {134: (200, _posting_with(control))}

    malformed, healthy = bot.run(dry_run=True, max_applications=10, expand="no")

    assert malformed.status is ApplicationStatus.NO_APPLY_BUTTON, malformed.reason
    assert healthy.status is ApplicationStatus.DRY_RUN, healthy.reason


def test_hidden_nested_submit_with_validation_error_after_submit_is_error_and_not_recorded(portal):
    bot, fake = portal
    fake.after_submit = FORM.replace(
        "<form",
        "<p>Thank you for your interest</p><p>This field is required</p>"
        "<button hidden><span>Submit</span></button><form",
    )

    result = bot.run(dry_run=False, max_applications=1, expand="no")[0]

    assert len(fake.submitted) == 1
    assert result.status is ApplicationStatus.ERROR
    assert "form still open" in result.reason
    assert bot._load_applied() == set()


def test_relative_href_on_board_opens_and_real_404_includes_full_url(portal):
    bot, fake = portal
    relative_card = (
        '<div class="job-card"><a href="details/42?src=board">Relative Role</a>'
        "<div>Organization: RelCo</div><div>Location: Ottawa, ON</div><div>Mobility: Hybrid</div></div>"
        '<div class="job-card"><a href="/job/404">Missing Role</a>'
        "<div>Organization: GoneCo</div><div>Location: Ottawa, ON</div><div>Mobility: Hybrid</div></div>"
    )
    referers: list[str] = []

    def handle_custom(route):
        req = route.request
        url = urlparse(req.url)
        if url.path == "/board" and url.query:
            return route.fulfill(
                body=board(True, cards_html=relative_card).replace(
                    "<html>", '<html><head><base href="https://index.test/portal/"></head>'
                ),
                content_type="text/html",
            )
        if url.path == "/portal/details/42" and url.query == "src=board":
            referers.append(req.headers.get("referer", ""))
            return route.fulfill(body=posting(42, with_apply=False), content_type="text/html")
        if url.path == "/job/404":
            return route.fulfill(
                status=404,
                body="<html><title>404</title><body>Not found</body></html>",
                content_type="text/html",
            )
        return fake.handle(route)

    bot.context.unroute_all()
    bot.context.route(re.compile(r"^https://(exp|index)\.test/.*"), handle_custom)

    results = {r.title: r for r in bot.run(dry_run=True, max_applications=10, expand="no")}
    assert results["Relative Role"].status is ApplicationStatus.NO_APPLY_BUTTON
    assert results["Relative Role"].job_id == "J-42"
    assert referers and referers[0].startswith("https://index.test/board")

    missing = results["Missing Role"]
    assert missing.status is ApplicationStatus.ERROR
    assert "HTTP 404" in missing.reason
    assert "https://index.test/job/404" in missing.reason
    assert missing.screenshot.endswith(".png")


def test_employer_form_needs_explicit_approval_and_never_guesses_legal_answers(portal):
    bot, fake = portal
    _serve(
        bot,
        {
            "https://employer.test/form": FORM,
            "https://employer.test/submitted": "<html><body>Application submitted</body></html>",
        },
    )
    _single_card(fake, {"id": 140, "title": "Employer Form Intern", "href": "https://employer.test/form"})
    question = "Are you legally eligible to work in Canada?"

    def score_then_auto(result: ApplicationResult) -> Approval:
        result.fit_score = 90
        return auto_approve(result)

    bot.approver = score_then_auto
    bot.profile = {"first_name": "Jane"}
    refused = bot.run(dry_run=False, max_applications=1, expand="no")[0]
    assert refused.status is ApplicationStatus.SKIPPED_NEEDS_REVIEW
    assert "explicit Approve" in refused.reason
    assert question not in refused.answers and question in [m.label for m in refused.manual]

    bot.approver = None
    bot.profile = {"first_name": "Jane", "work_authorized": True}
    approved = bot.run(dry_run=False, max_applications=1, expand="no", auto_confirm=True)[0]
    assert approved.status is ApplicationStatus.SUBMITTED, approved.reason
    assert approved.answers[question] == "Yes" and len(bot.prompts) == 1


def test_employer_form_whose_next_page_is_workday_switches_to_the_workday_flow(portal):
    bot, fake = portal
    workday = "https://acme.wd3.myworkdayjobs.com/step"
    _serve(bot, {"https://employer.test/form": INDEX_FORM_TO_SSO.replace("/job/96/expired", workday)})
    bot.context.route(
        f"{workday}*",
        lambda r: r.fulfill(
            body="<html><body><h1>Review</h1><button><span>Submit</span></button></body></html>",
            content_type="text/html",
        ),
    )
    _single_card(fake, {"id": 141, "title": "Handoff Intern", "href": "https://employer.test/form"})

    result = bot.run(dry_run=True, max_applications=1, expand="no")[0]

    assert result.status is ApplicationStatus.DRY_RUN, result.reason
    assert result.external_url == workday


LEGAL_QUESTION = "Are you legally eligible to work in Canada?"
LEGAL_NOTE = "legal/self-identification - add explicit value to profile.json"
REQUIRED_LEGAL_FORM = FORM.replace('name="elig"', 'name="elig" required')


class NoLegalLLM(FakeLLM):
    """Writes the essay answer; any other prompt means a legal/EEO question reached the model."""

    def query(self, system_prompt: str, user_input: str, timeout: float = 30) -> str:
        if "UNSURE" in system_prompt or "Why do you want this role?" not in user_input:
            pytest.fail(f"legal/EEO question sent to the model: {user_input}")
        return super().query(system_prompt, user_input, timeout)


def _with_fields(extra: str) -> str:
    return FORM.replace('<button type="submit">', f'{extra}<button type="submit">')


def test_index_legal_radio_without_profile_value_needs_you_and_blocks_phone_approval(portal, capsys):
    bot, fake = portal
    fake.form = REQUIRED_LEGAL_FORM
    bot.profile = {"first_name": "Jane"}
    bot.answerer = ScreeningAnswerer(NoLegalLLM(), "resume", {})
    telegram = FakeTelegram(answer="approve")
    bot.approver = TelegramApprover(TelegramNotifier(TOKEN, CHAT, post=telegram.post, get=telegram.get))

    phone = bot.run(dry_run=False, max_applications=1, expand="no")[0]

    assert phone.manual == [ManualItem(LEGAL_QUESTION, LEGAL_NOTE, True)]
    assert LEGAL_QUESTION not in phone.answers and LEGAL_QUESTION not in phone.entered_values
    assert phone.status is ApplicationStatus.SKIPPED_NEEDS_REVIEW and LEGAL_QUESTION in phone.reason
    assert telegram.calls == []

    bot.approver = None
    bot.confirm = lambda prompt: bool(bot.prompts.append(prompt))
    capsys.readouterr()
    terminal = bot.run(dry_run=False, max_applications=1, expand="no")[0]

    out = capsys.readouterr().out
    assert f"[needs you, REQUIRED] {LEGAL_QUESTION} - {LEGAL_NOTE}" in out
    assert "Fix the fields above in the browser window before confirming." in out
    assert terminal.status is ApplicationStatus.DECLINED and len(bot.prompts) == 1
    assert fake.submitted == []


@pytest.mark.parametrize(("authorized", "answer"), [(True, "Yes"), (False, "No")])
def test_index_legal_radio_is_answered_from_profile_without_the_llm(portal, authorized, answer):
    bot, fake = portal
    # No value attributes: every radio reports "on", so only the label identifies the option.
    fake.form = REQUIRED_LEGAL_FORM.replace(' value="yes"', "").replace(' value="no"', ' id="no"')
    bot.profile = {"first_name": "Jane", "work_authorized": authorized}
    bot.answerer = ScreeningAnswerer(NoLegalLLM(), "resume", {})
    picked: list[bool] = []

    def confirm(prompt: str) -> bool:
        picked.append(bot.context.pages[-1].locator("#no").is_checked())
        return False

    bot.confirm = confirm
    result = bot.run(dry_run=False, max_applications=1, expand="no")[0]

    assert result.manual == []
    assert result.answers[LEGAL_QUESTION] == result.entered_values[LEGAL_QUESTION] == answer
    assert picked == [not authorized]


def test_index_legal_radio_without_a_matching_option_needs_you(portal):
    bot, fake = portal
    fake.form = _with_fields(
        "<fieldset><legend>Citizenship</legend>"
        '<label><input type="radio" name="cit" value="1" required> Permanent resident</label>'
        '<label><input type="radio" name="cit" value="2" required> Other</label></fieldset>'
    )
    bot.profile = {"first_name": "Jane", "work_authorized": True, "citizenship": "Canadian"}
    bot.answerer = ScreeningAnswerer(NoLegalLLM(), "resume", {})

    result = bot.run(dry_run=True, max_applications=1, expand="no")[0]

    assert result.manual == [ManualItem("Citizenship", "no option matching profile value 'Canadian'", True)]
    assert "Citizenship" not in result.answers


LEGAL_FIELDS = """
  <label for="spon">Will you require visa sponsorship?</label><select id="spon" name="spon" required>
    <option value="">-- Select --</option><option value="1">Yes</option><option value="0">No</option></select>
  <label for="eth">What is your ethnicity? Please describe it in your own words.</label>
  <textarea id="eth" name="eth" required></textarea>
  <label for="gen">Gender</label><input id="gen" name="gen" required>
  <label><input type="checkbox" name="d1" value="d1"> Yes, I have a disability</label>
  <label><input type="checkbox" name="d2" value="yes"> No, I do not have a disability</label>"""
SPONSOR, ETHNICITY = (
    "Will you require visa sponsorship?",
    "What is your ethnicity? Please describe it in your own words.",
)


def test_index_legal_fields_come_only_from_profile(portal):
    bot, fake = portal
    fake.form = _with_fields(LEGAL_FIELDS)
    bot.profile = {
        "first_name": "Jane",
        "work_authorized": True,
        "requires_sponsorship": False,
        "disability_status": True,
        "eeo": {"ethnicity": "Prefer not to say", "gender": "Woman"},
    }
    bot.answerer = ScreeningAnswerer(NoLegalLLM(), "resume", {})

    result = bot.run(dry_run=False, max_applications=1, expand="no")[0]

    expected = {
        LEGAL_QUESTION: "Yes",
        SPONSOR: "No",
        ETHNICITY: "Prefer not to say",
        "Gender": "Woman",
        "Yes, I have a disability": "Yes, I have a disability",
    }
    assert result.entered_values == expected
    assert expected.items() <= result.answers.items()
    assert [m.label for m in result.manual] == ["No, I do not have a disability"]
    assert result.status is ApplicationStatus.SUBMITTED, result.reason
    sent = parse_qs(fake.submitted[0])
    assert (sent["spon"], sent["eth"], sent["gen"]) == (["0"], ["Prefer not to say"], ["Woman"])
    assert sent["d1"] == ["d1"] and "d2" not in sent


def test_index_legal_fields_without_profile_values_all_need_you(portal):
    bot, fake = portal
    fake.form = _with_fields(LEGAL_FIELDS)
    bot.answerer = ScreeningAnswerer(NoLegalLLM(), "resume", {})

    result = bot.run(dry_run=True, max_applications=1, expand="no")[0]

    assert result.manual == [
        ManualItem(SPONSOR, LEGAL_NOTE, True),
        ManualItem(ETHNICITY, LEGAL_NOTE, True),
        ManualItem("Gender", LEGAL_NOTE, True),
        ManualItem("Yes, I have a disability", LEGAL_NOTE, False),
        ManualItem("No, I do not have a disability", LEGAL_NOTE, False),
    ]
    assert result.entered_values == {LEGAL_QUESTION: "Yes"}


PRESELECTED = """
  <label for="spon">Will you require visa sponsorship?</label><select id="spon" name="spon" required>
    <option value="1">Yes</option><option value="0">No</option></select>
  <fieldset><legend>Are you a veteran?</legend>
    <label><input type="radio" name="vet" value="1" checked> Yes</label>
    <label><input type="radio" name="vet" value="0"> No</label></fieldset>
  <label><input type="checkbox" name="dis" value="1" checked> Yes, I have a disability</label>
  <label for="gen">Gender</label><input id="gen" name="gen" value="Man">"""


def test_index_preselected_legal_answers_are_not_trusted(portal):
    bot, fake = portal
    fake.form = _with_fields(PRESELECTED)
    bot.answerer = ScreeningAnswerer(NoLegalLLM(), "resume", {})

    unknown = bot.run(dry_run=True, max_applications=1, expand="no")[0]
    assert [m.label for m in unknown.manual] == [
        SPONSOR,
        "Yes, I have a disability",
        "Gender",
        "Are you a veteran?",
    ]
    assert all(m.required for m in unknown.manual)
    assert all("portal preselected" in m.note for m in unknown.manual)

    # Phone Approve must refuse optional preselected legal answers instead of calling them "Left empty".
    telegram = FakeTelegram(answer="approve")
    bot.approver = TelegramApprover(TelegramNotifier(TOKEN, CHAT, post=telegram.post, get=telegram.get))
    blocked = bot.run(dry_run=False, max_applications=1, expand="no")[0]
    assert blocked.status is ApplicationStatus.SKIPPED_NEEDS_REVIEW
    assert fake.submitted == []
    assert not any("Left empty" in t for t in telegram.texts())

    bot.approver = None
    bot.profile = {
        **bot.profile,
        "requires_sponsorship": False,
        "veteran_status": False,
        "disability_status": True,
        "eeo": {"gender": "Woman"},
    }
    known = bot.run(dry_run=False, max_applications=1, expand="no")[0]
    assert known.manual == [] and known.status is ApplicationStatus.SUBMITTED, known.reason
    sent = parse_qs(fake.submitted[0])
    assert (sent["spon"], sent["vet"], sent["dis"], sent["gen"]) == (["0"], ["0"], ["1"], ["Woman"])


def test_index_legal_inputs_that_cannot_hold_the_profile_text_need_you(portal):
    bot, fake = portal
    fake.form = _with_fields(
        '<label for="cd">Citizenship date</label><input id="cd" type="date" name="cd">'
        '<label for="cp">Proof of citizenship</label><input id="cp" type="file" name="cp">'
        '<label for="ro">Gender</label><input id="ro" name="ro" readonly>'
    )
    bot.profile = {**bot.profile, "citizenship": "Canadian", "eeo": {"gender": "Woman"}}

    result = bot.run(dry_run=True, max_applications=1, expand="no")[0]

    assert result.status is ApplicationStatus.DRY_RUN, result.reason
    assert [m.label for m in result.manual] == ["Citizenship date", "Proof of citizenship", "Gender"]


@pytest.mark.parametrize(
    ("html_field", "field_name"),
    [
        (
            '<div class="form-group"><p>Are you legally eligible to work in Canada?</p>'
            '<label><input type="radio" name="q3" value="1"> Yes</label>'
            '<label><input type="radio" name="q3" value="0"> No</label></div>',
            "q3",
        ),
        (
            "<div><p>Are you legally eligible to work in Canada?</p>"
            '<label><input type="radio" name="q3" value="1"> Yes</label>'
            '<label><input type="radio" name="q3" value="0"> No</label></div>',
            "q3",
        ),
        (
            "<fieldset><legend>Which of these applies to you?</legend>"
            '<label><input type="radio" name="st" value="1"> Canadian citizen</label>'
            '<label><input type="radio" name="st" value="2"> Permanent resident</label>'
            '<label><input type="radio" name="st" value="3"> Study permit</label></fieldset>',
            "st",
        ),
        (
            '<p>Describe your citizenship and work permit status</p><textarea name="q9"></textarea>',
            "q9",
        ),
        (
            '<fieldset><legend>Disability</legend><label for="d">Please describe</label>'
            '<textarea id="d" name="d"></textarea></fieldset>',
            "d",
        ),
        (
            "<fieldset><legend>Application questions</legend>"
            "<p>Are you legally eligible to work in Canada?</p>"
            '<label><input type="radio" name="q" value="1"> Yes</label>'
            '<label><input type="radio" name="q" value="0"> No</label></fieldset>',
            "q",
        ),
        (
            "<h3>Screening questions</h3><table><tr><td>Are you legally eligible to work in Canada?</td>"
            '<td><label><input type="radio" name="q" value="1"> Yes</label>'
            '<label><input type="radio" name="q" value="0"> No</label></td></tr></table>',
            "q",
        ),
        (
            "<fieldset><legend>Additional questions</legend>"
            "<p>Describe your citizenship and work permit status</p>"
            '<textarea name="q"></textarea></fieldset>',
            "q",
        ),
        (
            "<p>Describe your citizenship and work permit status</p>"
            '<textarea name="q" placeholder="Type your answer here"></textarea>',
            "q",
        ),
    ],
    ids=[
        "form-group-p-radio",
        "plain-div-radio",
        "legal-option-labels",
        "unlabelled-textarea",
        "legend-textarea",
        "generic-legend-p-radio",
        "table-td-radio",
        "generic-legend-p-textarea",
        "placeholder-textarea",
    ],
)
def test_index_unresolved_or_legend_legal_fields_never_call_llm(portal, html_field, field_name):
    class StrictNoExtraLLM(FakeLLM):
        def query(self, system_prompt: str, user_input: str, timeout: float = 30) -> str:
            if "Why do you want this role?" in user_input:
                return super().query(system_prompt, user_input, timeout)
            raise AssertionError(f"LLM must not answer unresolved or legal field: {user_input}")

    bot, fake = portal
    fake.form = _with_fields(html_field)
    bot.profile = {"first_name": "Jane", "work_authorized": False}
    bot.answerer = ScreeningAnswerer(StrictNoExtraLLM(), "resume", {})

    result = bot.run(dry_run=False, max_applications=1, expand="no")[0]

    assert result.status is ApplicationStatus.SUBMITTED, result.reason
    sent = parse_qs(fake.submitted[0])
    # Either profile answered "No" ("0") after resolving the real legal question, or left ManualItem & blank.
    if sent.get(field_name) == ["0"]:
        assert result.entered_values.get("Are you legally eligible to work in Canada?") == "No"
    else:
        assert result.manual, f"expected ManualItem for {field_name}"
        assert field_name not in sent or sent[field_name] == [""]


@pytest.mark.parametrize(
    "html_field",
    [
        "<fieldset><legend>Do you have a disability?</legend>"
        '<label><input type="checkbox" name="d" value="yes" checked> Yes</label></fieldset>',
        "<p>Do you have a disability?</p>"
        '<label><input type="checkbox" name="q" value="1" checked> Yes</label>',
        '<p>Do you have a disability?</p><input type="checkbox" name="q" value="1" checked>',
        '<p>Are you a veteran?</p><select name="q"><option value="1" selected>Yes</option>'
        '<option value="0">No</option></select>',
        '<p>Describe your disability</p><textarea name="q">None</textarea>',
    ],
    ids=[
        "legend-checkbox",
        "p-yes-checkbox",
        "p-unlabelled-checkbox",
        "p-preselected-select",
        "p-prefilled-textarea",
    ],
)
def test_index_prechecked_legal_checkbox_under_legend_blocks_phone_submit(portal, html_field):
    bot, fake = portal
    fake.form = _with_fields(html_field)
    bot.profile = {"first_name": "Jane", "work_authorized": True, "disability_status": False}
    telegram = FakeTelegram(answer="approve")
    bot.approver = TelegramApprover(TelegramNotifier(TOKEN, CHAT, post=telegram.post, get=telegram.get))

    result = bot.run(dry_run=False, max_applications=1, expand="no")[0]

    assert result.status is ApplicationStatus.SKIPPED_NEEDS_REVIEW
    assert result.manual and result.manual[0].required is True
    assert fake.submitted == []


@pytest.mark.parametrize(
    ("html_field", "field_name", "profile_extra"),
    [
        (
            '<label><input type="checkbox" name="d" value="1">'
            " I have a disability (no documentation needed)</label>",
            "d",
            {"disability_status": False},
        ),
        (
            '<label><input type="checkbox" name="s" value="1">'
            " I will require visa sponsorship (no current permit)</label>",
            "s",
            {"requires_sponsorship": False},
        ),
        (
            '<label for="dis">Do you have a disability?</label><select id="dis" name="dis" required>'
            '<option value="">-- Select --</option>'
            '<option value="y">Yes, I have a disability (no accommodation needed)</option>'
            '<option value="n">I don\'t have a disability</option></select>',
            "dis",
            {"disability_status": False},
        ),
        (
            '<label for="dis">Do you have a disability?</label><select id="dis" name="dis" required>'
            '<option value="">No selection</option>'
            '<option value="y">Yes</option></select>',
            "dis",
            {"disability_status": False},
        ),
        (
            "<fieldset><legend>Will you require visa sponsorship?</legend>"
            '<label><input type="radio" name="spon" value="no" required> Yes</label></fieldset>',
            "spon",
            {"requires_sponsorship": False},
        ),
        (
            '<label for="dis">Do you have a disability?</label><select id="dis" name="dis" required>'
            '<option value="0">No answer</option><option value="1">Yes</option>'
            '<option value="2">I do not have a disability</option></select>',
            "dis",
            {"disability_status": False},
        ),
        (
            '<label for="dis">Do you have a disability?</label><select id="dis" name="dis" required>'
            '<option value="0">No value selected</option><option value="1">Yes</option></select>',
            "dis",
            {"disability_status": False},
        ),
    ],
    ids=[
        "checkbox-disability-no-doc",
        "checkbox-sponsorship-no-permit",
        "select-yes-no-accommodation",
        "select-empty-no-selection",
        "radio-value-no-labelled-yes",
        "select-no-answer",
        "select-no-value-selected",
    ],
)
def test_index_profile_no_never_picks_affirmative_or_placeholder_legal_option(
    portal, html_field, field_name, profile_extra
):
    bot, fake = portal
    fake.form = _with_fields(html_field)
    bot.profile = {"first_name": "Jane", "work_authorized": True, **profile_extra}
    bot.answerer = ScreeningAnswerer(NoLegalLLM(), "resume", {})

    result = bot.run(dry_run=True, max_applications=1, expand="no")[0]

    assert result.manual, f"expected ManualItem for {field_name}"
    assert all(field_name not in k.lower() for k in result.entered_values if k != LEGAL_QUESTION)
    assert len(result.entered_values) == 1  # only the form's base LEGAL_QUESTION


def test_index_non_telegram_custom_approver_cannot_auto_submit(portal):
    bot, fake = portal
    bot.approver = lambda _: Approval(True, "auto", "2026-01-01T00:00:00Z")

    result = bot.run(dry_run=False, max_applications=1, expand="no")[0]

    assert result.status is ApplicationStatus.SKIPPED_NEEDS_REVIEW
    assert fake.submitted == []


def test_index_non_legal_radio_model_unsure_records_manual_item(portal):
    class UnsureRadioLLM(FakeLLM):
        def query(self, system_prompt: str, user_input: str, timeout: float = 30) -> str:
            if "UNSURE" in system_prompt:
                return "UNSURE"
            return super().query(system_prompt, user_input, timeout)

    bot, fake = portal
    fake.form = _with_fields(
        "<fieldset><legend>Preferred office location</legend>"
        '<label><input type="radio" name="loc" value="k" required> Kanata</label>'
        '<label><input type="radio" name="loc" value="d" required> Downtown</label></fieldset>'
    )
    bot.answerer = ScreeningAnswerer(UnsureRadioLLM(), "resume", {})

    result = bot.run(dry_run=True, max_applications=1, expand="no")[0]

    assert result.manual == [ManualItem("Preferred office location", "model unsure - choose yourself", True)]


def test_index_eeo_banner_above_layout_table_does_not_block_normal_fields(portal):
    bot, fake = portal
    fake.form = (
        '<form method="post" action="/submitted">'
        "<p>We welcome applicants of any gender, race or disability.</p>"
        '<table><tr><td><label for="fn">First Name</label></td><td><input id="fn" name="fn"></td></tr>'
        '<tr><td><label for="q1">Why do you want this role?</label></td>'
        '<td><textarea id="q1" name="q1"></textarea></td></tr></table>'
        '<button type="submit">Submit Application</button></form>'
    )
    result = bot.run(dry_run=True, max_applications=1, expand="no")[0]
    assert result.manual == []
    assert "Why do you want this role?" in result.answers

    # Without a table, an EEO banner before a labelled Last Name input must still let Last Name be filled.
    fake.form = (
        '<form method="post" action="/submitted">'
        "<p>We welcome applicants of any gender, race or disability.</p>"
        '<label for="ln">Last Name</label><input id="ln" name="ln">'
        '<label for="q1">Why do you want this role?</label><textarea id="q1" name="q1"></textarea>'
        '<button type="submit">Submit Application</button></form>'
    )
    bot.profile = {"first_name": "Jane", "last_name": "Doe", "work_authorized": True}
    res2 = bot.run(dry_run=False, max_applications=1, expand="no")[0]
    assert res2.status is ApplicationStatus.SUBMITTED, res2.reason
    assert res2.manual == []
    assert parse_qs(fake.submitted[0]).get("ln") == ["Doe"]

    # Prefilled Last Name directly under an EEO banner must also stay skipped cleanly in phone mode.
    fake.submitted.clear()
    bot.settings.applied_log_path.unlink(missing_ok=True)
    fake.form = (
        '<form method="post" action="/submitted">'
        "<p>We welcome applicants of any gender, race or disability.</p>"
        '<label for="ln">Last Name</label><input id="ln" name="ln" value="Doe">'
        '<label for="q1">Why do you want this role?</label><textarea id="q1" name="q1"></textarea>'
        '<button type="submit">Submit Application</button></form>'
    )
    telegram = FakeTelegram(answer="approve")
    bot.approver = TelegramApprover(TelegramNotifier(TOKEN, CHAT, post=telegram.post, get=telegram.get))
    res3 = bot.run(dry_run=False, max_applications=1, expand="no")[0]
    assert res3.status is ApplicationStatus.SUBMITTED, res3.reason
    assert res3.manual == []
    assert parse_qs(fake.submitted[0]).get("ln") == ["Doe"]


def test_index_optional_legal_select_with_placeholder_option_stays_optional_in_phone_mode(portal):
    bot, fake = portal
    fake.form = _with_fields(
        '<label for="vet">Are you a veteran?</label><select id="vet" name="vet">'
        '<option value="0">-- Select --</option><option value="1">Yes</option>'
        '<option value="2">No</option></select>'
    )
    telegram = FakeTelegram(answer="approve")
    bot.approver = TelegramApprover(TelegramNotifier(TOKEN, CHAT, post=telegram.post, get=telegram.get))

    result = bot.run(dry_run=False, max_applications=1, expand="no")[0]

    assert result.status is ApplicationStatus.SUBMITTED, result.reason
    assert result.manual == [ManualItem("Are you a veteran?", LEGAL_NOTE, False)]


def test_index_preselected_choose_not_to_disclose_blocks_phone_submit(portal):
    bot, fake = portal
    fake.form = _with_fields(
        '<label for="vet">Are you a veteran?</label><select id="vet" name="vet">'
        '<option value="0" selected>Choose not to disclose</option><option value="1">Yes</option></select>'
    )
    telegram = FakeTelegram(answer="approve")
    bot.approver = TelegramApprover(TelegramNotifier(TOKEN, CHAT, post=telegram.post, get=telegram.get))

    blocked = bot.run(dry_run=False, max_applications=1, expand="no")[0]
    assert blocked.status is ApplicationStatus.SKIPPED_NEEDS_REVIEW
    assert blocked.manual and blocked.manual[0].required is True
    assert fake.submitted == []


@pytest.mark.parametrize(
    ("html_field", "field_name"),
    [
        (
            "<fieldset><legend>Are you legally eligible to work in Canada?</legend>"
            "<p>Please select one.</p>"
            '<label><input type="radio" name="q" value="1"> Yes</label>'
            '<label><input type="radio" name="q" value="0"> No</label></fieldset>',
            "q",
        ),
        (
            "<fieldset><legend>Are you legally eligible to work in Canada?</legend><span>*</span>"
            '<label><input type="radio" name="q" value="1"> Yes</label>'
            '<label><input type="radio" name="q" value="0"> No</label></fieldset>',
            "q",
        ),
        (
            '<div class="form-group">'
            '<label class="control-label">Are you legally eligible to work in Canada?</label>'
            '<span class="help">Required</span>'
            '<label><input type="radio" name="q" value="1"> Yes</label>'
            '<label><input type="radio" name="q" value="0"> No</label></div>',
            "q",
        ),
        (
            "<p>Are you legally eligible to work in Canada?</p><p>Please select one.</p>"
            '<label><input type="radio" name="q" value="1"> Yes</label>'
            '<label><input type="radio" name="q" value="0"> No</label>',
            "q",
        ),
        (
            "<table><tr><td>Are you legally eligible to work in Canada?</td><td>*</td>"
            '<td><label><input type="radio" name="q" value="1"> Yes</label>'
            '<label><input type="radio" name="q" value="0"> No</label></td></tr></table>',
            "q",
        ),
        (
            "<fieldset><legend>Disability</legend><p>Optional section</p>"
            '<label for="d">Please explain</label><textarea id="d" name="d"></textarea></fieldset>',
            "d",
        ),
    ],
    ids=[
        "legend-hint-p-radios",
        "legend-star-radios",
        "form-group-help-radios",
        "p-question-hint-p-radios",
        "td-question-star-radios",
        "legend-disability-hint-textarea",
    ],
)
def test_index_hint_text_never_hides_legal_question_from_guard(portal, html_field, field_name):
    class FailOnExtraLLM(FakeLLM):
        def query(self, system_prompt: str, user_input: str, timeout: float = 30) -> str:
            if "Why do you want this role?" in user_input:
                return super().query(system_prompt, user_input, timeout)
            raise AssertionError(f"LLM must never answer legal field behind hint: {user_input}")

    bot, fake = portal
    fake.form = _with_fields(html_field)
    bot.profile = {"first_name": "Jane", "work_authorized": False}
    bot.answerer = ScreeningAnswerer(FailOnExtraLLM(), "resume", {})
    telegram = FakeTelegram(answer="approve")
    bot.approver = TelegramApprover(TelegramNotifier(TOKEN, CHAT, post=telegram.post, get=telegram.get))

    result = bot.run(dry_run=False, max_applications=1, expand="no")[0]

    assert result.status is ApplicationStatus.SUBMITTED, result.reason
    sent = parse_qs(fake.submitted[0])
    if field_name == "q" and sent.get("q") == ["0"]:
        assert result.entered_values.get(LEGAL_QUESTION) == "No"
    else:
        assert result.manual, f"expected ManualItem for {field_name}"
        assert sent.get(field_name) != ["1"]


@pytest.mark.parametrize(
    "html_field",
    [
        "<fieldset><legend>Do you have a disability?</legend><p>Optional section</p>"
        '<label><input type="radio" name="d" value="1" checked> Yes</label>'
        '<label><input type="radio" name="d" value="0"> No</label></fieldset>',
        "<fieldset><legend>Do you have a disability?</legend><p>Optional section</p>"
        '<label for="d">Response</label><select id="d" name="d">'
        '<option value="1" selected>Yes</option><option value="0">No</option></select></fieldset>',
        "<fieldset><legend>Do you have a disability?</legend><p>Optional section</p>"
        '<label><input type="checkbox" name="d" value="1" checked> I do</label></fieldset>',
    ],
    ids=["legend-hint-preselected-radio", "legend-hint-preselected-select", "legend-hint-prechecked-box"],
)
def test_index_hint_text_never_hides_preselected_legal_default(portal, html_field):
    bot, fake = portal
    fake.form = _with_fields(html_field)
    bot.profile = {"first_name": "Jane", "work_authorized": True}
    telegram = FakeTelegram(answer="approve")
    bot.approver = TelegramApprover(TelegramNotifier(TOKEN, CHAT, post=telegram.post, get=telegram.get))

    result = bot.run(dry_run=False, max_applications=1, expand="no")[0]

    assert result.status is ApplicationStatus.SKIPPED_NEEDS_REVIEW
    assert result.manual and any(m.required for m in result.manual)
    assert fake.submitted == []


def test_index_ul_radios_after_paragraph_question_still_resolve_from_profile(portal):
    bot, fake = portal
    fake.form = _with_fields(
        "<p>Will you require visa sponsorship?</p>"
        '<ul><li><label><input type="radio" name="sp" value="1"> Yes</label></li>'
        '<li><label><input type="radio" name="sp" value="0"> No</label></li></ul>'
    )
    bot.profile = {"first_name": "Jane", "work_authorized": True, "requires_sponsorship": False}
    result = bot.run(dry_run=False, max_applications=1, expand="no")[0]
    assert result.status is ApplicationStatus.SUBMITTED, result.reason
    assert result.entered_values.get(SPONSOR) == "No"
    assert parse_qs(fake.submitted[0]).get("sp") == ["0"]


@pytest.mark.parametrize(
    ("html_field", "field_name"),
    [
        (
            '<p>Do you have a disability?</p><label for="d">Please explain</label>'
            '<textarea id="d" name="d"></textarea>',
            "d",
        ),
        (
            '<p>Are you legally eligible to work in Canada?</p><label for="d">Please explain</label>'
            '<textarea id="d" name="d"></textarea>',
            "d",
        ),
        (
            '<p>Do you have a disability?</p><label>Please explain <textarea name="d"></textarea></label>',
            "d",
        ),
        (
            '<p>Do you have a disability?</p><div><label for="d">Please explain</label>'
            '<textarea id="d" name="d"></textarea></div>',
            "d",
        ),
        (
            '<p>Do you have a disability?</p><label for="d">Please explain</label>'
            '<div><textarea id="d" name="d"></textarea></div>',
            "d",
        ),
        (
            '<p>Do you have a disability?</p><div><label for="d">Please explain</label>'
            '<small>Max 100 words</small><textarea id="d" name="d"></textarea></div>',
            "d",
        ),
        (
            '<p>Do you have a disability?</p><div><input type="hidden" name="h" value="1">'
            '<label for="d">Please explain</label><textarea id="d" name="d"></textarea></div>',
            "d",
        ),
        (
            '<p>Do you have a disability?</p><section><label for="d">Please explain</label>'
            '<textarea id="d" name="d"></textarea></section>',
            "d",
        ),
        (
            '<p>Do you have a disability?</p><div><div><div><label for="d">Please explain</label>'
            '<textarea id="d" name="d"></textarea></div></div></div>',
            "d",
        ),
    ],
    ids=[
        "p-disability-label-textarea",
        "p-workauth-label-textarea",
        "p-disability-wrapping-label-textarea",
        "p-disability-div-label-textarea",
        "p-disability-label-div-textarea",
        "p-disability-div-hint-textarea",
        "p-disability-div-hidden-textarea",
        "p-disability-section-textarea",
        "p-disability-3-divs-textarea",
    ],
)
def test_index_legal_paragraph_above_generically_labelled_textarea_never_calls_llm(
    portal, html_field, field_name
):
    class FailOnExtraLLM(FakeLLM):
        def query(self, system_prompt: str, user_input: str, timeout: float = 30) -> str:
            if "Why do you want this role?" in user_input:
                return super().query(system_prompt, user_input, timeout)
            raise AssertionError(f"LLM must not answer legal textarea: {user_input}")

    bot, fake = portal
    fake.form = _with_fields(html_field)
    bot.answerer = ScreeningAnswerer(FailOnExtraLLM(), "resume", {})
    result = bot.run(dry_run=True, max_applications=1, expand="no")[0]
    assert result.manual and field_name not in result.answers


@pytest.mark.parametrize(
    "html_field",
    [
        '<p>Do you have a disability?</p><label for="d">Response</label>'
        '<select id="d" name="d"><option value="1" selected>Yes</option>'
        '<option value="0">No</option></select>',
        '<p>What is your citizenship?</p><label for="d">Response</label>'
        '<input id="d" name="d" value="Canadian">',
        '<p>Do you have a disability?</p><div><label for="d">Response</label>'
        '<select id="d" name="d"><option value="1" selected>Yes</option>'
        '<option value="0">No</option></select></div>',
        "<p>What is your ethnicity?</p>"
        '<label><input type="checkbox" name="e_w" value="1"> White</label>'
        '<label><input type="checkbox" name="e_a" value="1" checked> Asian</label>',
        "<p>Do you have a disability?</p>"
        '<label><input type="checkbox" name="d_y" value="1"> Yes</label>'
        '<label><input type="checkbox" name="d_x" value="1" checked> Prefer not to say</label>',
        "<p>What is your ethnicity?</p><div>"
        '<label><input type="checkbox" name="e_w" value="1"> White</label>'
        '<label><input type="checkbox" name="e_a" value="1" checked> Asian</label></div>',
        "<p>What is your ethnicity?</p>"
        + "".join(
            f'<label><input type="checkbox" name="e_{i}" value="1"> Opt {i}</label><br>' for i in range(9)
        )
        + '<label><input type="checkbox" name="e_9" value="1" checked> Asian</label>',
        "<p>What is your ethnicity?</p>"
        '<label><input type="checkbox" name="e1" value="1"> White</label>'
        "<small>Including European</small>"
        '<label><input type="checkbox" name="e2" value="1" checked> Asian</label>',
        "<p>What is your ethnicity?</p>"
        '<input type="checkbox" name="e1" aria-label="White"><span>White</span>'
        '<input type="checkbox" name="e2" aria-label="Asian" checked><span>Asian</span>',
    ],
    ids=[
        "p-disability-labelled-preselected-select",
        "p-citizenship-labelled-prefilled-input",
        "p-disability-div-labelled-preselected-select",
        "p-ethnicity-distinct-named-prechecked-box",
        "p-disability-distinct-named-prechecked-box",
        "p-ethnicity-shared-div-checkboxes",
        "p-ethnicity-long-checkbox-list",
        "p-ethnicity-inline-hint-between-checkboxes",
        "p-ethnicity-aria-label-span-checkboxes",
    ],
)
def test_index_legal_paragraph_above_labelled_preselected_field_blocks_phone_submit(portal, html_field):
    bot, fake = portal
    fake.form = _with_fields(html_field)
    telegram = FakeTelegram(answer="approve")
    bot.approver = TelegramApprover(TelegramNotifier(TOKEN, CHAT, post=telegram.post, get=telegram.get))
    result = bot.run(dry_run=False, max_applications=1, expand="no")[0]
    assert result.status is ApplicationStatus.SKIPPED_NEEDS_REVIEW
    assert result.manual and any(m.required for m in result.manual)
    assert fake.submitted == []


def test_index_generic_table_heading_preserves_distinct_row_radio_questions(portal):
    bot, fake = portal
    fake.form = _with_fields(
        "<h3>Screening questions</h3><table>"
        "<tr><td>Are you willing to relocate?</td>"
        '<td><label><input type="radio" name="r1" value="y"> Yes</label>'
        '<label><input type="radio" name="r1" value="n"> No</label></td></tr>'
        '<tr><td>Do you have a car?</td><td><label><input type="radio" name="r2" value="y"> Yes</label>'
        '<label><input type="radio" name="r2" value="n"> No</label></td></tr></table>'
    )
    result = bot.run(dry_run=True, max_applications=1, expand="no")[0]
    assert "Are you willing to relocate?" in result.answers
    assert "Do you have a car?" in result.answers


def test_index_earlier_legal_radio_group_does_not_leak_into_next_normal_radio_group(portal):
    bot, fake = portal
    fake.form = _with_fields(
        "<p>Do you have a disability?</p>"
        '<label><input type="radio" name="dis" value="1"> Yes</label>'
        '<label><input type="radio" name="dis" value="0"> No</label>'
        "<p>Are you willing to relocate?</p>"
        '<label><input type="radio" name="rel" value="1"> Yes</label>'
        '<label><input type="radio" name="rel" value="0"> No</label>'
    )
    result = bot.run(dry_run=True, max_applications=1, expand="no")[0]
    assert [m.label for m in result.manual] == ["Do you have a disability?"]
    assert "Are you willing to relocate?" in result.answers


def test_index_earlier_legal_checkbox_group_does_not_leak_into_next_normal_checkbox_group(portal):
    bot, fake = portal
    fake.form = _with_fields(
        "<p>Do you have a disability?</p>"
        '<label><input type="checkbox" name="d_y" value="1"> Yes</label>'
        "<p>Which tools do you know?</p>"
        '<label><input type="checkbox" name="t_py" value="1" checked> Python</label>'
        "<h3>Preferences</h3>"
        '<label><input type="checkbox" name="pref" value="1" checked> Email me about jobs</label>'
    )
    telegram = FakeTelegram(answer="approve")
    bot.approver = TelegramApprover(TelegramNotifier(TOKEN, CHAT, post=telegram.post, get=telegram.get))
    result = bot.run(dry_run=False, max_applications=1, expand="no")[0]
    assert result.status is ApplicationStatus.SUBMITTED, result.reason
    assert [m.label for m in result.manual] == ["Do you have a disability?"]
