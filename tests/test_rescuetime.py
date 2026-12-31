import logging
from datetime import date
import pytest
from conftest import login, save, chg, HEADERS, rt_rows
from models import db, DailyPlan, TimeBlock
import rescuetime
from rescuetime import classify

D = '2026-12-08'


def preview(c, rows, d=D, headers=HEADERS):
    import io
    csv = ','.join(headers) + '\n' + '\n'.join(','.join(f'"{x}"' for x in r) for r in rows)
    r = c.post('/api/import/rescuetime/preview', data={'date': d, 'csv': (io.BytesIO(csv.encode()), 'x.csv')},
               content_type='multipart/form-data')
    assert r.status_code == 200, r.get_data(as_text=True)
    return r.get_json()['preview']


def aps_day(slot_starts=('09:00', '09:05', '09:10')):
    """Three 5-minute QuickBase buckets (a full 15 minutes) at the given start."""
    return rt_rows(D, [(t, 300, 'aps.quickbase.com', 'Dashboard') for t in slot_starts])


def apply(c, prev, task):
    items = [{'start_time': k, 'task_id': task, 'notes': r['notes']} for r in prev['ranges'] for k in r['slots']
             if r['status'] == 'proposed']
    return c.post('/api/import/rescuetime/apply', json={'date': prev['date'], 'items': items})


# ---------- classification (user-specified rules) ----------
@pytest.mark.parametrize('act,doc,decision', [
    ('aps.quickbase.com', '', 'aps'), ('QuickBase', 'x', 'aps'),
    ('Sage Intacct', '', 'aps'), ('sage', '', 'aps'), ('Message Center', '', 'excluded'),   # \bsage\b, not "Message"
    ('Microsoft Outlook', 'Inbox', 'aps'),
    ('outlook.office.com', 'Inbox - Safari', 'excluded'),     # Outlook in Safari = CCFW
    ('outlook.office.com', 'Inbox', 'aps'), ('outlook.cloud.microsoft', '', 'aps'),
    ('youtube.com', 'market outlook', 'excluded'),
    ('MS Excel', '', 'aps'), ('Microsoft Word', '', 'aps'), ('wordpress.com', '', 'excluded'),
    ('Notion', '', 'aps'), ('Microsoft Teams', '', 'aps'), ('Parallels Client', '', 'aps'),
    ('financials.aps.work', '', 'aps'), ('maps.work', '', 'excluded'),
    ('chatgpt.com', '', 'aps'), ('gemini.com', '', 'excluded'),
    ('Visual Studio Code', 'app.py — timeblocker — Visual Studio Code', 'aps'),
    ('Visual Studio Code', 'app.py — synthetic-personal — Visual Studio Code', 'excluded'),
    ('Visual Studio Code', '', 'aps'),
    ('railway.com', 'aps-portal | Railway', 'aps'),
    ('railway.com', 'my-hobby | Railway', 'excluded'),
    ('railway.com', 'Dashboard | Railway', 'flagged'),
    ('youtube.com', 'cats', 'excluded'),
])
def test_classification(act, doc, decision):
    assert classify(act, doc, ['synthetic-personal', 'my-hobby'])['decision'] == decision


# ---------- threshold, label, rounding ----------
def test_block_counts_only_if_more_than_7_5_minutes(app, seed):
    c = login(app, seed['me'])
    exactly = rt_rows(D, [('09:00', 300, 'QuickBase', ''), ('09:05', 150, 'QuickBase', '')])        # 450s
    assert preview(c, exactly)['slots'] == []
    over = rt_rows(D, [('09:00', 300, 'QuickBase', ''), ('09:05', 151, 'QuickBase', '')])           # 451s
    p = preview(c, over)
    assert [s['start_time'] for s in p['slots']] == ['09:00'] and p['summary']['proposed_hours'] == 0.25
    assert p['summary']['estimate'] is True


def test_label_is_most_likely_aps_task_and_note_is_short(app, seed):
    c = login(app, seed['me'])
    rows = rt_rows(D, [('09:00', 200, 'QuickBase', ''), ('09:05', 100, 'Visual Studio Code', 'a.py — timeblocker — Visual Studio Code'),
                       ('09:10', 190, 'QuickBase', '')])
    s = preview(c, rows)['slots'][0]
    assert s['task_id'] == seed['qb'] and s['notes'].startswith('QuickBase')       # QuickBase task wins by seconds
    assert 'VS Code: timeblocker' in s['notes'] and len(s['notes']) <= 80


def test_personal_and_ambiguous_left_out_and_not_applied(app, seed):
    c = login(app, seed['me'])
    rows = aps_day() + rt_rows(D, [('10:00', 300, 'youtube.com', ''), ('10:05', 300, 'youtube.com', ''), ('10:10', 300, 'youtube.com', '')])
    p = preview(c, rows)
    assert [s['start_time'] for s in p['slots']] == ['09:00']
    assert p['left_out'][0]['name'] == 'youtube.com' and p['left_out'][0]['minutes'] == 15.0


def test_flagged_not_selected_by_default_and_not_counted_as_proposed(app, seed):
    c = login(app, seed['me'])
    rows = rt_rows(D, [(t, 300, 'railway.com', 'Dashboard | Railway') for t in ('09:00', '09:05', '09:10')])
    p = preview(c, rows)
    s = p['slots'][0]
    assert s['status'] == 'flagged' and not s['default_selected'] and p['summary']['proposed_blocks'] == 0
    assert 'project not identified' in s['reasons'][0]


def test_overlapping_activity_counted_once(app, seed):
    c = login(app, seed['me'])
    # identical rows repeated (e.g. the same report merged twice) count once: 300 + 100 = 400s -> no block
    dup = rt_rows(D, [('09:00', 300, 'QuickBase', '')] * 3 + [('09:05', 100, 'QuickBase', '')])
    assert preview(c, dup)['slots'] == []
    # two APS apps in the SAME 5-minute bucket cannot exceed 5 minutes: 300 + 300 -> capped to 300s -> no block
    both = rt_rows(D, [('09:00', 300, 'QuickBase', ''), ('09:00', 300, 'Sage', '')])
    assert preview(c, both)['slots'] == []
    # ...but three genuine buckets fill the slot
    assert len(preview(c, rt_rows(D, [('09:00', 300, 'QuickBase', ''), ('09:00', 300, 'Sage', ''),
                                      ('09:05', 300, 'Sage', '')]))['slots']) == 1


# ---------- writes: blank only, idempotent ----------
def test_apply_then_import_twice_no_duplicates(app, seed):
    c = login(app, seed['me'])
    p = preview(c, aps_day())
    r1 = apply(c, p, seed['aps']).get_json()
    assert r1['created'] == ['09:00']
    db.session.expire_all()
    count = TimeBlock.query.count()
    p2 = preview(c, aps_day())                                           # re-run the same import
    assert p2['slots'][0]['status'] == 'already_imported' and p2['summary']['proposed_blocks'] == 0
    r2 = apply(c, p, seed['aps']).get_json()                             # even replaying the old apply
    assert r2['created'] == [] and r2['skipped_occupied'] == ['09:00']
    db.session.expire_all()
    assert TimeBlock.query.count() == count
    b = TimeBlock.query.one()
    assert b.source == 'rescuetime' and b.import_key


def test_overlap_with_manual_block_never_overwritten(app, seed):
    c = login(app, seed['me'])
    save(c, D, 0, [chg('09:00', seed['home'], 'dentist (manual)')])
    p = preview(c, aps_day())
    assert p['slots'][0]['status'] == 'overlap' and p['summary']['overlap_blocks'] == 1
    # even if the client tries to force it, the server refuses to overwrite
    r = c.post('/api/import/rescuetime/apply', json={'date': D, 'items': [{'start_time': '09:00', 'task_id': seed['aps'], 'notes': 'x'}]}).get_json()
    assert r['created'] == [] and r['skipped_occupied'] == ['09:00']
    db.session.expire_all()
    b = TimeBlock.query.one()
    assert b.notes == 'dentist (manual)' and b.task_id == seed['home'] and b.source == 'manual'


def test_stale_autosave_after_import(app, seed):
    tab = login(app, seed['me']); other = login(app, seed['me'])
    # tab loads the empty day at revision 0
    p = preview(other, aps_day(('09:00', '09:05', '09:10')))
    assert apply(other, p, seed['aps']).get_json()['created'] == ['09:00']
    # stale tab autosaves an edit to an unrelated slot: merges, import survives
    r = save(tab, D, 0, [chg('13:00', seed['home'], 'late edit')])
    assert r.status_code == 200
    blks = r.get_json()['blocks']
    assert blks['09:00']['notes'].startswith('QuickBase') and blks['13:00']['notes'] == 'late edit'
    # a different stale tab that typed into the imported slot gets a conflict, import preserved
    stale2 = login(app, seed['me'])
    r = save(stale2, D, 0, [chg('09:00', seed['home'], 'typed over import')])
    assert r.status_code == 409 and r.get_json()['conflicts'][0]['theirs']['notes'].startswith('QuickBase')
    db.session.expire_all()
    b = TimeBlock.query.filter_by(source='rescuetime').one()
    assert b.notes.startswith('QuickBase')


def test_editing_imported_block_makes_it_manual(app, seed):
    c = login(app, seed['me'])
    apply(c, preview(c, aps_day()), seed['aps'])
    cur = c.get(f'/?date={D}')  # page loads
    blk = TimeBlock.query.one()
    r = save(c, D, DailyPlan.query.one().revision, [chg('09:00', seed['aps'], 'mine now',
             {'task_id': blk.task_id, 'notes': blk.notes, 'completed': False})])
    assert r.status_code == 200
    db.session.expire_all()
    assert TimeBlock.query.one().source == 'manual'


def test_import_rejects_other_users_task(app, seed):
    c = login(app, seed['me'])
    r = c.post('/api/import/rescuetime/apply', json={'date': D, 'items': [{'start_time': '09:00', 'task_id': seed['theirs'], 'notes': ''}]})
    assert r.status_code == 403 and TimeBlock.query.count() == 0


# ---------- Pacific date boundaries ----------
def _slots(c, rows, d):
    return [s['start_time'] for s in preview(c, rows, d)['slots']]


def test_pacific_boundary_with_utc_account(app, seed, monkeypatch):
    monkeypatch.setenv('RESCUETIME_ACCOUNT_TZ', 'UTC')
    c = login(app, seed['me'])
    # 07:45Z..08:10Z on Dec 9 = 23:45..00:10 PST (Dec 8 -> Dec 9)
    rows = [['2026-12-09T07:45:00', 300, 1, 'QuickBase', ''], ['2026-12-09T07:50:00', 300, 1, 'QuickBase', ''], ['2026-12-09T07:55:00', 300, 1, 'QuickBase', ''],
            ['2026-12-09T08:00:00', 300, 1, 'QuickBase', ''], ['2026-12-09T08:05:00', 300, 1, 'QuickBase', ''], ['2026-12-09T08:10:00', 300, 1, 'QuickBase', '']]
    assert _slots(c, rows, '2026-12-08') == ['23:45']
    assert _slots(c, rows, '2026-12-09') == ['00:00']


def test_pacific_boundary_with_pacific_account_and_utc_morning(app, seed):
    c = login(app, seed['me'])
    rows = [[f'2026-12-08T23:{m}:00', 300, 1, 'QuickBase', ''] for m in ('45', '50', '55')] + \
           [[f'2026-12-09T00:{m}:00', 300, 1, 'QuickBase', ''] for m in ('00', '05', '10')]
    assert _slots(c, rows, '2026-12-08') == ['23:45'] and _slots(c, rows, '2026-12-09') == ['00:00']


def test_dst_spring_forward_and_fall_back(app, seed, monkeypatch):
    monkeypatch.setenv('RESCUETIME_ACCOUNT_TZ', 'UTC')
    c = login(app, seed['me'])
    # 2026-03-08: PST->PDT at 10:00Z. 09:45Z = 01:45 PST ; 10:00Z = 03:00 PDT (02:xx doesn't exist)
    rows = [['2026-03-08T09:45:00', 300, 1, 'QuickBase', ''], ['2026-03-08T09:50:00', 300, 1, 'QuickBase', ''], ['2026-03-08T09:55:00', 300, 1, 'QuickBase', ''],
            ['2026-03-08T10:00:00', 300, 1, 'QuickBase', ''], ['2026-03-08T10:05:00', 300, 1, 'QuickBase', ''], ['2026-03-08T10:10:00', 300, 1, 'QuickBase', '']]
    assert _slots(c, rows, '2026-03-08') == ['01:45', '03:00']
    # 2026-11-01 fall back at 09:00Z: 08:00Z = 01:00 PDT, 09:00Z = 01:00 PST; both exist in UTC data
    rows = [[f'2026-11-01T{h}:{m}:00', 300, 1, 'QuickBase', ''] for h in ('08', '09') for m in ('00', '05', '10')]
    p = preview(c, rows, '2026-11-01')          # the repeated 01:00 hour lands in one slot, capped at 15 minutes
    assert [s['start_time'] for s in p['slots']] == ['01:00'] and p['slots'][0]['aps_minutes'] == 15.0


def test_ambiguous_local_times_skipped_and_reported(app, seed):
    c = login(app, seed['me'])                      # account tz = Pacific: 01:00-01:59 on Nov 1 is ambiguous
    rows = [[f'2026-11-01T01:{m}:00', 300, 1, 'QuickBase', ''] for m in ('00', '05', '10')]
    p = preview(c, rows, '2026-11-01')
    assert p['slots'] == [] and any('daylight' in n for n in p['notes'])


# ---------- fetching: key handling, source choice ----------
class FakeResp:
    def __init__(self, status=200, body=None): self.status_code, self._b = status, body
    ok = property(lambda s: s.status_code < 400)
    def json(self): return self._b


class FakeHTTP:
    def __init__(self, *resps): self.resps, self.calls = list(resps), []
    def get(self, url, **kw): self.calls.append((url, kw)); return self.resps.pop(0)


def test_fetch_uses_interval_report_header_auth_and_never_leaks_key(monkeypatch, caplog):
    monkeypatch.setenv('RESCUETIME_API_KEY', 'SECRET-KEY-123')
    body = {'row_headers': HEADERS, 'rows': []}
    http = FakeHTTP(FakeResp(400), FakeResp(200, body))           # document kind refused -> activity fallback
    with caplog.at_level(logging.DEBUG):
        h, rows = rescuetime.fetch_rows(date(2026, 12, 8), session=http)
    url, kw = http.calls[0]
    assert kw['params']['perspective'] == 'interval' and kw['params']['resolution_time'] == 'minute'
    assert 'SECRET-KEY-123' not in url and 'SECRET-KEY-123' not in str(kw['params'])      # not in URL/params
    assert kw['headers']['Authorization'] == 'Bearer SECRET-KEY-123'
    assert http.calls[1][1]['params']['restrict_kind'] == 'activity'
    assert kw['params']['restrict_begin'] == '2026-12-07' and kw['params']['restrict_end'] == '2026-12-09'
    assert 'SECRET-KEY-123' not in caplog.text


def test_missing_or_rejected_key_gives_clean_error(app, seed, monkeypatch):
    c = login(app, seed['me'])
    r = c.post('/api/import/rescuetime/preview', json={'date': D})
    assert r.status_code == 502 and 'not configured' in r.get_json()['error'] and 'CSV' in r.get_json()['error']
    monkeypatch.setenv('RESCUETIME_API_KEY', 'SECRET-KEY-123')
    monkeypatch.setattr(rescuetime.requests, 'get', lambda *a, **k: FakeResp(401))
    r = c.post('/api/import/rescuetime/preview', json={'date': D})
    assert r.status_code == 502 and 'SECRET-KEY-123' not in r.get_data(as_text=True)


def test_preview_writes_nothing(app, seed):
    c = login(app, seed['me'])
    preview(c, aps_day())
    assert DailyPlan.query.count() == 0 and TimeBlock.query.count() == 0


# ---------- personal projects are managed in the app, per user ----------
def test_personal_projects_crud_validation_and_isolation(app, seed):
    me, other = login(app, seed['me']), login(app, seed['other'])
    r = me.post('/api/import/rescuetime/personal-projects', json={'name': '  my-hobby '})
    assert [p['name'] for p in r.get_json()['projects']] == ['my-hobby']
    assert len(me.post('/api/import/rescuetime/personal-projects', json={'name': 'MY-HOBBY'}).get_json()['projects']) == 1  # no dupes
    assert me.post('/api/import/rescuetime/personal-projects', json={'name': 'ab'}).status_code == 400                       # too broad
    assert other.get('/api/import/rescuetime/personal-projects').get_json()['projects'] == []                              # per user
    pid = r.get_json()['projects'][0]['id']
    assert other.delete(f'/api/import/rescuetime/personal-projects/{pid}').status_code == 404
    assert me.delete(f'/api/import/rescuetime/personal-projects/{pid}').status_code == 200
    assert me.get('/api/import/rescuetime/personal-projects').get_json()['projects'] == []


def test_preview_uses_saved_personal_projects(app, seed):
    c = login(app, seed['me'])
    rows = rt_rows(D, [(t, 300, 'Visual Studio Code', 'a.py — hobby-site — Visual Studio Code') for t in ('09:00', '09:05', '09:10')])
    assert preview(c, rows)['slots'][0]['notes'] == 'VS Code: hobby-site'          # unknown project: APS by default
    c.post('/api/import/rescuetime/personal-projects', json={'name': 'hobby-site'})
    p = preview(c, rows)
    assert p['slots'] == [] and p['personal_projects'] == ['hobby-site']
    assert 'personal project' in p['left_out'][0]['reason']
    # another user's list does not leak
    o = login(app, seed['other']); assert preview(o, rows)['personal_projects'] == []
