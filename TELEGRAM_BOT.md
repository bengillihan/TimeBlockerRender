# Telegram bot

Send `summary` for your APS hours (the "Work" category) today, over the last 7 days and over the last 30, with PTO, against the 30h and 130h targets. The daily job sends the same report about the previous day.

Add time with a message such as `APS meeting 11am-noon today` or `work from 1 to 2:30pm yesterday`.
- Dates: today (default), yesterday, a weekday name, `12/29` or `2026-12-29`.
- Times are rounded out to quarter hours. Bare hours: 7-11 is morning, 1-6 afternoon.
- Task: one named in the message, else one in a named category, else "Other APS Work" if you say APS or work. Otherwise nothing is added and the bot lists the categories.
- Entries you typed are never overwritten; RescueTime estimates are replaced. Times outside your day go into Extra Time.

Replies start with "Hours:" and name categories only. Messages from any other chat are ignored.

## Setup
1. The bot can be one that already sends messages, as long as nothing else receives from it (Telegram allows one webhook, and `getUpdates` stops working while it is set).
2. On the Railway web service set `TELEGRAM_WEBHOOK_SECRET` (long, random, letters and digits), `TELEGRAM_USER_EMAIL` (your planner account) and `TELEGRAM_ALLOWED_CHAT_ID`. Deploy.
3. `TELEGRAM_BOT_TOKEN=... TELEGRAM_WEBHOOK_SECRET=... python telegram_setup.py https://tb.bengillihan.com`

The web app never needs the bot token; only the daily job does, to send the report.

## Turn it off
Call Telegram's `deleteWebhook` method for the bot. Sending messages keeps working.
