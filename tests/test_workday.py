"""Unit and end-to-end Playwright tests for Workday / external ATS prefill and approval."""

import json
import re
import time
from contextlib import contextmanager
from itertools import count
from types import SimpleNamespace
from urllib.parse import urlparse

import pytest

from adapters.coop_approval import TelegramApprover, auto_approve
from adapters.coop_parsing import is_legal_or_eeo_question, profile_attestation_value
from adapters.coop_selectors import CoopSelectors
from adapters.uottawa_coop import ApplicationStatus, UOttawaCoopApplier
from adapters.workday import _match_choice, detect_workday_blocker, is_external_host, is_workday_url
from core.config import CoopSettings
from core.notify import TelegramNotifier
from core.summary import build_summary, format_messages
from engine.cv import CvMaker, parse_master
from engine.fit import FitChecker
from engine.screening import ScreeningAnswerer
from tests.fake_telegram import CHAT, TOKEN, FakeTelegram
from tests.test_coop_flow import DASHBOARD, LOGIN, FakeLLM, board

sync_api = pytest.importorskip("playwright.sync_api")


# ------------------------------------------------------------------ pure unit tests


def test_external_and_workday_host_detection():
    portal = ("exp.test", "index.test")
    sso = ("login.microsoftonline.com",)
    assert not is_external_host("https://index.test/job/1", portal, sso)
    assert not is_external_host("https://login.microsoftonline.com/oauth2", portal, sso)
    assert is_external_host("https://acme.wd3.myworkdayjobs.com/en-US/jobs/1", portal, sso)
    assert is_workday_url("https://acme.wd3.myworkdayjobs.com/en-US/jobs/1")
    assert is_workday_url("https://wd5.myworkdaysite.com/recruiting/acme/jobs")
    assert not is_workday_url("https://index.test/job/1")
    assert not is_workday_url("https://myworkdayjobs.com.evil.test/job/1")


def test_workday_blocker_detection():
    assert detect_workday_blocker("Sign In", "Sign in to apply", has_password_input=True) == "sign_in"
    assert detect_workday_blocker("Create Account", "Create an account to apply") == "sign_in"
    assert detect_workday_blocker("Just a moment...", "Verify you are human CAPTCHA") == "captcha"
    assert (
        detect_workday_blocker("Verify", "Enter the verification code sent to email") == "email_verification"
    )
    assert detect_workday_blocker("Expired", "Your session has expired") == "session_expired"
    assert detect_workday_blocker("My Information", "First Name Last Name Email") is None


def test_sign_in_text_alone_never_blocks_a_page_with_application_controls():
    text = "Create Account/Sign In My Information Review Submit"
    assert detect_workday_blocker("Review", text) == "sign_in"
    assert detect_workday_blocker("Review", text, has_application_controls=True) is None
    for evidence in (
        {"has_password_input": True},
        {"has_sign_in_control": True},
        {"heading": "Create Account"},
        {"heading": "Sign in to apply"},
    ):
        assert detect_workday_blocker("Review", text, has_application_controls=True, **evidence) == "sign_in"
    assert detect_workday_blocker("Sign In - Workday", "Email", has_application_controls=True) == "sign_in"
    assert (
        detect_workday_blocker("Acme", "Create account to apply", has_application_controls=True) == "sign_in"
    )


@pytest.mark.parametrize(
    "notice",
    [
        "This site is protected by reCAPTCHA and the Google Privacy Policy applies.",
        "This site is protected by reCAPTCHA and the Google Privacy Policy and Terms of Service apply.",
        "This site is protected by reCAPTCHA Enterprise.",
        "Protected by reCAPTCHA",
        "protected\nby  reCAPTCHA",
        "Google Privacy Policy and Terms of Service apply",
        "Ce site est protégé par reCAPTCHA.",
    ],
)
def test_passive_recaptcha_notice_is_not_a_captcha(notice):
    assert detect_workday_blocker("My Information", f"First Name\n{notice}") is None
    assert detect_workday_blocker("My Information", notice, has_captcha_widget=True) == "captcha"
    # The notice must never hide a real challenge next to it.
    for challenge in (
        "Verify you are human",
        "Please check the box to prove you are not a robot",
        "Just a moment...",
        "Checking your browser before accessing",
        "Please complete the CAPTCHA",
        "Complete the reCAPTCHA below",
        "hCaptcha",
        "Turnstile",
    ):
        assert detect_workday_blocker("", challenge) == "captcha", challenge
        assert detect_workday_blocker("", f"{notice} {challenge}") == "captcha", challenge


def test_legal_and_eeo_questions_never_guessed():
    assert is_legal_or_eeo_question("Are you legally authorized to work in Canada?")
    assert is_legal_or_eeo_question("Will you require visa sponsorship?")
    assert is_legal_or_eeo_question("Self-Identification: Gender")
    assert not is_legal_or_eeo_question("Why do you want this software internship?")

    assert profile_attestation_value("Are you legally authorized to work in Canada?", {}) is None
    assert (
        profile_attestation_value("Are you legally authorized to work in Canada?", {"work_authorized": True})
        == "Yes"
    )
    assert (
        profile_attestation_value("Will you require visa sponsorship?", {"requires_sponsorship": False})
        == "No"
    )
    assert (
        profile_attestation_value("Gender", {"eeo": {"gender": "Prefer not to say"}}) == "Prefer not to say"
    )
    assert profile_attestation_value("Gender", {}) is None

    # Compound legal questions and foreign work-authorization countries must never auto-answer.
    full_profile = {"work_authorized": True, "requires_sponsorship": False}
    assert (
        profile_attestation_value(
            "Will you now or in the future require sponsorship for work authorization?", full_profile
        )
        is None
    )
    assert (
        profile_attestation_value(
            "Are you legally authorized to work in Canada without sponsorship?",
            {"work_authorized": True, "requires_sponsorship": True},
        )
        is None
    )
    for foreign_q in (
        "Are you legally authorized to work in the United States?",
        "Are you legally authorized to work in the U.S.?",
        "Are you legally authorized to work in U.S.A.?",
        "Are you legally authorized to work in the U.K.?",
        "Are you legally authorized to work in America?",
        "Are you legally authorized to work in Ireland?",
        "Will you now or in the future require sponsorship to work in the United States?",
        "Êtes-vous autorisé à travailler aux États-Unis?",
    ):
        assert profile_attestation_value(foreign_q, full_profile) is None, foreign_q

    # Work-permit, need/require, temporary, expiry, restriction, and negative work-auth questions
    # must be recognized as legal but never answered from work_authorized.
    for permit_q in (
        "Do you require a work permit to work in Canada?",
        "Do you have a valid work permit?",
        "Are you currently on a work permit?",
        "Do you require work authorization?",
        "Do you need work authorization?",
        "Will you now or in the future need work authorization to work in Canada?",
        "Do you require authorization to work in Canada?",
        "Will you need authorization to work in Canada?",
        "Is your authorization to work in Canada temporary?",
        "Is your work authorization in Canada temporary?",
        "Does your authorization to work in Canada expire?",
        "Are there any restrictions on your work authorization?",
        "Are there any restrictions on your eligibility to work in Canada?",
        "Are you not authorized to work in Canada?",
        "Is your work authorization pending?",
        "Will your employment authorization end before 2028?",
        "Has your authorization to work in Canada been revoked?",
        "Do you lack work authorization in Canada?",
        "Do you hold a study permit?",
        "What is your visa status?",
        "Avez-vous besoin d'un permis de travail?",
        "Do you require employment authorization?",
    ):
        assert is_legal_or_eeo_question(permit_q), permit_q
        assert profile_attestation_value(permit_q, full_profile) is None, permit_q

    # Ordinary schedule/skill questions must NOT be mistaken for legal work-authorization questions.
    for non_legal in (
        "Are you able to work on weekends?",
        "Are you able to work overtime?",
        "Are you able to work on-site in Ottawa 5 days a week?",
        "Are you able to work with Kubernetes?",
        "Are you permitted to work more than 24 hours per week?",
    ):
        assert not is_legal_or_eeo_question(non_legal), non_legal

    # All common legal and self-ID phrasings must be recognized so they are never sent to the LLM.
    for phrasing in (
        "Are you authorized to work in Canada?",
        "Are you authorised to work in Canada?",
        "Are you eligible to work?",
        "Are you eligible to work in Canada?",
        "Are you currently eligible to work for any employer in Canada?",
        "Are you entitled to work in Canada?",
        "Are you permitted to work in Canada?",
        "Are you able to work in Canada?",
        "Are you legally allowed to work in Canada?",
        "Can you legally work in Canada?",
        "Are you legally entitled to work in Canada?",
        "Do you have the legal right to work in Canada?",
        "Do you have the right to work in Canada?",
        "Are you legally able to work in Canada?",
        "Êtes-vous autorisée à travailler au Canada?",
        "Êtes-vous légalement autorisé(e) à travailler au Canada?",
        "Aurez-vous besoin d'un parrainage?",
        "Are you Hispanic or Latino?",
        "What is your sex?",
        "What is your ethnic origin?",
        "Do you identify as a racialized person?",
        "Do you identify as transgender?",
        "Do you identify as a person of Aboriginal descent?",
        "Voluntary Self-Identification",
        "Do you identify as LGBTQ2S+?",
    ):
        assert is_legal_or_eeo_question(phrasing), phrasing


def test_attestation_choice_needs_one_whole_word_match():
    options = [("1", "Female (she/her)"), ("2", "Male (he/him)"), ("3", "I do not know")]
    assert _match_choice(options, "Male") == ("2", "Male (he/him)")
    assert _match_choice(options, "No") is None
    assert _match_choice([("1", "Yes, as a citizen"), ("2", "Yes, on a permit")], "Yes") is None
    # Positive profile values must never match negated options (straight or curly apostrophes, non-*).
    assert _match_choice([("1", "I am not a veteran")], "veteran") is None
    assert _match_choice([("1", "I don\u2019t identify as a veteran")], "veteran") is None
    assert _match_choice([("1", "Non-veteran")], "veteran") is None
    assert _match_choice([("1", "No, I am not a citizen")], "citizen") is None
    assert _match_choice([("1", "Non-citizen")], "citizen") is None
    assert _match_choice([("1", "Non-Hispanic")], "Hispanic") is None
    assert _match_choice([("1", "Not male")], "male") is None
    assert _match_choice([("1", "No, I do not have a disability")], "Yes") is None
    assert _match_choice([("1", "Yes, I have a disability")], "Yes") == ("1", "Yes, I have a disability")
    # Profile "No" must never pick an affirmative option containing "no", an empty placeholder, or value="no".
    assert _match_choice([("", "I have a disability (no documentation needed)")], "No") is None
    assert _match_choice([("", "I will require visa sponsorship (no current permit)")], "No") is None
    assert (
        _match_choice(
            [
                ("y", "Yes, I have a disability (no accommodation needed)"),
                ("n", "I don't have a disability"),
            ],
            "No",
        )
        is None
    )
    assert _match_choice([("", "No selection"), ("y", "Yes")], "No", require_nonempty_value=True) is None
    assert _match_choice([("no", "Yes")], "No") is None
    assert _match_choice([("0", "No answer"), ("1", "Yes")], "No") is None
    assert _match_choice([("0", "No response"), ("1", "Yes")], "No") is None
    assert _match_choice([("0", "No preference"), ("1", "Yes")], "No") is None
    assert _match_choice([("0", "No value selected"), ("1", "Yes")], "No") is None


def test_summary_handles_workday_statuses(tmp_path):
    from datetime import date

    coop = tmp_path / "coop"
    coop.mkdir()
    entries = [
        {"title": "A", "company": "Acme", "status": "skipped_by_user", "deadline": "", "manual": []},
        {"title": "B", "company": "Beta", "status": "skipped_timeout", "deadline": "", "manual": []},
        {
            "title": "C",
            "company": "Gamma",
            "status": "needs_you",
            "reason": "CAPTCHA detected",
            "deadline": "",
            "manual": [],
        },
    ]
    (coop / "run-live-20261215-090000.json").write_text(json.dumps(entries), encoding="utf-8")
    summary = build_summary(coop, tmp_path / "outreach", date(2026, 12, 15))
    msg = format_messages(summary)[0]
    assert "Skipped by you: 1" in msg
    assert "Skipped (timed out): 1" in msg
    assert "Needs your action: 1" in msg
    assert "C @ Gamma: CAPTCHA detected" in msg


# ------------------------------------------------------------------ fake Workday portal


WD_HOST = "acme.wd3.myworkdayjobs.com"
WD_BASE = f"https://{WD_HOST}"

WD_LANDING = f"""<html><title>Software Intern - Workday</title><body>
  <h1>Software Developer Intern</h1>
  <button data-automation-id="adventureButton" onclick="location.href='{WD_BASE}/apply-mode'">Apply</button>
</body></html>"""

WD_APPLY_MODE = f"""<html><title>Start Application</title><body>
  <button data-automation-id="applyManually" onclick="location.href='{WD_BASE}/step1'">Apply Manually</button>
</body></html>"""

WD_SIGN_IN = """<html><title>Sign In - Workday</title><body>
  <h2>Sign In</h2>
  <form><input type="email" name="email"><input type="password" name="pw">
  <button data-automation-id="signInSubmitButton" type="submit">Sign In</button></form>
</body></html>"""

WD_STEP1 = f"""<html><title>My Information</title><body>
  <form method="post" action="{WD_BASE}/step2">
    <label for="fn">First Name</label><input id="fn" name="fn" required>
    <label for="em">Email</label><input id="em" name="em" type="email" required>
    <label for="cv">Resume</label>
    <input id="cv" name="cv" type="file" data-automation-id="file-upload-input-ref">
    <button data-automation-id="bottom-navigation-next-button" type="submit">Save and Continue</button>
  </form></body></html>"""

WD_STEP2 = f"""<html><title>Application Questions</title><body>
  <form method="post" action="{WD_BASE}/review">
    <label for="q1">Why do you want this software developer internship? (100 words)</label>
    <textarea id="q1" name="q1" required></textarea>
    <fieldset><legend>Are you legally authorized to work in Canada?</legend>
      <label><input type="radio" name="auth" value="yes" required> Yes</label>
      <label><input type="radio" name="auth" value="no" required> No</label></fieldset>
    {{extra}}
    <button data-automation-id="bottom-navigation-next-button" type="submit">Save and Continue</button>
  </form></body></html>"""

WD_REVIEW = f"""<html><title>Review</title><body>
  <h2>Review and Submit</h2>
  <form method="post" action="{WD_BASE}/submitted">
    <button data-automation-id="bottom-navigation-submit-button" type="submit">Submit</button>
  </form></body></html>"""

WD_CAPTCHA = """<html><title>Just a moment...</title><body>
  <p>Please verify you are human and complete the CAPTCHA.</p></body></html>"""


class WorkdayPortal:
    def __init__(self) -> None:
        self.submitted: list[str] = []
        self.step1_posts: list[str] = []
        self.step2_posts: list[str] = []
        self.external_posts: list[tuple[str, str]] = []
        self.require_signin = False
        self.signed_in = False
        self.captcha = False
        self.step2_extra = ""
        self.step_banner = ""
        self.landing_extra = ""
        self.apply_control = f'<a href="{WD_BASE}/job/1">Apply</a>'
        self.sign_in = WD_SIGN_IN
        self.review = WD_REVIEW
        self.after_submit = "<h1>Thank you! Your application has been submitted.</h1>"

    def handle(self, route) -> None:
        req = route.request
        url = urlparse(req.url)
        html = lambda body, headers=None: route.fulfill(  # noqa: E731
            body=body, content_type="text/html", headers=headers or {}
        )
        form_step = lambda body: html(  # noqa: E731
            body.replace("<body>", f"<body>{self.step_banner}")
        )
        if url.hostname == "exp.test":
            return html(DASHBOARD)
        if url.hostname == "index.test":
            if url.path == "/login":
                return html(LOGIN.format(error=""))
            if url.path == "/board" and req.method == "POST":
                return html(board(False))
            if url.path == "/board":
                card = (
                    '<div class="job-card"><a href="/job/1">Software Developer Intern</a>'
                    "<div>Organization: Acme</div><div>Location: Ottawa, ON</div>"
                    "<div>Mobility: Hybrid</div></div>"
                )
                return html(board(True, cards_html=card) if url.query else board(False))
            if url.path == "/job/1":
                return html(
                    f"<html><body><h1>Software Developer Intern</h1><table>"
                    f"<tr><th>Job ID</th><td>WD-1</td></tr>"
                    f"<tr><th>Job Description</th><td>Build Python and web services.</td></tr>"
                    f"</table>{self.apply_control}</body></html>"
                )
        if url.hostname == WD_HOST:
            if req.method == "POST":
                self.external_posts.append((url.path, req.post_data or ""))
            if self.captcha:
                return html(WD_CAPTCHA)
            has_cookie = "wd_session=ok" in req.headers.get("cookie", "")
            if self.require_signin and not (self.signed_in or has_cookie):
                return html(self.sign_in)
            if url.path == "/job/1":
                return html(WD_LANDING.replace("<body>", f"<body>{self.landing_extra}"))
            if url.path == "/apply-mode":
                return html(WD_APPLY_MODE)
            if url.path == "/step1":
                return form_step(WD_STEP1)
            if url.path == "/step2":
                self.step1_posts.append(req.post_data or "")
                return form_step(WD_STEP2.format(extra=self.step2_extra))
            if url.path == "/review":
                self.step2_posts.append(req.post_data or "")
                return form_step(self.review)
            if url.path == "/submitted":
                self.submitted.append(req.post_data or "")
                return html(f"<html><body>{self.after_submit}</body></html>")
        if url.hostname == "careers.test":
            return html(
                "<html><body><main><h1>Intern</h1><button "
                f"onclick=\"location.href='{WD_BASE}/job/1'\"><span>Apply now</span></button></main>"
                "</body></html>"
            )
        return route.fulfill(status=404, body="missing")


@pytest.fixture(scope="module")
def browser():
    with sync_api.sync_playwright() as p:
        try:
            chromium = p.chromium.launch(headless=True, args=["--host-resolver-rules=MAP * ~NOTFOUND"])
        except sync_api.Error as exc:
            pytest.skip(f"Chromium not installed: {exc}")
        yield chromium
        chromium.close()


@pytest.fixture(autouse=True)
def fast_polling(monkeypatch):
    """Same waits and conditions, polled more often; the fake pages load nothing after `load`."""
    fast_time = SimpleNamespace(monotonic=time.monotonic, sleep=lambda s: time.sleep(min(s, 0.02)))
    monkeypatch.setattr("adapters.browser_utils.time", fast_time)
    wait_for_load_state = sync_api.Page.wait_for_load_state

    def without_quiet_period(page, state="load", **kwargs) -> None:
        wait_for_load_state(page, "load" if state == "networkidle" else state, **kwargs)

    monkeypatch.setattr(sync_api.Page, "wait_for_load_state", without_quiet_period)


@contextmanager
def _make_bot(
    browser, tmp_path, portal_obj: WorkdayPortal, profile: dict, telegram: FakeTelegram, *, with_cv=True
):
    context = browser.new_context()
    try:
        context.route(
            re.compile(r"^https://(exp\.test|index\.test|careers\.test|acme\.wd3\.myworkdayjobs\.com)/.*"),
            portal_obj.handle,
        )

        tmp_path.mkdir(parents=True, exist_ok=True)
        resume = tmp_path / "resume.pdf"
        resume.write_bytes(b"%PDF-1.4 base")
        settings = CoopSettings(
            base_url="https://exp.test",
            dashboard_url="https://exp.test/dashboard",
            email="jdoe@uottawa.ca",
            index_username="jdoe@uottawa.ca",
            password="pw-123",
            auth_path=tmp_path / "auth.json",
            profile_path=tmp_path / "p.json",
            resume_candidates=(resume,),
            resume_path=resume,
            transcript_path=None,
            resume_doc_name="",
            transcript_doc_name="",
            cover_letter_doc_name="",
            selectors_path=tmp_path / "s.json",
            log_dir=tmp_path / "logs",
            applied_log_path=tmp_path / "applied.json",
            term="2027, Winter",
            faculty="Engineering",
            program="Computer Science",
            hide_applied=True,
            local_regex=re.compile(r"\bottawa\b", re.I),
            max_applications=5,
            min_delay=0,
            max_delay=0,
            seconds_between_applications=0,
            headless=True,
            llm_endpoint="",
            llm_model="",
            llm_answer_timeout=1,
        )
        cv_maker = None
        if with_cv:
            master = parse_master(
                {"name": "Jane", "projects": [{"name": "Bot", "bullets": ["Built Python bot"]}]}
            )
            cv_maker = CvMaker(
                master, None, tmp_path / "cvs", lambda html, path: path.write_bytes(b"%PDF") and 1
            )

        class HighFitLLM:
            name = "fake-fit"

            def query(self, system_prompt: str, user_input: str, timeout: float = 60) -> str:
                return '{"score": 88, "cs_related": true, "reasons": ["Python match"], "red_flags": []}'

        ticks = count(step=60)
        approver = TelegramApprover(
            TelegramNotifier(TOKEN, CHAT, post=telegram.post, get=telegram.get),
            timeout_min=5,
            clock=lambda: next(ticks),
        )
        bot = UOttawaCoopApplier(
            context,
            context.new_page(),
            settings,
            CoopSelectors(),
            profile,
            ScreeningAnswerer(FakeLLM(), "Python resume", profile),
            confirm=lambda _: False,
            interactive=False,
            cv_maker=cv_maker,
            approver=approver,
            fit_checker=FitChecker(HighFitLLM(), "Python resume", profile, min_fit=60),
        )
        bot.workday.probe_timeout_ms = 20
        bot.workday.nav_timeout_ms = 1000
        bot.workday.spa_settle_s = 0.3
        yield bot
    finally:
        context.close()


def test_workday_multipage_prefill_approve_submits_and_records(browser, tmp_path):
    wd = WorkdayPortal()
    telegram = FakeTelegram(answer="approve")
    profile = {"first_name": "Jane", "email": "jane@uottawa.ca", "work_authorized": True}
    with _make_bot(browser, tmp_path, wd, profile, telegram) as bot:
        res = bot.run(dry_run=False, max_applications=5, expand="no")[0]
        assert res.status is ApplicationStatus.SUBMITTED
        assert res.external_url == f"{WD_BASE}/job/1"
        assert res.entered_values["First Name"] == "Jane"
        assert res.entered_values["Email"] == "jane@uottawa.ca"
        assert res.entered_values["Resume"] == "cv.pdf"
        assert res.entered_values["Are you legally authorized to work in Canada?"] == "Yes"
        assert len(wd.submitted) == 1
        assert len(bot._load_applied()) == 1

        # Telegram received the summary with entered values, fit score, CV PDF, and screenshot.
        prompt_text = telegram.texts()[0]
        assert "Software Developer Intern @ Acme" in prompt_text
        assert "Fit: 88/100" in prompt_text
        assert "Entered values:" in prompt_text and "First Name: Jane" in prompt_text
        assert any(d == "cv.pdf" for d in telegram.documents)
        assert any(d.endswith(".png") and "pre-submit" in d for d in telegram.documents)


def test_workday_skip_and_timeout_never_submit(browser, tmp_path):
    profile = {"first_name": "Jane", "email": "jane@uottawa.ca", "work_authorized": True}

    wd_skip = WorkdayPortal()
    tg_skip = FakeTelegram(answer="skip")
    with _make_bot(browser, tmp_path / "skip", wd_skip, profile, tg_skip) as bot:
        res = bot.run(dry_run=False, max_applications=5, expand="no")[0]
        assert res.status is ApplicationStatus.SKIPPED_BY_USER
        assert wd_skip.submitted == []
        assert bot._load_applied() == set()

    wd_to = WorkdayPortal()
    tg_to = FakeTelegram(answer=None)
    with _make_bot(browser, tmp_path / "timeout", wd_to, profile, tg_to) as bot2:
        res2 = bot2.run(dry_run=False, max_applications=5, expand="no")[0]
        assert res2.status is ApplicationStatus.SKIPPED_TIMEOUT
        assert wd_to.submitted == []


def test_workday_signin_alerts_waits_for_continue_and_saves_profile(browser, tmp_path):
    wd = WorkdayPortal()
    wd.require_signin = True
    profile = {"first_name": "Jane", "email": "jane@uottawa.ca", "work_authorized": True}

    bot_ref: list[UOttawaCoopApplier] = []

    def simulate_user_signin(choice: str, text: str) -> None:
        if choice == "continue":
            # User signs in in the browser window before tapping Continue.
            wd.signed_in = True
            bot_ref[0].context.add_cookies(
                [{"name": "wd_session", "value": "ok", "domain": WD_HOST, "path": "/"}]
            )
            bot_ref[0].context.pages[-1].goto(f"{WD_BASE}/job/1")

    telegram = FakeTelegram(answer=["continue", "approve"], on_prompt=simulate_user_signin)
    with _make_bot(browser, tmp_path, wd, profile, telegram) as bot:
        bot_ref.append(bot)
        res = bot.run(dry_run=False, max_applications=5, expand="no")[0]
        assert res.status is ApplicationStatus.SUBMITTED
        assert any(
            "Sign in to Acme Workday in the browser window, then tap Continue" in t for t in telegram.texts()
        )
        saved = tmp_path / "browser_profiles" / WD_HOST / "storage_state.json"
        assert saved.is_file()
        data = json.loads(saved.read_text(encoding="utf-8"))
        assert any(c["name"] == "wd_session" for c in data["cookies"])
        assert len(wd.submitted) == 1


def test_workday_unknown_required_field_becomes_needs_you_with_alert(browser, tmp_path):
    wd = WorkdayPortal()
    wd.step2_extra = '<label for="gpa">Cumulative GPA</label><input id="gpa" name="gpa" required>'
    telegram = FakeTelegram(answer="approve")
    profile = {"first_name": "Jane", "email": "jane@uottawa.ca", "work_authorized": True}
    with _make_bot(browser, tmp_path, wd, profile, telegram) as bot:
        res = bot.run(dry_run=False, max_applications=5, expand="no")[0]
        assert res.status is ApplicationStatus.NEEDS_YOU
        assert "Cumulative GPA" in res.reason
        assert res.screenshot.endswith(".png")
        assert wd.submitted == []
        assert any("External application needs you" in t for t in telegram.texts())


def test_workday_captcha_stops_with_alert(browser, tmp_path):
    wd = WorkdayPortal()
    wd.captcha = True
    telegram = FakeTelegram(answer="approve")
    profile = {"first_name": "Jane", "email": "jane@uottawa.ca", "work_authorized": True}
    with _make_bot(browser, tmp_path, wd, profile, telegram) as bot:
        res = bot.run(dry_run=False, max_applications=5, expand="no")[0]
        assert res.status is ApplicationStatus.NEEDS_YOU
        assert "CAPTCHA" in res.reason
        assert res.screenshot.endswith(".png")
        assert wd.submitted == []
        assert any("CAPTCHA" in t for t in telegram.texts())


PROFILE = {"first_name": "Jane", "email": "jane@uottawa.ca", "work_authorized": True}
WD_EMAIL_ONLY = """<html><title>Welcome</title><body><h1>Acme Careers</h1>
  <form><label for="em">Email</label><input id="em" type="email" name="em">
  <button onclick="window.name='typed:' + em.value">Continue</button></form></body></html>"""


class PickApplyLLM(FakeLLM):
    def query(self, system_prompt: str, user_input: str, timeout: float = 30) -> str:
        if "visible clickable elements" in system_prompt:
            index = next(i["index"] for i in json.loads(user_input) if i["text"] == "Apply now")
            return json.dumps({"index": index})
        return super().query(system_prompt, user_input, timeout)


@pytest.mark.parametrize("signed_in", [True, False], ids=["open", "sign-in-wall"])
@pytest.mark.parametrize(
    "control",
    [
        f'<a href="{WD_BASE}/job/1" target="_blank"><span>Apply now</span></a>',
        '<a href="https://careers.test/job"><span>Apply now</span></a>',
        f'<div role="button" onclick="location.href=\'{WD_BASE}/job/1\'">Apply now</div>',
    ],
    ids=["popup", "employer-page", "fallback-click"],
)
def test_every_apply_route_to_workday_uses_the_workday_flow(browser, tmp_path, control, signed_in):
    wd = WorkdayPortal()
    wd.apply_control, wd.require_signin = control, not signed_in

    def sign_in(choice: str, text: str) -> None:
        if choice == "continue":
            wd.signed_in = True
            bot.context.pages[-1].goto(f"{WD_BASE}/job/1")

    telegram = FakeTelegram(answer=["approve"] if signed_in else ["continue", "approve"], on_prompt=sign_in)
    with _make_bot(browser, tmp_path, wd, PROFILE, telegram) as bot:
        bot.answerer = ScreeningAnswerer(PickApplyLLM(), "Python resume", PROFILE)
        res = bot.run(dry_run=False, max_applications=5, expand="no")[0]
        assert res.status is ApplicationStatus.SUBMITTED, res.reason
        assert res.approval.by.startswith("telegram:")
        assert len(wd.submitted) == 1


WD_PROGRESS_BAR = """<ol><li>Create Account/Sign In</li><li>My Information</li>
  <li>Application Questions</li><li>Review</li></ol>"""
WD_PASSWORD_ONLY = f"""<html><title>Acme</title><body>{WD_PROGRESS_BAR}<form>
  <label for="em">Email</label><input id="em" type="email"><input type="password">
  <button type="button">Save and Continue</button></form></body></html>"""
WD_SIGN_IN_BUTTON_ONLY = f"""<html><title>Acme</title><body>{WD_PROGRESS_BAR}<form>
  <label for="fn">First Name</label><input id="fn"><label for="em">Email</label><input id="em" type="email">
  <button type="button" data-automation-id="createAccountSubmitButton">Create Account</button>
  <button type="button">Continue</button></form></body></html>"""


WD_SIGN_IN_EMAIL_SUBMIT = f"""<html><title>Acme</title><body><p>Sign in to apply</p>
  <form method="post" action="{WD_BASE}/submitted">
    <label for="em">Email</label><input id="em" name="em" type="email">
    <button type="submit">Submit</button></form></body></html>"""
WD_SIGN_IN_EMAIL_SAVE_CONT = f"""<html><title>Acme</title><body><p>Sign in to apply</p>
  <form method="post" action="{WD_BASE}/submitted">
    <label for="em">Email</label><input id="em" name="em" type="email">
    <button type="submit">Save and Continue</button></form></body></html>"""
WD_CREATE_ACCOUNT_TO_APPLY = f"""<html><title>Acme</title><body><p>Create an account to apply</p>
  <form method="post" action="{WD_BASE}/submitted">
    <label for="em">Email</label><input id="em" name="em" type="email">
    <label for="fn">First Name</label><input id="fn" name="fn">
    <button type="submit">Next</button></form></body></html>"""
WD_CREATE_ACCOUNT_BUTTON = f"""<html><title>Acme</title><body><p>Create Account</p>
  <form method="post" action="{WD_BASE}/submitted">
    <label for="em">Email</label><input id="em" name="em" type="email">
    <label for="fn">First Name</label><input id="fn" name="fn">
    <button type="submit">Create Account</button></form></body></html>"""
WD_SIGN_IN_GOOGLE_WITH_HEADER = """<html><title>Acme</title><body>
  <header><input type="search" name="q" placeholder="Search jobs">
    <select name="language" aria-label="Language"><option>English</option></select></header>
  <main><a href="#google">Sign in with Google</a></main></body></html>"""
WD_H1_BRAND_H2_CREATE = f"""<html><title>Acme</title><body>
  <h1>Acme Careers</h1><h2>Create Account</h2>
  <form method="post" action="{WD_BASE}/step2">
    <label for="em">Email</label><input id="em" name="em" type="email">
    <label for="fn">First Name</label><input id="fn" name="fn">
    <button type="submit">Next</button></form></body></html>"""
WD_PROGRESS_H2_CREATE_SIGNIN = f"""<html><title>Acme</title><body>{WD_PROGRESS_BAR}
  <h2>Create Account/Sign In</h2>
  <form method="post" action="{WD_BASE}/step2">
    <label for="em">Email</label><input id="em" name="em" type="email">
    <label for="fn">First Name</label><input id="fn" name="fn">
    <button type="submit">Next</button></form></body></html>"""
WD_H3_CREATE_CONTINUE = f"""<html><title>Acme</title><body><h3>Create Account</h3>
  <form method="post" action="{WD_BASE}/step2">
    <label for="em">Email</label><input id="em" name="em" type="email">
    <label for="fn">First Name</label><input id="fn" name="fn">
    <button type="submit">Continue</button></form></body></html>"""
WD_P_CREATE_NEXT = f"""<html><title>Acme</title><body><p>Create Account</p>
  <form method="post" action="{WD_BASE}/step2">
    <label for="em">Email</label><input id="em" name="em" type="email">
    <label for="fn">First Name</label><input id="fn" name="fn">
    <button type="submit">Next</button></form></body></html>"""
WD_P_PLEASE_SIGNIN_SAVE = f"""<html><title>Acme</title><body><p>Please sign in</p>
  <form method="post" action="{WD_BASE}/step2">
    <label for="em">Email</label><input id="em" name="em" type="email">
    <button type="submit">Save and Continue</button></form></body></html>"""
WD_MUST_SIGNIN_NEXT = f"""<html><title>Acme</title><body><p>You must sign in before applying</p>
  <form method="post" action="{WD_BASE}/step2">
    <label for="em">Email</label><input id="em" name="em" type="email">
    <label for="fn">First Name</label><input id="fn" name="fn">
    <button type="submit">Next</button></form></body></html>"""
WD_H1_BRAND_H2_SIGNIN_SUBMIT = f"""<html><title>Acme</title><body>
  <h1>Acme Careers</h1><h2>Sign In</h2>
  <form method="post" action="{WD_BASE}/submitted">
    <label for="em">Email</label><input id="em" name="em" type="email">
    <button type="submit">Submit</button></form></body></html>"""
WD_P_SIGNIN_SUBMIT = f"""<html><title>Acme</title><body><p>Sign in</p>
  <form method="post" action="{WD_BASE}/submitted">
    <label for="em">Email</label><input id="em" name="em" type="email">
    <button type="submit">Submit</button></form></body></html>"""
WD_REGISTER_BUTTON = f"""<html><title>Acme</title><body><p>Create account</p>
  <form method="post" action="{WD_BASE}/step2">
    <label for="em">Email</label><input id="em" name="em" type="email">
    <label for="fn">First Name</label><input id="fn" name="fn">
    <button type="submit">Register</button></form></body></html>"""
WD_REMEMBER_ME_SIGNIN = """<html><title>Acme</title><body>
  <label><input type="checkbox" name="rem"> Remember me</label>
  <a href="#login">Sign in</a></body></html>"""
WD_CREATE_YOUR_ACCOUNT_BANNER = f"""<html><title>Acme</title><body>
  <h1>Create Your Account</h1><p>Already have an account? <a href="#in">Sign In</a></p>
  <form method="post" action="{WD_BASE}/step2">
    <label for="em">Email</label><input id="em" name="em" type="email">
    <label for="fn">First Name</label><input id="fn" name="fn">
    <button type="submit">Next</button></form></body></html>"""
WD_CREATE_YOUR_ACCOUNT_NO_BANNER = f"""<html><title>Acme</title><body>
  <h2>Create your candidate account</h2>
  <form method="post" action="{WD_BASE}/step2">
    <label for="em">Email</label><input id="em" name="em" type="email">
    <label for="fn">First Name</label><input id="fn" name="fn">
    <button type="submit">Continue</button></form></body></html>"""
WD_H4_CREATE_SIGNIN = f"""<html><title>Acme</title><body>
  <h4>Create Account/Sign In</h4>
  <form method="post" action="{WD_BASE}/step2">
    <label for="em">Email</label><input id="em" name="em" type="email">
    <label for="fn">First Name</label><input id="fn" name="fn">
    <button type="submit">Next</button></form></body></html>"""


@pytest.mark.parametrize(
    "page",
    [
        WD_SIGN_IN,
        WD_EMAIL_ONLY,
        WD_EMAIL_ONLY.replace("<body>", f"<body>{WD_PROGRESS_BAR}"),
        WD_PASSWORD_ONLY,
        WD_SIGN_IN_BUTTON_ONLY,
        WD_SIGN_IN_EMAIL_SUBMIT,
        WD_SIGN_IN_EMAIL_SAVE_CONT,
        WD_CREATE_ACCOUNT_TO_APPLY,
        WD_CREATE_ACCOUNT_BUTTON,
        WD_SIGN_IN_GOOGLE_WITH_HEADER,
        WD_H1_BRAND_H2_CREATE,
        WD_PROGRESS_H2_CREATE_SIGNIN,
        WD_H3_CREATE_CONTINUE,
        WD_P_CREATE_NEXT,
        WD_P_PLEASE_SIGNIN_SAVE,
        WD_MUST_SIGNIN_NEXT,
        WD_H1_BRAND_H2_SIGNIN_SUBMIT,
        WD_P_SIGNIN_SUBMIT,
        WD_REGISTER_BUTTON,
        WD_REMEMBER_ME_SIGNIN,
        WD_CREATE_YOUR_ACCOUNT_BANNER,
        WD_CREATE_YOUR_ACCOUNT_NO_BANNER,
        WD_H4_CREATE_SIGNIN,
    ],
    ids=[
        "password",
        "email-only",
        "email-only-progress-bar",
        "password-only",
        "sign-in-button-only",
        "email-submit",
        "email-save-and-continue",
        "create-account-to-apply",
        "create-account-button",
        "sign-in-with-google-header-chrome",
        "h1-brand-h2-create",
        "progress-h2-create-signin",
        "h3-create-continue",
        "p-create-next",
        "p-please-signin-save",
        "must-signin-next",
        "h1-brand-h2-signin-submit",
        "p-signin-submit",
        "register-button",
        "remember-me-signin",
        "create-your-account-banner",
        "create-your-account-no-banner",
        "h4-create-signin",
    ],
)
def test_workday_sign_in_is_never_filled_and_auto_policy_never_prompts(browser, tmp_path, page):
    wd = WorkdayPortal()
    wd.require_signin, wd.sign_in = True, page
    with _make_bot(browser, tmp_path, wd, PROFILE, FakeTelegram()) as bot:
        bot.approver = auto_approve
        bot.confirm = lambda _: pytest.fail("the auto policy must never prompt")
        values: list[str] = []
        capture = bot.workday.capture_failure

        def spy(page_, label: str) -> str:
            values.extend(
                page_.locator('input:not([type="checkbox"])').evaluate_all("els => els.map(e => e.value)")
            )
            values.append(page_.evaluate("window.name"))
            return capture(page_, label)

        bot.workday.capture_failure = spy
        res = bot.run(dry_run=False, max_applications=5, expand="no")[0]
        assert res.status is ApplicationStatus.NEEDS_YOU, res.reason
        assert "sign-in" in res.reason
        assert values and not any(values)
        assert res.entered_values == {} and wd.external_posts == [] and wd.submitted == []


PASSIVE_RECAPTCHA = """<div class="grecaptcha-badge" style="width:256px;height:60px"></div>
  <div class="g-recaptcha" data-size="invisible" style="width:256px;height:60px"></div>
  <button type="button" class="g-recaptcha">Help</button>
  <div style="visibility:hidden"><iframe title="recaptcha challenge expires in two minutes"
    src="https://www.google.com/recaptcha/api2/bframe?k=x"></iframe></div>
  <iframe title="reCAPTCHA" src="https://www.google.com/recaptcha/api2/anchor?size=invisible"></iframe>
  <footer>This site is protected by reCAPTCHA and the Google Privacy Policy applies.</footer>"""


@pytest.mark.parametrize(
    "banner",
    [WD_PROGRESS_BAR, PASSIVE_RECAPTCHA],
    ids=["progress-bar", "recaptcha"],
)
def test_workday_harmless_page_text_never_stops_any_form_step(browser, tmp_path, banner):
    wd = WorkdayPortal()
    wd.step_banner = banner
    telegram = FakeTelegram(answer="approve")
    with _make_bot(browser, tmp_path, wd, PROFILE, telegram) as bot:
        res = bot.run(dry_run=False, max_applications=5, expand="no")[0]
        assert res.status is ApplicationStatus.SUBMITTED, res.reason
        assert res.approval.by.startswith("telegram:")
        assert len(wd.step1_posts) == len(wd.step2_posts) == len(wd.submitted) == 1
        assert not any("Sign in to" in t for t in telegram.texts())


@pytest.mark.parametrize(
    "landing_extra",
    [
        '<div class="top-nav"><button type="button">Sign In</button></div>',
        '<section><h2>Join our talent community</h2><button type="button">Create Account</button></section>',
        "<p>Our enterprise customers log in with SAML and manage large fleets of services.</p>",
    ],
    ids=["div-header-signin", "talent-community-create-account", "description-log-in-with"],
)
def test_workday_long_landing_page_with_incidental_auth_copy_still_applies(browser, tmp_path, landing_extra):
    filler = "<p>" + ("Build reliable distributed systems in Python and cloud services. " * 25) + "</p>"
    wd = WorkdayPortal()
    wd.landing_extra = landing_extra + filler
    with _make_bot(browser, tmp_path, wd, PROFILE, FakeTelegram()) as bot:
        res = bot.run(dry_run=True, max_applications=5, expand="no")[0]
        assert res.status is ApplicationStatus.DRY_RUN, res.reason


def test_workday_progress_bar_on_a_step_with_only_next_continues(browser, tmp_path):
    wd = WorkdayPortal()
    wd.step_banner = WD_PROGRESS_BAR
    wd.review = """<html><title>Almost done</title><body>
      <button type="button" onclick="this.textContent = 'Submit'">Continue</button></body></html>"""
    with _make_bot(browser, tmp_path, wd, PROFILE, FakeTelegram()) as bot:
        res = bot.run(dry_run=True, max_applications=5, expand="no")[0]
        assert res.status is ApplicationStatus.DRY_RUN, res.reason
        assert wd.submitted == []


@pytest.mark.parametrize(
    "challenge",
    [
        "<p>Please verify you are human</p>",
        '<div class="g-recaptcha" style="width:304px;height:78px"></div>',
        '<iframe title="reCAPTCHA" src="https://www.google.com/recaptcha/api2/anchor?size=normal"></iframe>',
        '<iframe src="https://www.google.com/recaptcha/api2/bframe?k=x"></iframe>',
        '<iframe title="recaptcha challenge expires in two minutes" src="about:blank"></iframe>',
        '<iframe src="https://newassets.hcaptcha.com/captcha/v1/x"></iframe>',
        '<div class="h-captcha" style="width:304px;height:78px"></div>',
        '<iframe src="https://challenges.cloudflare.com/turnstile/x"></iframe>',
        '<div class="cf-turnstile" style="width:304px;height:78px"></div>',
    ],
    ids=[
        "text", "recaptcha", "recaptcha-checkbox-iframe", "recaptcha-bframe", "recaptcha-title",
        "hcaptcha-iframe", "hcaptcha", "cloudflare-iframe", "turnstile",
    ],
)  # fmt: skip
def test_workday_real_captcha_on_a_form_step_stops_before_filling(browser, tmp_path, challenge):
    wd = WorkdayPortal()
    wd.step_banner = f"{challenge}<footer>Protected by reCAPTCHA</footer>"
    telegram = FakeTelegram(answer="approve")
    with _make_bot(browser, tmp_path, wd, PROFILE, telegram) as bot:
        res = bot.run(dry_run=False, max_applications=5, expand="no")[0]
        assert res.status is ApplicationStatus.NEEDS_YOU, res.reason
        assert "CAPTCHA" in res.reason
        assert res.entered_values == {} and wd.step1_posts == wd.submitted == []
        assert any("CAPTCHA" in t for t in telegram.texts())


def test_workday_never_submits_with_auto_policy_or_yes_flag(browser, tmp_path):
    wd = WorkdayPortal()
    with _make_bot(browser, tmp_path, wd, PROFILE, FakeTelegram()) as bot:
        bot.approver = auto_approve
        res = bot.run(dry_run=False, max_applications=5, expand="no", auto_confirm=True)[0]
        assert res.status is ApplicationStatus.NEEDS_YOU
        assert "explicit Approve" in res.reason

        bot.approver = None  # terminal: --yes doesn't replace the prompt, and the answer here is no
        res = bot.run(dry_run=False, max_applications=5, expand="no", auto_confirm=True)[0]
        assert res.status is ApplicationStatus.SKIPPED_BY_USER
        assert wd.submitted == [] and bot._load_applied() == set()


def test_workday_dry_run_stops_at_nested_submit_despite_hidden_decoys(browser, tmp_path):
    wd = WorkdayPortal()
    wd.step2_extra = "<button hidden><span>Next</span></button>"
    wd.review = (
        f'<html><title>Review</title><body><form method="post" action="{WD_BASE}/submitted">'
        "<button hidden><span>Next</span></button><button hidden><span>Submit</span></button>"
        "<button><span>Submit</span></button></form></body></html>"
    )
    with _make_bot(browser, tmp_path, wd, PROFILE, FakeTelegram()) as bot:
        res = bot.run(dry_run=True, max_applications=5, expand="no")[0]
        assert res.status is ApplicationStatus.DRY_RUN, res.reason
        assert "stopped before Submit" in res.reason
        assert wd.submitted == []


def test_workday_form_still_open_after_submit_is_error_and_not_recorded(browser, tmp_path):
    wd = WorkdayPortal()
    wd.after_submit = "<p>Thank you for your interest</p><p>Error</p><button><span>Submit</span></button>"
    with _make_bot(browser, tmp_path, wd, PROFILE, FakeTelegram(answer="approve")) as bot:
        res = bot.run(dry_run=False, max_applications=5, expand="no")[0]
        assert res.status is ApplicationStatus.ERROR
        assert "form still open" in res.reason
        assert bot._load_applied() == set()


def test_workday_uploads_tailored_cover_letter(browser, tmp_path):
    wd = WorkdayPortal()
    wd.step2_extra = '<label for="cl">Cover Letter</label><input id="cl" name="cl" type="file">'
    letter = tmp_path / "letter.pdf"
    letter.write_bytes(b"%PDF")
    with _make_bot(browser, tmp_path, wd, PROFILE, FakeTelegram()) as bot:

        def make_cv(posting, result) -> None:
            result.cover_letter_path = str(letter)

        bot._make_cv = make_cv
        res = bot.run(dry_run=True, max_applications=5, expand="no")[0]
        assert res.status is ApplicationStatus.DRY_RUN, res.reason
        assert "letter.pdf" in res.entered_values.values()


@pytest.mark.parametrize("auto_id", ["bottom-navigation-next-button", "pageFooterNextButton"])
@pytest.mark.parametrize("label", ["Submit", "Soumettre"])
def test_workday_shared_next_id_submit_button_never_bypasses_approval(browser, tmp_path, auto_id, label):
    review_html = (
        f'<html><title>Review</title><body><form method="post" action="{WD_BASE}/submitted">'
        f'<button data-automation-id="{auto_id}" type="submit">{label}</button>'
        "</form></body></html>"
    )

    # Dry run, auto policy, phone Skip, and terminal No must all produce 0 submits.
    for mode in ("dry", "auto", "phone_skip", "terminal_no"):
        wd = WorkdayPortal()
        wd.review = review_html
        tg = FakeTelegram(answer="skip")
        with _make_bot(browser, tmp_path / f"{auto_id}-{label}-{mode}", wd, PROFILE, tg) as bot:
            if mode == "auto":
                bot.approver = auto_approve
            elif mode == "terminal_no":
                bot.approver = None
                bot.confirm = lambda _: False
            res = bot.run(dry_run=(mode == "dry"), max_applications=5, expand="no")[0]
            assert wd.submitted == [], f"{mode} submitted with {auto_id}/{label}: {res.status} {res.reason}"
            if mode == "dry":
                assert res.status is ApplicationStatus.DRY_RUN
            elif mode == "auto":
                assert res.status is ApplicationStatus.NEEDS_YOU
            else:
                assert res.status is ApplicationStatus.SKIPPED_BY_USER


def test_workday_legal_questions_never_call_llm_and_checkboxes_do_not_contradict(browser, tmp_path):
    class FailOnLegalLLM(FakeLLM):
        def query(self, system_prompt: str, user_input: str, timeout: float = 30) -> str:
            if "UNSURE" in system_prompt:
                raise AssertionError(f"LLM must never answer legal/EEO radios: {user_input}")
            return super().query(system_prompt, user_input, timeout)

    wd = WorkdayPortal()
    wd.step2_extra = (
        "<fieldset><legend>Are you Hispanic or Latino?</legend>"
        '<label><input type="radio" name="hisp" value="y" required> Yes</label>'
        '<label><input type="radio" name="hisp" value="n" required> No</label></fieldset>'
    )
    with _make_bot(browser, tmp_path / "eeo", wd, PROFILE, FakeTelegram(answer="approve")) as bot:
        bot.answerer = ScreeningAnswerer(FailOnLegalLLM(), "Python resume", PROFILE)
        res = bot.run(dry_run=True, max_applications=5, expand="no")[0]
        assert res.status is ApplicationStatus.NEEDS_YOU
        assert "Hispanic" in res.reason
        assert wd.submitted == []

    # Contradictory disability checkboxes with disability_status=True must only tick Yes, never No,
    # even when the No checkbox has value="yes".
    wd2 = WorkdayPortal()
    wd2.step2_extra = (
        '<label><input type="checkbox" name="d1" value="d1"> Yes, I have a disability</label>'
        '<label><input type="checkbox" name="d2" value="yes"> No, I do not have a disability</label>'
    )
    profile_dis = {**PROFILE, "disability_status": True}
    with _make_bot(browser, tmp_path / "checkbox", wd2, profile_dis, FakeTelegram(answer="approve")) as bot2:
        res2 = bot2.run(dry_run=True, max_applications=5, expand="no")[0]
        assert res2.status is ApplicationStatus.DRY_RUN, res2.reason
        assert wd2.step2_posts and "d1=d1" in wd2.step2_posts[0]
        assert "d2=" not in wd2.step2_posts[0]

    # Radio inputs without explicit value attributes share DOM value="on"; must pick by (value, label).
    wd3 = WorkdayPortal()
    wd3.step2_extra = (
        "<fieldset><legend>Will you require visa sponsorship?</legend>"
        '<label><input type="radio" name="spon" required> Yes</label>'
        '<label><input type="radio" name="spon" required> No</label></fieldset>'
    )
    profile_spon = {**PROFILE, "requires_sponsorship": False}
    with _make_bot(
        browser, tmp_path / "dup-radio", wd3, profile_spon, FakeTelegram(answer="approve")
    ) as bot3:
        checked_label: list[str] = []
        orig_click = bot3.workday._click_next_atomically

        def spy_click(page_, button):
            lbl = page_.evaluate(
                """() => {
                  const r = document.querySelector('input[name="spon"]:checked');
                  return r && r.closest('label') ? r.closest('label').innerText.trim() : '';
                }"""
            )
            if lbl:
                checked_label.append(lbl)
            return orig_click(page_, button)

        bot3.workday._click_next_atomically = spy_click
        res3 = bot3.run(dry_run=True, max_applications=5, expand="no")[0]
        assert res3.status is ApplicationStatus.DRY_RUN, res3.reason
        assert res3.entered_values["Will you require visa sponsorship?"] == "No"
        assert checked_label == ["No"]


def test_workday_slow_spa_relabel_to_submit_never_bypasses_approval(browser, tmp_path):
    """A Next button disabled during a 4s SPA save and relabelled to Submit must stop at approval."""
    spa_page = f"""<html><title>Application Questions</title><body>
      <form id="f" method="post" action="{WD_BASE}/submitted">
        <label for="q1">Why do you want this software developer internship? (100 words)</label>
        <textarea id="q1" name="q1" required></textarea>
        <button id="nav" data-automation-id="pageFooterNextButton" type="button">Save and Continue</button>
      </form>
      <script>
        const btn = document.getElementById('nav');
        let stage = 0;
        btn.addEventListener('click', () => {{
          if (stage === 0) {{
            stage = 1;
            btn.disabled = true;
            setTimeout(() => {{
              btn.textContent = 'Submit';
              btn.type = 'submit';
              btn.disabled = false;
            }}, 4000);
          }}
        }});
      </script></body></html>"""

    for mode in ("dry", "phone_skip"):
        wd = WorkdayPortal()
        orig_handle = wd.handle

        def custom_handle(route, *, _orig=orig_handle):
            if urlparse(route.request.url).path == "/step2":
                return route.fulfill(body=spa_page, content_type="text/html")
            return _orig(route)

        wd.handle = custom_handle
        with _make_bot(browser, tmp_path / mode, wd, PROFILE, FakeTelegram(answer="skip")) as bot:
            res = bot.run(dry_run=(mode == "dry"), max_applications=5, expand="no")[0]
            assert wd.submitted == [], f"{mode} submitted on delayed SPA relabel: {res.status} {res.reason}"
            expected = ApplicationStatus.DRY_RUN if mode == "dry" else ApplicationStatus.SKIPPED_BY_USER
            assert res.status is expected, res.reason


def test_workday_multiline_model_answer_in_text_input_never_submits(browser, tmp_path):
    """A newline in an LLM answer for a single-line <input type=text> must not press Enter and submit."""

    class MultilineLLM(FakeLLM):
        def query(self, system_prompt: str, user_input: str, timeout: float = 30) -> str:
            if "UNSURE" in system_prompt:
                return "1"
            return "First paragraph about Python.\n\nSecond paragraph about systems."

    wd = WorkdayPortal()
    wd.review = (
        f'<html><title>Review</title><body><form method="post" action="{WD_BASE}/submitted">'
        '<label for="q_text">Describe a relevant software engineering project you built recently?</label>'
        '<input id="q_text" type="text" name="q_text" required>'
        '<button data-automation-id="bottom-navigation-submit-button" type="submit">Submit</button>'
        "</form></body></html>"
    )
    with _make_bot(browser, tmp_path, wd, PROFILE, FakeTelegram(answer="skip")) as bot:
        bot.answerer = ScreeningAnswerer(MultilineLLM(), "Python resume", PROFILE)
        res = bot.run(dry_run=True, max_applications=5, expand="no")[0]
        assert res.status is ApplicationStatus.DRY_RUN, res.reason
        assert wd.submitted == []


def test_workday_final_apply_button_after_form_steps_never_submits(browser, tmp_path):
    """After form steps start, a final button labelled Apply must never be clicked as a landing button."""
    for dry in (True, False):
        wd = WorkdayPortal()
        wd.review = (
            f'<html><title>Review</title><body><form method="post" action="{WD_BASE}/submitted">'
            '<button type="submit">Apply</button></form></body></html>'
        )
        with _make_bot(browser, tmp_path / str(dry), wd, PROFILE, FakeTelegram(answer="skip")) as bot:
            res = bot.run(dry_run=dry, max_applications=5, expand="no")[0]
            assert wd.submitted == [], f"dry={dry} submitted on final Apply button: {res.status} {res.reason}"
            assert res.status is ApplicationStatus.ERROR


def test_workday_corrupt_saved_profile_does_not_abort_run(browser, tmp_path):
    wd = WorkdayPortal()
    profile_file = tmp_path / "browser_profiles" / WD_HOST / "storage_state.json"
    profile_file.parent.mkdir(parents=True, exist_ok=True)
    profile_file.write_text("[]", encoding="utf-8")
    with _make_bot(browser, tmp_path, wd, PROFILE, FakeTelegram()) as bot:
        res = bot.run(dry_run=True, max_applications=5, expand="no")[0]
        assert res.status is ApplicationStatus.DRY_RUN, res.reason


@pytest.mark.skip(reason="Needs a live employer Workday tenant to verify real Workday widget DOM selectors")
def test_live_workday_tenant_dom_selectors():
    raise NotImplementedError
