"""Nightly job: import yesterday's RescueTime work into one user's planner.

    python auto_import.py            # yesterday (Pacific)
    python auto_import.py --days 3   # also catch up the two days before

RESCUETIME_API_KEY holds one person's data, so RESCUETIME_AUTO_USER_EMAIL must name the one
account to import into.
"""
import argparse
import os
import sys
from datetime import datetime, timedelta

from app import app
from models import User
import rescuetime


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
                continue
            print(f"{day}: {result['status']}, {len(result.get('created', []))} blocks, "
                  f"{result.get('unplaced', 0)} did not fit in Extra Time")
    sys.exit(1 if failed else 0)


if __name__ == '__main__':
    main()
