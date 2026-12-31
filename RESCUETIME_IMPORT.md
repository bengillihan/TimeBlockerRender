# RescueTime import, safe saves, and sessions

## Setup (Railway)
- `RESCUETIME_API_KEY` – set only as a Railway variable. Sent in an `Authorization: Bearer` header; never in URLs, logs or responses.
- `RESCUETIME_ACCOUNT_TZ` – time zone RescueTime reports timestamps in (default `America/Los_Angeles`). **RescueTime's docs do not state this for interval data; check the first/last timestamps shown in the import preview against a day you know.**
- Personal projects are managed **in the app** (Import dialog -> "Personal projects", or the "mark personal" buttons in a preview), stored per user. Names match case-insensitively as substrings; minimum 3 characters.
- The app migrates the schema itself at startup (additive only): `daily_plan.revision`, `time_block.source/import_key`, `time_block.notes` widened 15 -> 200, new `user_session` table. `users.current_session_id` is kept but unused.

## What counts as APS work
- Outlook (desktop or web; Outlook in Safari is CCFW and left out), Excel, Word, Notion, Teams, Parallels, VS Code, QuickBase, Sage and every `aps.work` site.
- Half of ChatGPT, Claude and Gemini time.
- Railway, unless the project is unidentified (flagged) or personal.
- VS Code and Railway projects in your personal-projects list are left out, as is everything not listed here (including Gmail and Google Docs/Sheets).
- Task: Outlook goes to an Email task, QuickBase and Sage to their own, everything else to "Other APS Work".

## Manual import (the dialog)
- A 15-minute block is proposed only if **more than 7.5 minutes** of it was work. Only blank slots are written; re-running adds nothing. Imported blocks are marked as estimates (`source = rescuetime`) until you edit them.

## Automatic nightly import
- Same rule for each quarter hour. The shorter pieces are **added up for the day** and fill Extra Time slots, as does work outside your day's start and end. Quarter hours you already filled are not counted again.
- Work that does not fit in Extra Time is not added; the job log says how many blocks. Raise "extra blocks" in settings (maximum 20).
- Each day is imported once (`import_run` table), so blocks you delete or edit are not re-added.
- Setup: add a second Railway service from this repo, set its config file path to `/railway.cron.json` (runs 14:00 UTC, 6 a.m. Pacific in winter), give it the web service's variables plus `RESCUETIME_AUTO_USER_EMAIL` (the account to import into). For the daily Telegram report also give it `TELEGRAM_BOT_TOKEN` and `TELEGRAM_ALLOWED_CHAT_ID`.
- Catch up missed days: `python auto_import.py --days 3`.

## Source
Analytic Data API, `perspective=interval`, 5-minute buckets with window titles. Checked against the live API on 2026-12-31: the request, column names and window titles work. The timestamp time zone is still an assumption.

## Tests
`pip install -r requirements.txt pytest`, point `TEST_DATABASE_URL` at a scratch Postgres, then `cd tests && pytest` and `node --test tests/js/plan-sync.test.js`.
