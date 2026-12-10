"""Revision-checked, per-block saving for daily plans.

Design:
* DailyPlan.revision is bumped by every write (manual save, import, template).
* A client sends only the blocks/fields it changed, each with the value it *started from*
  (its "base"). If the plan's revision still equals the client's base_revision nothing else
  has changed and the edit is applied. Otherwise every changed item is compared with the
  server's current value: same as base -> safe to apply; already equal to the new value ->
  no-op; anything else -> conflict. Any conflict aborts the whole save (nothing is written)
  and the conflicting items are returned so the UI can show them.
* The revision bump is a compare-and-swap UPDATE, so two writers racing past the checks
  cannot both win.
"""
from datetime import datetime, time

from sqlalchemy import update

from models import db, DailyPlan, Priority, TimeBlock, Task, NOTES_MAX_LENGTH

SLOT_MINUTES = 15
FIELD_NAMES = ('brain_dump', 'productivity_rating', 'pto_hours', 'priorities')


class SaveError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


class RevisionConflict(Exception):
    """Revision moved between our read and our write (lost the compare-and-swap)."""


def parse_hhmm(value):
    try:
        t = datetime.strptime(value, '%H:%M').time()
    except (TypeError, ValueError):
        raise SaveError(f'Invalid time: {value!r}')
    if t.minute % SLOT_MINUTES:
        raise SaveError(f'Time {value} is not on a 15-minute boundary')
    return t


def add_slot(t):
    total = t.hour * 60 + t.minute + SLOT_MINUTES
    return time((total // 60) % 24, total % 60)


def norm_task_id(v):
    if v in (None, '', 'null'):
        return None
    try:
        return int(v)
    except (TypeError, ValueError):
        raise SaveError(f'Invalid task id: {v!r}')


def norm_notes(v):
    return (v or '').strip()[:NOTES_MAX_LENGTH]


def block_state(b):
    """Comparable state of one slot; None means 'blank'."""
    if b is None:
        return None
    return {'task_id': b.task_id, 'notes': b.notes or '', 'completed': bool(b.completed)}


def _is_blank(state):
    return state is None or (state['task_id'] is None and not state['notes'])


def _same(a, b):
    if _is_blank(a) and _is_blank(b):
        return True
    if _is_blank(a) or _is_blank(b):
        return False
    return (a['task_id'], a['notes'], a['completed']) == (b['task_id'], b['notes'], b['completed'])


def _norm_client_state(d):
    if d is None:
        return None
    return {'task_id': norm_task_id(d.get('task_id')),
            'notes': norm_notes(d.get('notes')),
            'completed': bool(d.get('completed', False))}


def slots_by_time(plan):
    """Existing rows keyed by 'HH:MM'. If legacy duplicates exist, the lowest id wins."""
    out = {}
    if plan is None or plan.id is None:
        return out
    for b in sorted(plan.time_blocks, key=lambda x: x.id):
        out.setdefault(b.start_time.strftime('%H:%M'), b)
    return out


def snapshot(plan):
    """Server state for the client: {revision, blocks:{HH:MM:{...}}, fields:{...}}."""
    blocks = {k: block_state(b) for k, b in slots_by_time(plan).items()}
    return {
        'revision': plan.revision or 0 if plan else 0,
        'blocks': blocks,
        'fields': field_state(plan),
    }


def field_state(plan):
    if plan is None:
        return {'brain_dump': '', 'productivity_rating': None, 'pto_hours': 0.0, 'priorities': []}
    return {
        'brain_dump': plan.brain_dump or '',
        'productivity_rating': plan.productivity_rating or None,
        'pto_hours': float(plan.pto_hours or 0.0),
        'priorities': [{'content': p.content, 'completed': bool(p.completed)}
                       for p in sorted(plan.priorities, key=lambda p: p.order)],
    }


def _norm_field(name, value):
    if name == 'brain_dump':
        return value or ''
    if name == 'productivity_rating':
        try:
            v = int(value) if value not in (None, '', 0, '0') else None
        except (TypeError, ValueError):
            raise SaveError('Invalid productivity_rating')
        return v
    if name == 'pto_hours':
        try:
            return float(value or 0)
        except (TypeError, ValueError):
            raise SaveError('Invalid pto_hours')
    if name == 'priorities':
        out = []
        for p in value or []:
            c = (p.get('content') or '').strip()[:200]
            if c:
                out.append({'content': c, 'completed': bool(p.get('completed', False))})
        return out
    raise SaveError(f'Unknown field {name}')


def get_or_create_plan(user_id, date):
    plan = DailyPlan.query.filter_by(user_id=user_id, date=date).order_by(DailyPlan.id).first()
    if plan is None:
        plan = DailyPlan(user_id=user_id, date=date, revision=0)
        db.session.add(plan)
        db.session.flush()
    return plan


def bump_revision(plan, expected):
    """Atomically move revision expected -> expected+1, or raise RevisionConflict."""
    res = db.session.execute(
        update(DailyPlan)
        .where(DailyPlan.id == plan.id, DailyPlan.revision == expected)
        .values(revision=expected + 1, updated_at=datetime.utcnow())
        .execution_options(synchronize_session=False)
    )
    if res.rowcount != 1:
        raise RevisionConflict()
    db.session.refresh(plan)


def check_task_ownership(user_id, task_ids):
    """Every referenced task must belong to this user (404-style failure otherwise)."""
    ids = {t for t in task_ids if t is not None}
    if not ids:
        return {}
    tasks = Task.query.filter(Task.id.in_(ids), Task.user_id == user_id).all()
    found = {t.id: t for t in tasks}
    missing = ids - set(found)
    if missing:
        raise SaveError('One or more tasks were not found', 403)
    return found


def apply_save(user_id, date, payload):
    """Apply a client save. Returns (result_dict, http_status).

    payload: {base_revision, block_changes:[{start_time, task_id, notes, completed, base:{...}|null}],
              fields:{name: new}, base_fields:{name: old}}
    """
    if payload.get('time_blocks'):
        # The old full-replace format is what let stale saves erase newer data.
        raise SaveError('Outdated client: reload the page to get the safe-save version.', 400)

    changes = payload.get('block_changes') or []
    fields = payload.get('fields') or {}
    base_fields = payload.get('base_fields') or {}
    base_rev = payload.get('base_revision')
    try:
        base_rev = int(base_rev) if base_rev is not None else None
    except (TypeError, ValueError):
        raise SaveError('Invalid base_revision')

    plan = DailyPlan.query.filter_by(user_id=user_id, date=date).order_by(DailyPlan.id).first()
    if plan is None:
        if base_rev not in (None, 0):
            raise SaveError('Plan not found', 404)
        if not changes and not fields:
            return {'status': 'success', 'revision': 0, 'blocks': {}, 'fields': field_state(None), 'noop': True}, 200
        plan = get_or_create_plan(user_id, date)
    if base_rev is None:
        raise SaveError('base_revision is required')

    # Normalise and validate input before touching anything.
    parsed = []
    seen = set()
    for ch in changes:
        t = parse_hhmm(ch.get('start_time'))
        key = t.strftime('%H:%M')
        if key in seen:
            raise SaveError(f'Duplicate change for {key}')
        seen.add(key)
        parsed.append((key, t, _norm_client_state(ch), _norm_client_state(ch.get('base'))))
    new_fields = {k: _norm_field(k, v) for k, v in fields.items()}
    base_f = {k: _norm_field(k, v) for k, v in base_fields.items() if k in new_fields}
    tasks = check_task_ownership(user_id, [p[2]['task_id'] for p in parsed])

    existing = slots_by_time(plan)
    cur_fields = field_state(plan)
    stale = (base_rev != (plan.revision or 0))

    conflicts, field_conflicts = [], []
    if stale:
        for key, _t, mine, base in parsed:
            theirs = block_state(existing.get(key))
            if _same(theirs, base) or _same(theirs, mine):
                continue
            conflicts.append({'start_time': key, 'base': None if _is_blank(base) else base,
                              'mine': None if _is_blank(mine) else mine,
                              'theirs': None if _is_blank(theirs) else theirs})
        for name, mine in new_fields.items():
            theirs = cur_fields[name]
            if name in base_f and (theirs == base_f[name] or theirs == mine):
                continue
            if name not in base_f and theirs == mine:
                continue
            field_conflicts.append({'field': name, 'base': base_f.get(name), 'mine': mine, 'theirs': theirs})
    if conflicts or field_conflicts:
        db.session.rollback()
        snap = snapshot(plan)
        return {'status': 'conflict', 'conflict': True,
                'message': 'This day was changed elsewhere (another tab, device, or an import) since you opened it.',
                'conflicts': conflicts, 'field_conflicts': field_conflicts,
                'revision': snap['revision'], 'blocks': snap['blocks'], 'fields': snap['fields']}, 409

    changed = False
    for key, t, mine, _base in parsed:
        row = existing.get(key)
        theirs = block_state(row)
        if _same(theirs, mine):
            continue
        changed = True
        if _is_blank(mine):
            if row is not None:
                db.session.delete(row)
            continue
        if row is None:
            row = TimeBlock(daily_plan_id=plan.id, start_time=t, end_time=add_slot(t))
            db.session.add(row)
        task_changed = row.task_id != mine['task_id']
        row.task_id, row.notes, row.completed = mine['task_id'], mine['notes'], mine['completed']
        row.source, row.import_key = 'manual', None  # a human touched it: no longer an import
        if task_changed and mine['task_id'] is not None:
            task = tasks[mine['task_id']]
            task.usage_count = (task.usage_count or 0) + 1
            task.last_used = datetime.utcnow()

    for name, mine in new_fields.items():
        if cur_fields[name] == mine:
            continue
        changed = True
        if name == 'brain_dump':
            plan.brain_dump = mine
        elif name == 'productivity_rating':
            plan.productivity_rating = mine
        elif name == 'pto_hours':
            plan.pto_hours = mine
        elif name == 'priorities':
            Priority.query.filter_by(daily_plan_id=plan.id).delete()
            for i, p in enumerate(mine):
                db.session.add(Priority(daily_plan_id=plan.id, content=p['content'], order=i,
                                        completed=p['completed']))

    try:
        if changed:
            bump_revision(plan, plan.revision or 0)
        db.session.commit()
    except RevisionConflict:
        db.session.rollback()
        # Lost a race after passing the checks. Tell the client to resync; nothing was written.
        db.session.expire_all()
        plan = DailyPlan.query.get(plan.id)
        snap = snapshot(plan)
        return {'status': 'conflict', 'conflict': True, 'conflicts': [], 'field_conflicts': [],
                'message': 'This day changed while saving. Your edits are still on screen; try again.',
                'revision': snap['revision'], 'blocks': snap['blocks'], 'fields': snap['fields']}, 409

    plan = DailyPlan.query.get(plan.id)
    snap = snapshot(plan)
    return {'status': 'success', 'revision': snap['revision'], 'blocks': snap['blocks'],
            'fields': snap['fields'], 'noop': not changed}, 200
