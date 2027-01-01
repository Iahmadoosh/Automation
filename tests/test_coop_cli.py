import argparse
import json
import os
import time
from types import SimpleNamespace

import pytest

import coop
from adapters.uottawa_coop import ApplicationResult, ApplicationStatus
from core.errors import LayoutChangedError, SessionExpiredError
from core.notify import TelegramNotifier
from tests.fake_telegram import CHAT, TOKEN, FakeTelegram


def test_unattended_defaults_to_phone_approval():
    args = coop._parse_args(["run", "--unattended", "--live", "--expand", "no"])
    assert args.approve == "phone"
    assert coop._parse_args(["run", "--live"]).approve == "terminal"


@pytest.mark.parametrize(
    "argv",
    [
        ["run", "--unattended"],  # --expand ask would prompt
        ["run", "--unattended", "--expand", "yes", "--approve", "terminal"],
    ],
)
def test_unattended_rejects_anything_that_would_prompt(argv):
    with pytest.raises(SystemExit) as exit_:
        coop._parse_args(argv)
    assert exit_.value.code == 2


@pytest.mark.parametrize(
    "argv",
    [
        ["run", "--live", "--approve", "auto"],
        ["run", "--live", "--yes"],
        ["run", "--unattended", "--live", "--approve", "auto", "--expand", "no"],
        ["run", "--unattended", "--live", "--yes", "--expand", "no"],
        ["run", "--approve", "auto"],
    ],
)
def test_automatic_submission_flags_exit_with_a_clear_message(argv, monkeypatch, capsys):
    monkeypatch.setattr(coop, "load_coop_settings", lambda: pytest.fail("nothing may start"))
    with pytest.raises(SystemExit) as exit_:
        coop.main(argv)
    assert exit_.value.code == 2
    error = capsys.readouterr().err
    assert "automatic submission is disabled" in error
    assert "terminal" in error and "--approve phone" in error


def test_short_reason_drops_tokens_passwords_and_evidence_paths():
    exc = LayoutChangedError(
        "Login page https://login.microsoftonline.com/x/oauth2?code=SECRET&state=1 kept pw-123 "
        "Evidence: C:/logs/error-x.png\nsecond line with <html>"
    )
    text = coop._short_reason(exc, "pw-123")
    assert text == "Login page https://login.microsoftonline.com/x/oauth2 kept ***"
    assert coop._evidence(exc) == "C:/logs/error-x.png"


def test_approval_timeout_from_env(monkeypatch):
    monkeypatch.setenv("APPROVAL_TIMEOUT_MIN", "")
    assert coop._approval_timeout_min() == 30
    monkeypatch.setenv("APPROVAL_TIMEOUT_MIN", "abc")
    with pytest.raises(coop.ConfigError):
        coop._approval_timeout_min()


def test_phone_approval_needs_telegram():
    with pytest.raises(coop.ConfigError, match="TELEGRAM_BOT_TOKEN"):
        coop._make_approver("phone", None)
    assert coop._make_approver("terminal", None) is None


def test_auto_approver_is_a_configuration_error():
    with pytest.raises(coop.ConfigError, match="automatic submission is disabled"):
        coop._make_approver("auto", None)


def test_min_fit_cli_override_and_bounds():
    assert coop._parse_args(["run", "--min-fit", "75"]).min_fit == 75
    assert coop._parse_args(["run"]).min_fit is None
    with pytest.raises(SystemExit) as exit_:
        coop._parse_args(["run", "--min-fit", "150"])
    assert exit_.value.code == 2


class FakeBot:
    """Stands in for UOttawaCoopApplier in coop._run: processes some listings, then fails."""

    def __init__(self, done: int, error: Exception | None) -> None:
        self.done, self.error = done, error
        self.results: list[ApplicationResult] = []
        self.context = SimpleNamespace(pages=[object()])

    def run(self, **_: object) -> list[ApplicationResult]:
        self.results = []
        for n in range(self.done):
            self.results.append(
                ApplicationResult("Ottawa", f"J-{n}", "Dev", "Acme", "Ottawa", ApplicationStatus.DRY_RUN)
            )
        if self.error:
            raise self.error
        return self.results

    def save_session(self) -> None:
        pass

    def capture_failure(self, page: object, label: str) -> str:
        return ""


def _run(tmp_path, bot: FakeBot) -> int:
    settings = SimpleNamespace(log_dir=tmp_path, password="pw", max_applications=5)
    args = argparse.Namespace(max=None, yes=False, expand="no")
    return coop._run(bot, args, settings, "dry", None)


@pytest.mark.parametrize(
    "error, code",
    [(SessionExpiredError("expired"), 3), (LayoutChangedError("moved"), 4)],
)
def test_failed_run_still_reports_listings_done_so_far(tmp_path, error, code):
    assert _run(tmp_path, FakeBot(2, error)) == code
    [report] = tmp_path.glob("run-dry-*.json")
    assert [r["job_id"] for r in json.loads(report.read_text(encoding="utf-8"))] == ["J-0", "J-1"]


def test_crash_after_one_listing_reports_it_and_reraises(tmp_path):
    with pytest.raises(RuntimeError):
        _run(tmp_path, FakeBot(1, RuntimeError("boom")))
    [report] = tmp_path.glob("run-dry-*.json")
    assert len(json.loads(report.read_text(encoding="utf-8"))) == 1


def test_failure_before_any_listing_writes_no_report(tmp_path):
    assert _run(tmp_path, FakeBot(0, SessionExpiredError("expired"))) == 3
    (tmp_path / "run.lock").write_text("held", encoding="utf-8")
    assert _run(tmp_path, FakeBot(3, None)) == 6  # locked: never started
    assert not list(tmp_path.glob("run-*.json"))


def test_finished_run_reports_once_even_when_empty(tmp_path):
    assert _run(tmp_path, FakeBot(0, None)) == 0
    assert len(list(tmp_path.glob("run-dry-*.json"))) == 1


def test_run_keeps_its_lock_fresh_and_flags_unconfirmed_submits(tmp_path):
    seen: list[float] = []

    class ProgressBot(FakeBot):
        def run(self, **_: object) -> list[ApplicationResult]:
            lock = tmp_path / "run.lock"
            os.utime(lock, (0, 0))  # as if the run had been going for hours
            self.on_progress()
            seen.append(lock.stat().st_mtime)
            self.results = [
                ApplicationResult(
                    "Ottawa", "J-1", "Dev", "Acme", "Ottawa", ApplicationStatus.SUBMIT_UNCONFIRMED
                )
            ]
            return self.results

    telegram = FakeTelegram()
    settings = SimpleNamespace(log_dir=tmp_path, password="pw", max_applications=5)
    args = argparse.Namespace(max=None, yes=False, expand="no")
    notifier = TelegramNotifier(TOKEN, CHAT, post=telegram.post, get=telegram.get)
    assert coop._run(ProgressBot(0, None), args, settings, "live", notifier) == 0
    assert seen[0] > time.time() - 60
    assert "Submitted but not confirmed, check these on the portal:\n- Dev @ Acme" in telegram.texts()[-1]


def test_keyboard_interrupt_releases_lock_writes_report_and_no_traceback(tmp_path, capsys):
    code = _run(tmp_path, FakeBot(2, KeyboardInterrupt()))
    out = capsys.readouterr().out
    assert code == 130
    assert not (tmp_path / "run.lock").exists()
    [report] = tmp_path.glob("run-dry-*.json")
    assert [r["job_id"] for r in json.loads(report.read_text(encoding="utf-8"))] == ["J-0", "J-1"]
    assert "Run stopped by you. Progress so far is saved." in out
    assert "Traceback" not in out


def test_browser_close_error_after_interrupt_is_one_line_with_no_traceback(tmp_path, monkeypatch, capsys):
    from contextlib import contextmanager

    from playwright.sync_api import Error as PlaywrightError

    class BrokenBrowser:
        def new_context(self, **_: object):
            return SimpleNamespace(new_page=lambda: object(), pages=[])

        def close(self) -> None:
            raise PlaywrightError("Connection closed while reading from the driver\nextra details")

    @contextmanager
    def fake_playwright():
        yield SimpleNamespace(chromium=SimpleNamespace(launch=lambda **_: BrokenBrowser()))

    settings = SimpleNamespace(
        selectors_path=tmp_path / "s.json",
        profile_path=tmp_path / "p.json",
        auth_path=tmp_path / "auth.json",
        log_dir=tmp_path,
        resume_candidates=(),
        llm_endpoint="",
        llm_model="",
        llm_answer_timeout=1,
        min_fit=60,
        allow_companies=(),
        block_companies=(),
        block_keywords=None,
        skip_keywords=None,
        headless=True,
        max_applications=5,
        password="",
        approval_timeout_min=30.0,
    )
    monkeypatch.setattr(coop, "load_coop_settings", lambda: settings)
    monkeypatch.setattr(coop, "load_notifier", lambda: None)
    monkeypatch.setattr(coop, "load_selectors", lambda _: object())
    monkeypatch.setattr(coop, "load_profile", lambda _: {})
    monkeypatch.setattr(coop, "load_resume", lambda _: SimpleNamespace(for_prompt=lambda: ""))
    monkeypatch.setattr(coop, "sync_playwright", fake_playwright)
    monkeypatch.setattr(coop, "UOttawaCoopApplier", lambda *a, **k: FakeBot(1, KeyboardInterrupt()))

    code = coop.main(["run", "--expand", "no"])
    out = capsys.readouterr().out
    assert code == 130
    assert not (tmp_path / "run.lock").exists()
    [report] = tmp_path.glob("run-dry-*.json")
    assert len(json.loads(report.read_text(encoding="utf-8"))) == 1
    assert "Run stopped by you. Progress so far is saved." in out
    assert "Browser close failed: Connection closed while reading from the driver" in out
    assert "extra details" not in out and "Traceback" not in out
