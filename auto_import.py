"""Daily job: import yesterday's RescueTime work into one user's planner, then report it on Telegram.

    python auto_import.py            # yesterday (Pacific)
    python auto_import.py --days 3   # also catch up the two days before

RESCUETIME_API_KEY holds one person's data, so RESCUETIME_AUTO_USER_EMAIL must name the one
account to import into. The report is sent when TELEGRAM_BOT_TOKEN and TELEGRAM_ALLOWED_CHAT_ID
are set.
"""
import argparse
import os
import sys
from datetime import datetime, timedelta

from app import app
from models import User
import rescuetime
import telegram_bot


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--days', type=int, default=1)
    days = parser.parse_args().days
    email = os.environ.get('RESCUETIME_AUTO_USER_EMAIL', '').strip().lower()
    if not email:
        sys.exit('RESCUETIME_AUTO_USER_EMAIL is not set; nothing imported.')
    failed = False
    with app.app_context():
        user = User.query.filter(User.email.ilike(email.replace('%', r'\%').replace('_', r'\_'))).first()
        if user is None:
            sys.exit('No user matches RESCUETIME_AUTO_USER_EMAIL.')
        today = datetime.now(rescuetime.PACIFIC).date()
        for n in range(days, 0, -1):
            day = today - timedelta(days=n)
            try:
                result = rescuetime.auto_import(user.id, day, *rescuetime.fetch_rows(day))
            except rescuetime.ImportError_ as e:
                failed = True
                print(f'{day}: failed: {e}')
                result, problem = {}, f'RescueTime import failed: {e}'
            else:
                problem = 'RescueTime has no data for this day yet.' if result['status'] == 'no_data' else None
                print(f"{day}: {result['status']}, {len(result.get('created', []))} blocks, "
                      f"{result.get('unplaced', 0)} did not fit in Extra Time")
            if n == 1:                                    # report once, after any catch-up days
                posted = len(result['created']) if 'created' in result else None
                try:
                    telegram_bot.send_message(telegram_bot.report_text(
                        user.id, day, posted, result.get('unposted_minutes', 0), problem))
                except RuntimeError as e:
                    failed = True
                    print(e)
    sys.exit(1 if failed else 0)


if __name__ == '__main__':
    main()
