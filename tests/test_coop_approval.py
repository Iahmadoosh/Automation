from itertools import count

from adapters.coop_approval import TelegramApprover, approval_text, auto_approve, review_reasons
from adapters.uottawa_coop import ApplicationResult, ApplicationStatus, ManualItem
from core.notify import TelegramNotifier
from tests.fake_telegram import CHAT, TOKEN, FakeTelegram


def result(tmp_path=None, **extra) -> ApplicationResult:
    r = ApplicationResult("Ottawa", "J-1", "Dev Intern", "Acme", "Ottawa, ON", ApplicationStatus.DRY_RUN)
    r.deadline = "2026-12-20"
    r.answers = {"Why this role?": "I build Python tools."}
    r.fit_score = 80
    for key, value in extra.items():
        setattr(r, key, value)
    return r


def approver(fake: FakeTelegram, minutes: float = 30) -> TelegramApprover:
    ticks = count(step=60)  # each clock read is one minute later
    notifier = TelegramNotifier(TOKEN, CHAT, post=fake.post, get=fake.get)
    return TelegramApprover(notifier, minutes, clock=lambda: next(ticks))


def test_auto_never_approves_even_a_clean_scored_form():
    decision = auto_approve(result())
    assert not decision.approved and decision.needs_review
    assert decision.by == "auto" and decision.at
    assert "automatic submission is disabled" in decision.reason


def test_auto_refuses_anything_uncertain_with_reasons():
    cases = {
        "needs you: GPA": result(manual=[ManualItem("GPA", "short factual field", False)]),
        "portal dialog": result(dialogs=["Are you sure?"]),
        "no fit score": result(fit_score=None),
    }
    for expected, r in cases.items():
        decision = auto_approve(r)
        assert not decision.approved and decision.needs_review
        assert expected in decision.reason
    assert review_reasons(result()) == []


def test_approval_text_shows_job_answers_and_fit():
    text = approval_text(result(manual=[ManualItem("Cover letter", "no file", False)]))
    for part in ("Dev Intern @ Acme", "Ottawa, ON", "2026-12-20", "Fit: 80/100", "Q: Why this role?",
                 "A: I build Python tools.", "Cover letter"):  # fmt: skip
        assert part in text


def test_phone_approve_sends_files_and_records_who(tmp_path):
    cv, shot = tmp_path / "cv.pdf", tmp_path / "J-1-pre-submit.png"
    cv.write_bytes(b"%PDF")
    shot.write_bytes(b"png")
    fake = FakeTelegram(answer="approve")

    decision = approver(fake)(result(cv_path=str(cv), screenshot=str(shot)))

    assert decision.approved and decision.by == f"telegram:user{CHAT}" and decision.at
    assert fake.documents == ["cv.pdf", "J-1-pre-submit.png"]
    assert "answerCallbackQuery" in fake.methods()
    assert fake.texts()[-1].startswith(f"APPROVED by user{CHAT}")


def test_phone_skip():
    fake = FakeTelegram(answer="skip")
    decision = approver(fake)(result())
    assert not decision.approved and not decision.needs_review
    assert decision.reason == "skipped on phone"
    assert fake.texts()[-1].startswith("SKIPPED by")


def test_phone_timeout_skips_and_edits_message():
    fake = FakeTelegram(answer=None)
    decision = approver(fake, minutes=5)(result())
    assert not decision.approved and decision.by == "timeout"
    assert fake.texts()[-1].startswith("SKIPPED: no answer on phone within 5 min")


def test_press_from_stranger_is_ignored():
    fake = FakeTelegram(answer=None, stranger_first=True)
    decision = approver(fake, minutes=5)(result())
    assert not decision.approved and decision.by == "timeout"
    assert "answerCallbackQuery" not in fake.methods()


def test_stale_button_from_an_earlier_request_is_ignored():
    fake = FakeTelegram(answer=None)
    fake._queue(1, "approve:oldnonce", CHAT)
    assert not approver(fake, minutes=5)(result()).approved


def test_network_error_is_a_logged_skip(capsys):
    decision = approver(FakeTelegram(down=True))(result())
    assert not decision.approved
    assert decision.reason.startswith("Telegram error")
    assert TOKEN not in decision.reason and TOKEN not in capsys.readouterr().out


def test_required_field_is_never_offered_for_approval():
    fake = FakeTelegram(answer="approve")
    decision = approver(fake)(result(manual=[ManualItem("GPA", "short factual field", True)]))
    assert not decision.approved and decision.needs_review and "GPA" in decision.reason
    assert fake.calls == []


def test_approval_text_includes_term():
    text = approval_text(result(term="2026, Fall"))
    assert "Term: 2026, Fall" in text


def test_approval_text_explains_fit_with_reasons_flags_and_threshold():
    r = result(
        fit_source="keywords",
        min_fit=60,
        fit_reasons=["Matched tech: python, sql", "Unmatched posting tech: kubernetes"],
        fit_red_flags=["Requires security clearance"],
    )
    text = approval_text(r)
    assert "Fit: 80/100 (keywords, minimum 60)" in text
    assert "+ Matched tech: python, sql" in text and "+ Unmatched posting tech: kubernetes" in text
    assert "! Requires security clearance" in text
