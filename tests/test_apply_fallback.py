import json
import logging
from collections.abc import Iterator
from pathlib import Path

import pytest
import requests
from playwright.sync_api import Page, sync_playwright

from adapters.apply_fallback import (
    MAX_CLICKABLE_ELEMENTS,
    ClickableElement,
    classify_post_click,
    collect_clickable_elements,
    pick_apply_element,
    read_signin_signals,
    save_elements_json,
    validate_apply_pick,
)

FIXTURE_PATH = Path(__file__).parent / "fixtures" / "apply_elements.json"


def _load_fixture() -> list[ClickableElement]:
    raw = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    return [ClickableElement.from_dict(item) for item in raw]


@pytest.fixture(scope="module")
def page() -> Iterator[Page]:
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        yield browser.new_page()
        browser.close()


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


def _classify(**overrides: object) -> str:
    state = {
        "before_url": "https://careers.acme.test/job/1",
        "after_url": "https://careers.acme.test/job/1/start",
        "is_sso": False,
        "has_password_input": False,
        "has_form": False,
        "body_text": "Acme careers",
    }
    return classify_post_click(**(state | overrides))[0]


@pytest.mark.parametrize(
    "overrides",
    [
        {"has_email_only_prompt": True},
        {"heading": "Sign in"},
        {"heading": "Log in to your account"},
        {"heading": "Connexion"},
        {"after_url": "https://login.acme.test/start"},
        {"after_url": "https://careers.acme.test/Account/Login.aspx?job=1"},
        {"after_url": "https://careers.acme.test/#/login"},
    ],
)
def test_classify_post_click_detects_sign_in_without_password(overrides: dict[str, object]):
    assert _classify(**overrides) == "needs_you"


@pytest.mark.parametrize(
    "overrides",
    [
        {"has_form": True, "after_url": "https://careers.acme.test/apply?return=/login"},
        {"has_form": True, "body_text": "Sign in to apply faster. First name"},
        {"has_form": True, "heading": "Sign in or apply as a guest"},
    ],
)
def test_classify_post_click_keeps_real_application_forms(overrides: dict[str, object]):
    assert _classify(**overrides) == "form"


def test_classify_post_click_ignores_job_titles_that_mention_login():
    assert _classify(heading="Login Systems Developer") == "no_application_form"


@pytest.mark.parametrize(
    "body,email_only",
    [
        ('<main><input type="email"><button>Continue</button></main>', True),
        ('<form><input type="email"><button><span>Next</span></button></form>', True),
        ('<form><input type="email"><button>Send code</button></form>', True),
        ('<form><input name="username"><input type="submit" value="Sign in"></form>', True),
        (
            '<header><input type="search"></header><select name="language"><option>EN</option></select>'
            '<form><input type="email"><input type="checkbox"><button>Next</button></form>',
            True,
        ),
        ('<form><input type="email"><button>Subscribe</button></form>', False),
        ('<form><input type="email"><input name="first"><button>Next</button></form>', False),
        ('<form><input type="email"><input type="file" hidden><button>Next</button></form>', False),
        (
            '<form><input type="email"><textarea name="research"></textarea><button>Next</button></form>',
            False,
        ),
        ('<form><input type="email"><select name="program"></select><button>Next</button></form>', False),
        ('<footer><form><input type="email"><button>Continue</button></form></footer>', False),
        (
            "<header><button>Sign in</button></header>"
            '<main><input type="email"><button>Subscribe</button></main>',
            False,
        ),
    ],
)
def test_signin_signals_tell_email_only_prompts_from_forms(page: Page, body: str, email_only: bool):
    page.set_content(f"<html><body><h1>Acme</h1>{body}</body></html>")
    signals = read_signin_signals(page)
    assert signals.has_email_only_prompt is email_only
    assert signals.has_password_input is False
    assert signals.heading == "Acme"


def test_signin_signals_ignore_password_box_in_page_header(page: Page):
    page.set_content('<header><input type="password"></header><main><input name="first"></main>')
    assert read_signin_signals(page).has_password_input is False
    page.set_content('<input type="password" hidden><main><input type="password"></main>')
    assert read_signin_signals(page).has_password_input is True


def test_element_cap_keeps_apply_behind_long_nav_and_click_hits_it(page: Page):
    nav = "".join(f'<a href="/n/{i}">Nav {i}</a> ' for i in range(65))
    page.set_content(
        f"<header><nav>{nav}<button>Apply now</button></nav></header><main><h1>Intern</h1>"
        '<div role="button">Save</div>'
        '<div role="button" onclick="window.applied = true">Apply now</div></main>'
    )

    elements, frame_by_idx = collect_clickable_elements(page)

    assert len(elements) == MAX_CLICKABLE_ELEMENTS
    assert [(e.text, e.in_posting_container) for e in elements[:5]] == [
        ("Apply now", True),
        ("Save", True),
        ("Apply now", False),
        ("Nav 0", False),
        ("Nav 1", False),
    ]
    assert set(frame_by_idx) == {e.index for e in elements}
    for element in elements:
        tagged = frame_by_idx[element.index].locator(f'[data-coop-apply-idx="{element.index}"]')
        assert tagged.count() == 1 and tagged.inner_text().strip() == element.text

    picked = pick_apply_element(MockLLM(json.dumps({"index": elements[0].index})), elements).element
    assert picked is not None
    frame_by_idx[picked.index].locator(f'[data-coop-apply-idx="{picked.index}"]').click()
    assert page.evaluate("window.applied") is True


def test_element_cap_keeps_apply_inside_iframe(page: Page):
    nav = "".join(f'<a href="/n/{i}">Nav {i}</a> ' for i in range(65))
    page.set_content(
        f"<nav>{nav}</nav><main><h1>Intern</h1><a href='/x'>Details</a>"
        "<iframe srcdoc=\"<div role='button' onclick='window.applied = true'>Apply now</div>\"></iframe>"
        "</main>"
    )
    page.frame_locator("iframe").get_by_text("Apply now").wait_for()

    elements, frame_by_idx = collect_clickable_elements(page)

    assert len(elements) == MAX_CLICKABLE_ELEMENTS
    first = elements[0]
    assert (first.text, first.in_iframe) == ("Apply now", True)
    frame = frame_by_idx[first.index]
    frame.locator(f'[data-coop-apply-idx="{first.index}"]').click()
    assert frame != page.main_frame and frame.evaluate("window.applied") is True


MALFORMED_URLS = (
    "http://[company-site]/apply",
    "http://example.com:bad/apply",
    "http://example.com:99999/apply",
)


@pytest.mark.parametrize("href", MALFORMED_URLS)
def test_apply_link_with_malformed_href_is_rejected_without_raising(href: str):
    link = ClickableElement(0, "a", "", "Apply now", href, True, False)

    picked, reason = validate_apply_pick(0, [link])
    result = pick_apply_element(MockLLM('{"index": 0}'), [link])

    assert picked is None
    assert "navigation link" in reason
    assert result.element is None
    assert "navigation link" in result.reason


@pytest.mark.parametrize("url", MALFORMED_URLS)
def test_classify_post_click_tolerates_malformed_urls(url: str):
    assert _classify(after_url=url) == "no_application_form"
    assert _classify(after_url=url, has_form=True) == "form"
    assert _classify(after_url=url, heading="Sign in") == "needs_you"
    assert _classify(before_url=url, after_url="https://external-ats.example/apply/1") == "needs_you"
