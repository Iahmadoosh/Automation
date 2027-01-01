import json
from datetime import date

from core.summary import build_summary, format_messages

DAY = date(2026, 11, 24)


def entry(title, status, **extra):
    return {"title": title, "company": "Acme", "status": status, "deadline": "", "manual": [], **extra}


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


def test_counts_only_that_days_runs(tmp_path):
    coop = tmp_path / "coop"
    write(coop / "run-live-20261124-090000.json", [entry("A", "submitted"), entry("B", "submitted")])
    write(
        coop / "run-dry-20261124-180000.json",
        [entry("C", "dry_run_complete"), entry("D", "error", reason="boom")],
    )
    write(coop / "run-live-20261123-090000.json", [entry("Old", "submitted")])
    write(coop / "inspect-20261124-090000.json", [entry("Ignored", "submitted")])

    s = build_summary(coop, tmp_path / "outreach", DAY)
    assert s.runs == 2
    assert s.statuses["submitted"] == 2
    assert s.submitted == ["A @ Acme", "B @ Acme"]
    assert s.errors == ["D @ Acme: boom"]


def test_needs_you_and_deadlines(tmp_path):
    coop = tmp_path / "coop"
    manual = [{"label": "GPA", "note": "fill", "required": True}, {"label": "Opt", "required": False}]
    write(
        coop / "run-dry-20261124-090000.json",
        [
            entry("Gpa job", "dry_run_complete", manual=manual, deadline="2026-11-26"),
            entry("Far job", "dry_run_complete", deadline="December 30, 2026"),
            entry("Done job", "submitted", deadline="2026-11-25"),
        ],
    )
    s = build_summary(coop, tmp_path / "outreach", DAY)
    assert s.needs_you == ["Gpa job @ Acme: GPA"]
    assert s.deadlines_soon == ["Gpa job @ Acme (due Nov 26)"]


def test_skips_for_review_and_low_fit_are_reported_with_fit_scores(tmp_path):
    coop = tmp_path / "coop"
    write(
        coop / "run-live-20261124-090000.json",
        [
            entry("Rev", "skipped_needs_review", reason="needs you: GPA (short factual field)", fit_score=75),
            entry("Low", "skipped_low_fit", reason="fit 30 < 60", fit_score=30),
            entry("Sent", "submitted", fit_score=88),
        ],
    )
    s = build_summary(coop, tmp_path / "outreach", DAY)
    assert s.needs_you == ["Rev @ Acme (fit 75): needs you: GPA (short factual field)"]
    assert s.submitted == ["Sent @ Acme (fit 88)"]
    text = format_messages(s)[0]
    assert "Skipped, needs your review: 1" in text and "Skipped, low fit: 1" in text


def test_messages_include_counts_and_one_message_per_draft(tmp_path):
    coop = tmp_path / "coop"
    write(
        coop / "run-live-20261124-090000.json",
        [entry("A", "submitted", cv_path="output/cvs/a/cv.pdf", term="2027, Winter")],
    )
    drafts = [
        {
            "name": "Sam Lee",
            "company": "Shopify",
            "profile_url": "https://linkedin.com/in/sam",
            "message": "Hi Sam!",
        },
        {
            "name": "Kim",
            "company": "Ciena",
            "profile_url": "",
            "message": "Hi Kim!",
            "job_title": "SWE Intern",
        },
        {"name": "No message", "company": "X", "message": ""},
    ]
    write(tmp_path / "outreach" / "drafts-20261124.json", drafts)

    messages = format_messages(build_summary(coop, tmp_path / "outreach", DAY))
    assert len(messages) == 3
    assert "Applied: 1" in messages[0]
    assert "Connections found: 2" in messages[0]
    assert "Messages drafted: 2" in messages[0]
    assert "- A @ Acme [2027, Winter]" in messages[0]
    assert "Tailored CVs made: 1" in messages[0]
    assert messages[1].startswith("Draft 1/2: Sam Lee")
    assert messages[1].endswith("Hi Sam!")
    assert "Ciena (SWE Intern)" in messages[2]


def test_empty_day(tmp_path):
    messages = format_messages(build_summary(tmp_path / "coop", tmp_path / "outreach", DAY))
    assert messages == ["Job hunt summary - Tue Nov 24\n\nNothing ran today."]


def test_new_statuses_appear_in_summary_and_needs_you(tmp_path):
    coop = tmp_path / "coop"
    write(
        coop / "run-dry-20261124-090000.json",
        [
            entry("PhD Role", "skipped_eligibility", reason="requires doctoral enrolment"),
            entry("Gone Role", "posting_closed", reason="This job is no longer available"),
            entry("Auth Role", "needs_you", reason="sign-in required after clicking Apply"),
        ],
    )
    summary = build_summary(coop, tmp_path / "outreach", DAY)
    assert summary.needs_you == ["Auth Role @ Acme: sign-in required after clicking Apply"]
    text = format_messages(summary)[0]
    assert "Skipped, ineligible: 1" in text
    assert "Posting closed: 1" in text
    assert "Needs your action: 1" in text
