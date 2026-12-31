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
| M2 | Bring `feat/workday-prefill` (`21ece18`) up to date with `integration/v1`, resolve conflicts keeping both sides, review fully, merge | In progress | worktree off `integration/v1` | — |

### Milestone 3: Offline End-to-End Tests
| Task | Scope | Status | Branch / Commit | Verification |
| --- | --- | --- | --- | --- |
| M3 | Local fake pages full E2E suite (nested buttons, new tab, multi-step, sign-in wall, closed, missing required, approval refused/timeout, submit unconfirmed; prove no unapproved submit) | Pending | — | — |

### Milestone 4: Documentation
| Task | Scope | Status | Branch / Commit | Verification |
| --- | --- | --- | --- | --- |
| M4 | Update `README.md` and `ROADMAP.md` (from `docs/roadmap`) to reflect offline-tested vs live-confirmed state | Pending | — | — |

## Decisions
- **Base commit `0f1bd7f`**: Created `integration/v1` from `origin/fix/apply-detection-eligibility` (`0f1bd7f`) rather than the local unpushed commit `3b872b1` on `fix/apply-detection-eligibility`, per lead instructions; unset upstream tracking on `integration/v1` to avoid pushing to `fix/apply-detection-eligibility`.
- **Milestone 1 parallelization**: Split Group B into `M1-B1` (pure parsing in `adapters/coop_parsing.py` + `tests/test_coop_parsing.py`, runs in parallel with M1-A and M1-C with zero file overlap) and `M1-B2` (`adapters/uottawa_coop.py` + `tests/test_coop_flow.py` wiring after M1-A merges) to maximize safe parallelism while avoiding conflicts on `adapters/uottawa_coop.py`.
- **Python toolchain**: Use repository `.venv\Scripts\{python,pytest,ruff}.exe` (Python 3.14.6, pytest 9.1.1, ruff 0.17.1) because system Python 3.12 lacks project dev dependencies.

- **Squash-merging subagent branches**: Squash-merge approved branches onto `integration/v1` with clean commit messages free of AI model names or `Co-Authored-By` trailers (enforces HARD RULE).
- **M1-C heading ranking tie-breaker**: Accepted the minor trade-off noted in M1-C final review (two equal-rank headings where an early bare `Requirements` is followed by a long late bare heading) to keep `_truncate_description` simple and deterministic.

## Open Problems
- Existing test `tests/test_coop_flow.py::test_sign_in_redirect_after_submit_is_unconfirmed_and_not_recorded` uses a 302 redirect to `login.microsoftonline.com` which Playwright does not intercept via `context.route`, causing a real network attempt; plan to replace with a local intercepted redirect in Milestone 3 (or earlier if it flakes).
- Malformed bracketed URLs (`http://[company-site]/apply`) are guarded in `adapters/uottawa_coop.py::_is_direct_sso_href`, but `urlsplit` is still unguarded in `adapters/apply_fallback.py::_is_navigation_link` (for LLM-picked `<a>` controls) and `adapters/coop_parsing.py::canonical_href` (for malformed board card links); logged for follow-up hardening.
- M1-B1 non-blocking note: fragment prefix lookahead (`search`, `list`, `result`, etc.) in `_JOB_FRAGMENT` could treat a fragment-routed slug like `#/job/search-engineer` as closed.
- M1-A non-blocking note: `requirements.txt` pins `playwright>=1.45`, while `Locator.filter(visible=True)` requires Playwright >= 1.51 (installed: 1.62.0); logged for user approval before changing dependency pins.
