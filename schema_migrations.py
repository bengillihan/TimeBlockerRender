"""Idempotent, additive schema upgrades run at startup (the app has no Alembic).

Never drops or rewrites data. Safe to run repeatedly.
"""
import logging
from sqlalchemy import inspect, text

logger = logging.getLogger(__name__)


def _cols(insp, table):
    return {c['name']: c for c in insp.get_columns(table)}


def run(db, notes_max_length):
    db.create_all()  # creates new tables (user_session) only; never alters existing ones
    engine = db.engine
    insp = inspect(engine)
    dialect = engine.dialect.name
    stmts = []

    plan_cols = _cols(insp, 'daily_plan')
    if 'revision' not in plan_cols:
        stmts.append("ALTER TABLE daily_plan ADD COLUMN revision INTEGER NOT NULL DEFAULT 0")

    tb_cols = _cols(insp, 'time_block')
    if 'source' not in tb_cols:
        stmts.append("ALTER TABLE time_block ADD COLUMN source VARCHAR(20) NOT NULL DEFAULT 'manual'")
    if 'import_key' not in tb_cols:
        stmts.append("ALTER TABLE time_block ADD COLUMN import_key VARCHAR(64)")

    # Widen notes (15 -> 200). Widening VARCHAR never loses data. SQLite does not enforce lengths.
    if dialect == 'postgresql':
        length = getattr(tb_cols['notes']['type'], 'length', None)
        if length is not None and length < notes_max_length:
            stmts.append(f"ALTER TABLE time_block ALTER COLUMN notes TYPE VARCHAR({int(notes_max_length)})")

    with engine.begin() as conn:
        for s in stmts:
            logger.info("schema migration: %s", s)
            conn.execute(text(s))
        # Non-unique lookup index for slot checks (a unique one could fail on pre-existing duplicate rows).
        conn.execute(text("CREATE INDEX IF NOT EXISTS idx_timeblock_plan_start ON time_block (daily_plan_id, start_time)"))
    return stmts
