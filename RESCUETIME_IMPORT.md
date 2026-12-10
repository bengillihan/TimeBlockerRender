# RescueTime import, safe saves, and sessions

## Setup (Railway)
- `RESCUETIME_API_KEY` – set only as a Railway variable. Sent in an `Authorization: Bearer` header; never in URLs, logs or responses.
- `RESCUETIME_ACCOUNT_TZ` – time zone RescueTime reports timestamps in (default `America/Los_Angeles`). **RescueTime's docs do not state this for interval data; check the first/last timestamps shown in the import preview against a day you know.**
- Personal projects are managed **in the app** (Import dialog -> "Personal projects", or the "mark personal" buttons in a preview), stored per user. Names match case-insensitively as substrings; minimum 3 characters.
- The app migrates the schema itself at startup (additive only): `daily_plan.revision`, `time_block.source/import_key`, `time_block.notes` widened 15 -> 200, new `user_session` table. `users.current_session_id` is kept but unused.

## Import behaviour
- Source: Analytic Data API, `perspective=interval`, finest resolution (5-minute buckets), with window titles when the plan allows (falls back to activity-only). The Daily Summary feed is not used (daily totals only). A CSV export of the same report can be uploaded instead.
- A 15-minute block is proposed only if **more than 7.5 minutes** of it was APS work; label = APS task with the most seconds in the block. Buckets are capped at 5 minutes, exact duplicate rows count once.
- Rules: QuickBase, Sage, desktop Outlook = APS. VS Code / Railway = APS unless the workspace/project is in your personal-projects list; unidentifiable ones are flagged (unchecked). Outlook in Safari = CCFW (excluded); Outlook that can't be told apart is flagged. Everything else is left out and listed.
- Only blank slots are written; existing entries are never changed; re-running adds nothing. Imported blocks are marked as estimates (`source = rescuetime`) until you edit them.
- Not verified against the live API (no key used): exact column headers, the `interval`/`resolution_time` parameter name, and whether window titles are available on your plan.

## Tests
`pip install -r requirements.txt pytest`, point `TEST_DATABASE_URL` at a scratch Postgres, then `cd tests && pytest` and `node --test tests/js/plan-sync.test.js`.
