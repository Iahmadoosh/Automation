# Integration Status (`integration/v1`)

Base branch: `origin/fix/apply-detection-eligibility` (`0f1bd7f`)
Integration branch: `integration/v1` (never push to or merge into `main`)

## Baseline Verification (`0f1bd7f`)
- `.venv\Scripts\pytest.exe -rs`: **226 passed, 0 skipped** (exit 0; Playwright browser tests ran)
- `.venv\Scripts\ruff.exe check .`: **All checks passed** (exit 0)
- `.venv\Scripts\ruff.exe format --check .`: **45 files already formatted** (exit 0)

## Tasks & Branches

### Milestone 1: Fix the application flow
| Task | Scope | Owned Files | Status | Branch / Commit | Verification |
| --- | --- | --- | --- | --- | --- |
| M1-A | Items 1-4: Nested button/link selectors (apply/next/submit), employer SSO -> `needs_you` (real IndEX SSO still raises), fixed-rule sign-in detection incl. email-only, prioritized 50-element cap | `adapters/coop_selectors.py`, `adapters/uottawa_coop.py`, `adapters/apply_fallback.py`, `tests/test_apply_fallback.py`, `tests/test_coop_flow.py` | **Merged & Verified** | `t3/milestone-1-apply-fixes` -> `eab2776` | `pytest -rs`: 476 passed, 0 skipped (exit 0); `ruff check .`: exit 0; `ruff format --check .`: exit 0 |
| M1-B1 | Items 5-6 (pure parsing): Doctoral/graduate eligibility gate (titles, optional/multi-degree, PhD/Master's vs undergrad, ambiguous=keep) & closed-posting redirect fixes (fragments, http->https, www-only) | `adapters/coop_parsing.py`, `tests/test_coop_parsing.py` | **Merged & Verified** | `t3/coop-eligibility-closed-redirect` -> `73216fe` | `pytest -rs`: 433 passed, 0 skipped (exit 0); `ruff check .`: exit 0; `ruff format --check .`: exit 0 |
| M1-B2 | Items 5-6 (wiring + hardening): Wire `eligibility_skip_reason` into `adapters/uottawa_coop.py`, safe `_is_direct_sso_href`, post-submit hidden Submit + flow tests | `adapters/uottawa_coop.py`, `tests/test_coop_flow.py` | **Merged & Verified** | `t3/m1-b2-eligibility-gate-wiring` -> `ac49207` | `pytest -rs`: 487 passed, 0 skipped (exit 0); `ruff check .`: exit 0; `ruff format --check .`: exit 0 |
| M1-C | Item 7: Fit scoring — preserve Qualifications/Requirements when truncating to 3,500 chars; systems/distributed systems/compilers/ML infra = CS (analog/circuit/PCB/mechanical stay non-CS); include education_level in student profile block; keep threshold & temperature | `engine/fit.py`, `tests/test_fit.py` | **Merged & Verified** | `t3/fit-scoring-milestone-1c` -> `09df98a` | `pytest -rs`: 262 passed, 0 skipped (exit 0); `ruff check .`: exit 0; `ruff format --check .`: exit 0 |

### Milestone 2: Workday (`feat/workday-prefill`)
| Task | Scope | Status | Branch / Commit | Verification |
| --- | --- | --- | --- | --- |
| M2 | Bring `feat/workday-prefill` (`21ece18`) up to date with `integration/v1`, resolve all 8 conflict files keeping both sides, harden Workday approval gate (atomic Next click, newline sanitization, post-form Apply guard) & legal/EEO detection, full review, merge | **Merged & Verified** | `t3/milestone-2-workday-integration` -> `d6ae8d6` | `pytest -rs`: 525 passed, 1 skipped (`test_live_workday_tenant_dom_selectors`, pre-existing live placeholder; all browser tests ran), exit 0; `ruff check .`: exit 0; `ruff format --check .`: exit 0 |

### Milestone 3: Offline End-to-End Tests
| Task | Scope | Status | Branch / Commit | Verification |
| --- | --- | --- | --- | --- |
| M3 | Local fake pages full E2E suite (`tests/test_e2e_offline.py`: nested buttons, new tab, multi-step, sign-in wall, closed, missing required, approval refused/timeout, submit unconfirmed; prove no unapproved submit; Chromium DNS block + `requests` block + fix 302 network leak in `tests/test_coop_flow.py`) | **Merged & Verified** | `t3/offline-e2e-tests` -> `247b4bf` | `pytest -rs`: 541 passed, 1 skipped (`test_live_workday_tenant_dom_selectors`, pre-existing live placeholder; all browser tests ran), exit 0; `ruff check .`: exit 0; `ruff format --check .`: exit 0 |

### Milestone 4: Documentation
| Task | Scope | Status | Branch / Commit | Verification |
| --- | --- | --- | --- | --- |
| M4 | Update `README.md` and `ROADMAP.md` (from `origin/docs/roadmap`) to reflect offline-tested vs live-confirmed state | **Merged & Verified** | `t3/docs-milestone-4-readme-roadmap` -> `1612815` | `pytest -rs`: 541 passed, 1 skipped (`test_live_workday_tenant_dom_selectors`, pre-existing live placeholder; all browser tests ran), exit 0; `ruff check .`: exit 0; `ruff format --check .`: exit 0 |

## Decisions
- **Base commit `0f1bd7f`**: Created `integration/v1` from `origin/fix/apply-detection-eligibility` (`0f1bd7f`) rather than the local unpushed commit `3b872b1` on `fix/apply-detection-eligibility`, per lead instructions; unset upstream tracking on `integration/v1` to avoid pushing to `fix/apply-detection-eligibility`.
- **Milestone 1 parallelization**: Split Group B into `M1-B1` (pure parsing in `adapters/coop_parsing.py` + `tests/test_coop_parsing.py`, runs in parallel with M1-A and M1-C with zero file overlap) and `M1-B2` (`adapters/uottawa_coop.py` + `tests/test_coop_flow.py` wiring after M1-A merges) to maximize safe parallelism while avoiding conflicts on `adapters/uottawa_coop.py`.
- **Python toolchain**: Use repository `.venv\Scripts\{python,pytest,ruff}.exe` (Python 3.14.6, pytest 9.1.1, ruff 0.17.1) because system Python 3.12 lacks project dev dependencies.

- **Squash-merging subagent branches**: Squash-merge approved branches onto `integration/v1` with clean commit messages free of AI model names or `Co-Authored-By` trailers (enforces HARD RULE).
- **M1-C heading ranking tie-breaker**: Accepted the minor trade-off noted in M1-C final review (two equal-rank headings where an early bare `Requirements` is followed by a long late bare heading) to keep `_truncate_description` simple and deterministic.
- **M2 pre-existing live-tenant skip**: Kept `tests/test_workday.py::test_live_workday_tenant_dom_selectors` (`@pytest.mark.skip`) from `feat/workday-prefill` (`21ece18`) rather than deleting a test; all offline browser tests run with 0 skips.
- **M2 pre-existing IndEX legal radio behavior (B5)**: Left IndEX `_answer_radio` behavior unchanged in M2 because it predates Workday and is asserted by pre-existing `tests/test_coop_flow.py:215`; external/Workday forms enforce strict `profile.json`-only legal/EEO answers, and IndEX alignment is logged below and in `ROADMAP.md` for owner decision.
- **M3 offline DNS isolation**: Launched Chromium with `--host-resolver-rules=MAP * ~NOTFOUND` in both `tests/test_e2e_offline.py` and `tests/test_coop_flow.py` (plus catch-all route abort and `requests.Session.request` blocking in `tests/test_e2e_offline.py`) so HTTP 302 redirects cannot leak DNS/network requests.

## Open Problems
- Older browser test modules (`tests/test_apply_fallback.py`, `tests/test_cv.py`, `tests/test_external_upload.py`, `tests/test_workday.py`) launch Chromium without `--host-resolver-rules=MAP * ~NOTFOUND`; `tests/test_coop_flow.py` and `tests/test_e2e_offline.py` now block DNS resolution completely.
- Malformed bracketed URLs (`http://[company-site]/apply`) are guarded in `adapters/uottawa_coop.py::_is_direct_sso_href`, but `urlsplit` is still unguarded in `adapters/apply_fallback.py::_is_navigation_link` (for LLM-picked `<a>` controls) and `adapters/coop_parsing.py::canonical_href` (for malformed board card links); logged for follow-up hardening.
- M1-B1 non-blocking note: fragment prefix lookahead (`search`, `list`, `result`, etc.) in `_JOB_FRAGMENT` could treat a fragment-routed slug like `#/job/search-engineer` as closed.
- M1-A non-blocking note: `requirements.txt` pins `playwright>=1.45`, while `Locator.filter(visible=True)` requires Playwright >= 1.51 (installed: 1.62.0); logged for user approval before changing dependency pins.
- Pre-existing IndEX fixed-rule gaps (logged in `ROADMAP.md` under "Decisions for the owner"): on IndEX forms (not Workday/external), `--approve auto` / `--yes` can submit without per-application approval, and `_answer_radio` still allows the LLM to answer legal questions when `work_authorized` is unset in `profile.json`.
- M2 non-blocking legal/EEO edge cases in `adapters/coop_parsing.py`: `eligible to work overtime/weekends` can match `work_authorized`; `able to work in the U.S.?` misses trailing `.?`; positive-form end-date phrasings (`ends before 2028`, `only until 2027`) and `unauthorized`/`ineligible` can still be tightened; always review legal answers before approving Submit.
- M2 non-blocking Workday notes: live Workday tenant widget DOM selectors remain unverified (including custom `button[aria-haspopup="listbox"]` dropdowns); `--unattended --approve phone` headless sign-in prompt asks to sign in in the browser window.
