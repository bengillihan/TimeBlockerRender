from datetime import date, time

from conftest import HEADERS, rt_rows
from models import db, DailyPlan, TimeBlock, User, ImportRun
import plan_sync
import rescuetime

D = '2026-12-08'
DAY = date(2026, 12, 8)


def run(seed, spec):
    result = rescuetime.auto_import(seed['me'], DAY, HEADERS, rt_rows(D, spec))
    db.session.expire_all()
    return result


def grid(seed, extra=4):
    user = db.session.get(User, seed['me'])
    user.day_start_time, user.day_end_time, user.extra_blocks = time(7, 0), time(16, 30), extra
    db.session.commit()


def full(hour, activity='QuickBase'):
    return [(f'{hour}:{m}', 300, activity, '') for m in ('00', '05', '10')]


def blocks():
    return {b.start_time.strftime('%H:%M'): b for b in TimeBlock.query.all()}


def test_full_slot_in_place_and_short_bursts_pooled_into_extra_time(app, seed):
    grid(seed)
    # four 5-minute bursts in different quarter hours = 20 min -> one extra block (5 min left over is dropped)
    bursts = [(t, 300, 'QuickBase', '') for t in ('10:00', '11:00', '13:00', '14:00')]
    r = run(seed, full('09') + bursts)
    assert r['created'] == ['09:00', '16:45'] and r['unplaced'] == 0
    b = blocks()
    assert b['16:45'].notes.startswith('Short bursts') and b['16:45'].source == 'rescuetime'


def test_ai_time_counts_half(app, seed):
    grid(seed)
    # 30 minutes of ChatGPT is 15 minutes of work: 7.5 per quarter hour, so pooled into one extra block
    assert run(seed, full('09', 'chatgpt.com') + full('10', 'chatgpt.com'))['created'] == ['16:45']


def test_work_outside_the_visible_day_goes_to_extra_time(app, seed):
    grid(seed)
    assert run(seed, full('21'))['created'] == ['16:45']


def test_never_runs_twice_even_after_blocks_are_deleted(app, seed):
    grid(seed)
    run(seed, full('09'))
    TimeBlock.query.delete(); db.session.commit()
    assert run(seed, full('09'))['status'] == 'already_run' and TimeBlock.query.count() == 0


def test_existing_entries_kept_and_not_counted_twice(app, seed):
    grid(seed)
    plan = plan_sync.get_or_create_plan(seed['me'], DAY)
    db.session.add(TimeBlock(daily_plan_id=plan.id, start_time=time(9, 0), end_time=time(9, 15),
                             task_id=seed['home'], notes='mine'))
    db.session.commit()
    r = run(seed, full('09'))
    assert r['created'] == [] and blocks()['09:00'].notes == 'mine'


def test_overflow_is_reported_when_extra_time_is_full(app, seed):
    grid(seed, extra=1)
    r = run(seed, full('20') + full('21'))
    assert r['created'] == ['16:45'] and r['unplaced'] == 1


def test_no_data_is_not_marked_as_done(app, seed):
    grid(seed)
    assert run(seed, [])['status'] == 'no_data'
    assert ImportRun.query.count() == 0 and DailyPlan.query.count() == 0


def test_general_work_is_not_filed_as_a_meeting(app, seed):
    grid(seed)
    work = db.session.get(rescuetime.Task, seed['aps']).category_id
    for title in ('APS Meeting', 'Other APS Work', 'Email'):
        db.session.add(rescuetime.Task(title=title, category_id=work, user_id=seed['me'], usage_count=1 if title != 'APS Meeting' else 999))
    db.session.commit()
    run(seed, full('09', 'MS Excel') + full('10', 'Microsoft Outlook'))
    assert blocks()['09:00'].task.title == 'Other APS Work' and blocks()['10:00'].task.title == 'Email'
