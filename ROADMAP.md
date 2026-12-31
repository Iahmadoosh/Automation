# Roadmap

## Goal
A personal assistant that runs on the owner's PC and works mostly on its own. It reads and acts on the
owner's accounts and tasks, asks for approval before anything irreversible, and reports to the owner on
Telegram. The job-hunt tool is the first feature. Every later feature reuses the same foundation.

## Fixed rules (never change without the owner's written approval)
1. Nothing is submitted, sent or paid without an explicit approval from the owner (a Telegram Approve tap,
   or the terminal prompt). No setting, flag or policy removes this. Applications to Workday and other
   outside sites follow the same rule.
2. Never automate MFA, CAPTCHAs or account creation. The bot pauses and asks the owner to sign in.
3. Never store third-party passwords. Keep sign-in state in per-site browser profiles (git-ignored).
4. Legal and self-identification answers (work authorization, sponsorship, citizenship, EEO) come only from
   explicit values in `data/profile.json`. Anything else is left for the owner.
5. Secrets (tokens, keys, passwords) never appear in logs, messages, screenshots' names, files or commits.
6. Personal files stay git-ignored: `.env`, `data/*` personal files, `logs/`, `output/`.
7. Anything uncertain is skipped and reported, not guessed.

## Done

### Confirmed live by the owner
- Real portal: IndEX login and preview. Nothing else has been confirmed live, including the dry run, live
  submits, and everything listed below.

### On `main` (tested offline)
- uOttawa co-op tool: login, preview, dry run, and live run with terminal confirmation, tested on the fake
  portal.
- Tailored CV generator (`cv.py`): one-page PDF per job, fact checks, local model or Gemini, two styles.
  Co-op runs with `--cvs` also make a cover letter and attach both PDFs to upload fields.
- Telegram: daily summary, `notify-test`, and phone approval with Approve/Skip buttons (PR #2).
- Setup checker `doctor.py`; fit scoring with allow and block lists (PR #2).
- Unattended mode with `--approve phone|auto`, run lock, and failure alerts (PR #2).
- All configured terms (`COOP_TERMS`), CS-only fit targeting, a separate "couldn't open posting" error, and
  the post-submit safety fixes (PR #4).

### On `integration/v1` (tested offline, not confirmed live, not merged into `main`)
- **Milestone 1, application flow:**
  - Apply, Next and Submit are found when their text is nested in other elements, and hidden copies are
    ignored.
  - An employer's Microsoft sign-in (`login.live.com`, `login.microsoftonline.com`) returns `needs_you` and
    the run continues. A real IndEX session expiry still raises `SessionExpiredError` and stops the run.
  - Sign-in pages are detected by fixed rules, including pages that ask only for an email.
  - When no Apply button matches, the model picks from at most 50 controls, most relevant first.
  - Doctoral-only postings and "PhD or Master's" postings (for undergraduates) are skipped using the title,
    level and description. Master's-only wording without a PhD mention and ambiguous wording are kept.
  - Closed-posting redirects: job links in URL fragments, and redirects that change only `http` to `https`
    or `www`, no longer count as closed.
  - Fit scoring keeps the qualifications section when it cuts a posting to 3,500 characters, counts systems,
    distributed systems, compilers, ML infrastructure and web/front-end roles as CS, and sends
    `education_level` to the model.
- **Milestone 2, Workday prefill (`adapters/workday.py`):**
  - Sign-in is manual only. Each site's session is kept in its own profile under `data/browser_profiles/`.
  - Submit always needs an explicit approval. The Next button's label is checked in the same step as the
    click, line breaks are removed from single-line answers, and Apply is never clicked once the form has
    started.
  - Legal and EEO answers on outside sites come only from `data/profile.json`.
  - **The selectors have never been checked against a live Workday tenant.** The test for this is a skipped
    placeholder.
- **Milestone 3, offline end-to-end tests (`tests/test_e2e_offline.py`):**
  - Covers the whole flow: posting, fit score, CV and cover letter, nested buttons, new tab, multi-step
    form, approval, and confirmed submit.
  - Covers sign-in walls, closed postings, missing required answers, approval refused or timed out, and
    unconfirmed submits, and proves nothing is submitted without approval.
  - The browser resolves no hostnames (`--host-resolver-rules=MAP * ~NOTFOUND`), Python `requests` calls are
    blocked, and any request outside the fake pages fails the test. `tests/test_coop_flow.py` uses the same
    DNS block so the post-submit SSO redirect test never contacts Microsoft.

## In progress
- **Milestone 4, documentation:** this file and `README.md`.
- **`integration/v1` is waiting for the owner:** a live dry run, then approval to merge into `main`.

## Decisions for the owner
- On IndEX forms, `--approve auto` and `--yes` submit without a per-application approval, which conflicts with
  fixed rule 1. Outside sites already ignore both. Until this is decided, use `--approve phone` or the
  terminal prompt.
- On IndEX forms, the model may still answer legal questions such as work eligibility, which conflicts with
  fixed rule 4. Outside sites already use only `data/profile.json`.

## Next, in order
1. Test `integration/v1` on the real portal: a preview, then a dry run on the owner's PC, including one
   Workday posting to check the selectors. Fix what breaks, one fix per PR. Merge into `main` after the owner
   approves.
2. First supervised live submits, approving each one on Telegram, for about a week.
3. Stage 2, the foundation (owner: Claude). One program with one settings file, a SQLite database as its
   memory (jobs, applications, CVs, contacts, deadlines), two-way Telegram (commands and approvals from
   the phone), and scheduled jobs running in the background on the PC.
4. Referral helper: find contacts at target companies and draft messages. The owner sends each one.
5. Stage 3, tool-using assistant: plain-language requests from Telegram, with the local model choosing
   which tool to run. Each new ability is a new tool.
6. Stage 4, beyond jobs: Gmail (recruiter replies, drafted responses), Google Calendar (interviews,
   deadlines), school deadlines, and a morning brief.
7. Stage 5, later: voice messages in both directions (speech-to-text and text-to-speech on the PC).

## Notes for whoever works on this
- The local model is Qwen (LM Studio). It's good for scoring and short answers, and weaker for long,
  polished writing. Gemini is the optional cloud writer for CVs.
- Each PR is one change, with its tests and README updates. Branches are named by area, such as
  `feat/...`, `fix/...`, `docs/...`.
- Update this file's status sections when a task starts or finishes.
