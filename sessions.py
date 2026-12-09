"""Server-side, per-browser sessions (replaces the single User.current_session_id)."""
import secrets
from datetime import datetime, timedelta

from flask import session

from models import db, UserSession

IDLE_LIFETIME = timedelta(days=14)       # sliding window, extended on activity
ABSOLUTE_LIFETIME = timedelta(days=60)   # hard cap, then Google sign-in is required again
TOUCH_INTERVAL = timedelta(minutes=5)    # avoid a DB write on every request
SESSION_KEY = 'sid'


def _now():
    return datetime.utcnow()


def start_session(user, user_agent=''):
    """Create a new session row for this browser and remember its token in the cookie."""
    token = secrets.token_urlsafe(32)
    now = _now()
    row = UserSession(
        user_id=user.id,
        token_hash=UserSession.hash_token(token),
        label=(user_agent or '')[:200],
        created_at=now,
        last_seen_at=now,
        expires_at=now + IDLE_LIFETIME,
        absolute_expires_at=now + ABSOLUTE_LIFETIME,
    )
    db.session.add(row)
    db.session.commit()
    session[SESSION_KEY] = token
    return row


def current_session_row(user_id):
    token = session.get(SESSION_KEY)
    if not token:
        return None
    row = UserSession.query.filter_by(token_hash=UserSession.hash_token(token)).first()
    if row is None or row.user_id != user_id:
        return None
    return row


def validate_and_touch(user_id):
    """True if this browser's session is live. Extends the sliding expiry."""
    row = current_session_row(user_id)
    if row is None or row.revoked_at is not None:
        return False
    now = _now()
    if row.expires_at <= now or row.absolute_expires_at <= now:
        return False
    if now - row.last_seen_at > TOUCH_INTERVAL:
        row.last_seen_at = now
        row.expires_at = min(now + IDLE_LIFETIME, row.absolute_expires_at)
        db.session.commit()
    return True


def revoke_current(user_id):
    row = current_session_row(user_id)
    if row and row.revoked_at is None:
        row.revoked_at = _now()
        db.session.commit()
    session.pop(SESSION_KEY, None)


def revoke_by_id(user_id, session_id):
    """Revoke one of the user's own sessions. Returns False if not found."""
    row = UserSession.query.filter_by(id=session_id, user_id=user_id).first()
    if not row:
        return False
    if row.revoked_at is None:
        row.revoked_at = _now()
        db.session.commit()
    return True


def list_active(user_id):
    now = _now()
    return UserSession.query.filter(
        UserSession.user_id == user_id,
        UserSession.revoked_at.is_(None),
        UserSession.expires_at > now,
        UserSession.absolute_expires_at > now,
    ).order_by(UserSession.last_seen_at.desc()).all()
