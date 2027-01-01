# Job Application Assistant

[![CI](https://github.com/iahmadoosh/automation/actions/workflows/ci.yml/badge.svg)](https://github.com/iahmadoosh/automation/actions/workflows/ci.yml)

A job application assistant built with Python, Playwright, and a local Qwen model (via LM Studio).
It has two independent tools that share one LLM client:

- **uOttawa co-op assistant (`coop.py`)**: the main tool. It signs in to the Experiential
  Learning portal and IndEX, filters co-op listings, and fills application forms for you,
  Ottawa listings first.
- **LinkedIn job screener (`main.py`)**: an earlier prototype. It searches LinkedIn Easy Apply
  listings, has Qwen score each one against your resume, and opens Easy Apply on matches. It
  does not fill in or submit applications.

## Status

Only two things have been confirmed on the real portal: **IndEX login and `run --preview`**.

| Feature | Tested offline | Confirmed live |
| --- | --- | --- |
| IndEX login and preview | Yes | Yes |
| Dry run (form filling) | Yes | Not yet |
| Live submit, phone approval, unattended runs | Yes | Not yet |
| Apply/Next/Submit detection, employer sign-in, eligibility and closed-posting checks, updated fit scoring | Yes | Not yet |
| Tailored CVs, cover letters, Telegram messages | Yes | Not yet |
| Workday prefill | Yes, on fake pages | Not yet; selectors never checked on a real Workday site |

"Tested offline" means automated tests against fake local pages. Real pages can differ, so supervise the
first runs. See [ROADMAP.md](ROADMAP.md) for what's merged and what's next.

## Features
- **IndEX filtering**: Applies the term, faculty, program, and "hide applied" filters (set in `.env`),
  then groups listings into Ottawa and everywhere else.
- **Form filling**: Fills contact and profile fields from `data/profile.json`, picks or uploads your
  resume and transcript, and leaves anything uncertain (GPA, dropdowns, attestations) for you.
- **Screening answers**: Your local Qwen model writes free-text answers within each question's
  word or character limit and picks multiple-choice answers, grounded in your resume. It answers
  UNSURE rather than guessing.
- **Safe by default**: Preview mode never clicks Apply, the default dry run stops before Submit,
  and live mode always requires your explicit approval in the terminal or on Telegram (`--approve phone`)
  before any Submit (see [Approval](#approval)).
- **Employer sites**: Prefills Workday and other outside application forms, and never submits one
  without your explicit approval. You always sign in and create accounts yourself.
- **Tailored CVs**: Builds a one-page PDF CV for each job from your master resume, using your local
  model or Gemini. It can only select, reorder and reword what you wrote, and it checks every line.
- **Daily summary on your phone**: Sends the day's results to a Telegram bot.
- **LinkedIn screening**: Turns your target role into search queries and rates each listing as a
  match or reject, with a reason.

## Tech Stack
- **Language**: Python 3.12+
- **Automation**: Playwright (`>=1.51`)
- **LLM**: Local Qwen via LM Studio's REST API, optional Google Gemini API for CVs
- **Environment**: Virtual Environment (`venv`), Git/GitHub

## Architecture

```
main.py                 LinkedIn entry point (prototype)
coop.py                 uOttawa co-op entry point: login | inspect | run | summary | notify-test
cv.py                   Tailored CV generator: check | test-ai | make
doctor.py               Setup checker (env, profile, resume, Playwright, LM Studio/Gemini, Telegram)
adapters/
  linkedin.py           LinkedIn page actions
  uottawa_index.py      IndexNavigator: SSO -> dashboard -> IndEX Jobs card -> IndEX login,
                        sidebar filters, job-card scraping
  uottawa_coop.py       UOttawaCoopApplier: Ottawa-first loop, intermediary pages, form filling,
                        submit gate, search-expansion prompt
  coop_approval.py      TelegramApprover (phone buttons); auto_approve always refuses
  workday.py            WorkdayApplier: external ATS prefill, per-site profiles, explicit approval
  apply_fallback.py     Model-picked Apply button when no rule matches, sign-in page detection
  browser_utils.py      first_visible / click_and_follow (popup, tab or same page) / backoff goto
  coop_parsing.py       Pure rules: cards, location grouping, filter option matching, field plans
  coop_selectors.py     Optional selector overrides (tried before built-in fallbacks)
  cv_pdf.py             CV HTML -> PDF with headless Chromium
engine/
  evaluator.py          Shared Qwen client (JobEvaluator.query) + LinkedIn match scoring
  resume.py             resume.pdf/.txt -> cached text split into education/skills/projects/experience
  screening.py          Qwen prompts for free-text answers and multiple-choice (radio) questions
  llm.py                LM Studio and Gemini clients behind one query() interface
  cv.py                 Master resume -> tailored CV (selection, rewording, fact checks, layout)
  cover_letter.py       Cover letters for co-op runs with --cvs
  fit.py                Posting fit scoring (LLM + keyword fallback) and allow/block lists
core/
  config.py             .env -> frozen settings
  throttle.py           Jittered pauses, per-application rate limit, exponential backoff
  notify.py             Telegram bot messages, inline buttons, documents and long polling
  lock.py               Run lock preventing overlapping coop.py runs (stale after 3 h)
  summary.py            Daily summary built from the run logs
  errors.py             ConfigError / SessionExpiredError / IndexLoginError / LayoutChangedError / NotifyError
```

Each platform owns its adapter and entry point and they share the `engine/` Qwen client.
Nothing in the LinkedIn flow imports the co-op code.

## Setup

```powershell
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements-dev.txt
playwright install chromium
copy .env.example .env                       # then edit it
copy data\profile.template.json data\profile.json   # then edit it
copy data\master_resume.template.yaml data\master_resume.yaml   # then fill in (for CVs)
```

Put your resume at `assets/resume.pdf` (`data/` and the project root also work, as do `.txt`
resumes). Start LM Studio's local server with your Qwen model loaded.

### Profile (`data/profile.json`)
Besides your contact details, `program`, `year`, `coursework`, `skills` and `projects`:

| Field | Values | Used for |
| --- | --- | --- |
| `education_level` | `undergraduate` (default), `masters` or `phd` | Skipping postings you can't apply to, and fit scoring |
| `work_authorized` | `true` / `false` | "Are you authorized to work in Canada?" on IndEX and employer sites |
| `requires_sponsorship` | `true` / `false` | Sponsorship questions on IndEX and employer sites |
| `citizenship` | text matching the form's option | Citizenship questions on IndEX and employer sites |
| `eeo` | object with any of `gender`, `ethnicity`, `veteran_status`, `disability_status`, `self_identification` | Self-identification questions on IndEX and employer sites |

`requires_sponsorship`, `citizenship` and `eeo` aren't in the template; add them if you want those
questions answered. On IndEX forms, legal and self-identification answers (in English and French) come
only from explicit values in this file, never reach the model, and preselected portal defaults are left
for you rather than trusted. On employer sites, recognised legal/EEO questions also come only from this
file, but preselected defaults and neutral questions whose legal meaning appears only in the options or
surrounding text are not caught there yet — check those before approving. On both sites, a missing or
unmatched value, a work or study permit question, a work authorization or sponsorship question about
another country, or wording that isn't clear is left for you.

## uOttawa co-op (Experiential Learning -> IndEX)

> Check that automating applications is allowed by the co-op office and the platform's terms
> of use before running in live mode. You stay responsible for every application submitted.

### How a run works
1. Opens `/dashboard`. If Microsoft SSO is required, it fills in your email and waits while you
   complete MFA.
2. Clicks the **IndEX Jobs** card and follows it into a popup, a new tab, or the same tab.
3. IndEX login: sets **User Type = Student**, fills the username and password, and clicks
   **Login**. If the password is empty or a field isn't recognised, it waits for you to finish
   in the browser. A rejected login is never retried, to avoid locking your account.
4. Filters: for each configured term in `COOP_TERMS` (e.g. `2026, Fall; 2027, Winter; 2027, Summer`;
   `COOP_TERM` still works as a single-term fallback), selects Term, Faculty `Engineering`, Program
   `Computer Science`, **Hide Jobs Marked as Applied**, then clicks **Filter**. If a configured term
   isn't in the IndEX dropdown yet, it prints the available options and continues with the others.
   Postings with "Winter 2027" in the title are always skipped (`skipped_low_fit`), whatever terms you set.
5. Within each term, scrapes the job cards (title, organization, location, mobility, duration,
   programs) and splits them into **Ottawa** and **everything else**. `--max` caps applications
   across all terms combined.
6. For each Ottawa listing it opens the posting and checks it in this order: closed
   (`posting_closed`), unreadable (HTTP error, block or CAPTCHA page: `error` with a screenshot),
   eligibility (`skipped_eligibility`), then fit score (`skipped_low_fit`). See
   [Which postings are skipped](#which-postings-are-skipped).
7. It clicks through intermediary pages (Apply, Continue to Application, employer redirect notice). If no
   Apply button matches the built-in rules, the local model picks one from up to 50 visible controls, and
   the pick is checked before it's clicked. An employer sign-in page is reported as `needs_you` and the run
   moves on; if your own IndEX session has expired, the run stops instead.
8. It fills the form: profile fields, documents, Qwen free-text answers within their word/character
   limits, and Qwen multiple-choice answers (it answers UNSURE when your resume doesn't establish
   the answer).
9. Prompts: *"Finished applying to all Ottawa listings. Would you like to expand your search to
   listings outside Ottawa? (y/n)"*, then prints a summary.

### Commands
```powershell
python doctor.py                     # check .env, profile, resume, Chromium, LLM, and Telegram
python doctor.py --no-telegram       # same checks without sending a test Telegram message
python coop.py login                 # sign in once (SSO/MFA + IndEX); saves data/coop_auth.json
python coop.py run --preview         # filters + cards + posting pages only; never clicks Apply
python coop.py run                   # dry run (default): fill forms, click Next, stop before Submit
python coop.py run --live            # submit; asks "Submit this application? [y/N]" each time
python coop.py run --live --approve phone  # approve or skip each application from Telegram
python coop.py run --unattended --live --approve phone --cvs --expand yes  # headless unattended run
python coop.py run --min-fit 70      # override COOP_MIN_FIT (default 60) for this run
python coop.py run --expand no       # don't ask about non-Ottawa listings (or --expand yes)
python coop.py run --max 20          # raise the per-run cap (default 5)
python coop.py run --cvs             # also make a tailored CV and cover letter per posting (see below)
python coop.py inspect               # snapshot any pages to calibrate selectors
```

Run `--preview` first, then a dry run, before going live. A dry run still types into real forms and
clicks Next, so a site may save a draft. Every run writes `logs/coop/run-*.json`, and postings that reach
preview, a form, a sign-in wall, an error, or have no Apply button/form get a screenshot. When a step can't
find what it needs, it saves a screenshot and the page HTML to `logs/coop/error-*` and names that file in
the error message.

Never filled automatically: attestation checkboxes, unknown dropdowns, and short factual
fields (GPA, availability). They're listed as "needs you". The exception is recognised legal and
self-identification fields (on both IndEX and employer sites), filled only from explicit values in
`data/profile.json` (on employer sites, still check preselected defaults and option-only legal questions
before approving). Portal `confirm()` dialogs are always dismissed, so a dialog can't submit anything
without you.

A Submit only counts as `submitted` when the page afterwards shows confirmation text
(`submitted_regex`: "thank you", "application submitted/received", "already applied", and the
French equivalents). If the page redirects to Microsoft sign-in, or shows no confirmation text, the
result is `submit_unconfirmed`: it isn't added to the applied list, the end-of-run Telegram message
lists it, and you should check on the portal whether it went through. **On your first live
submit, check that the portal's confirmation page matches `submitted_regex`**; if it doesn't, set
`submitted_regex` in `data/coop_selectors.json`.

### Which postings are skipped
- **Closed** (`posting_closed`): the page says the job is no longer available, or the link redirects to the
  company's general job board. A redirect that only changes `http` to `https`, adds or removes `www`, or
  points to a job slug in a URL fragment (including slugs starting with board words such as
  `#/job/search-engineer`) doesn't count. Malformed Apply links, redirect checks, and non-PDF job-card
  links are ignored safely instead of aborting the run (malformed PDF-card links remain an open follow-up).
- **Not eligible** (`skipped_eligibility`): based on `education_level` and the posting's title, level and
  description. `undergraduate` skips postings open only to PhD students, or only to master's and PhD
  students; `masters` skips doctoral-only postings; `phd` skips none. Postings that ask only for a master's
  or just say "graduate students", "preferred" degrees, and unclear wording are not skipped by this check.
- **Blocked** (`skipped_low_fit`): matches `COOP_BLOCK_COMPANIES` (`COOP_ALLOW_COMPANIES` overrides it),
  `COOP_BLOCK_KEYWORDS`, a non-CS title (`COOP_SKIP_KEYWORDS`; the built-in default covers sales, marketing,
  retail, electrical, mechanical and similar), or a hard blocker: security clearance, controlled goods, or
  5+ years of experience.
- **Low fit** (`skipped_low_fit`): scored 0-100 against your resume and profile, below `COOP_MIN_FIT`
  (default `60`) or `--min-fit`. CS roles include software, web and front-end, mobile, AI/ML and ML
  infrastructure, data, cybersecurity, cloud, DevOps, systems, distributed systems, compilers, IT and
  software QA. Descriptions over 3,500 characters are shortened, keeping the qualifications section when it
  has a recognisable heading. If the model isn't available, keyword matching sets the score.

The run start message prints the minimum fit in use, and the fit score appears in the terminal, Telegram
approval requests and the run log. Before trusting unattended runs, review the first 20 fit decisions
(`fit_score`, `fit_reasons`, `fit_red_flags` and `status` in `logs/coop/run-*.json`) and adjust
`COOP_MIN_FIT` if good jobs are being skipped or poor ones kept.

### Approval
| Mode | IndEX forms | Employer sites, Workday included |
| --- | --- | --- |
| Terminal (default with `--live`) | Asks before each Submit | Asks before each Submit |
| `--approve phone` | Needs an Approve tap | Needs an Approve tap |
| `--yes` / `--approve auto` | Disabled (exits with code 2; never submits) | Disabled (exits with code 2; never submits) |

Every submission — on both IndEX and employer sites — requires an explicit approval in the terminal or via
Telegram (`--approve phone`), matching fixed rule 1 in [ROADMAP.md](ROADMAP.md). Passing `--yes` or
`--approve auto` exits immediately with a clear message before opening a browser.

### Workday and other employer sites
- **Sign-in is always yours.** The tool never types employer passwords, creates accounts, or handles
  CAPTCHAs or email verification. At a Workday sign-in it asks you to sign in in the browser window, then waits for a
  **Continue** tap (phone) or `y` (terminal). `--unattended` has no visible window, so sign in to that site
  during a normal run first. On other employer sites, a sign-in page is reported as `needs_you`. Form steps
  carrying a `"Create Account/Sign In"` progress bar or a passive `"Protected by reCAPTCHA"` footer continue
  normally, while real sign-in/account-creation pages and real CAPTCHA challenges still stop before filling.
- **Workday sessions are saved per site** in `data/browser_profiles/<host>/` (git-ignored), with that site's
  session data and no passwords.
- **Required fields it can't fill stop a Workday application** as `needs_you`, before any approval request.
- **Workday selectors are unverified on real sites.** Start with a dry run and watch it.

### Calibrating
Every step tries an optional override from `data/coop_selectors.json` first, then built-in
role, label, and text fallbacks. If a step fails, use `python coop.py inspect` on that page and
set only the key you need (see `data/coop_selectors.template.json`).

### Pacing
Random 0.8–2.5 s pauses between actions, at least 90 s (+ jitter) between applications, at most 5
applications per run, and exponential backoff on navigation timeouts and 5xx responses. All of
these are set in `.env`.

## Tailored CVs

`cv.py` makes a one-page PDF CV for a specific job from `data/master_resume.yaml`, your master
resume with everything you could ever list. For each job it picks the most relevant experience,
projects and skills, puts them in the best order, rewords bullets toward the job, and writes a
short summary.

**It never makes things up.** Names, employers, titles, dates and links always come from your
master resume. Every reworded line is checked, and is replaced by your original wording (with a
warning) if it:
- contains a number that isn't in that item in your master resume (no invented metrics);
- names a tool or technology from the job posting that isn't anywhere in your resume;
- lists a skill you didn't list.

If the AI isn't running or gives an unusable answer, the CV is still made by keyword matching,
using your exact wording.

Co-op runs with `--cvs` also make a one-page cover letter. Gemini writes it when `GEMINI_API_KEY` is set,
whatever `CV_PROVIDER` is; otherwise it's a plain template. Sentences that can't be backed by your master
resume or the posting are dropped. Both PDFs are attached to matching upload fields.

### Setup
1. `copy data\master_resume.template.yaml data\master_resume.yaml` and fill it in. Put in more than
   fits on one page; the generator chooses. It's git-ignored.
2. Check it, which also renders an untailored CV so you can see the layout:
   ```powershell
   python cv.py check
   ```
3. Choose who writes the CVs in `.env`:
   - `CV_PROVIDER=local`: your LM Studio model (`LLM_WRITING_MODEL`, or `LLM_MODEL` if empty).
     Bigger models write better; on an 8 GB GPU with 64 GB RAM, `qwen3-30b-a3b` is a good choice.
   - `CV_PROVIDER=gemini`: needs `GEMINI_API_KEY`, free from aistudio.google.com (a Gemini app
     subscription doesn't include API access). On the free tier Google may use prompts to improve
     its products.
   - `CV_PROVIDER=none`: keyword matching only, no AI.

   `CV_STYLE` sets the look: `classic` (default) or `modern`.
4. Check the AI answers: `python cv.py test-ai` (or `python cv.py test-ai --provider gemini`).

### Commands
```powershell
python cv.py make --title "Software Developer Intern" --company "Acme" --job job.txt
python cv.py make --title "..." --company "..."        # paste the description, then type END
python cv.py make ... --provider gemini                # override CV_PROVIDER for one CV
python cv.py make ... --force                          # redo today's CV for this job
python coop.py run --cvs                               # one CV per IndEX posting the run opens
```

Each CV goes in `output/cvs/<date>-<company>-<title>/`: `cv.pdf`, `cv.html`, `cv.txt` (plain text
for pasting into forms), `job.txt` and `report.json` (which model wrote it, and any warnings), plus
`cover_letter.pdf`, `.html` and `.txt` from co-op runs. If a CV runs over one page, the least relevant
lines are removed until it fits. **Read every CV and cover letter before you send it.** When a form offers
a dropdown of documents already on the portal instead of an upload field, upload the tailored PDF to the
portal yourself. The daily summary counts how many CVs were made.

## Daily summary on your phone (Telegram)

`python coop.py summary` collects the day's run logs and sends a summary to your phone through a
Telegram bot: how many applications were submitted, what needs you (fields left for you, PDF
postings), deadlines in the next 3 days, errors, and how many referral contacts were found. Each
drafted referral message arrives as its own Telegram message, ready to copy into LinkedIn.

### Setup
1. In Telegram, message **@BotFather**, send `/newbot`, and follow the prompts. It gives you a token.
2. Open your bot's chat (`t.me/<your_bot_username>`), tap **Start**, and send it any message.
3. Get your chat ID from PowerShell (paste as one line, replacing `<TOKEN>`):
   ```powershell
   $token = "<TOKEN>"; $u = Invoke-RestMethod "https://api.telegram.org/bot$token/getUpdates"; "TELEGRAM_CHAT_ID=" + $u.result[-1].message.chat.id
   ```
4. Add both values to `.env`, then check the setup:
   ```powershell
   python coop.py notify-test
   ```

### Commands
```powershell
python coop.py summary                    # send today's summary
python coop.py summary --print            # show it in the terminal instead of sending
python coop.py summary --date 2026-11-24  # summarise another day
```

### Run it automatically
First verify your setup passes cleanly with `python doctor.py`, then register two Windows Task
Scheduler jobs (run once in PowerShell; adjust `$dir` and the times to suit you):

```powershell
$dir = "$HOME\Automation"
$py = "$dir\.venv\Scripts\python.exe"
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable

# Morning unattended run (sends each ready application to your phone to Approve or Skip)
$runAction = New-ScheduledTaskAction -Execute $py `
  -Argument "coop.py run --unattended --live --approve phone --cvs --expand yes" `
  -WorkingDirectory $dir
$runTrigger = New-ScheduledTaskTrigger -Daily -At 8am
Register-ScheduledTask -TaskName "Co-op auto-applier" -Action $runAction -Trigger $runTrigger -Settings $settings

# Evening 9 PM daily summary
$sumAction = New-ScheduledTaskAction -Execute $py -Argument "coop.py summary" -WorkingDirectory $dir
$sumTrigger = New-ScheduledTaskTrigger -Daily -At 9pm
Register-ScheduledTask -TaskName "Job hunt summary" -Action $sumAction -Trigger $sumTrigger -Settings $settings
```

`-StartWhenAvailable` runs a missed task as soon as your PC is awake. Two overlapping runs cannot
collide: a run lock (`logs/coop/run.lock`) prevents concurrent runs. A running job refreshes it at
each listing, so it only expires (after 3 hours without progress) when a previous run crashed.

**Unattended & approval modes:**
- `--unattended` forces headless mode, disables all terminal prompts (requires `--expand yes` or
  `--expand no`), and defaults to `--approve phone`.
- `--approve terminal` (default for interactive runs) asks in the terminal before each Submit. It can't be
  used with `--unattended`.
- `--approve phone` (the recommended unattended mode) sends the tailored CV and cover letter, pre-submit
  screenshot, and a message with the job's location and deadline, the fit score with the minimum that applied,
  the fit reasons (matched and missing skills) and red flags, and answer previews (truncated at 400 characters
  for IndEX essay answers and 200 for entered values, including employer-site answers), with **Approve** /
  **Skip** buttons. If a required field needs you (including a preselected legal default on IndEX), phone mode
  skips it as `skipped_needs_review` on IndEX and non-Workday employer sites (or `needs_you` with a phone
  alert on Workday) without sending an approval request. It waits up to `APPROVAL_TIMEOUT_MIN` minutes
  (default `30`; timeout or Telegram errors skip safely).
- `--approve auto` and `--yes` are disabled: passing either exits with configuration error code `2` and never
  submits. Every application, on both IndEX and employer sites, requires explicit terminal or Telegram approval.

**Exit codes (`coop.py`):** `0` success, `2` configuration error, `3` session expired or IndEX login
failed, `4` portal layout changed, `5` notification error, `6` another run is already in progress
(run lock held).

**MFA limit:** Microsoft SSO and Duo/Authenticator MFA are never automated. Whenever your saved
login in `data/coop_auth.json` expires, the unattended run detects the sign-in redirect, stops
cleanly, and sends you a Telegram alert (`Login needed: run python coop.py login on your PC`).
Run `python coop.py login` on your PC to sign in again and refresh the saved session.

### Referral drafts
Referral drafts are read from `logs/outreach/drafts-YYYYMMDD.json` (a list of objects with `name`,
`company`, `profile_url` and `message`). The outreach tool that writes them is still to come, so
until then the summary reports 0 connections.

## Tests & lint
```powershell
python -m pytest -rs                 # -rs lists skipped tests and why
python -m ruff check .
python -m ruff format --check .
```
- `tests/test_coop_flow.py` drives the real applier through a fake two-tier portal (dashboard -> IndEX
  popup -> login -> filters -> cards -> intermediary page -> form). It checks Ottawa-first ordering, that
  dry runs never POST, that live runs submit only after confirmation, and that a bad password is tried
  exactly once.
- `tests/test_workday.py` does the same for a fake Workday site. One test is always skipped: it's a
  placeholder for checking selectors on a real Workday site.
- `tests/test_e2e_offline.py` runs the whole flow, from posting to approved submit, with DNS resolution and
  Python `requests` calls blocked so no real network traffic can leave the machine. `pytest` includes it, or
  run it alone with `python -m pytest -rs tests/test_e2e_offline.py`.

No test uses the real portal or a real employer site (`tests/test_coop_flow.py` and `tests/test_workday.py`
also block Chromium DNS resolution). The browser tests need Chromium (`playwright install chromium`); `tests/test_e2e_offline.py`
fails if Chromium is missing, while the older browser test files skip without it.

GitHub Actions (`.github/workflows/ci.yml`) runs four parallel jobs on every push and pull request:
`lint-and-unit` (`ruff check .`, `ruff format --check .`, and unit/light browser tests),
`browser-coop-flow` (`tests/test_coop_flow.py`), `browser-e2e-offline` (`tests/test_e2e_offline.py`), and
`browser-workday` (`tests/test_workday.py`).
