"""Submit approvals for unattended runs: a tap on your phone (Telegram buttons), or a policy that refuses.

Both are UOttawaCoopApplier `approver` hooks: called with the filled-in ApplicationResult right
before Submit, they return an Approval. Anything uncertain is refused, never guessed.
"""

import secrets
import time
from collections.abc import Callable
from pathlib import Path

from adapters.uottawa_coop import ApplicationResult, Approval, now_iso
from core.errors import NotifyError
from core.notify import TelegramNotifier

POLL_S = 25  # long-poll length; Telegram allows up to 50
AUTO_SUBMIT_DISABLED = (
    "automatic submission is disabled: approve every application yourself, in the terminal (default) "
    "or on Telegram (--approve phone)"
)


def review_reasons(result: ApplicationResult) -> list[str]:
    """What needs a human look in this application; empty never means it may be submitted unasked.

    An empty model answer is already a ManualItem ("model returned no answer"), and postings
    under COOP_MIN_FIT are skipped before the form, so a missing score means fit was never checked.
    """
    reasons = [f"needs you: {m.label[:60]} ({m.note})" for m in result.manual]
    if result.dialogs:
        reasons.append(f"portal dialog dismissed: {result.dialogs[0][:80]}")
    if result.fit_score is None:
        reasons.append("no fit score")
    return reasons


def auto_approve(result: ApplicationResult) -> Approval:
    """Never approves: every submit needs an explicit terminal or Telegram approval."""
    reason = "; ".join([*review_reasons(result), AUTO_SUBMIT_DISABLED])
    return Approval(False, "auto", now_iso(), reason, needs_review=True)


def approval_text(result: ApplicationResult) -> str:
    lines = [
        "Submit this application?",
        f"{result.title} @ {result.company or '?'}",
    ]
    if result.term:
        lines.append(f"Term: {result.term}")
    lines += [
        f"Location: {result.location or 'n/a'}",
        f"Deadline: {result.deadline or 'n/a'}",
    ]
    if result.fit_score is not None:
        minimum = f", minimum {result.min_fit}" if result.min_fit is not None else ""
        lines.append(f"Fit: {result.fit_score}/100 ({result.fit_source or 'unknown'}{minimum})")
        lines += [f"+ {reason[:200]}" for reason in result.fit_reasons]
        lines += [f"! {flag[:200]}" for flag in result.fit_red_flags]
    if result.entered_values:
        lines += ["", "Entered values:"]
        lines += [f"- {name[:80]}: {val[:200]}" for name, val in result.entered_values.items()]
    for question, answer in result.answers.items():
        if question in result.entered_values:
            continue
        lines += ["", f"Q: {question[:120]}", f"A: {answer[:400]}{'...' if len(answer) > 400 else ''}"]
    if result.manual:
        header = "Needs you:" if any(m.required for m in result.manual) else "Left empty (optional):"
        lines += ["", header, *(f"- {m.label[:80]} ({m.note})" for m in result.manual)]
    if result.dialogs:
        lines += ["", f"Portal dialog dismissed: {result.dialogs[0][:120]}"]
    return "\n".join(lines)


class TelegramApprover:
    """Sends the CV, the pre-submit screenshot and [Approve] [Skip] buttons, then waits for a tap.
    No answer within the timeout, or any Telegram failure, means Skip."""

    def __init__(
        self,
        notifier: TelegramNotifier,
        timeout_min: float = 30,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.notifier = notifier
        self.timeout_min = timeout_min
        self.clock = clock

    def __call__(self, result: ApplicationResult) -> Approval:
        required = [m.label[:60] for m in result.manual if m.required]
        if required:  # a headless browser can't be fixed from a phone
            reason = f"required field(s) need you: {', '.join(required)}"
            return Approval(False, "phone", now_iso(), reason, needs_review=True)
        try:
            return self._ask(result)
        except NotifyError as exc:
            print(f"  Phone approval failed ({exc}); skipping this application.")
            return Approval(False, "phone", now_iso(), f"Telegram error, skipped: {exc}")

    def _ask(self, result: ApplicationResult) -> Approval:
        for path, caption in (
            (result.cv_path, "Tailored CV"),
            (result.cover_letter_path, "Tailored Cover Letter"),
            (result.screenshot, "Form before Submit"),
        ):
            if path and Path(path).is_file():
                self.notifier.send_document(Path(path), f"{caption}: {result.title}")
        text = approval_text(result)
        nonce = secrets.token_hex(4)  # ties presses to this request; stale buttons never match
        message_id = self.notifier.send_buttons(
            text, [("Approve", f"approve:{nonce}"), ("Skip", f"skip:{nonce}")]
        )
        print(f"  Waiting up to {self.timeout_min:g} min for your answer on Telegram...")
        deadline = self.clock() + self.timeout_min * 60
        while (left := deadline - self.clock()) > 0:
            for press in self.notifier.poll_callbacks(int(min(POLL_S, left))):
                action, _, tag = str(press.get("data", "")).partition(":")
                if tag != nonce or action not in ("approve", "skip"):
                    continue
                sender = press.get("from") or {}
                name = sender.get("username") or sender.get("first_name") or str(sender.get("id", "?"))
                approved, at = action == "approve", now_iso()
                self._tidy(
                    self.notifier.answer_callback,
                    str(press.get("id", "")),
                    "Submitting" if approved else "Skipped",
                )
                verdict = "APPROVED" if approved else "SKIPPED"
                self._tidy(self.notifier.edit_message, message_id, f"{verdict} by {name} at {at}\n\n{text}")
                return Approval(approved, f"telegram:{name}", at, "" if approved else "skipped on phone")
        reason = f"no answer on phone within {self.timeout_min:g} min"
        self._tidy(self.notifier.edit_message, message_id, f"SKIPPED: {reason}\n\n{text}")
        return Approval(False, "timeout", now_iso(), reason)

    def wait_for_continue(self, message: str) -> bool:
        """Send a one-button [Continue] prompt (e.g. after manual sign-in) and wait for the tap."""
        nonce = secrets.token_hex(4)
        try:
            message_id = self.notifier.send_buttons(message, [("Continue", f"continue:{nonce}")])
            deadline = self.clock() + self.timeout_min * 60
            while (left := deadline - self.clock()) > 0:
                for press in self.notifier.poll_callbacks(int(min(POLL_S, left))):
                    action, _, tag = str(press.get("data", "")).partition(":")
                    if tag != nonce or action != "continue":
                        continue
                    sender = press.get("from") or {}
                    name = sender.get("username") or sender.get("first_name") or str(sender.get("id", "?"))
                    at = now_iso()
                    self._tidy(self.notifier.answer_callback, str(press.get("id", "")), "Continuing")
                    self._tidy(
                        self.notifier.edit_message,
                        message_id,
                        f"CONTINUED by {name} at {at}\n\n{message}",
                    )
                    return True
            reason = f"no Continue tap within {self.timeout_min:g} min"
            self._tidy(self.notifier.edit_message, message_id, f"TIMED OUT: {reason}\n\n{message}")
            return False
        except NotifyError as exc:
            print(f"  Phone continue prompt failed ({exc}).")
            return False

    def alert(self, message: str, screenshot: str = "") -> None:
        """Best-effort phone alert with optional screenshot attachment."""
        try:
            self.notifier.send([message])
            if screenshot and Path(screenshot).is_file():
                self.notifier.send_document(Path(screenshot), "Screenshot")
        except NotifyError as exc:
            print(f"  (Phone alert not sent: {exc})")

    @staticmethod
    def _tidy(call: Callable[..., None], *args: object) -> None:
        """Cosmetic updates after the decision: a failure is logged and never changes the decision."""
        try:
            call(*args)
        except NotifyError as exc:
            print(f"  (Telegram message not updated: {exc})")
