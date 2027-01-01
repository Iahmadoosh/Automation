"""uOttawa co-op (IndEX) application assistant.

python coop.py login                  # SSO/MFA + IndEX login once, saves the session
python coop.py inspect [URL]          # snapshot pages to calibrate selectors
python coop.py run --preview          # filters + listings + posting pages only; no Apply clicks
python coop.py run                    # dry run (default): fill forms, stop before Submit
python coop.py run --live             # submit, with a confirmation per application
python coop.py run --unattended --live --expand yes   # headless; approve each submit on your phone
python coop.py summary                # send today's summary to your phone (Telegram)
python coop.py notify-test            # send a test message to check the Telegram setup
"""

import argparse
import json
import os
import re
import sys
from collections import Counter
from collections.abc import Callable
from datetime import date, datetime
from pathlib import Path

from playwright.sync_api import Browser, Page, sync_playwright
from playwright.sync_api import Error as PlaywrightError

from adapters.coop_approval import AUTO_SUBMIT_DISABLED, TelegramApprover
from adapters.coop_selectors import load_selectors
from adapters.cv_pdf import make_pdf_renderer
from adapters.uottawa_coop import (
    ENUMERATE_FIELDS_JS,
    EXTRACT_POSTING_JS,
    ApplicationResult,
    ApplicationStatus,
    Approval,
    UOttawaCoopApplier,
)
from core.config import CoopSettings, load_coop_settings, load_cv_settings, load_profile
from core.errors import (
    ConfigError,
    IndexLoginError,
    LayoutChangedError,
    NotifyError,
    RunLockedError,
    SessionExpiredError,
)
from core.lock import refresh_lock, run_lock
from core.notify import TelegramNotifier, load_notifier
from core.summary import build_summary, format_messages
from engine.cover_letter import CoverLetterMaker, make_cover_letter_llm
from engine.cv import CvMaker, load_master
from engine.fit import FitChecker
from engine.llm import LocalLLM, make_llm
from engine.resume import load_resume
from engine.screening import ScreeningAnswerer


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="uOttawa co-op (IndEX) application assistant")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("login", help="Sign in (SSO/MFA + IndEX) once and save the session")

    inspect = sub.add_parser("inspect", help="Capture page structure to calibrate selectors")
    inspect.add_argument("url", nargs="?", help="Start URL (defaults to the dashboard)")

    run = sub.add_parser("run", help="Filter IndEX listings and fill applications, Ottawa first")
    mode = run.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Fill everything, stop before Submit (default)")
    mode.add_argument("--live", action="store_true", help="Actually submit applications")
    mode.add_argument("--preview", action="store_true", help="Open postings only; never click Apply")
    run.add_argument("--max", type=int, help="Max applications this run (default COOP_MAX_APPLICATIONS)")
    run.add_argument(
        "--expand",
        choices=("ask", "yes", "no"),
        default="ask",
        help="After Ottawa: ask (default), or always/never continue with listings elsewhere",
    )
    run.add_argument(
        "--cvs",
        action="store_true",
        help="Make a tailored CV (output/cvs/) for each posting opened, using CV_PROVIDER",
    )
    run.add_argument(
        "--yes",
        action="store_true",
        help="Disabled: every application needs your explicit approval",
    )
    run.add_argument(
        "--unattended",
        action="store_true",
        help="Headless and never prompts (needs --expand yes|no); submits only with --approve phone",
    )
    run.add_argument(
        "--approve",
        choices=("terminal", "phone", "auto"),
        help="Live mode: where you approve each submit: terminal (default) or phone (Telegram buttons; "
        "the default with --unattended). auto is disabled",
    )
    run.add_argument(
        "--min-fit",
        type=int,
        default=None,
        help="Minimum fit score 0-100 to apply (default COOP_MIN_FIT)",
    )

    summary = sub.add_parser("summary", help="Send the day's job-hunt summary to your phone (Telegram)")
    summary.add_argument(
        "--date", type=date.fromisoformat, default=None, help="Day to summarise, YYYY-MM-DD (default today)"
    )
    summary.add_argument("--print", action="store_true", help="Print the summary instead of sending it")
    sub.add_parser("notify-test", help="Send a test message to check the Telegram setup")
    args = parser.parse_args(argv)
    if args.command == "run":
        if args.yes or args.approve == "auto":
            parser.error(f"{'--yes' if args.yes else '--approve auto'}: {AUTO_SUBMIT_DISABLED}")
        args.approve = args.approve or ("phone" if args.unattended else "terminal")
        if args.unattended and args.expand == "ask":
            parser.error("--unattended needs --expand yes or --expand no (nobody is there to answer)")
        if args.unattended and args.approve == "terminal":
            parser.error("--unattended can't use --approve terminal; use phone")
        if args.min_fit is not None and not 0 <= args.min_fit <= 100:
            parser.error("--min-fit must be between 0 and 100")
    return args


def _snapshot(page: Page, out_dir: Path, n: int) -> None:
    target = out_dir / f"{n:02d}"
    target.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(target / "page.png"), full_page=True)
    (target / "page.html").write_text(page.content(), encoding="utf-8")
    controls = page.evaluate(
        """() => Array.from(document.querySelectorAll('a, button, input[type=submit]'))
             .filter(e => e.offsetParent !== null)
             .map(e => ({tag: e.tagName.toLowerCase(),
                         text: (e.innerText || e.value || '').trim().slice(0, 80),
                         href: e.getAttribute('href') || '', id: e.id, cls: e.className}))
             .filter(e => e.text)"""
    )
    summary = {
        "url": page.url,
        "posting_pairs": page.evaluate(EXTRACT_POSTING_JS)["pairs"],
        "form_fields": page.evaluate(ENUMERATE_FIELDS_JS, ""),
        "controls": controls,
    }
    (target / "summary.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"  Saved {target} ({len(summary['form_fields'])} fields, {len(controls)} controls)")


def _inspect(page: Page, settings: CoopSettings, url: str | None) -> None:
    out_dir = settings.log_dir / f"inspect-{datetime.now():%Y%m%d-%H%M%S}"
    page.goto(url or settings.dashboard_url, wait_until="domcontentloaded")
    print("Navigate in the browser and press Enter to snapshot each page. Nothing is clicked")
    print("or submitted for you. Type q to quit.")
    n = 1
    while input(f"[{n}] Enter = snapshot, q = quit: ").strip().lower() != "q":
        _snapshot(page.context.pages[-1], out_dir, n)
        n += 1
    print(f"Snapshots in {out_dir}. They contain personal data; they're git-ignored.")


def _report(settings: CoopSettings, results: list[ApplicationResult], label: str) -> None:
    path = settings.log_dir / f"run-{label}-{datetime.now():%Y%m%d-%H%M%S}.json"
    path.write_text(
        json.dumps([r.to_dict() for r in results], indent=2, ensure_ascii=False), encoding="utf-8"
    )
    print("\n" + "=" * 60 + "\nSummary")
    for group in dict.fromkeys(r.group for r in results):
        counts: dict[str, int] = {}
        for r in results:
            if r.group == group:
                counts[r.status.value] = counts.get(r.status.value, 0) + 1
        print(f"  {group}: " + ", ".join(f"{k}={v}" for k, v in counts.items()))
    if not results:
        print("  No listings processed.")
    print(f"Report: {path}")


def _summary(settings: CoopSettings, day: date | None, print_only: bool) -> int:
    messages = format_messages(
        build_summary(settings.log_dir, settings.log_dir.parent / "outreach", day or date.today())
    )
    notifier = None if print_only else load_notifier()
    if notifier is None:
        if not print_only:
            print("Telegram isn't set up (TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID), so printing instead.\n")
        print("\n\n".join(messages))
        return 0
    sent = notifier.send(messages)
    print(f"Sent the summary to Telegram ({sent} message(s)).")
    return 0


def _notify_test() -> int:
    notifier = load_notifier()
    if notifier is None:
        print("Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in .env first.")
        return 2
    notifier.send(["Hello from your job bot! Telegram notifications are working."])
    print("Test message sent. Check your phone.")
    return 0


_EVIDENCE = re.compile(r"\s*Evidence:\s*(\S+)")
_URL_TAIL = re.compile(r"(https?://[^\s?#]+)[?#]\S*")


def _short_reason(exc: BaseException, secret: str = "") -> str:
    """One line for a phone alert: no query strings (SSO tokens), no password, no evidence path."""
    lines = str(exc).strip().splitlines()
    text = _URL_TAIL.sub(r"\1", _EVIDENCE.sub("", lines[0] if lines else ""))
    if secret:
        text = text.replace(secret, "***")
    return (text or type(exc).__name__)[:200]


def _evidence(exc: BaseException) -> str:
    match = _EVIDENCE.search(str(exc))
    return match[1] if match else ""


def _alert(notifier: TelegramNotifier | None, text: str, screenshot: str = "") -> None:
    """Best-effort phone alert: a Telegram failure is printed and never hides the original problem."""
    if notifier is None:
        return
    try:
        notifier.send([text])
        if screenshot and Path(screenshot).is_file():
            notifier.send_document(Path(screenshot), "Screenshot")
    except NotifyError as exc:
        print(f"(Phone alert not sent: {exc})")


def _approval_timeout_min() -> float:
    raw = os.getenv("APPROVAL_TIMEOUT_MIN", "").strip() or "30"
    try:
        minutes = float(raw)
    except ValueError:
        raise ConfigError(f"APPROVAL_TIMEOUT_MIN must be a number of minutes, got {raw!r}") from None
    if minutes <= 0:
        raise ConfigError("APPROVAL_TIMEOUT_MIN must be more than 0.")
    return minutes


def _make_approver(
    approve: str, notifier: TelegramNotifier | None, timeout_min: float | None = None
) -> Callable[[ApplicationResult], Approval] | None:
    if approve == "auto":
        raise ConfigError(AUTO_SUBMIT_DISABLED)
    if approve == "phone":
        if notifier is None:
            raise ConfigError("--approve phone needs TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in .env.")
        return TelegramApprover(notifier, _approval_timeout_min() if timeout_min is None else timeout_min)
    return None


def _run(
    bot: UOttawaCoopApplier,
    args: argparse.Namespace,
    settings: CoopSettings,
    label: str,
    notifier: TelegramNotifier | None,
) -> int:
    """The run itself, under the run lock. Whole-run failures alert your phone when Telegram is set up."""
    finished = False
    lock = settings.log_dir / "run.lock"
    try:
        with run_lock(lock):
            bot.on_progress = lambda: refresh_lock(lock)
            bot.run(
                dry_run=label != "live",
                max_applications=args.max or settings.max_applications,
                expand=args.expand,
                preview=label == "preview",
            )
            finished = True
            bot.save_session()  # refresh rolling SSO cookies
    except KeyboardInterrupt:
        print("\nRun stopped by you. Progress so far is saved.")
        return 130
    except RunLockedError as exc:
        print(f"\nNot started: {exc}")
        _alert(notifier, f"Co-op run not started: {_short_reason(exc)}")
        return 6
    except SessionExpiredError as exc:
        print(f"\nSession expired: {exc}")
        _alert(notifier, "Login needed: run `python coop.py login` on your PC.")
        return 3
    except IndexLoginError as exc:
        print(f"\nIndEX login failed: {exc}")
        _alert(notifier, f"IndEX login failed: {_short_reason(exc, settings.password)}", _evidence(exc))
        return 3
    except LayoutChangedError as exc:
        print(f"\nPortal layout mismatch: {exc}")
        shot = _evidence(exc) or bot.capture_failure(bot.context.pages[-1], "layout")
        _alert(
            notifier,
            f"Co-op run stopped, portal layout changed: {_short_reason(exc, settings.password)}",
            shot,
        )
        return 4
    except Exception as exc:  # any crash: alert, then let the traceback through
        shot = bot.capture_failure(bot.context.pages[-1], "crash") if bot.context.pages else ""
        reason = f"{type(exc).__name__}: {_short_reason(exc, settings.password)}"
        _alert(notifier, f"Co-op run crashed: {reason}", shot)
        raise
    finally:
        # A run that fails midway still logs the listings it got through.
        if finished or bot.results:
            _report(settings, bot.results, label)
    counts = Counter(r.status.value for r in bot.results)
    lines = [f"Co-op {label} run finished: {len(bot.results)} listing(s)."]
    lines += [f"{status}: {n}" for status, n in counts.most_common()]
    unconfirmed = [r for r in bot.results if r.status is ApplicationStatus.SUBMIT_UNCONFIRMED]
    if unconfirmed:
        lines += ["", "Submitted but not confirmed, check these on the portal:"]
        lines += [f"- {r.title} @ {r.company or '?'}" for r in unconfirmed]
    _alert(notifier, "\n".join(lines))
    return 0


def _close_browser(browser: Browser | None) -> None:
    if browser is None:
        return
    try:
        browser.close()
    except PlaywrightError as exc:
        first = str(exc).splitlines()[0] if str(exc) else type(exc).__name__
        print(f"Browser close failed: {first}")


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    notifier = None
    try:
        settings = load_coop_settings()
        # Summary and notify-test only read logs and .env, so they don't need a profile.
        if args.command == "summary":
            return _summary(settings, args.date, args.print)
        if args.command == "notify-test":
            return _notify_test()
        if args.command == "run":
            notifier = load_notifier()
        approver = (
            _make_approver(args.approve, notifier, settings.approval_timeout_min)
            if getattr(args, "live", False)
            else None
        )
        selectors = load_selectors(settings.selectors_path)
        profile = load_profile(settings.profile_path)
        cv_parts = None
        if getattr(args, "cvs", False):
            cv_settings = load_cv_settings()
            cv_parts = (cv_settings, load_master(cv_settings.master_path), make_llm(cv_settings))
    except ConfigError as exc:
        print(f"Configuration error: {exc}")
        _alert(notifier, f"Co-op run not started, configuration error: {_short_reason(exc)}")
        return 2
    except NotifyError as exc:
        print(f"Notification failed: {exc}")
        return 5

    live = getattr(args, "live", False)
    preview = getattr(args, "preview", False)
    unattended = getattr(args, "unattended", False)
    label = "live" if live else "preview" if preview else "dry"
    if args.command == "run":
        print("=" * 60)
        print(
            {
                "live": f"LIVE MODE: applications WILL be submitted (approval: {args.approve}).",
                "preview": "PREVIEW: filters + listings + posting pages only. No Apply clicks.",
                "dry": "DRY RUN: forms are filled, nothing is submitted.",
            }[label]
        )
        min_fit = args.min_fit if args.min_fit is not None else settings.min_fit
        print(f"Minimum fit score: {min_fit}/100 (lower-scoring postings are skipped)")
        print("=" * 60)

    resume = load_resume(settings.resume_candidates)  # parsed once, cached for every answer
    llm = LocalLLM(settings.llm_endpoint, settings.llm_model)
    answerer = ScreeningAnswerer(llm, resume.for_prompt(), profile, settings.llm_answer_timeout)
    fit_checker = None
    if args.command == "run":
        fit_checker = FitChecker(
            llm,
            resume.for_prompt(),
            profile,
            min_fit=min_fit,
            allow_companies=settings.allow_companies,
            block_companies=settings.block_companies,
            block_keywords=settings.block_keywords,
            skip_keywords=settings.skip_keywords,
            timeout=settings.llm_answer_timeout,
        )

    exit_code: int | None = None
    try:
        with sync_playwright() as p:
            headless = (settings.headless or unattended) and args.command == "run"
            browser = p.chromium.launch(headless=headless, slow_mo=50)
            pdf_browser: Browser | None = None
            state = str(settings.auth_path) if settings.auth_path.exists() else None
            context = browser.new_context(storage_state=state, viewport={"width": 1366, "height": 900})
            page = context.new_page()
            cv_maker = None
            if cv_parts:
                cv_settings, master, cv_llm = cv_parts
                pdf_browser = p.chromium.launch(headless=True)  # PDF printing needs headless Chromium
                pdf_renderer = make_pdf_renderer(pdf_browser)
                cover_llm = make_cover_letter_llm(cv_settings)
                cover_maker = CoverLetterMaker(master, cover_llm, pdf_renderer)
                cv_maker = CvMaker(
                    master,
                    cv_llm,
                    cv_settings.out_dir,
                    pdf_renderer,
                    cv_settings.max_projects,
                    cv_settings.style,
                    cover_letter_maker=cover_maker,
                )
                print(
                    f"Tailored CVs on ({cv_llm.name if cv_llm else 'keyword matching'}, "
                    f"style: {cv_settings.style}); "
                    f"cover letters via {cover_llm.name if cover_llm else 'plain template fallback'}."
                )
            bot = UOttawaCoopApplier(
                context,
                page,
                settings,
                selectors,
                profile,
                answerer,
                confirm=(lambda _: False) if unattended else None,  # never input() when nobody is there
                interactive=not headless,
                cv_maker=cv_maker,
                approver=approver,
                fit_checker=fit_checker,
            )
            try:
                if args.command == "login":
                    bot.login()
                    exit_code = 0
                elif args.command == "inspect":
                    _inspect(page, settings, args.url)
                    exit_code = 0
                else:
                    exit_code = _run(bot, args, settings, label, notifier)
                return exit_code
            except KeyboardInterrupt:
                print("\nRun stopped by you. Progress so far is saved.")
                exit_code = 130
                return exit_code
            except SessionExpiredError as exc:
                print(f"\nSession expired: {exc}")
                return 3
            except IndexLoginError as exc:
                print(f"\nIndEX login failed: {exc}")
                return 3
            except LayoutChangedError as exc:
                print(f"\nPortal layout mismatch: {exc}")
                return 4
            finally:
                _close_browser(browser)
                _close_browser(pdf_browser)
    except KeyboardInterrupt:
        print("\nRun stopped by you. Progress so far is saved.")
        return 130
    except PlaywrightError as exc:
        if exit_code == 130:
            first = str(exc).splitlines()[0] if str(exc) else type(exc).__name__
            print(f"Browser close failed: {first}")
            return 130
        raise


if __name__ == "__main__":
    sys.exit(main())
