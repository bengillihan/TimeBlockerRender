from datetime import date, time

import pytest

from conftest import login
from models import db, TimeBlock, User
import telegram_bot as bot

TODAY = date(2026, 12, 31)   # a Thursday


@pytest.mark.parametrize('text,day,start,end,desc', [
    ('I was in a APS meeting from 11am-noon today', TODAY, '11:00', '12:00', 'APS meeting'),
    ('APS meeting 11-12', TODAY, '11:00', '12:00', 'APS meeting'),
    ('APS 1-2:30pm yesterday', date(2026, 12, 30), '13:00', '14:30', 'APS'),
    ('log APS 11 to 1pm', TODAY, '11:00', '13:00', 'APS'),
    ('APS 12-1', TODAY, '12:00', '13:00', 'APS'),
    ('APS 9:10am - 9:50am monday', date(2026, 12, 28), '09:00', '10:00', 'APS'),
    ('APS 8pm-9pm 12/29', date(2026, 12, 29), '20:00', '21:00', 'APS'),
])
def test_reads_times_and_dates(text, day, start, end, desc):
    d, s, e, what = bot.parse_entry(text, TODAY)
    assert (d, bot._hhmm(s), bot._hhmm(e), what) == (day, start, end, desc)


@pytest.mark.parametrize('text', ['APS 2pm-1pm', 'APS 11-12 tomorrow', 'APS 25:00-26:00', 'APS 11-12 2/30'])
def test_rejects_bad_times(text):
    with pytest.raises(bot.ParseError):
        bot.parse_entry(text, TODAY)


@pytest.fixture()
def chat(app, seed, monkeypatch):
    for k, v in (('TELEGRAM_WEBHOOK_SECRET', 's3cret'), ('TELEGRAM_ALLOWED_CHAT_ID', '42'),
                 ('TELEGRAM_USER_EMAIL', 'ME@example.test')):
        monkeypatch.setenv(k, v)
    user = db.session.get(User, seed['me'])
    user.day_start_time, user.day_end_time, user.extra_blocks = time(7, 0), time(16, 30), 4
    db.session.commit()
    client = app.test_client()

    def send(text, chat_id=42, secret='s3cret'):
        r = client.post('/telegram/webhook', headers={'X-Telegram-Bot-Api-Secret-Token': secret},
                        json={'message': {'chat': {'id': chat_id, 'type': 'private'}, 'text': text}})
        db.session.expire_all()
        return r
    return send


def test_meeting_is_added_once_and_shows_in_summary(chat, seed):
    text = 'I was in a APS meeting from 11am-noon today'
    assert 'added 1.00 h' in chat(text).get_json()['text']
    assert 'added 0.00 h' in chat(text).get_json()['text']
    assert TimeBlock.query.count() == 4 and {b.task_id for b in TimeBlock.query} == {seed['aps']}
    out = chat('summary').get_json()['text']
    assert out.count('1.00 h') >= 3 and 'Last 30 days' in out


def test_typed_entries_kept_and_estimates_replaced(chat, seed):
    chat('Home stuff 9-9:15')
    assert 'Left your existing entries at 09:00' in chat('APS 9-9:30').get_json()['text']
    block = TimeBlock.query.filter_by(start_time=time(9, 15)).one()
    block.source = 'rescuetime'; db.session.commit()
    assert 'added 0.25 h' in chat('Home stuff 9:15-9:30').get_json()['text']


def test_outside_the_day_uses_extra_time_once(chat):
    chat('APS 8pm-9pm'); chat('APS 8pm-9pm')
    assert sorted(b.start_time.strftime('%H:%M') for b in TimeBlock.query) == ['16:45', '17:00', '17:15', '17:30']


def test_time_entry_mentioning_summary_is_still_logged(chat):
    assert 'added 1.00 h' in chat('APS summary report 1-2pm').get_json()['text']


def test_unknown_task_adds_nothing(chat):
    assert 'Nothing added' in chat('dentist 2-3pm').get_json()['text']
    assert TimeBlock.query.count() == 0


def test_only_the_owner_can_use_it(chat):
    assert chat('APS 11-12', secret='wrong').status_code == 404
    assert chat('summary', chat_id=7).get_json() == {}
    assert TimeBlock.query.count() == 0
