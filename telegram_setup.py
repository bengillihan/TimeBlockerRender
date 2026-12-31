"""One-time: point a Telegram bot at the planner. Run on your own machine.

    TELEGRAM_BOT_TOKEN=... TELEGRAM_WEBHOOK_SECRET=... python telegram_setup.py https://your-app-host

A bot has only one webhook, so this refuses to replace another one unless you add --force.
"""
import os
import sys

import requests


def main():
    args = [a for a in sys.argv[1:] if a != '--force']
    token, secret = os.environ.get('TELEGRAM_BOT_TOKEN'), os.environ.get('TELEGRAM_WEBHOOK_SECRET')
    if not (args and token and secret):
        sys.exit(__doc__)
    url = args[0].rstrip('/') + '/telegram/webhook'
    api = f'https://api.telegram.org/bot{token}/'
    try:
        current = requests.get(api + 'getWebhookInfo', timeout=30).json()['result'].get('url')
        if current and current != url and '--force' not in sys.argv:
            sys.exit('This bot already sends its messages somewhere else. Use a new bot, or add --force.')
        r = requests.post(api + 'setWebhook', timeout=30,
                          json={'url': url, 'secret_token': secret, 'allowed_updates': ['message'],
                                'drop_pending_updates': True}).json()
    except (requests.RequestException, KeyError, ValueError) as e:
        sys.exit(f'Could not talk to Telegram ({type(e).__name__}). Check the token.')  # never print the URL
    print('Webhook set.' if r.get('ok') else f"Telegram refused: {r.get('description')}")


if __name__ == '__main__':
    main()
