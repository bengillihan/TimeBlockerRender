# Telegram bot

Send `summary` for hours today, over the last 7 days and over the last 30 days (both include today), by category.

Add time with a message such as `APS meeting 11am-noon today` or `QuickBase from 1 to 2:30pm yesterday`.
- Dates: today (default), yesterday, a weekday name, `12/29` or `2026-12-29`.
- Times are rounded out to quarter hours. Bare hours: 7-11 is morning, 1-6 afternoon.
- Task: one named in the message, else one in a named category, else "Other APS Work" if you say APS. Otherwise nothing is added and the bot lists the tasks.
- Entries you typed are never overwritten; RescueTime estimates are replaced. Times outside your day go into Extra Time.

## Setup
1. Create a bot with @BotFather (or use one that has no webhook yet).
2. On the Railway web service set `TELEGRAM_WEBHOOK_SECRET` (a long random string of letters and digits) and `TELEGRAM_USER_EMAIL` (your planner account). Deploy.
3. On your computer: `TELEGRAM_BOT_TOKEN=... TELEGRAM_WEBHOOK_SECRET=... python telegram_setup.py https://tb.bengillihan.com`
4. Message the bot. It replies with your chat id; set it as `TELEGRAM_ALLOWED_CHAT_ID`.

The web app never needs the bot token.
