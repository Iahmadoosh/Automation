"""External forms: file inputs are labelled by their section heading, and the tailored CV is attached."""

from pathlib import Path

import pytest

from adapters.coop_parsing import DocumentPrefs, FieldAction, FormField, plan_field
from adapters.uottawa_coop import (
    ENUMERATE_FIELDS_JS,
    ApplicationResult,
    ApplicationStatus,
    UOttawaCoopApplier,
)

sync_api = pytest.importorskip("playwright.sync_api")

GREENHOUSE_LIKE = """
<form id="application">
  <label>Email <input type="email" name="email"></label>
  <div>
    <h3>Resume/CV</h3>
    <div class="upload">
      <input type="file" name="resume" style="display:none">
      <button type="button">Attach</button>
    </div>
  </div>
  <div>
    <h3>Cover Letter</h3>
    <div class="upload">
      <input type="file" name="cover_letter" style="display:none">
      <button type="button">Attach</button>
    </div>
  </div>
</form>
"""

NO_DOCS = DocumentPrefs(None, None, "", "")


@pytest.fixture
def page():
    with sync_api.sync_playwright() as p:
        try:
            browser = p.chromium.launch(headless=True)
        except sync_api.Error as exc:
            pytest.skip(f"Chromium not installed: {exc}")
        page = browser.new_page()
        page.set_content(GREENHOUSE_LIKE)
        yield page
        browser.close()


def _file_fields(page: sync_api.Page) -> dict[str, dict]:
    fields = page.evaluate(ENUMERATE_FIELDS_JS, "#application")
    return {f["name"]: f for f in fields if f["type"] == "file"}


def test_file_input_is_labelled_by_its_section_heading(page: sync_api.Page) -> None:
    files = _file_fields(page)

    assert "Resume/CV" in files["resume"]["label"]
    assert "Cover Letter" in files["cover_letter"]["label"]


def test_resume_section_uploads_the_resume_and_cover_letter_is_left_for_the_owner(
    page: sync_api.Page, tmp_path: Path
) -> None:
    resume = tmp_path / "cv.pdf"
    resume.write_bytes(b"%PDF")
    docs = DocumentPrefs(resume, None, "", "")
    files = _file_fields(page)

    resume_plan = plan_field(FormField.from_dom(files["resume"]), {}, docs)
    cover_plan = plan_field(FormField.from_dom(files["cover_letter"]), {}, docs)

    assert resume_plan.action is FieldAction.UPLOAD
    assert resume_plan.value == str(resume)
    assert cover_plan.action is FieldAction.MANUAL


def test_form_uses_the_tailored_cv_when_one_was_made(tmp_path: Path) -> None:
    applier = UOttawaCoopApplier.__new__(UOttawaCoopApplier)
    applier.documents = DocumentPrefs(tmp_path / "base.pdf", None, "", "")
    tailored = tmp_path / "cv.pdf"
    tailored.write_bytes(b"%PDF")

    def result(cv_path: str) -> ApplicationResult:
        return ApplicationResult(
            group="g",
            job_id="1",
            title="t",
            company="c",
            location="",
            status=ApplicationStatus.PREVIEW,
            cv_path=cv_path,
        )

    with_cv = applier._documents_for(result(str(tailored)))
    without_cv = applier._documents_for(result(""))

    assert with_cv.resume_path == tailored
    assert without_cv.resume_path == tmp_path / "base.pdf"


def test_cover_letter_file_input_receives_tailored_cover_letter(page: sync_api.Page, tmp_path: Path) -> None:
    applier = UOttawaCoopApplier.__new__(UOttawaCoopApplier)
    applier.documents = DocumentPrefs(tmp_path / "base.pdf", None, "", "")
    tailored_cv = tmp_path / "cv.pdf"
    tailored_cl = tmp_path / "cover_letter.pdf"
    tailored_cv.write_bytes(b"%PDF")
    tailored_cl.write_bytes(b"%PDF")

    res = ApplicationResult(
        group="Ottawa",
        job_id="1",
        title="Dev Intern",
        company="Acme",
        location="Ottawa, ON",
        status=ApplicationStatus.PREVIEW,
        cv_path=str(tailored_cv),
        cover_letter_path=str(tailored_cl),
    )
    docs = applier._documents_for(res)
    files = _file_fields(page)

    resume_plan = plan_field(FormField.from_dom(files["resume"]), {}, docs)
    cover_plan = plan_field(FormField.from_dom(files["cover_letter"]), {}, docs)

    assert resume_plan.action is FieldAction.UPLOAD and resume_plan.value == str(tailored_cv)
    assert cover_plan.action is FieldAction.UPLOAD and cover_plan.value == str(tailored_cl)
    assert cover_plan.note == "cover letter"
