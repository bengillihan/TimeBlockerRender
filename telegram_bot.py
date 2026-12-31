"""Telegram bot: hour summaries and logging time by message.

The webhook replies inside its HTTP response, so the running app never needs the bot token.
Two checks guard it: Telegram's secret header (TELEGRAM_WEBHOOK_SECRET) and the one chat allowed
to use it (TELEGRAM_ALLOWED_CHAT_ID). Everything acts on the account in TELEGRAM_USER_EMAIL.

Messages are read by fixed rules (no AI service):
    summary
    APS meeting 11am-noon today
    I was in an APS meeting from 1 to 2:30pm yesterday
"""
import hashlib
import hmac
import logging
import os
import re
from collections import defaultdict
from datetime import date, datetime, timedelta

import requests
from flask import Blueprint, jsonify, request

from models import db, DailyPlan, TimeBlock, Task, Category, User, NOTES_MAX_LENGTH
import plan_sync
import rescuetime

logger = logging.getLogger(__name__)
telegram = Blueprint('telegram', __name__)

HELP = ('Send "summary" for your APS hours, or add time like this:\n'
        '  APS meeting 11am-noon today\n'
        '  work from 1 to 2:30pm yesterday')

_TIME = r'(noon|midnight|\d{1,2}(?::\d{2})?\s*(?:[ap]\.?m\.?)?)'
RANGE_RE = re.compile(rf'(?<![\d/:-])(?:from\s+)?{_TIME}\s*(?:-|–|—|\bto\b|\buntil\b|\btill?\b)\s*{_TIME}(?![\d/:-])', re.I)
WEEKDAYS = ('monday', 'tuesday', 'wednesday', 'thursday', 'friday', 'saturday', 'sunday')


class ParseError(Exception):
    pass


def today_pacific():
    return datetime.now(rescuetime.PACIFIC).date()


# ----------------------------------------------------------------------------- reading a message

def _clock(token):
    """-> (hour, minute, 'am'|'pm'|'fixed'|None)."""
    t = token.lower().replace('.', '').replace(' ', '')
    if t == 'noon':
        return 12, 0, 'fixed'
    if t == 'midnight':
        return 0, 0, 'fixed'
    m = re.fullmatch(r'(\d{1,2})(?::(\d{2}))?(am|pm)?', t)
    h, mins, half = int(m[1]), int(m[2] or 0), m[3]
    if mins > 59 or h > 23 or (half and not 1 <= h <= 12):
        raise ParseError(f'"{token}" is not a time I understand.')
    if half:
        return h % 12 + (12 if half == 'pm' else 0), mins, half
    return h, mins, None


def parse_range(first, second):
    """-> (start, end) in minutes after midnight. Bare hours: 7-11 morning, 12 noon, 1-6 afternoon."""
    (h1, m1, k1), (h2, m2, k2) = _clock(first), _clock(second)
    end = h2 * 60 + m2
    if k2 == 'fixed' and h2 == 0:
        end = 24 * 60
    if k1 is None and h1 <= 12:
        start = h1 % 12 * 60 + m1                       # morning reading
        pm = start + 12 * 60
        if k2 == 'pm' and pm < end:                     # "1-2pm"
            start = pm
        elif k2 is None and not 7 <= h1 <= 11:          # "12-1", "2-3"
            start = pm
    else:
        start = h1 * 60 + m1
    if k2 is None and end <= start and h2 <= 12:        # "11-1"
        end += 12 * 60
    if not 0 < end - start <= 12 * 60 or end > 24 * 60:
        raise ParseError('The end time needs to be after the start, within 12 hours.')
    return start, end


def parse_day(text, today):
    """-> (date, text without the date words)."""
    patterns = [
        (r'\b(\d{4})-(\d{1,2})-(\d{1,2})\b', lambda m: date(int(m[1]), int(m[2]), int(m[3]))),
        (r'\b(\d{1,2})/(\d{1,2})(?:/(\d{4}))?\b', lambda m: _month_day(m, today)),
        (r'\byesterday\b', lambda m: today - timedelta(days=1)),
        (r'\b(?:today|this (?:morning|afternoon|evening))\b', lambda m: today),
        (r'\b(?:on |last )?(' + '|'.join(WEEKDAYS) + r')\b',
         lambda m: today - timedelta(days=(today.weekday() - WEEKDAYS.index(m[1].lower())) % 7)),
    ]
    if re.search(r'\btomorrow\b', text, re.I):
        raise ParseError('I only log time that has already happened.')
    for pattern, to_date in patterns:
        m = re.search(pattern, text, re.I)
        if m:
            try:
                day = to_date(m)
            except ValueError:
                raise ParseError(f'"{m[0]}" is not a real date.')
            if day > today:
                raise ParseError('I only log time that has already happened.')
            return day, text[:m.start()] + ' ' + text[m.end():]
    return today, text


def _month_day(m, today):
    d = date(int(m[3] or today.year), int(m[1]), int(m[2]))
    return d.replace(year=d.year - 1) if not m[3] and d > today else d   # "12/30" said in January


def parse_entry(text, today=None):
    """-> (day, start_min, end_min, description) widened to whole quarter hours, or None."""
    today = today or today_pacific()
    day, rest = parse_day(text, today)
    m = RANGE_RE.search(rest)
    if not m:
        return None
    start, end = parse_range(m[1], m[2])
    start, end = start // 15 * 15, -(-end // 15) * 15
    desc = ' '.join((rest[:m.start()] + ' ' + rest[m.end():]).split())
    desc = re.sub(r'^(?:please\s+)?(?:add|log)\s+', '', desc, flags=re.I)
    desc = re.sub(r'^i\s+(?:was|worked|had|did|spent time)\s+(?:(?:in|on|at)\s+)?', '', desc, flags=re.I)
    desc = re.sub(r'^(?:an?|the)\s+', '', desc, flags=re.I).strip(' .,;:-')
    return day, start, end, desc


def pick_task(user_id, description):
    """A task named in the message, else one in a named category, else the usual APS task."""
    tasks = (Task.query.filter(Task.user_id == user_id, Task.completed.isnot(True),
                               db.or_(Task.is_template.is_(False), Task.is_template.is_(None)))
             .join(Category, Task.category_id == Category.id).all())
    said = lambda name: bool(name) and re.search(rf'(?<!\w){re.escape(name.lower())}(?!\w)', description.lower())
    usage = lambda t: (t.usage_count or 0, t.last_used or datetime.min)
    named = [t for t in tasks if said(t.title)]
    if named:
        return max(named, key=lambda t: (len(t.title), usage(t)))
    in_category = [t for t in tasks if said(t.category.name) and t.category.name.lower() != 'work']
    if in_category:
        return max(in_category, key=usage)
    return rescuetime._default_aps_task(tasks) if said('aps') or said('work') else None


# ----------------------------------------------------------------------------- writing

def _hhmm(minutes):
    return f'{minutes // 60:02d}:{minutes % 60:02d}'


def add_time(user_id, day, start, end, task, note):
    """Write the quarter hours. Typed entries are kept; RescueTime estimates are replaced.

    Times outside the visible day go into Extra Time slots, with the real time in the note.
    """
    main, extra = rescuetime._grid(db.session.get(User, user_id))
    plan = plan_sync.get_or_create_plan(user_id, day)
    existing = plan_sync.slots_by_time(plan)
    by_key = {b.import_key for b in existing.values() if b.import_key}
    free = [k for k in extra if plan_sync._is_blank(plan_sync.block_state(existing.get(k)))]
    result = {'added': 0, 'already': 0, 'kept': [], 'no_room': 0}

    for minute in range(start, end, 15):
        real = _hhmm(minute)
        key, text = real, note
        # makes a repeated or re-delivered message harmless, wherever the block ended up
        stamp = hashlib.sha1(f'tg|{day}|{real}|{task.id}|{note}'.encode()).hexdigest()
        if stamp in by_key:
            result['already'] += 1
            continue
        if real not in main:
            if not free:
                result['no_room'] += 1
                continue
            key, text = free.pop(0), f'{real} {note}'
        row = existing.get(key)
        if row is not None and row.source != 'rescuetime' and not plan_sync._is_blank(plan_sync.block_state(row)):
            result['kept'].append(real)
            continue
        if row is None:
            t = plan_sync.parse_hhmm(key)
            row = TimeBlock(daily_plan_id=plan.id, start_time=t, end_time=plan_sync.add_slot(t))
            db.session.add(row)
        row.task_id, row.notes, row.completed = task.id, text[:NOTES_MAX_LENGTH], False
        row.source, row.import_key = 'manual', stamp
        result['added'] += 1

    if result['added']:
        task.usage_count = (task.usage_count or 0) + 1
        task.last_used = datetime.utcnow()
        plan_sync.bump_revision(plan, plan.revision or 0)
        db.session.commit()
    else:
        db.session.rollback()
    return result


# ----------------------------------------------------------------------------- daily report

PREFIX = 'Hours: '           # the chat is shared with other updates
APS_CATEGORY = 'work'        # APS hours are the "Work" category
MONTHS = ('Jan.', 'Feb.', 'Mar.', 'Apr.', 'May', 'June', 'July', 'Aug.', 'Sept.', 'Oct.', 'Nov.', 'Dec.')


def _duration(minutes):
    h, m = divmod(int(round(minutes)), 60)
    return f'{h}h {m}m' if h and m else f'{m}m' if m else f'{h}h'


def report_text(user_id, day=None, posted=None, unposted=0, problem=None):
    """Hours for `day` and the 7 and 30 days ending on it, against the targets on the summary page."""
    from app import WEEKLY_TARGET_HOURS, ROLLING_30_TARGET_HOURS
    day = day or today_pacific()
    rows = (db.session.query(DailyPlan.date, Category.name, TimeBlock.source)
            .join(TimeBlock, TimeBlock.daily_plan_id == DailyPlan.id)
            .join(Task, Task.id == TimeBlock.task_id)
            .join(Category, Category.id == Task.category_id)
            .filter(DailyPlan.user_id == user_id, Task.user_id == user_id,
                    db.func.lower(Category.name) == APS_CATEGORY,
                    DailyPlan.date > day - timedelta(days=30), DailyPlan.date <= day).all())

    today_minutes = 15 * sum(1 for d, _c, _s in rows if d == day)
    category = next((c for d, c, _s in rows if d == day), '')
    today_line = (f'- Today: {_duration(today_minutes)} ({category}).' if today_minutes
                  else '- Today: no APS time posted.')

    out = [f'APS hours — {MONTHS[day.month - 1]} {day.day}', today_line]
    totals, estimated = [], 0
    for days, target in ((7, WEEKLY_TARGET_HOURS), (30, ROLLING_30_TARGET_HOURS)):
        first = day - timedelta(days=days - 1)
        worked = 15 * sum(1 for d, _c, _s in rows if d >= first)
        estimated = 15 * sum(1 for d, _c, source in rows if d >= first and source == 'rescuetime')
        pto = 60 * float(db.session.query(db.func.coalesce(db.func.sum(DailyPlan.pto_hours), 0)).filter(
            DailyPlan.user_id == user_id, DailyPlan.date >= first, DailyPlan.date <= day).scalar() or 0)
        totals.append(worked + pto)
        out.append(f'- Last {days} days: {_duration(worked)} worked + {_duration(pto)} PTO/holiday = '
                   f'{_duration(worked + pto)} / {target}h.')

    if estimated:
        out.append(f'{_duration(estimated)} of the 30-day work is estimated from RescueTime.')
    if unposted:
        out.append(f'About {_duration(unposted)} of APS activity was not posted. Including it, the totals are '
                   f'{_duration(totals[0] + unposted)} and {_duration(totals[1] + unposted)}.')
    if problem:
        out.append(problem)
    elif posted is not None:
        out.append(f'Posted {_duration(posted * 15)} from RescueTime. No changes to existing time or PTO.')
    return PREFIX + '\n'.join(out)


def send_message(text):
    """Push a message to the owner's chat. Used by the scheduled job; needs TELEGRAM_BOT_TOKEN."""
    token, chat = os.environ.get('TELEGRAM_BOT_TOKEN'), os.environ.get('TELEGRAM_ALLOWED_CHAT_ID')
    if not (token and chat):
        return False
    try:
        r = requests.post(f'https://api.telegram.org/bot{token}/sendMessage', timeout=30,
                          json={'chat_id': chat, 'text': text[:4000]})
    except requests.RequestException as e:
        raise RuntimeError(f'Telegram send failed ({type(e).__name__})') from None   # the URL holds the token
    if not r.ok:
        raise RuntimeError(f'Telegram send failed (HTTP {r.status_code})')
    return True


# ----------------------------------------------------------------------------- webhook

def reply_to(user_id, text):
    text = text.strip()
    if re.fullmatch(r'/?(summary|hours|today|week|month|status)(@\w+)?\??', text, re.I) \
            \
            or (re.search(r'\b(summary|how many hours)\b', text, re.I) and not RANGE_RE.search(text)):
        return report_text(user_id)
    try:
        entry = parse_entry(text)
        if entry is None:
            return HELP
        day, start, end, description = entry
        task = pick_task(user_id, description)
        if task is None:
            names = sorted(c.name for c in Category.query.filter_by(user_id=user_id))
            return ('Nothing added: I could not tell what that was. Send it again saying APS, or one of these '
                    'categories: ' + ', '.join(names) + '.')
        r = add_time(user_id, day, start, end, task, description or task.title)
    except (ParseError, plan_sync.SaveError) as e:
        return f'Nothing added: {e}'
    except plan_sync.RevisionConflict:
        db.session.rollback()
        return 'Nothing added: that day changed while I was saving. Send it again.'
    out = [f'{day:%a %b %-d}, {_hhmm(start)}-{_hhmm(end)} ({task.category.name}): added {r["added"] * 15 / 60:.2f} h.']
    if r['already']:
        out.append(f'{r["already"] * 15 / 60:.2f} h was already logged by this message.')
    if r['kept']:
        out.append('Left your existing entries at ' + ', '.join(r['kept']) + '.')
    if r['no_room']:
        out.append(f'{r["no_room"] * 15 / 60:.2f} h is outside your day and Extra Time is full, so it was not added.')
    return '\n'.join(out)


@telegram.route('/telegram/webhook', methods=['POST'])
def webhook():
    secret = os.environ.get('TELEGRAM_WEBHOOK_SECRET', '')
    sent = request.headers.get('X-Telegram-Bot-Api-Secret-Token', '')
    if not secret or not hmac.compare_digest(sent.encode(), secret.encode()):
        return jsonify({'error': 'Resource not found'}), 404
    message = (request.get_json(silent=True) or {}).get('message') or {}
    chat = message.get('chat') or {}
    text = message.get('text')
    if not text or chat.get('type') != 'private':
        return jsonify({})

    def answer(body):
        body = body if body.startswith(PREFIX) else PREFIX + body
        return jsonify({'method': 'sendMessage', 'chat_id': chat['id'], 'text': body[:4000]})

    allowed = os.environ.get('TELEGRAM_ALLOWED_CHAT_ID', '').strip()
    if not allowed or str(chat.get('id')) != allowed:  # anyone else gets silence
        return jsonify({})
    email = os.environ.get('TELEGRAM_USER_EMAIL', '').strip().lower()
    user = User.query.filter(db.func.lower(User.email) == email).first() if email else None
    if user is None:
        return answer('Setup incomplete: TELEGRAM_USER_EMAIL does not match an account.')
    try:
        return answer(reply_to(user.id, text))
    except Exception:
        db.session.rollback()
        logger.exception('Telegram message failed')  # still 200, so Telegram does not redeliver it forever
        return answer('Something went wrong; nothing may have been saved. Send "summary" to check.')
