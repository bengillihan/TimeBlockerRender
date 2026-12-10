from datetime import datetime, timedelta
import pytz
from conftest import login, save, chg
from models import db, DailyPlan, TimeBlock, Task, NOTES_MAX_LENGTH
import schema_migrations

PAC = pytz.timezone('America/Los_Angeles')


def put(c, d, n_blocks, task, note='', start_hour=6):
    """n_blocks consecutive 15-minute blocks on date d (manual)."""
    ch = [chg(f'{start_hour + i // 4:02d}:{(i % 4) * 15:02d}', task, note) for i in range(n_blocks)]
    r = save(c, d.isoformat(), 0, ch)
    assert r.status_code == 200, r.get_data(as_text=True)


def test_summary_windows_notes_imports_and_pto(app, seed):
    from datetime import date
    from app import build_summary_overview
    from rescuetime import apply_import
    c = login(app, seed['me'])
    today = date(2026, 12, 9)                       # a Wednesday -> week starts Mon 12-07
    monday = date(2026, 12, 7)
    put(c, today, 4, seed['aps'], 'QuickBase')                         # 1.0 h, in every window
    put(c, monday - timedelta(days=1), 8, seed['aps'], 'Sage')         # Sun 12-06: 2.0 h, last-7 yes, week-to-date NO
    put(c, today - timedelta(days=29), 4, seed['qb'], 'edge')          # 1.0 h: day 29 is inside last-30
    put(c, today - timedelta(days=30), 40, seed['qb'], 'too old')      # day 30 is outside
    apply_import(seed['me'], today, [{'start_time': '15:00', 'task_id': seed['aps'], 'notes': 'Imp note'}])  # 0.25 h estimate
    plan = DailyPlan.query.filter_by(user_id=seed['me'], date=today).one()
    plan.pto_hours = 8; db.session.commit()

    ov, cats, notes = build_summary_overview(seed['me'], today, today - timedelta(days=29))
    w = ov['windows']
    assert w['week_to_date']['hours'] == 1.25
    assert w['last_7']['hours'] == 3.25                            # differs from week-to-date: includes Sunday
    assert w['last_30']['hours'] == 4.25
    assert (ov['weekly_target'], ov['rolling_target']) == (30, 130)
    assert w['week_to_date']['imported_hours'] == 0.25 and w['week_to_date']['manual_hours'] == 1.0
    assert w['week_to_date']['pto_hours'] == 8.0 and w['last_30']['pto_hours'] == 8.0
    assert w['week_to_date']['hours'] == 1.25                      # PTO never added to logged hours
    assert cats[0]['name'] == 'Work' and cats[0]['minutes'] == 15 * (4 + 1 + 8 + 4)
    nm = {n['note']: n for n in notes}
    assert nm['Sage']['minutes'] == 120 and nm['Imp note']['imported_minutes'] == 15 and nm['QuickBase']['imported_minutes'] == 0
    assert 'too old' not in nm


def test_summary_page_renders_labels(app, seed):
    c = login(app, seed['me'])
    from datetime import datetime
    today = datetime.now(PAC).date()
    from rescuetime import apply_import
    apply_import(seed['me'], today, [{'start_time': '15:00', 'task_id': seed['aps'], 'notes': 'Imp note'}])
    html = c.get('/summary?period=30').get_data(as_text=True)
    for text in ('Week to date', 'Last 7 days', 'Last 30 days', 'of ~130 h', 'of ~30 h',
                 'imported from RescueTime (estimate)', 'What I worked on', 'Top categories', 'Imp note'):
        assert text in html, text


def test_summary_other_users_data_excluded(app, seed):
    me, other = login(app, seed['me']), login(app, seed['other'])
    today = datetime.now(PAC).date()
    put(other, today, 8, seed['theirs'], 'secret')
    from app import build_summary_overview
    ov, cats, notes = build_summary_overview(seed['me'], today, today - timedelta(days=6))
    assert ov['windows']['last_30']['hours'] == 0 and notes == []


def test_migration_preserves_rows_widens_notes_and_is_idempotent(app, seed):
    """Rebuild the OLD schema shape on real Postgres, add a row, run the migration, check nothing is lost."""
    ex = lambda q: db.session.execute(db.text(q))
    ex("DROP INDEX IF EXISTS idx_timeblock_plan_start")
    ex("ALTER TABLE time_block DROP COLUMN source")
    ex("ALTER TABLE time_block DROP COLUMN import_key")
    ex("ALTER TABLE time_block ALTER COLUMN notes TYPE VARCHAR(15)")
    ex("ALTER TABLE daily_plan DROP COLUMN revision")
    ex("INSERT INTO daily_plan (id, date, user_id, brain_dump) VALUES (900, '2026-01-02', %d, 'keep this')" % seed['me'])
    ex("INSERT INTO time_block (daily_plan_id, start_time, end_time, task_id, notes) VALUES (900, '09:00', '09:15', %d, 'old note')" % seed['aps'])
    db.session.commit()

    applied = schema_migrations.run(db, NOTES_MAX_LENGTH)
    assert any('revision' in a for a in applied) and any('TYPE VARCHAR(200)' in a for a in applied)
    row = db.session.execute(db.text("SELECT notes, source, import_key FROM time_block")).one()
    assert tuple(row) == ('old note', 'manual', None)
    plan = db.session.execute(db.text("SELECT revision, brain_dump FROM daily_plan WHERE id=900")).one()
    assert tuple(plan) == (0, 'keep this')
    db.session.execute(db.text("UPDATE time_block SET notes = :n"), {'n': 'z' * 200}); db.session.commit()   # now fits
    assert schema_migrations.run(db, NOTES_MAX_LENGTH) == []        # idempotent: second run changes nothing
