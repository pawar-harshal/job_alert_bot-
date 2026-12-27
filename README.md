# job_alert_bot

Finds relevant job openings and pushes them to Telegram as a single digest per run, so applications can be made manually — via the platform, the company's own career page, or a drafted email to an HR contact.

Structure mirrors [TicketPilot](https://github.com/pawar-harshal) — same `ConfigReader`/`Configuration`/`Logger` split, same PascalCase module naming, same file-only rotating log, same exception-handling shape (narrow/expected exceptions logged at `warning` and handled; a final `except Exception` logged at `error`; one bad item never kills the whole run).

Full design: see the project's design document (shared separately).

## What's working now

- Sources LinkedIn + Indeed via `python-jobspy`, across an expanded list of search terms (generic SDE/full-stack titles, AI/RAG/Agentic titles, stack-specific titles)
- Proactive broad web search (`sourcing/ProactiveSearch.py`) for postings outside LinkedIn/Indeed/Naukri — self-throttled to protect the shared Google search quota
- Filters every result: Mumbai-area or remote, ≤3 years experience (or unspecified), matches the configured skill set, hard-excludes .NET/C++/C#
- Dedupes against a local SQLite file, including within a single run (a job matching two search terms isn't alerted twice)
- Per-job company career-page matching (`enrichment/CareerPageFinder.py`) — best effort, links the digest straight to the company's own listing when found
- HR/recruiter contact lookup (`enrichment/HrContact.py`) — LinkedIn X-ray search + email verification primary, Hunter.io/Apollo.io domain search backup, a free `hr@domain` guess as the always-available floor; every company cached so each is only looked up once ever
- Sends one Telegram digest message per run (splits only if it would exceed Telegram's message length limit)
- Interactive `/mail <number>` Telegram command (`telegram/Commands.py`) — drafts a tailored outreach email (via LLM, `email_drafting/Draft.py`) for any digest job, with its HR contact, for you to review and send yourself
- File-only logging (`job_alert_bot/logs/job_alert_bot.log`) — nothing prints to the terminal on a normal run

## Screening pipeline (accuracy)

Each new job goes through, cheapest check first:

1. **Seen before?** by URL *or* by company + title + city (catches the same job on LinkedIn and Indeed, and reposts with a new ID, for `repost_window_days`).
2. **Location + title** -- whole-word title matching with a built-in seniority list (senior, sr, lead, principal, staff, manager, architect, SDE II/III, intern, trainee, ...) on top of `exclude_title_keywords`.
3. **Full description** for LinkedIn jobs, fetched only for jobs that survived step 2, capped per run, cached forever, and paused automatically if LinkedIn starts blocking (`sourcing/LinkedInDescription.py`).
4. **Stack + experience rules** -- whole-word keywords; understands `5-8 years`, `5-8 years` with an en dash, "five years", `yrs`, and ignores "last 3 years".
5. **LLM scoring** (`scoring/LlmScorer.py`) -- reads the real text against `data/profile.txt` and returns min years, seniority and a 0-100 fit score. Only `match_score >= min_match_score` and `min_years <= max_experience_years` are alerted. Jobs with no description are scored on the title alone and must reach `min_match_score_no_description` (default 75). Falls back to the rules if no LLM key / the call fails.
6. **Digest** is sorted best match first, each entry shows the score and a one-line reason. A job whose description could not be fetched is sent with a clear warning, ranked last.

Edit `data/profile.txt` when your experience or target roles change -- the LLM scores against it.

### Dry run (recommended before going live)

```bash
python -m job_alert_bot.JobAlertBot --dry-run
```

Decides everything, sends nothing to Telegram, marks nothing as seen, and appends every decision (with the reason) to `job_alert_bot/data/dry_run_report.csv`.

### Tests

```bash
pip install pytest
python -m pytest -q tests      # uses data/config.example.ini, no network, no secrets
```

## Optional API keys (all work fine left blank — each feature just degrades cleanly)

Set any of these in `config.ini`'s `[ENVIRONMENT]` section when you have them:
- `llm_api_key` — already set (reuses TicketPilot's OpenRouter key) — powers `Draft.py`
- `hunter_api_key` / `apollo_api_key` — HR-contact backup sources
- `google_search_api_key` + `google_search_engine_id` — powers the LinkedIn search, `ProactiveSearch.py`, and `CareerPageFinder.py` (all three share one free 100-queries/day quota)

## Running the two long-lived pieces on the VM

```bash
# The main cron job (every 20-30 min) -- see below
python -m job_alert_bot.JobAlertBot

# The /mail command listener -- run as its OWN separate, continuously-running
# process (systemd/screen/tmux), NOT via cron -- it needs to stay listening.
python -m job_alert_bot.telegram.Commands
```

## Architecture

```
job_alert_bot/
├── job_alert_bot/
│   ├── JobAlertBot.py        # entrypoint
│   ├── utils/
│   │   ├── ConfigReader.py    # thin configparser wrapper
│   │   ├── Configuration.py   # typed constants, GENERAL/ENVIRONMENT split
│   │   └── Logger.py          # file-only rotating logger
│   ├── data/config.ini        # gitignored -- create this yourself (see below)
│   ├── sourcing/               # JobspySource.py, ProactiveSearch.py
│   ├── filtering/               # Location.py, Experience.py, Stack.py
│   ├── dedupe/Store.py          # SQLite dedupe (in-run + persistent)
│   ├── enrichment/               # CareerPageFinder.py, HrContact.py + its Hunter/Apollo/
│   │                             # LinkedIn/EmailGuesser/ContactCache providers
│   ├── telegram/                  # Digest.py, Commands.py, MailMapping.py
│   ├── utils/LlmClient.py         # shared OpenAI-compatible LLM call (retry/logging)
│   └── email_drafting/Draft.py
├── setup.py
└── .gitignore
```

## Setup

`config.ini` is gitignored (it holds the live Telegram bot token) — after cloning, create `job_alert_bot/data/config.ini` yourself with real values. See `utils/Configuration.py` for every key it expects, split into `[GENERAL]` (behaviour/algorithm settings, same on any machine) and `[ENVIRONMENT]` (secrets and machine-specific values — each one can also be set as an OS environment variable of the same name to override the file).

```bash
python -m venv venv
source venv/bin/activate   # or venv\Scripts\activate on Windows
pip install -e .
python -m job_alert_bot.JobAlertBot
```

Check `job_alert_bot/logs/job_alert_bot.log` to see what happened — logging is file-only, nothing prints to the terminal.

## Running on a schedule (VM, via cron)

```
*/25 * * * * /home/<user>/job_alert_bot/venv/bin/python -m job_alert_bot.JobAlertBot
```

---

Built as a personal project by [Harshal Pawar](https://github.com/pawar-harshal).


## Telegram buttons, Mail HR and the tracker

Each new match arrives as its own message with buttons:

| Button | What it does |
|---|---|
| Apply | Opens the job page |
| Mail HR | Finds the HR contact, drafts an email and shows it with **Send / Redraft / Cancel**. Send mails it from your Gmail with your resume attached, only after you tap it |
| Save | Adds the job to the tracker |
| Skip | Marks the job as not interested |

Commands (the listener `python -m job_alert_bot.telegram.Commands` must be running):
`/tracker`, `/applied N`, `/interview N`, `/offer N`, `/rejected N`, `/saved N`, `/export` (CSV for Excel / Google Sheets; `/export all` includes untouched jobs), `/mail N`, `/help`.

Only the configured `telegram_chat_id` is obeyed. At most `max_mails_per_day` mails are sent per 24 hours.

To enable sending, set `smtp_user` and `smtp_app_password` (Google Account -> Security -> 2-Step Verification -> App passwords) in `[ENVIRONMENT]`, and put your resume at `job_alert_bot/data/resume.pdf` (it is gitignored). Without these, Mail HR still shows the draft to copy into Gmail.

## Target companies (direct career boards)

`job_alert_bot/data/companies.txt` lists companies to watch. Greenhouse, Lever and Ashby publish their jobs as free public feeds with the full description, so these jobs are scored on real text and appear the day they are posted -- no LinkedIn blocking.

    python -m job_alert_bot.sourcing.CompanyBoards discover   # probe the list, save the boards that exist
    python -m job_alert_bot.sourcing.CompanyBoards list       # show eligible jobs right now

`discover` writes `data/company_boards.json` (gitignored, per machine). After that every normal run reads those boards at most every `company_boards_interval_hours`. Only Mumbai / Navi Mumbai / Thane jobs and remote jobs open to India (or with no country named) are kept; US/EU-only remote jobs are dropped before scoring.
