import json
from dataclasses import replace
from datetime import date
from pathlib import Path

from adapters.coop_approval import TelegramApprover
from adapters.uottawa_coop import ApplicationResult, ApplicationStatus
from core.config import CvSettings
from core.notify import TelegramNotifier
from engine.cover_letter import (
    TONE_PHRASES,
    CoverLetterMaker,
    _split_sentences,
    build_cover_letter_request,
    check_letter_sentence,
    clean_title,
    cover_letter_text,
    generate_cover_letter,
    make_cover_letter_llm,
    render_cover_letter_html,
    template_cover_letter,
)
from engine.cv import CvMaker, JobPosting, parse_master
from tests.fake_telegram import CHAT, TOKEN, FakeTelegram

MASTER = parse_master(
    {
        "name": "Jane Doe",
        "contact": {"email": "jane@uottawa.ca", "github": "https://github.com/jane"},
        "summary": "CS co-op student who builds tools in Python.",
        "education": [
            {
                "school": "University of Ottawa",
                "degree": "BSc Computer Science",
                "start": "2024",
                "end": "2028",
            }
        ],
        "skills": {"Languages": ["Python", "Java", "SQL"], "Tools": ["Git", "Playwright", "pytest"]},
        "experience": [
            {
                "id": "store",
                "title": "Sales Associate",
                "company": "Example Store",
                "bullets": ["Served 50+ customers per shift", "Trained 3 new hires"],
            }
        ],
        "projects": [
            {
                "id": "bot",
                "name": "Job Bot",
                "tech": ["Python", "Playwright"],
                "bullets": ["Automated forms with Playwright", "Wrote 60 tests with pytest"],
            },
            {
                "id": "sched",
                "name": "Course Scheduler",
                "tech": ["Java", "SQL"],
                "bullets": ["Built a timetable tool in Java and SQL"],
            },
        ],
    }
)

JOB = JobPosting(
    "QA Automation Intern",
    "Acme",
    "Write Python test automation with Playwright and pytest for Acme's web portal. "
    "Kubernetes and Docker are nice-to-have assets.",
    job_id="J-42",
)


class FakeLLM:
    name = "gemini:test"

    def __init__(self, reply: object) -> None:
        self.reply = reply
        self.prompts: list[tuple[str, str]] = []

    def query(self, system_prompt: str, user_input: str, timeout: float = 0) -> str:
        self.prompts.append((system_prompt, user_input))
        return self.reply if isinstance(self.reply, str) else json.dumps(self.reply)


def test_cover_letter_passes_fact_checks_and_sends_only_job_and_resume():
    llm = FakeLLM(
        {
            "paragraphs": [
                "I am writing to apply for the QA Automation Intern position at Acme. "
                "I am a BSc Computer Science student at University of Ottawa focused on Python and testing.",
                "In my Job Bot project, I automated forms with Playwright and wrote 60 tests with pytest. "
                "In Course Scheduler, I built a timetable tool in Java and SQL. "
                "At Example Store, I trained 3 new hires and served 50+ customers per shift.",
                "Acme's focus on Python test automation for its web portal matches the testing work I have "
                "built with Playwright and pytest. Thank you for considering my application.",
            ]
        }
    )
    letter = generate_cover_letter(MASTER, JOB, llm)
    assert letter.source == "gemini:test"
    assert letter.warnings == []
    assert len(letter.paragraphs) == 3

    _, user_prompt = build_cover_letter_request(MASTER, JOB)
    assert "QA Automation Intern" in user_prompt and "Acme" in user_prompt
    assert "Job Bot" in user_prompt
    assert "GEMINI_API_KEY" not in user_prompt and "TELEGRAM" not in user_prompt

    day = date(2026, 12, 15)
    html_out = render_cover_letter_html(MASTER, letter, day)
    txt_out = cover_letter_text(MASTER, letter, day)
    assert "Jane Doe" in html_out and "Dear Hiring Manager," in html_out and "December 15, 2026" in html_out
    assert "Sincerely," in txt_out and "Acme" in txt_out


def test_cover_letter_drops_invented_numbers_tools_employers_and_filler(tmp_path: Path):
    assert check_letter_sentence("I reduced test latency by 45%.", MASTER, JOB) is not None
    assert (
        check_letter_sentence("I deployed microservices on Kubernetes and Docker.", MASTER, JOB) is not None
    )
    assert check_letter_sentence("I worked at Google building search tools.", MASTER, JOB) is not None
    assert check_letter_sentence("I am a passionate team player.", MASTER, JOB) is not None
    assert (
        check_letter_sentence("In Job Bot, I wrote 60 tests with pytest and Playwright.", MASTER, JOB) is None
    )

    llm = FakeLLM(
        {
            "paragraphs": [
                "I am applying for the QA Automation Intern role at Acme. "
                "I am a passionate team player looking for my dream company.",
                "In Job Bot, I automated forms with Playwright and wrote 60 tests with pytest. "
                "I also deployed clusters on Kubernetes with 99% uptime. "
                "I worked at Google building cloud pipelines.",
                "Acme's work on Python test automation matches my background with pytest.",
            ]
        }
    )
    maker = CoverLetterMaker(MASTER, llm)
    out = maker.make(JOB, date(2026, 12, 15), tmp_path)
    text = out.txt.read_text(encoding="utf-8")

    assert "Playwright" in text and "60 tests" in text
    assert "Kubernetes" not in text and "99%" not in text
    assert "Google" not in text and "passionate team player" not in text
    report = json.loads((tmp_path / "report.json").read_text(encoding="utf-8"))
    joined = " ".join(report["cover_letter_warnings"])
    assert "Kubernetes" in joined and "Google" in joined and "passionate team player" in joined
    assert all(w in report["warnings"] for w in report["cover_letter_warnings"])


def test_gemini_fallback_missing_key_and_failed_call_logs_and_uses_template(tmp_path: Path, capsys):
    no_key_settings = CvSettings(
        master_path=tmp_path / "m.yaml",
        out_dir=tmp_path,
        provider="local",
        llm_endpoint="",
        writing_model="",
        gemini_api_key="",
        gemini_model="gemini-2.5-flash",
        max_projects=3,
    )
    assert make_cover_letter_llm(no_key_settings) is None
    assert "template" in capsys.readouterr().out.lower()

    letter_no_key = generate_cover_letter(MASTER, JOB, None)
    assert letter_no_key.source == "template"
    assert len(letter_no_key.paragraphs) == 3
    assert "QA Automation Intern" in letter_no_key.paragraphs[0] and "Acme" in letter_no_key.paragraphs[0]
    assert letter_no_key.warnings and "template" in letter_no_key.warnings[0].lower()

    letter_failed = generate_cover_letter(MASTER, JOB, FakeLLM(""))
    out_log = capsys.readouterr().out.lower()
    assert letter_failed.source == "template"
    assert "template" in out_log
    assert letter_failed.warnings


def test_cover_letter_fits_one_page_and_writes_alongside_cv(tmp_path: Path):
    renders: list[str] = []

    def fake_pdf(html_doc: str, path: Path) -> int:
        renders.append(html_doc)
        path.write_bytes(b"%PDF-1.4")
        if "Cover Letter" in html_doc:
            # First 2 attempts overflow to 2 pages (standard CSS, then compact CSS), 3rd fits after trimming.
            cl_renders = sum("Cover Letter" in h for h in renders)
            return 2 if cl_renders < 3 else 1
        return 1

    llm = FakeLLM(
        {
            "paragraphs": [
                "I am applying for the QA Automation Intern role at Acme. "
                "I study BSc Computer Science at University of Ottawa.",
                "In Job Bot, I automated forms with Playwright. "
                "I wrote 60 tests with pytest. "
                "In Course Scheduler, I built a timetable tool in Java and SQL.",
                "Acme builds Python test automation for its web portal. "
                "Thank you for your time and consideration.",
            ]
        }
    )
    cl_maker = CoverLetterMaker(MASTER, llm, fake_pdf)
    cv_maker = CvMaker(MASTER, None, tmp_path, fake_pdf, cover_letter_maker=cl_maker)
    out = cv_maker.make(JOB, date(2026, 12, 15))

    assert out.pdf == out.folder / "cv.pdf"
    assert out.cover_letter_pdf == out.folder / "cover_letter.pdf"
    assert {p.name for p in out.folder.iterdir()} == {
        "cv.pdf",
        "cv.html",
        "cv.txt",
        "cover_letter.pdf",
        "cover_letter.html",
        "cover_letter.txt",
        "job.txt",
        "report.json",
    }
    report = json.loads((out.folder / "report.json").read_text(encoding="utf-8"))
    assert report["pages"] == 1
    assert report["cover_letter_pages"] == 1
    assert report["cover_letter_source"] == "gemini:test"


def test_phone_approval_sends_cover_letter_with_cv(tmp_path: Path):
    cv_pdf = tmp_path / "cv.pdf"
    cl_pdf = tmp_path / "cover_letter.pdf"
    shot = tmp_path / "pre-submit.png"
    for p in (cv_pdf, cl_pdf, shot):
        p.write_bytes(b"data")

    res = ApplicationResult(
        group="Ottawa",
        job_id="J-42",
        title="QA Automation Intern",
        company="Acme",
        location="Ottawa, ON",
        status=ApplicationStatus.DRY_RUN,
        cv_path=str(cv_pdf),
        cover_letter_path=str(cl_pdf),
        screenshot=str(shot),
        fit_score=85,
    )
    fake = FakeTelegram(answer="approve")
    approver = TelegramApprover(TelegramNotifier(TOKEN, CHAT, post=fake.post, get=fake.get))
    decision = approver(res)

    assert decision.approved
    assert fake.documents == ["cv.pdf", "cover_letter.pdf", "pre-submit.png"]


def test_senior_sounding_phrases_are_dropped_and_recorded(tmp_path: Path):
    system, _ = build_cover_letter_request(MASTER, JOB)
    for phrase in TONE_PHRASES:
        assert phrase in system
        problem = check_letter_sentence(f"In Job Bot, {phrase} Python and pytest.", MASTER, JOB)
        assert problem and problem.startswith("tone"), phrase
    assert check_letter_sentence("In Job Bot, I wrote 60 tests with pytest.", MASTER, JOB) is None

    llm = FakeLLM(
        {
            "paragraphs": [
                "I'm a co-op student at University of Ottawa. I bring years of experience in Python.",
                "In Job Bot, I wrote 60 tests with pytest. I am confident I can leverage Playwright.",
                "I want to learn how Acme tests its web portal. Thank you for your time.",
            ]
        }
    )
    out = CoverLetterMaker(MASTER, llm).make(JOB, date(2026, 12, 15), tmp_path)
    text = out.txt.read_text(encoding="utf-8")
    assert "I bring" not in text and "I am confident" not in text
    assert "60 tests" in text and "I want to learn" in text

    report = json.loads((tmp_path / "report.json").read_text(encoding="utf-8"))
    tone = [w for w in report["cover_letter_warnings"] if "tone" in w]
    assert len(tone) == 2
    assert "I bring years of experience" in tone[0] and "I am confident" in tone[1]
    assert all(w in report["warnings"] for w in tone)


def test_bilingual_title_keeps_english_part_once():
    assert (
        clean_title("Développeur logiciel stagiaire; Software Developer Intern")
        == "Software Developer Intern"
    )
    assert (
        clean_title("Software Developer Intern; Développeur logiciel stagiaire")
        == "Software Developer Intern"
    )
    assert clean_title("Analyste de données; Analyste des systèmes") == "Analyste de données"
    assert clean_title("QA Automation Intern") == "QA Automation Intern"

    job = replace(JOB, title="Stagiaire en automatisation; QA Automation Intern")
    llm = FakeLLM({"paragraphs": ["I'm applying for the QA Automation Intern role at Acme."]})
    for letter in (generate_cover_letter(MASTER, job, None), generate_cover_letter(MASTER, job, llm)):
        joined = " ".join(letter.paragraphs)
        assert joined.count("QA Automation Intern") == 1
        assert "Stagiaire" not in joined and ";" not in joined
    _, user_prompt = build_cover_letter_request(MASTER, replace(job, title=clean_title(job.title)))
    assert "Job title: QA Automation Intern\n" in user_prompt


def test_template_fallback_uses_student_voice():
    letter = template_cover_letter(MASTER, JOB)
    joined = " ".join(letter.paragraphs)
    assert joined.startswith("I'm a co-op student in the BSc Computer Science program")
    assert joined.count("QA Automation Intern") == 1
    assert "Job Bot" in joined and "Sales Associate" not in joined  # one related project, not the job
    assert "I can already work with" in joined and "I want to learn" in joined
    for sentence in (s for p in letter.paragraphs for s in _split_sentences(p)):
        assert check_letter_sentence(sentence, MASTER, JOB) is None, sentence
        assert len(sentence.split()) <= 20, sentence
