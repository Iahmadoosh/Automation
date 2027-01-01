import logging
from pathlib import Path

import pytest

from adapters.coop_selectors import CoopSelectors, load_selectors
from core.config import load_coop_settings, load_cv_settings, load_profile
from core.errors import ConfigError

ENV_VARS = (
    "COOP_BASE_URL",
    "COOP_DASHBOARD_URL",
    "UOTTAWA_EMAIL",
    "UOTTAWA_PASSWORD",
    "INDEX_USERNAME",
    "COOP_TERM",
    "COOP_TERMS",
    "COOP_FACULTY",
    "COOP_PROGRAM",
    "COOP_MIN_DELAY",
    "COOP_MAX_DELAY",
    "CV_PROVIDER",
    "CV_STYLE",
    "GEMINI_API_KEY",
    "GEMINI_MODEL",
    "LLM_MODEL",
    "LLM_WRITING_MODEL",
    "COOP_MIN_FIT",
    "COOP_ALLOW_COMPANIES",
    "COOP_BLOCK_COMPANIES",
    "COOP_BLOCK_KEYWORDS",
    "COOP_SKIP_KEYWORDS",
    "APPROVAL_TIMEOUT_MIN",
)


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in ENV_VARS:
        monkeypatch.delenv(name, raising=False)


def write_env(tmp_path: Path, body: str) -> Path:
    env = tmp_path / ".env"
    env.write_text(body, encoding="utf-8")
    return env


def test_missing_base_url_is_config_error(tmp_path):
    with pytest.raises(ConfigError, match="COOP_BASE_URL"):
        load_coop_settings(write_env(tmp_path, ""))


def test_rejects_non_https(tmp_path):
    with pytest.raises(ConfigError, match="https"):
        load_coop_settings(write_env(tmp_path, "COOP_BASE_URL=http://coop.example\n"))


def test_rejects_non_uottawa_email(tmp_path):
    env = write_env(tmp_path, "COOP_BASE_URL=https://coop.example\nUOTTAWA_EMAIL=me@gmail.com\n")
    with pytest.raises(ConfigError, match="uottawa"):
        load_coop_settings(env)


def test_loads_settings_from_env(tmp_path):
    env = write_env(tmp_path, "COOP_BASE_URL=https://coop.example/\nUOTTAWA_EMAIL=jdoe@uottawa.ca\n")
    settings = load_coop_settings(env)
    assert settings.base_url == "https://coop.example"
    assert settings.dashboard_url == "https://coop.example/dashboard"
    assert settings.email == settings.index_username == "jdoe@uottawa.ca"
    assert (settings.term, settings.faculty, settings.program) == (
        "2027, Winter",
        "Engineering",
        "Computer Science",
    )
    assert settings.local_regex.search("Ottawa, ON")


def test_password_never_in_repr(tmp_path, monkeypatch):
    monkeypatch.setenv("UOTTAWA_PASSWORD", "hunter2-secret")
    settings = load_coop_settings(write_env(tmp_path, "COOP_BASE_URL=https://coop.example\n"))
    assert settings.password == "hunter2-secret"
    assert "hunter2-secret" not in repr(settings)


def test_selector_overrides(tmp_path):
    path = tmp_path / "sel.json"
    path.write_text('{"_comment": "x", "index_card": "a.job", "login_hosts": ["sso.example"]}')
    sel = load_selectors(path)
    assert sel.index_card == "a.job" and sel.login_hosts == ("sso.example",)
    assert sel.submit_button == CoopSelectors().submit_button


def test_unknown_selector_key_rejected(tmp_path):
    path = tmp_path / "sel.json"
    path.write_text('{"index_crad": "a"}')
    with pytest.raises(ConfigError, match="index_crad"):
        load_selectors(path)


def test_cv_settings_defaults_and_validation(tmp_path):
    settings = load_cv_settings(write_env(tmp_path, "LLM_MODEL=qwen3-8b\n"))
    assert settings.provider == "local" and settings.writing_model == "qwen3-8b"
    assert settings.gemini_model == "gemini-3.5-flash-lite"
    assert settings.master_path.name == "master_resume.yaml"
    with pytest.raises(ConfigError, match="GEMINI_API_KEY"):
        load_cv_settings(write_env(tmp_path, "CV_PROVIDER=gemini\n"))
    with pytest.raises(ConfigError, match="CV_PROVIDER"):
        load_cv_settings(write_env(tmp_path, "CV_PROVIDER=openai\n"))


def test_cv_style_defaults_to_classic_and_is_validated(tmp_path, monkeypatch):
    assert load_cv_settings(write_env(tmp_path, "")).style == "classic"
    monkeypatch.setenv("CV_STYLE", "Modern")
    assert load_cv_settings(write_env(tmp_path, "")).style == "modern"
    monkeypatch.setenv("CV_STYLE", "fancy")
    with pytest.raises(ConfigError, match="CV_STYLE"):
        load_cv_settings(write_env(tmp_path, ""))


def test_fit_and_approval_settings(tmp_path, monkeypatch):
    env = write_env(
        tmp_path,
        "COOP_BASE_URL=https://coop.example\n"
        "COOP_MIN_FIT=75\n"
        "COOP_ALLOW_COMPANIES=Shopify, Ciena\n"
        "COOP_BLOCK_COMPANIES=BadCorp, SpamCo\n"
        "COOP_BLOCK_KEYWORDS=unpaid|wordpress\n"
        "APPROVAL_TIMEOUT_MIN=45\n",
    )
    settings = load_coop_settings(env)
    assert settings.min_fit == 75
    assert settings.allow_companies == ("Shopify", "Ciena")
    assert settings.block_companies == ("BadCorp", "SpamCo")
    assert settings.block_keywords is not None and settings.block_keywords.search("WordPress dev")
    assert settings.approval_timeout_min == 45.0

    monkeypatch.setenv("COOP_MIN_FIT", "120")
    with pytest.raises(ConfigError, match="COOP_MIN_FIT"):
        load_coop_settings(env)

    monkeypatch.setenv("COOP_MIN_FIT", "60")
    monkeypatch.setenv("APPROVAL_TIMEOUT_MIN", "0")
    with pytest.raises(ConfigError, match="APPROVAL_TIMEOUT_MIN"):
        load_coop_settings(env)

    monkeypatch.setenv("APPROVAL_TIMEOUT_MIN", "30")
    monkeypatch.setenv("COOP_BLOCK_KEYWORDS", "[bad")
    with pytest.raises(ConfigError, match="COOP_BLOCK_KEYWORDS"):
        load_coop_settings(env)


def test_multi_term_and_skip_keywords_settings(tmp_path, monkeypatch):
    env = write_env(
        tmp_path,
        "COOP_BASE_URL=https://coop.example\nCOOP_TERMS=2026, Fall; 2027, Winter; 2027, Summer\n",
    )
    settings = load_coop_settings(env)
    assert settings.terms == ("2026, Fall", "2027, Winter", "2027, Summer")
    assert settings.active_terms == ("2026, Fall", "2027, Winter", "2027, Summer")
    assert settings.term == "2026, Fall"
    assert settings.skip_keywords is not None and settings.skip_keywords.search("Sales Intern")

    monkeypatch.delenv("COOP_TERMS", raising=False)
    fallback = load_coop_settings(
        write_env(tmp_path, "COOP_BASE_URL=https://coop.example\nCOOP_TERM=2026, Fall\n")
    )
    assert fallback.active_terms == ("2026, Fall",)

    monkeypatch.setenv("COOP_SKIP_KEYWORDS", "off")
    assert load_coop_settings(env).skip_keywords is None

    monkeypatch.setenv("COOP_SKIP_KEYWORDS", "[bad")
    with pytest.raises(ConfigError, match="COOP_SKIP_KEYWORDS"):
        load_coop_settings(env)


def test_load_profile_education_level_validation_and_default(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
):
    missing = tmp_path / "profile_missing.json"
    missing.write_text('{"first_name": "Jane"}', encoding="utf-8")
    with caplog.at_level(logging.WARNING):
        profile = load_profile(missing)
    assert profile["education_level"] == "undergraduate"
    assert "education_level" in caplog.text

    for raw, expected in (
        ("undergraduate", "undergraduate"),
        ("Masters", "masters"),
        ("PHD", "phd"),
    ):
        path = tmp_path / f"profile_{expected}.json"
        path.write_text(f'{{"first_name": "Jane", "education_level": "{raw}"}}', encoding="utf-8")
        assert load_profile(path)["education_level"] == expected

    bad = tmp_path / "profile_bad.json"
    bad.write_text('{"first_name": "Jane", "education_level": "postdoc"}', encoding="utf-8")
    with pytest.raises(ConfigError, match="education_level"):
        load_profile(bad)
