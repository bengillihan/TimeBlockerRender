from datetime import date
from conftest import login, save, chg
from models import db, DailyPlan, TimeBlock, Task, NOTES_MAX_LENGTH
import rescuetime

D = '2026-12-08'


def blocks(user_id, d=D):
    p = DailyPlan.query.filter_by(user_id=user_id, date=date.fromisoformat(d)).first()
    return {b.start_time.strftime('%H:%M'): b for b in (p.time_blocks if p else [])}


def test_notes_200_chars_saved_and_survive_reload(app, seed):
    c = login(app, seed['me'])
    note = ('n' * 199) + 'Z'
    r = save(c, D, 0, [chg('09:00', seed['aps'], note)])
    assert r.status_code == 200 and r.get_json()['revision'] == 1
    # longer than the limit is truncated server-side, not silently dropped
    r = save(c, D, 1, [chg('09:15', seed['aps'], 'x' * 300)])
    assert r.status_code == 200
    db.session.expire_all()
    assert blocks(seed['me'])['09:00'].notes == note
    assert len(blocks(seed['me'])['09:15'].notes) == NOTES_MAX_LENGTH
    # reload: the page renders the full note into the input and allows 200 chars
    html = login(app, seed['me']).get(f'/?date={D}').get_data(as_text=True)
    assert note in html and 'maxlength="200"' in html and 'maxlength="15"' not in html


def test_two_browsers_sessions_independent(app, seed):
    a, b = login(app, seed['me']), login(app, seed['me'])
    assert a.get('/api/sessions').status_code == 200 and b.get('/api/sessions').status_code == 200
    assert len(a.get('/api/sessions').get_json()['sessions']) == 2
    # signing out of A revokes only A
    assert a.get('/logout').status_code == 302
    assert a.get('/api/sessions').status_code in (302, 401)      # A is signed out
    assert b.get('/api/sessions').status_code == 200
    assert save(b, D, 0, [chg('09:00', seed['aps'], 'still works')]).status_code == 200


def test_session_expiry_is_per_session_and_revocable_remotely(app, seed):
    from datetime import datetime, timedelta
    from models import UserSession
    a, b, c3 = login(app, seed['me']), login(app, seed['me']), login(app, seed['me'])
    rows = UserSession.query.order_by(UserSession.id).all()
    rows[0].expires_at = datetime.utcnow() - timedelta(seconds=1); db.session.commit()   # A idles out
    assert a.get('/api/sessions').status_code == 401
    assert b.get('/api/sessions').status_code == 200
    # B revokes C from its session list; B and A are unaffected
    cid = [s for s in b.get('/api/sessions').get_json()['sessions'] if not s['current']][0]['id']
    assert b.post(f'/api/sessions/{cid}/revoke').status_code == 200
    assert c3.get('/api/sessions').status_code == 401
    assert b.get('/api/sessions').status_code == 200
    # absolute cap beats sliding expiry
    rows = UserSession.query.order_by(UserSession.id).all()
    rows[1].absolute_expires_at = datetime.utcnow() - timedelta(seconds=1); db.session.commit()
    assert b.get('/api/sessions').status_code == 401


def test_no_session_row_or_unauthenticated_write_rejected(app, seed):
    anon = app.test_client()
    r = anon.post('/api/daily-plan', json={'date': D, 'base_revision': 0})
    assert r.status_code in (401, 302)
    # a cookie with a user id but no/forged server-side session is not enough
    c = app.test_client()
    with c.session_transaction() as s:
        s['_user_id'] = str(seed['me']); s['sid'] = 'forged'
    assert c.post('/api/daily-plan', json={'date': D, 'base_revision': 0}).status_code == 401
    assert DailyPlan.query.count() == 0


def test_stale_tab_cannot_erase_newer_edit(app, seed):
    a, b = login(app, seed['me']), login(app, seed['me'])
    save(a, D, 0, [chg('09:00', seed['aps'], 'original')])             # rev 1; both tabs now at rev 1
    # tab B edits 09:00 (rev1->2); stale tab A (still thinks 09:00 == original) tries to clear it
    base = {'task_id': seed['aps'], 'notes': 'original', 'completed': False}
    assert save(b, D, 1, [chg('09:00', seed['aps'], 'newer edit', base)]).status_code == 200
    r = save(a, D, 1, [chg('09:00', None, '', base)])
    j = r.get_json()
    assert r.status_code == 409 and j['conflict']
    assert j['conflicts'][0]['theirs']['notes'] == 'newer edit' and j['conflicts'][0]['mine'] is None
    db.session.expire_all()
    assert blocks(seed['me'])['09:00'].notes == 'newer edit'          # nothing was written
    # a stale edit to a DIFFERENT slot merges fine and leaves the other edit alone
    r = save(a, D, 1, [chg('10:00', seed['aps'], 'tab A')])
    assert r.status_code == 200
    db.session.expire_all()
    assert blocks(seed['me'])['09:00'].notes == 'newer edit' and blocks(seed['me'])['10:00'].notes == 'tab A'


def test_old_full_replace_format_rejected(app, seed):
    c = login(app, seed['me'])
    r = c.post('/api/daily-plan', json={'date': D, 'time_blocks': [{'start_time': '09:00', 'end_time': '09:15'}]})
    assert r.status_code == 400 and DailyPlan.query.count() == 0


def test_conflict_is_all_or_nothing(app, seed):
    a, b = login(app, seed['me']), login(app, seed['me'])
    save(a, D, 0, [chg('09:00', seed['aps'], 'x')])
    save(b, D, 1, [chg('09:00', seed['qb'], 'y', {'task_id': seed['aps'], 'notes': 'x', 'completed': False})])
    r = save(a, D, 1, [chg('11:00', seed['aps'], 'would be fine'),
                       chg('09:00', seed['home'], 'conflicts', {'task_id': seed['aps'], 'notes': 'x', 'completed': False})],
             fields={'brain_dump': 'dump'}, base_fields={'brain_dump': ''})
    assert r.status_code == 409
    db.session.expire_all()
    assert '11:00' not in blocks(seed['me']) and DailyPlan.query.first().brain_dump in (None, '')


def test_task_ownership_enforced(app, seed):
    c = login(app, seed['me'])
    r = save(c, D, 0, [chg('09:00', seed['theirs'], 'steal')])
    assert r.status_code == 403
    assert DailyPlan.query.count() == 0 and db.session.get(Task, seed['theirs']).usage_count in (0, None)


def test_usage_count_only_on_task_change(app, seed):
    c = login(app, seed['me'])
    before = db.session.get(Task, seed['qb']).usage_count or 0
    save(c, D, 0, [chg('09:00', seed['qb'], 'a')])
    save(c, D, 1, [chg('09:00', seed['qb'], 'a edited', {'task_id': seed['qb'], 'notes': 'a', 'completed': False})])
    db.session.expire_all()
    assert db.session.get(Task, seed['qb']).usage_count == before + 1


def test_rev_cas_blocks_lost_race(app, seed, monkeypatch):
    """Two writers pass the stale check with the same base; only one can bump the revision."""
    import plan_sync
    c = login(app, seed['me'])
    save(c, D, 0, [chg('09:00', seed['aps'], 'one')])
    real = plan_sync.bump_revision
    def racing(plan, expected):
        # someone else commits first
        db.session.execute(db.text("UPDATE daily_plan SET revision = revision + 1 WHERE id = :i"), {'i': plan.id})
        return real(plan, expected)
    monkeypatch.setattr(plan_sync, 'bump_revision', racing)
    r = save(c, D, 1, [chg('10:00', seed['aps'], 'two')])
    assert r.status_code == 409
    db.session.expire_all()
    assert '10:00' not in blocks(seed['me'])


def test_close_day_carry_over_is_additive(app, seed):
    c = login(app, seed['me'])
    save(c, '2026-12-09', 0, [chg('09:00', seed['aps'], 'keep me')])
    r = c.post('/api/daily-plan/carry-over', json={'date': '2026-12-09', 'priorities': [{'content': 'p1'}, {'content': 'p1'}]})
    assert r.get_json()['added'] == 1
    assert blocks(seed['me'], '2026-12-09')['09:00'].notes == 'keep me'
