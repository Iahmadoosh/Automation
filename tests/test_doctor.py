from pathlib import Path

import pytest
import requests

import doctor
from core.config import CvSettings
from core.errors import NotifyError
from core.notify import TelegramNotifier

ENV_VARS = (
    "COOP_BASE_URL",
    "COOP_DASHBOARD_URL",
    "UOTTAWA_EMAIL",
    "UOTTAWA_PASSWORD",
    "INDEX_USERNAME",
    "PROFILE_PATH",
    "MASTER_RESUME_PATH",
    "COOP_RESUME_PATH",
    "COOP_AUTH_STATE",
    "LLM_ENDPOINT",
    "LLM_MODEL",
    "LLM_WRITING_MODEL",
    "CV_PROVIDER",
    "GEMINI_API_KEY",
    "GEMINI_MODEL",
    "TELEGRAM_BOT_TOKEN",
    "TELEGRAM_CHAT_ID",
)


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in ENV_VARS:
        monkeypatch.delenv(name, raising=False)


class FakeResponse:
    def __init__(self, status_code=200, body=None, text=""):
        self.status_code = status_code
        self._body = body
        self.text = text

    def json(self):
        if self._body is None:
            raise ValueError("not json")
        return self._body


def _write_valid_setup(tmp_path: Path, extra_env: str = "") -> Path:
    profile = tmp_path / "profile.json"
    profile.write_text(
        '{"first_name": "Alex", "last_name": "Smith", "email": "asmith@uottawa.ca"}',
        encoding="utf-8",
    )
    master = tmp_path / "master_resume.yaml"
    master.write_text(
        "name: Alex Smith\n"
        "contact:\n  email: asmith@uottawa.ca\n"
        "projects:\n  - name: Tool\n    bullets:\n      - Built a Python CLI\n",
        encoding="utf-8",
    )
    resume = tmp_path / "resume.pdf"
    resume.write_bytes(b"%PDF-1.4")
    auth = tmp_path / "coop_auth.json"
    auth.write_text('{"cookies": []}', encoding="utf-8")

    env = tmp_path / ".env"
    env.write_text(
        "\n".join(
            [
                "COOP_BASE_URL=https://coop.example",
                "UOTTAWA_EMAIL=asmith@uottawa.ca",
                f"PROFILE_PATH={profile}",
                f"MASTER_RESUME_PATH={master}",
                f"COOP_RESUME_PATH={resume}",
                f"COOP_AUTH_STATE={auth}",
                "LLM_ENDPOINT=http://localhost:1234/api/v1/chat",
                "LLM_MODEL=qwen-test",
                extra_env,
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    return env


def test_env_missing_and_template_email(tmp_path):
    res, coop, cv = doctor.check_env(tmp_path / "missing.env")
    assert res.status is doctor.Status.FAIL and coop is None and cv is None

    env = tmp_path / ".env"
    env.write_text("COOP_BASE_URL=https://coop.example\nUOTTAWA_EMAIL=jdoe123@uottawa.ca\n", encoding="utf-8")
    res, _, _ = doctor.check_env(env)
    assert res.status is doctor.Status.FAIL
    assert "template" in res.detail.lower()


def test_profile_rejects_template_and_invalid_json(tmp_path):
    p = tmp_path / "profile.json"
    assert doctor.check_profile(p).status is doctor.Status.FAIL

    p.write_text("{bad json", encoding="utf-8")
    assert doctor.check_profile(p).status is doctor.Status.FAIL

    p.write_text('{"first_name": "Jane", "last_name": "Doe", "email": "real@uottawa.ca"}', encoding="utf-8")
    res = doctor.check_profile(p)
    assert res.status is doctor.Status.FAIL and "Jane Doe" in res.detail

    p.write_text(
        '{"first_name": "Alex", "last_name": "Chen", "email": "janedoe@example.com"}', encoding="utf-8"
    )
    assert doctor.check_profile(p).status is doctor.Status.FAIL

    p.write_text('{"first_name": "Alex", "last_name": "Chen", "email": "achen@uottawa.ca"}', encoding="utf-8")
    assert doctor.check_profile(p).status is doctor.Status.OK


def test_master_resume_rejects_template_and_accepts_real(tmp_path):
    m = tmp_path / "master.yaml"
    assert doctor.check_master_resume(m).status is doctor.Status.FAIL

    m.write_text(
        "name: Jane Doe\ncontact:\n  email: jdoe123@uottawa.ca\n"
        "projects:\n  - name: P\n    bullets:\n      - Did thing\n",
        encoding="utf-8",
    )
    res = doctor.check_master_resume(m)
    assert res.status is doctor.Status.FAIL and "template" in res.detail.lower()

    m.write_text(
        "name: Alex Chen\ncontact:\n  email: achen@uottawa.ca\n"
        "projects:\n  - name: P\n    bullets:\n      - Did thing\n",
        encoding="utf-8",
    )
    assert doctor.check_master_resume(m).status is doctor.Status.OK


def test_auth_and_playwright_checks(tmp_path):
    auth = tmp_path / "coop_auth.json"
    res = doctor.check_auth_state(auth)
    assert res.status is doctor.Status.FAIL and "coop.py login" in res.fix

    auth.write_text('{"cookies": []}', encoding="utf-8")
    assert doctor.check_auth_state(auth).status is doctor.Status.OK

    assert doctor.check_playwright(launcher=lambda: None).status is doctor.Status.OK

    def broken():
        raise RuntimeError("Executable doesn't exist")

    fail = doctor.check_playwright(launcher=broken)
    assert fail.status is doctor.Status.FAIL and "playwright install" in fail.fix


def test_lm_studio_server_off_vs_model_missing_vs_ok():
    def conn_err(*args, **kwargs):
        raise requests.ConnectionError("refused")

    off = doctor.check_lm_studio("http://localhost:1234/api/v1/chat", "qwen-7b", "qwen-30b", post=conn_err)
    assert len(off) == 1
    assert off[0].status is doctor.Status.FAIL
    assert "not reachable" in off[0].detail.lower()

    def missing_model(url, headers, json, timeout):
        if json["model"] == "qwen-30b":
            return FakeResponse(404, {"error": {"message": "Model qwen-30b not found"}})
        return FakeResponse(200, {"output": "OK"})

    results = doctor.check_lm_studio(
        "http://localhost:1234/api/v1/chat", "qwen-7b", "qwen-30b", post=missing_model
    )
    assert [r.status for r in results] == [doctor.Status.OK, doctor.Status.FAIL]
    assert "not loaded" in results[1].detail.lower()


def test_gemini_check_passes_and_fails_without_leaking_key(tmp_path):
    cv = CvSettings(
        master_path=tmp_path / "m.yaml",
        out_dir=tmp_path / "out",
        provider="gemini",
        llm_endpoint="",
        writing_model="",
        gemini_api_key="super-secret-gemini-key",
        gemini_model="gemini-2.5-flash",
        max_projects=3,
    )

    ok_post = lambda *a, **k: FakeResponse(200, {"candidates": [{"content": {"parts": [{"text": "OK"}]}}]})  # noqa: E731
    assert doctor.check_gemini(cv, post=ok_post).status is doctor.Status.OK

    bad_post = lambda *a, **k: FakeResponse(403, {"error": {"message": "Forbidden"}})  # noqa: E731
    fail = doctor.check_gemini(cv, post=bad_post)
    assert fail.status is doctor.Status.FAIL
    assert "super-secret-gemini-key" not in fail.detail + fail.fix


def test_telegram_check_modes():
    assert doctor.check_telegram(skip=True).status is doctor.Status.WARN
    assert doctor.check_telegram(notifier_loader=lambda: None).status is doctor.Status.WARN

    sent: list[list[str]] = []

    def fake_post(url, json, timeout):
        sent.append(json["text"])
        return FakeResponse(200, {"ok": True})

    notifier = TelegramNotifier("123:secret-tok", "99", post=fake_post)
    res = doctor.check_telegram(notifier_loader=lambda: notifier)
    assert res.status is doctor.Status.OK
    assert sent == ["doctor: Telegram OK"]

    def half_configured():
        raise NotifyError("Set both TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID")

    assert doctor.check_telegram(notifier_loader=half_configured).status is doctor.Status.FAIL


def test_run_checks_all_pass_and_main_exit_code(tmp_path, monkeypatch):
    env = _write_valid_setup(tmp_path, extra_env="CV_PROVIDER=gemini\nGEMINI_API_KEY=gem-key\n")
    calls: list[str] = []

    def fake_post(url, headers=None, json=None, timeout=None):
        calls.append(url)
        if "generativelanguage" in url:
            return FakeResponse(200, {"candidates": [{"content": {"parts": [{"text": "OK"}]}}]})
        return FakeResponse(200, {"output": "OK"})

    results = doctor.run_checks(
        env_file=env,
        skip_telegram=True,
        post=fake_post,
        playwright_launcher=lambda: None,
    )
    assert not any(r.status is doctor.Status.FAIL for r in results), doctor.format_report(results)
    assert any("Gemini" in r.name and r.status is doctor.Status.OK for r in results)
    assert any("Telegram" in r.name and r.status is doctor.Status.WARN for r in results)

    monkeypatch.setattr(doctor, "run_checks", lambda **kw: results)
    assert doctor.main(["--no-telegram"]) == 0

    failing = [*results, doctor.CheckResult("Broken", doctor.Status.FAIL, "bad", "fix it")]
    monkeypatch.setattr(doctor, "run_checks", lambda **kw: failing)
    assert doctor.main(["--no-telegram"]) == 1
