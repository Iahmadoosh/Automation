import json
import logging
from pathlib import Path

import pytest
import requests

from adapters.apply_fallback import (
    ClickableElement,
    classify_post_click,
    pick_apply_element,
    save_elements_json,
    validate_apply_pick,
)

FIXTURE_PATH = Path(__file__).parent / "fixtures" / "apply_elements.json"


def _load_fixture() -> list[ClickableElement]:
    raw = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    return [ClickableElement.from_dict(item) for item in raw]


class MockLLM:
    name = "mock-apply"

    def __init__(self, reply: str = "", exc: Exception | None = None) -> None:
        self.reply = reply
        self.exc = exc
        self.seen_inputs: list[str] = []

    def query(self, system_prompt: str, user_input: str, timeout: float = 60) -> str:
        self.seen_inputs.append(user_input)
        if self.exc is not None:
            raise self.exc
        return self.reply


def test_valid_pick_selects_apply_now_and_sends_compact_json_not_html():
    elements = _load_fixture()
    llm = MockLLM('{"index": 4, "reason": "Starts application"}')

    result = pick_apply_element(llm, elements)

    assert result.element is not None
    assert result.element.index == 4
    assert result.element.text == "Apply now"
    assert result.error == ""
    assert len(llm.seen_inputs) == 1
    sent = json.loads(llm.seen_inputs[0])
    assert isinstance(sent, list) and len(sent) == len(elements)
    assert "<html" not in llm.seen_inputs[0].lower()


@pytest.mark.parametrize(
    "index,expected_fragment",
    [
        (5, "rejected"),  # "Add to cart"
        (6, "rejected"),  # "Save"
        (7, "rejected"),  # "Share"
        (1, "outside the posting container"),  # header nav "Locations"
        (3, "rejected"),  # "View All Jobs"
        (8, "navigation link"),  # <a href="/careers">Apply now</a>
        (9, "outside the posting container"),  # Apply now outside container
    ],
)
def test_rejected_picks_are_blocked_before_clicking(
    index: int, expected_fragment: str, caplog: pytest.LogCaptureFixture
):
    elements = _load_fixture()
    llm = MockLLM(json.dumps({"index": index, "reason": "guess"}))

    with caplog.at_level(logging.WARNING):
        result = pick_apply_element(llm, elements)

    assert result.element is None
    assert result.error == ""
    assert expected_fragment in result.reason.lower()


@pytest.mark.parametrize("bad_index", [99, -1, True, "4", None])
def test_out_of_range_and_invalid_indices_are_rejected(bad_index: object):
    elements = _load_fixture()
    picked, reason = validate_apply_pick(bad_index, elements)
    assert picked is None
    assert reason


def test_out_of_range_index_from_llm_is_rejected():
    elements = _load_fixture()
    llm = MockLLM('{"index": 42, "reason": "bad index"}')

    result = pick_apply_element(llm, elements)

    assert result.element is None
    assert "out of range" in result.reason.lower()


@pytest.mark.parametrize(
    "llm",
    [
        MockLLM(exc=TimeoutError("timed out")),
        MockLLM(exc=requests.Timeout("read timed out")),
        MockLLM(reply=""),
        MockLLM(reply="not valid json"),
    ],
)
def test_llm_failure_logs_and_reports_explicitly(llm: MockLLM, caplog: pytest.LogCaptureFixture):
    elements = _load_fixture()

    with caplog.at_level(logging.WARNING):
        result = pick_apply_element(llm, elements)

    assert result.element is None
    assert result.error
    assert caplog.text


def test_save_elements_json_writes_loadable_list(tmp_path: Path):
    elements = _load_fixture()
    out = save_elements_json(tmp_path / "200067926-no-form.elements.json", elements)
    loaded = [ClickableElement.from_dict(item) for item in json.loads(out.read_text(encoding="utf-8"))]
    assert loaded == elements


def test_classify_post_click_states():
    assert classify_post_click(
        before_url="https://careers.acme.test/job/1",
        after_url="https://careers.acme.test/job/1/apply",
        is_sso=False,
        has_password_input=False,
        has_form=True,
        body_text="First Name",
    ) == ("form", "")

    status, reason = classify_post_click(
        before_url="https://careers.acme.test/job/1",
        after_url="https://login.microsoftonline.com/oauth2",
        is_sso=True,
        has_password_input=False,
        has_form=False,
        body_text="Sign in",
    )
    assert status == "needs_you" and "sign-in" in reason.lower()

    status, reason = classify_post_click(
        before_url="https://careers.acme.test/job/1",
        after_url="https://careers.acme.test/job/1",
        is_sso=False,
        has_password_input=True,
        has_form=False,
        body_text="Password",
    )
    assert status == "needs_you" and "sign-in" in reason.lower()

    status, reason = classify_post_click(
        before_url="https://careers.acme.test/job/1",
        after_url="https://external-ats.example/apply/1",
        is_sso=False,
        has_password_input=False,
        has_form=False,
        body_text="Welcome to our portal",
    )
    assert status == "needs_you" and "external" in reason.lower()

    assert classify_post_click(
        before_url="https://careers.acme.test/job/1",
        after_url="https://careers.acme.test/job/1",
        is_sso=False,
        has_password_input=False,
        has_form=False,
        body_text="Same page",
    ) == ("no_application_form", "")
