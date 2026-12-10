"""RescueTime -> planner import (on demand, preview first, never overwrites).

Data source
-----------
Analytic Data API, perspective=interval with the finest resolution ("minute" = 5-minute buckets).
That is the only RescueTime report with intraday timestamps. The Daily Summary feed has daily
totals only, so it is NOT used (we do not invent start times). A CSV export of the same interval
report can be uploaded as a fallback.

Facts NOT confirmed by RescueTime's docs (verify with a real call before trusting):
  * the time zone of interval timestamps (we assume the account time zone, RESCUETIME_ACCOUNT_TZ,
    default America/Los_Angeles, and show first/last timestamps in the preview so it is checkable);
  * the exact column headers (we match them by name, case-insensitively);
  * whether the "document" kind (window titles, needed to tell VS Code/Railway projects apart)
    is available on the plan; if the request is refused we retry with activity-only and flag.

The API key is read from the RESCUETIME_API_KEY environment variable only, sent in an
Authorization header (never in the URL), and never logged or returned.
"""
import csv
import hashlib
import io
import logging
import os
import re
from collections import defaultdict
from datetime import date as date_cls, datetime, timedelta

import pytz
import requests

from models import db, DailyPlan, TimeBlock, Task, Category, ImportExclusion, NOTES_MAX_LENGTH
import plan_sync

logger = logging.getLogger(__name__)

API_URL = 'https://www.rescuetime.com/anapi/data'
PACIFIC = pytz.timezone('America/Los_Angeles')
BUCKET_SECONDS = 300           # RescueTime "minute" resolution = 5-minute buckets
SLOT_SECONDS = 15 * 60
MIN_APS_SECONDS = 450          # a 15-min block counts only if MORE than 7.5 min was APS work
MAX_CSV_BYTES = 2 * 1024 * 1024
MAX_NOTE = 80                  # imported notes stay short (the field allows 200)


class ImportError_(Exception):
    pass


def account_tz():
    return pytz.timezone(os.environ.get('RESCUETIME_ACCOUNT_TZ', 'America/Los_Angeles'))


MIN_EXCLUSION_LEN = 3   # a 1-2 character term would match almost everything


def personal_terms(user_id):
    return [e.name.strip().lower() for e in ImportExclusion.query.filter_by(user_id=user_id).all()]


def add_exclusion(user_id, name):
    name = ' '.join((name or '').split())[:100]
    if len(name) < MIN_EXCLUSION_LEN:
        raise ImportError_(f'Use at least {MIN_EXCLUSION_LEN} characters so the name is specific.')
    if name.lower() in personal_terms(user_id):
        return None
    row = ImportExclusion(user_id=user_id, name=name)
    db.session.add(row)
    db.session.commit()
    return row


# ----------------------------------------------------------------------------- fetching

def fetch_rows(day, session=None):
    """Return (headers, rows) covering `day` +/- 1 day (so Pacific day edges are complete)."""
    key = os.environ.get('RESCUETIME_API_KEY')
    if not key:
        raise ImportError_('RescueTime is not configured on the server (RESCUETIME_API_KEY is not set). '
                           'You can upload a RescueTime CSV export instead.')
    http = session or requests
    begin, end = (day - timedelta(days=1)).isoformat(), (day + timedelta(days=1)).isoformat()
    last_err = None
    for kind in ('document', 'activity'):
        params = {'perspective': 'interval', 'resolution_time': 'minute', 'interval': 'minute',
                  'restrict_kind': kind, 'restrict_begin': begin, 'restrict_end': end, 'format': 'json'}
        try:
            r = http.get(API_URL, params=params, headers={'Authorization': f'Bearer {key}'}, timeout=30)
        except requests.RequestException as e:
            logger.warning('RescueTime request failed: %s', type(e).__name__)
            raise ImportError_('Could not reach RescueTime. Try again shortly.')
        if r.status_code in (401, 403):
            raise ImportError_('RescueTime rejected the API key (check RESCUETIME_API_KEY).')
        if r.status_code == 429:
            raise ImportError_('RescueTime rate limit hit. Wait a few minutes and retry.')
        if r.ok:
            try:
                body = r.json()
                return body['row_headers'], body['rows']
            except (ValueError, KeyError):
                raise ImportError_('Unexpected response from RescueTime.')
        last_err = r.status_code
        logger.warning('RescueTime returned HTTP %s for kind=%s', r.status_code, kind)
    raise ImportError_(f'RescueTime returned an error (HTTP {last_err}).')


def parse_csv(text):
    if len(text.encode('utf-8', 'ignore')) > MAX_CSV_BYTES:
        raise ImportError_('CSV is too large.')
    reader = csv.reader(io.StringIO(text))
    try:
        headers = next(reader)
    except StopIteration:
        raise ImportError_('CSV is empty.')
    return headers, [r for r in reader if r]


def _col(headers, *needles):
    for i, h in enumerate(headers):
        hl = h.strip().lower()
        if any(n in hl for n in needles):
            return i
    return None


def normalize_rows(headers, rows, day):
    """-> (entries, notes). entries: [{start: aware Pacific datetime, seconds, activity, document}]
    restricted to Pacific calendar day `day`. Timestamps are interpreted in account_tz()."""
    i_date, i_secs = _col(headers, 'date'), _col(headers, 'time spent')
    i_act, i_doc = _col(headers, 'activity'), _col(headers, 'document')
    if i_date is None or i_secs is None or (i_act is None and i_doc is None):
        raise ImportError_('This does not look like a RescueTime interval report '
                           '(needs Date, Time Spent, and Activity/Document columns).')
    src_tz, notes = account_tz(), []
    seen, entries, skipped_dst = {}, [], 0
    for r in rows:
        try:
            naive = datetime.fromisoformat(str(r[i_date]).strip().replace('Z', '')).replace(tzinfo=None)
            secs = float(r[i_secs])
        except (ValueError, IndexError, TypeError):
            continue
        activity = (r[i_act] if i_act is not None and i_act < len(r) else '') or ''
        document = (r[i_doc] if i_doc is not None and i_doc < len(r) else '') or ''
        try:
            local = src_tz.localize(naive, is_dst=None)
        except (pytz.AmbiguousTimeError, pytz.NonExistentTimeError):
            skipped_dst += 1
            continue
        pac = local.astimezone(PACIFIC)
        if pac.date() != day:
            continue
        k = (pac, activity, document)
        seen[k] = max(seen.get(k, 0), secs)  # identical duplicate rows count once
    for (pac, activity, document), secs in seen.items():
        entries.append({'start': pac, 'seconds': secs, 'activity': activity, 'document': document})
    if skipped_dst:
        notes.append(f'{skipped_dst} row(s) fell in a daylight-saving gap/overlap and were skipped.')
    # A 5-minute bucket cannot hold more than 5 minutes: scale down if rows add up to more.
    by_bucket = defaultdict(list)
    for e in entries:
        by_bucket[e['start']].append(e)
    for items in by_bucket.values():
        total = sum(i['seconds'] for i in items)
        if total > BUCKET_SECONDS:
            for i in items:
                i['seconds'] *= BUCKET_SECONDS / total
    return entries, notes


# ----------------------------------------------------------------------------- classification

VSCODE_APPS = {'visual studio code', 'code', 'vs code', 'vscode', 'code - insiders', 'code.exe'}
OUTLOOK_DESKTOP = {'microsoft outlook', 'outlook.exe', 'outlook (classic)', 'new outlook', 'olk', 'olk.exe'}
GENERIC_RAILWAY_TITLES = {'', 'railway', 'dashboard', 'login', 'log in', 'new project', 'account',
                          'settings', 'projects', 'new', 'home', 'sign in'}


def vscode_workspace(document):
    t = re.sub(r'\s*[-—–]\s*(Visual Studio Code|Code)(\s*-\s*Insiders)?\s*$', '', document or '').strip()
    t = re.sub(r'\[[^\]]*\]|\((Workspace|Git)\)', '', t).strip()
    parts = [p.strip() for p in re.split(r'\s[-—–]\s', t) if p.strip()]
    return parts[-1] if parts else ''


def railway_project(document):
    first = re.split(r'\s[|–—-]\s', (document or '').strip())[0].strip()
    return '' if first.lower() in GENERIC_RAILWAY_TITLES else first


def _is_personal(terms, *texts):
    blob = ' '.join(t.lower() for t in texts if t)
    return any(t in blob for t in terms)


def classify(activity, document='', personal=()):
    """-> dict(decision='aps'|'excluded'|'flagged', hint, label, reason).
    hint is a keyword used to pick the matching APS task; label becomes the short project note."""
    a, d = (activity or '').strip().lower(), (document or '').strip().lower()
    both = f'{a} {d}'

    if 'quickbase' in both:
        return dict(decision='aps', hint='quickbase', label='QuickBase', reason='QuickBase is always APS')
    if re.search(r'\bsage\b', both):
        return dict(decision='aps', hint='sage', label='Sage', reason='Sage is always APS')

    if 'outlook' in both:
        if 'safari' in both:
            return dict(decision='excluded', reason='Outlook in Safari is CCFW, not APS')
        if a in OUTLOOK_DESKTOP:
            return dict(decision='aps', hint='outlook', label='Outlook', reason='Outlook desktop app is always APS')
        return dict(decision='flagged', hint='outlook', label='Outlook',
                    reason="Outlook: RescueTime doesn't say whether this is the desktop app (APS) or Safari (CCFW)")

    if a in VSCODE_APPS or 'visual studio code' in d:
        ws = vscode_workspace(document)
        if not ws:
            return dict(decision='flagged', hint='vs code', label='VS Code',
                        reason='VS Code: workspace/repo not identified')
        if _is_personal(personal, ws):
            return dict(decision='excluded', reason=f'VS Code workspace "{ws}" is a known personal project')
        return dict(decision='aps', hint='vs code', label=f'VS Code: {ws}', reason='VS Code (usually APS)')

    if 'railway' in a or 'railway' in d:
        proj = railway_project(document)
        if proj and _is_personal(personal, proj, document):
            return dict(decision='excluded', reason=f'Railway project "{proj}" is a known personal project')
        if not proj:
            return dict(decision='flagged', hint='railway', label='Railway',
                        reason='Railway: project not identified')
        return dict(decision='aps', hint='railway', label=f'Railway: {proj}', reason='Railway (usually APS)')

    return dict(decision='excluded', reason='Not mapped to APS (personal or ambiguous)')


# ----------------------------------------------------------------------------- task resolution

def resolve_task(tasks, hint, default_task):
    h = (hint or '').lower()
    if h:
        for t in tasks:
            if h in (t.title or '').lower():
                return t
    return default_task


def _default_aps_task(tasks):
    """Most-used task whose title mentions APS, else most-used task in a 'Work' category."""
    def usage(t):
        return (t.usage_count or 0, t.last_used or datetime.min)
    aps = [t for t in tasks if 'aps' in (t.title or '').lower() and not t.completed]
    if aps:
        return max(aps, key=usage)
    work = [t for t in tasks if t.category and (t.category.name or '').lower() == 'work' and not t.completed]
    return max(work, key=usage) if work else None


# ----------------------------------------------------------------------------- preview / apply

def _fmt(t):
    return t.strftime('%H:%M')


def build_preview(user_id, day, headers, rows):
    entries, notes = normalize_rows(headers, rows, day)
    tasks = (Task.query.filter(Task.user_id == user_id,
                               db.or_(Task.is_template.is_(False), Task.is_template.is_(None)))
             .join(Category, Task.category_id == Category.id).all())
    default_task = _default_aps_task(tasks)
    personal = personal_terms(user_id)
    task_by_id = {t.id: t for t in tasks}

    plan = DailyPlan.query.filter_by(user_id=user_id, date=day).order_by(DailyPlan.id).first()
    existing = plan_sync.slots_by_time(plan)

    slots = {}
    excluded = defaultdict(lambda: {'seconds': 0.0, 'reason': ''})
    for e in entries:
        c = classify(e['activity'], e['document'], personal)
        start = e['start']
        key = f"{start.hour:02d}:{(start.minute // 15) * 15:02d}"
        if c['decision'] == 'excluded':
            x = excluded[e['activity'] or e['document'] or '(unknown)']
            x['seconds'] += e['seconds']; x['reason'] = c['reason']
            continue
        s = slots.setdefault(key, {'aps': 0.0, 'flagged': 0.0, 'tasks': defaultdict(float),
                                   'labels': defaultdict(float), 'reasons': set()})
        bucket = 'aps' if c['decision'] == 'aps' else 'flagged'
        s[bucket] += e['seconds']
        s['labels'][c['label']] += e['seconds']
        if c['decision'] == 'flagged':
            s['reasons'].add(c['reason'])
        task = resolve_task(tasks, c.get('hint'), default_task)
        s['tasks'][task.id if task else None] += e['seconds']

    out, below = [], 0.0
    for key in sorted(slots):
        s = slots[key]
        total = s['aps'] + s['flagged']
        if total > SLOT_SECONDS:   # e.g. the repeated 01:00 hour on a daylight-saving fall-back day
            f = SLOT_SECONDS / total
            s['aps'] *= f; s['flagged'] *= f; total = SLOT_SECONDS
        if total <= MIN_APS_SECONDS:  # strictly more than 7.5 minutes
            below += total
            continue
        # APS-only seconds decide whether the slot is a clear proposal; flagged adds only if opted in.
        status = 'proposed' if s['aps'] > MIN_APS_SECONDS else 'flagged'
        tid = max(s['tasks'], key=s['tasks'].get) if s['tasks'] else None
        labels = [l for l, _ in sorted(s['labels'].items(), key=lambda kv: -kv[1])][:3]
        note = '; '.join(labels)[:MAX_NOTE]
        row = existing.get(key)
        ex = plan_sync.block_state(row)
        if row is not None and not plan_sync._is_blank(ex):
            status = 'already_imported' if row.source == 'rescuetime' else 'overlap'
        out.append({
            'start_time': key, 'end_time': _fmt(plan_sync.add_slot(plan_sync.parse_hhmm(key))),
            'status': status, 'task_id': tid, 'task_title': task_by_id[tid].title if tid in task_by_id else None,
            'notes': note, 'aps_minutes': round(s['aps'] / 60, 1), 'flagged_minutes': round(s['flagged'] / 60, 1),
            'reasons': sorted(s['reasons']), 'existing': ex,
            'selectable': status in ('proposed', 'flagged'), 'default_selected': status == 'proposed' and tid is not None,
        })

    ranges = []
    for s in out:
        last = ranges[-1] if ranges else None
        if last and last['end_time'] == s['start_time'] and last['status'] == s['status'] \
                and last['task_id'] == s['task_id'] and last['notes'] == s['notes']:
            last['end_time'] = s['end_time']; last['slots'].append(s['start_time'])
        else:
            ranges.append({'start_time': s['start_time'], 'end_time': s['end_time'], 'status': s['status'],
                           'task_id': s['task_id'], 'notes': s['notes'], 'slots': [s['start_time']]})

    stamps = sorted(e['start'] for e in entries)
    proposed_slots = [s for s in out if s['status'] == 'proposed']
    return {
        'date': day.isoformat(), 'timezone': 'America/Los_Angeles',
        'assumed_source_timezone': str(account_tz()),
        'first_timestamp': stamps[0].isoformat() if stamps else None,
        'last_timestamp': stamps[-1].isoformat() if stamps else None,
        'revision': (plan.revision or 0) if plan else 0,
        'slots': out, 'ranges': ranges,
        'summary': {'proposed_blocks': len(proposed_slots), 'proposed_hours': len(proposed_slots) * 0.25,
                    'flagged_blocks': sum(1 for s in out if s['status'] == 'flagged'),
                    'overlap_blocks': sum(1 for s in out if s['status'] == 'overlap'),
                    'already_imported_blocks': sum(1 for s in out if s['status'] == 'already_imported'),
                    'below_threshold_minutes': round(below / 60, 1),
                    'estimate': True},
        'left_out': sorted(({'name': k, 'minutes': round(v['seconds'] / 60, 1), 'reason': v['reason']}
                            for k, v in excluded.items()), key=lambda x: -x['minutes'])[:25],
        'notes': notes,
        'personal_projects': sorted(personal),
        'tasks': [{'id': t.id, 'title': t.title, 'category': t.category.name}
                  for t in sorted(tasks, key=lambda t: (t.category.name, t.title)) if not t.completed],
    }


def import_key(day, start_hhmm):
    return hashlib.sha1(f'rt|{day.isoformat()}|{start_hhmm}'.encode()).hexdigest()


def apply_import(user_id, day, items):
    """Write selected slots into BLANK slots only. Safe to repeat: filled slots are skipped.

    items: [{start_time, task_id, notes}]. Returns {created, skipped_occupied, revision}.
    """
    if not items:
        return {'created': [], 'skipped_occupied': [], 'revision': None}
    parsed, seen = [], set()
    for it in items:
        t = plan_sync.parse_hhmm(it.get('start_time'))
        k = _fmt(t)
        if k in seen:
            continue
        seen.add(k)
        tid = plan_sync.norm_task_id(it.get('task_id'))
        if tid is None:
            raise plan_sync.SaveError(f'Choose a task for {k} before importing')
        parsed.append((k, t, tid, plan_sync.norm_notes(it.get('notes'))))
    plan_sync.check_task_ownership(user_id, [p[2] for p in parsed])

    for attempt in range(2):
        plan = plan_sync.get_or_create_plan(user_id, day)
        existing = plan_sync.slots_by_time(plan)
        created, skipped = [], []
        for k, t, tid, note in parsed:
            row = existing.get(k)
            if row is not None and (row.task_id is not None or (row.notes or '')):
                skipped.append(k)
                continue
            if row is None:
                row = TimeBlock(daily_plan_id=plan.id, start_time=t, end_time=plan_sync.add_slot(t))
                db.session.add(row)
            row.task_id, row.notes, row.completed = tid, note, False
            row.source, row.import_key = 'rescuetime', import_key(day, k)
            created.append(k)
        try:
            if created:
                plan_sync.bump_revision(plan, plan.revision or 0)
            db.session.commit()
            return {'created': created, 'skipped_occupied': skipped, 'revision': plan.revision or 0}
        except plan_sync.RevisionConflict:
            db.session.rollback()  # someone saved in between; re-read slots and re-check blanks
    raise plan_sync.SaveError('The day changed while importing; nothing was written. Preview again.', 409)
