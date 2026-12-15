import pytest

import coop
from core.errors import LayoutChangedError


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


def test_min_fit_cli_override_and_bounds():
    assert coop._parse_args(["run", "--min-fit", "75"]).min_fit == 75
    assert coop._parse_args(["run"]).min_fit is None
    with pytest.raises(SystemExit) as exit_:
        coop._parse_args(["run", "--min-fit", "150"])
    assert exit_.value.code == 2
