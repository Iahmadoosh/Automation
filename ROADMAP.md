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

## Done (on `main`)
- uOttawa co-op tool: login, preview, dry run, live run with terminal confirmation. Tested on the fake
  portal and on the real portal's login and preview.
- Tailored CV generator (`cv.py`): one-page PDF per job, fact checks, local model or Gemini.
- Telegram: daily summary, `notify-test`, and phone approval with Approve/Skip buttons (PR #2).
- Setup checker `doctor.py`; fit scoring with allow and block lists (PR #2).
- Unattended mode with `--approve phone|auto`, run lock, and failure alerts (PR #2).

## In progress
- **`feat/cs-targeting` (owner: Claude, via T3):** searches all configured terms (`COOP_TERMS`), CS-only fit
  targeting, a separate "couldn't open posting" error, and the post-submit safety fixes. Pushed at
  merged to `main` as PR #4 (`9b8771a`).
- **`feat/workday-prefill` (owner: Claude, via T3):** fixes for web-development titles and the link
  error, plus Workday prefill with a one-tap approval. Pushed at `21ece18`, based on `main` at `9b8771a`.
  Not yet merged. Sandbox checks pass (187 passed, 1 skipped). Live Workday selectors are unverified.

## Next, in order
1. Review `feat/workday-prefill` against `AGENTS.md` and the rules above (owner: Gemini, review only).
   Merge `feat/workday-prefill` to `main` after the owner approves the PR.
2. Test on the real portal: a preview, then a dry run on the owner's PC. Fix what breaks, one fix per PR.
3. First supervised live submits, approving each one on Telegram, for about a week.
4. Stage 2, the foundation (owner: Claude). One program with one settings file, a SQLite database as its
   memory (jobs, applications, CVs, contacts, deadlines), two-way Telegram (commands and approvals from
   the phone), and scheduled jobs running in the background on the PC.
5. Referral helper: find contacts at target companies and draft messages. The owner sends each one.
6. Stage 3, tool-using assistant: plain-language requests from Telegram, with the local model choosing
   which tool to run. Each new ability is a new tool.
7. Stage 4, beyond jobs: Gmail (recruiter replies, drafted responses), Google Calendar (interviews,
   deadlines), school deadlines, and a morning brief.
8. Stage 5, later: voice messages in both directions (speech-to-text and text-to-speech on the PC).

## Notes for whoever works on this
- The local model is Qwen (LM Studio). It's good for scoring and short answers, and weaker for long,
  polished writing. Gemini is the optional cloud writer for CVs.
- Each PR is one change, with its tests and README updates. Branches are named by area, such as
  `feat/...`, `fix/...`, `docs/...`.
- Update this file's status sections when a task starts or finishes.
