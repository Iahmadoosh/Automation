"""Setup checker for the uOttawa co-op auto-applier.

Checks .env, profile, master resume, resume file, saved browser session, Playwright Chromium,
LM Studio (and Gemini if enabled), and Telegram, printing PASS/WARN/FAIL with a one-line fix.

Usage:
    python doctor.py
    python doctor.py --no-telegram
"""

import argparse
import json
import os
import sys
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

import requests
from dotenv import load_dotenv
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import sync_playwright

from core.config import BASE_DIR, CoopSettings, CvSettings, load_coop_settings, load_cv_settings
from core.errors import ConfigError, NotifyError
from core.notify import TelegramNotifier, load_notifier
from engine.cv import load_master
from engine.llm import GeminiLLM, _response_text
from engine.resume import find_resume

TEMPLATE_NAMES = frozenset({"jane doe"})
TEMPLATE_EMAILS = frozenset({"janedoe@example.com", "jdoe123@uottawa.ca"})
TEMPLATE_MARKERS = ("jane doe", "janedoe@example.com", "jdoe123@uottawa.ca")


class Status(StrEnum):
    OK = "PASS"
    WARN = "WARN"
    FAIL = "FAIL"


@dataclass(frozen=True)
class CheckResult:
    name: str
    status: Status
    detail: str
    fix: str = ""


def _has_template_marker(text: str) -> str | None:
    lowered = text.lower()
    for marker in TEMPLATE_MARKERS:
        if marker in lowered:
            return marker
    return None


def check_env(
    env_file: Path,
) -> tuple[CheckResult, CoopSettings | None, CvSettings | None]:
    if not env_file.is_file():
        return (
            CheckResult(
                "Environment (.env)",
                Status.FAIL,
                f"{env_file.name} not found",
                "Copy .env.example to .env and fill in your values.",
            ),
            None,
            None,
        )
    try:
        coop_settings = load_coop_settings(env_file)
    except ConfigError as exc:
        return (
            CheckResult(
                "Environment (.env)",
                Status.FAIL,
                str(exc),
                "Fix the invalid setting in .env (see .env.example).",
            ),
            None,
            None,
        )
    if not coop_settings.email:
        return (
            CheckResult(
                "Environment (.env)",
                Status.FAIL,
                "UOTTAWA_EMAIL is empty",
                "Set UOTTAWA_EMAIL to your @uottawa.ca address in .env.",
            ),
            coop_settings,
            None,
        )
    if coop_settings.email.lower() in TEMPLATE_EMAILS:
        return (
            CheckResult(
                "Environment (.env)",
                Status.FAIL,
                f"UOTTAWA_EMAIL is still the template value ({coop_settings.email})",
                "Replace UOTTAWA_EMAIL in .env with your real @uottawa.ca address.",
            ),
            coop_settings,
            None,
        )
    try:
        cv_settings = load_cv_settings(env_file)
    except ConfigError as exc:
        return (
            CheckResult(
                "Environment (.env)",
                Status.FAIL,
                str(exc),
                "Fix CV_PROVIDER / GEMINI_API_KEY in .env (see .env.example).",
            ),
            coop_settings,
            None,
        )
    return (
        CheckResult(
            "Environment (.env)",
            Status.OK,
            f"Loaded {coop_settings.base_url} for {coop_settings.email}",
        ),
        coop_settings,
        cv_settings,
    )


def check_profile(path: Path) -> CheckResult:
    if not path.is_file():
        return CheckResult(
            "Profile (profile.json)",
            Status.FAIL,
            f"{path} not found",
            "Copy data/profile.template.json to data/profile.json and fill it in.",
        )
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return CheckResult(
            "Profile (profile.json)",
            Status.FAIL,
            f"Could not parse JSON ({exc})",
            "Fix the JSON syntax in data/profile.json.",
        )
    if not isinstance(data, dict):
        return CheckResult(
            "Profile (profile.json)",
            Status.FAIL,
            "Profile JSON must be an object",
            "Compare data/profile.json against data/profile.template.json.",
        )
    full_name = f"{data.get('first_name', '')} {data.get('last_name', '')}".strip()
    email = str(data.get("email", "")).strip()
    if full_name.lower() in TEMPLATE_NAMES or email.lower() in TEMPLATE_EMAILS:
        return CheckResult(
            "Profile (profile.json)",
            Status.FAIL,
            "Still contains template example data (Jane Doe)",
            "Edit data/profile.json and replace the example fields with your own.",
        )
    marker = _has_template_marker(json.dumps(data))
    if marker:
        return CheckResult(
            "Profile (profile.json)",
            Status.FAIL,
            f"Still contains template placeholder ({marker})",
            "Edit data/profile.json and replace all example placeholders.",
        )
    return CheckResult("Profile (profile.json)", Status.OK, f"Loaded profile for {full_name or 'user'}")


def check_master_resume(path: Path) -> CheckResult:
    if not path.is_file():
        return CheckResult(
            "Master resume (YAML)",
            Status.FAIL,
            f"{path} not found",
            "Copy data/master_resume.template.yaml to data/master_resume.yaml and fill it in.",
        )
    try:
        master = load_master(path)
    except (ConfigError, OSError) as exc:
        return CheckResult(
            "Master resume (YAML)",
            Status.FAIL,
            str(exc),
            "Fix data/master_resume.yaml and verify with: python cv.py check",
        )
    contact_blob = " ".join((master.name, *master.contact))
    marker = _has_template_marker(contact_blob)
    if marker:
        return CheckResult(
            "Master resume (YAML)",
            Status.FAIL,
            f"Still contains template placeholder ({marker})",
            "Replace the Jane Doe example entries in data/master_resume.yaml with yours.",
        )
    return CheckResult(
        "Master resume (YAML)",
        Status.OK,
        f"Loaded {master.name} ({len(master.experience)} experience, {len(master.projects)} projects)",
    )


def check_resume_file(candidates: tuple[Path, ...]) -> CheckResult:
    found = find_resume(candidates)
    if found is None:
        return CheckResult(
            "Resume file",
            Status.FAIL,
            "No resume.pdf or resume.txt found",
            "Place your resume at assets/resume.pdf (or set COOP_RESUME_PATH in .env).",
        )
    return CheckResult("Resume file", Status.OK, f"Found {found}")


def check_auth_state(auth_path: Path) -> CheckResult:
    if not auth_path.is_file():
        return CheckResult(
            "Saved session (coop_auth.json)",
            Status.FAIL,
            f"{auth_path} not found",
            "Run: python coop.py login",
        )
    try:
        data = json.loads(auth_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("expected JSON object")
    except (OSError, ValueError) as exc:
        return CheckResult(
            "Saved session (coop_auth.json)",
            Status.FAIL,
            f"Saved session file is unreadable ({exc})",
            "Run: python coop.py login",
        )
    return CheckResult("Saved session (coop_auth.json)", Status.OK, f"Found {auth_path}")


def _launch_headless_chromium() -> None:
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        browser.close()


def check_playwright(launcher: Callable[[], None] = _launch_headless_chromium) -> CheckResult:
    try:
        launcher()
    except (PlaywrightError, OSError, RuntimeError) as exc:
        detail = str(exc).splitlines()[0] if str(exc) else type(exc).__name__
        return CheckResult(
            "Playwright Chromium",
            Status.FAIL,
            f"Failed to launch headless Chromium ({detail})",
            "Run: playwright install chromium",
        )
    return CheckResult("Playwright Chromium", Status.OK, "Headless Chromium launched")


def _probe_lm_studio_model(
    endpoint: str,
    model: str,
    label: str,
    post: Callable[..., requests.Response],
    timeout: float,
) -> CheckResult:
    payload = {"model": model, "system_prompt": "Reply with OK.", "input": "OK"}
    try:
        response = post(
            endpoint,
            headers={"Content-Type": "application/json"},
            json=payload,
            timeout=timeout,
        )
    except requests.ConnectionError:
        return CheckResult(
            label,
            Status.FAIL,
            f"LM Studio server is not reachable at {endpoint}",
            "Start LM Studio and turn on its local server (Developer -> Start Server).",
        )
    except requests.Timeout:
        return CheckResult(
            label,
            Status.FAIL,
            f"LM Studio timed out answering with '{model}'",
            f"Make sure '{model}' is loaded and responsive in LM Studio.",
        )
    except requests.RequestException as exc:
        return CheckResult(
            label,
            Status.FAIL,
            f"Request to LM Studio failed ({type(exc).__name__})",
            "Check LLM_ENDPOINT in .env and verify LM Studio is running.",
        )

    if response.status_code != 200:
        detail = ""
        try:
            body = response.json()
            err = body.get("error", "")
            detail = err.get("message", "") if isinstance(err, dict) else str(err)
        except ValueError:
            detail = (response.text or "")[:160]
        if response.status_code in (400, 404) or "model" in detail.lower():
            return CheckResult(
                label,
                Status.FAIL,
                f"Model '{model}' is not loaded or not found (HTTP {response.status_code}: {detail[:120]})",
                f"Load '{model}' in LM Studio or update LLM_MODEL / LLM_WRITING_MODEL in .env.",
            )
        return CheckResult(
            label,
            Status.FAIL,
            f"LM Studio returned HTTP {response.status_code} {detail[:120]}".strip(),
            "Check LM Studio server logs and verify the model is loaded.",
        )

    try:
        text = _response_text(response.json()).strip()
    except (ValueError, LookupError, TypeError, AttributeError):
        text = ""
    if not text:
        return CheckResult(
            label,
            Status.FAIL,
            f"LM Studio returned an empty reply for '{model}'",
            f"Verify '{model}' is loaded and working in LM Studio.",
        )
    return CheckResult(label, Status.OK, f"Model '{model}' answered")


def check_lm_studio(
    endpoint: str,
    model: str,
    writing_model: str = "",
    *,
    post: Callable[..., requests.Response] = requests.post,
    timeout: float = 20,
) -> list[CheckResult]:
    results = [_probe_lm_studio_model(endpoint, model, f"LM Studio ({model})", post, timeout)]
    # Don't probe a second model if the server itself is unreachable.
    if writing_model and writing_model != model and "not reachable" not in results[0].detail.lower():
        results.append(
            _probe_lm_studio_model(
                endpoint, writing_model, f"LM Studio writing ({writing_model})", post, timeout
            )
        )
    return results


def check_gemini(
    cv_settings: CvSettings,
    *,
    post: Callable[..., requests.Response] = requests.post,
    timeout: float = 20,
) -> CheckResult:
    client = GeminiLLM(cv_settings.gemini_api_key, cv_settings.gemini_model, post=post, json_output=False)
    reply = client.query("Reply with OK.", "OK", timeout=timeout)
    if not reply:
        return CheckResult(
            f"Gemini ({cv_settings.gemini_model})",
            Status.FAIL,
            "Gemini did not return an answer",
            "Check GEMINI_API_KEY, GEMINI_MODEL, and your internet connection.",
        )
    return CheckResult(f"Gemini ({cv_settings.gemini_model})", Status.OK, "Answered test prompt")


def check_telegram(
    *,
    skip: bool = False,
    notifier_loader: Callable[[], TelegramNotifier | None] = load_notifier,
) -> CheckResult:
    if skip:
        return CheckResult("Telegram", Status.WARN, "Skipped (--no-telegram)")
    try:
        notifier = notifier_loader()
    except NotifyError as exc:
        return CheckResult(
            "Telegram",
            Status.FAIL,
            str(exc),
            "Set both TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in .env (or leave both empty).",
        )
    if notifier is None:
        return CheckResult(
            "Telegram",
            Status.WARN,
            "Not configured (phone approval and alerts disabled)",
            "Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in .env (see README).",
        )
    try:
        notifier.send(["doctor: Telegram OK"])
    except NotifyError as exc:
        return CheckResult(
            "Telegram",
            Status.FAIL,
            str(exc),
            "Verify TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, and tap Start in your bot chat.",
        )
    return CheckResult("Telegram", Status.OK, "Sent 'doctor: Telegram OK'")


def run_checks(
    *,
    env_file: Path | None = None,
    skip_telegram: bool = False,
    post: Callable[..., requests.Response] = requests.post,
    playwright_launcher: Callable[[], None] = _launch_headless_chromium,
    notifier_loader: Callable[[], TelegramNotifier | None] = load_notifier,
) -> list[CheckResult]:
    env_path = env_file or BASE_DIR / ".env"
    if env_path.is_file():
        load_dotenv(env_path)

    results: list[CheckResult] = []
    env_result, coop_settings, cv_settings = check_env(env_path)
    results.append(env_result)

    profile_path = coop_settings.profile_path if coop_settings else BASE_DIR / "data" / "profile.json"
    master_path = cv_settings.master_path if cv_settings else BASE_DIR / "data" / "master_resume.yaml"
    resume_candidates = (
        coop_settings.resume_candidates
        if coop_settings
        else (
            BASE_DIR / "assets" / "resume.pdf",
            BASE_DIR / "data" / "resume.pdf",
            BASE_DIR / "resume.pdf",
            BASE_DIR / "assets" / "resume.txt",
            BASE_DIR / "data" / "resume.txt",
            BASE_DIR / "resume.txt",
        )
    )
    auth_path = coop_settings.auth_path if coop_settings else BASE_DIR / "data" / "coop_auth.json"

    results.append(check_profile(profile_path))
    results.append(check_master_resume(master_path))
    results.append(check_resume_file(resume_candidates))
    results.append(check_auth_state(auth_path))
    results.append(check_playwright(playwright_launcher))

    llm_endpoint = (
        coop_settings.llm_endpoint
        if coop_settings
        else os.getenv("LLM_ENDPOINT", "http://localhost:1234/api/v1/chat").strip()
    )
    llm_model = (
        coop_settings.llm_model
        if coop_settings
        else os.getenv("LLM_MODEL", "qwen2.5-coder-7b-instruct").strip()
    )
    writing_model = os.getenv("LLM_WRITING_MODEL", "").strip()
    if cv_settings and cv_settings.provider == "local" and cv_settings.writing_model != llm_model:
        writing_model = cv_settings.writing_model

    results.extend(check_lm_studio(llm_endpoint, llm_model, writing_model, post=post))

    if cv_settings and cv_settings.provider == "gemini":
        results.append(check_gemini(cv_settings, post=post))

    results.append(check_telegram(skip=skip_telegram, notifier_loader=notifier_loader))
    return results


def format_report(results: list[CheckResult]) -> str:
    lines: list[str] = []
    for item in results:
        line = f"[{item.status.value}] {item.name}: {item.detail}"
        if item.fix:
            line += f" -> Fix: {item.fix}"
        lines.append(line)
    passed = sum(r.status is Status.OK for r in results)
    warned = sum(r.status is Status.WARN for r in results)
    failed = sum(r.status is Status.FAIL for r in results)
    lines.append(f"\nSummary: {passed} passed, {warned} warning(s), {failed} failed.")
    return "\n".join(lines)


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Check setup for the uOttawa co-op auto-applier")
    parser.add_argument("--no-telegram", action="store_true", help="Skip sending a test Telegram message")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    results = run_checks(skip_telegram=args.no_telegram)
    print(format_report(results))
    return 0 if not any(r.status is Status.FAIL for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())
