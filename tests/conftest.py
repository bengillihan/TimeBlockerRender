import os, sys
os.environ.setdefault('DATABASE_URL', os.environ.get('TEST_DATABASE_URL', 'postgresql://test@localhost:54329/tbtest'))
os.environ['SESSION_SECRET'] = 'test-secret'
os.environ.pop('RAILWAY_ENVIRONMENT_NAME', None)
os.environ['RESCUETIME_PERSONAL_PROJECTS'] = 'synthetic-personal,my-hobby'
os.environ['RESCUETIME_ACCOUNT_TZ'] = 'America/Los_Angeles'
os.environ.pop('RESCUETIME_API_KEY', None)
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest
from datetime import date, datetime

from app import app as flask_app
from models import db, User, Category, Task, UserSession
import sessions as session_store


from flask.testing import FlaskClient
from flask import g


class IsolatedClient(FlaskClient):
    """The fixture keeps one app context open for DB assertions; in production every request gets its
    own. Drop Flask-Login's per-context cached user so simulated browsers don't leak into each other."""
    def open(self, *a, **k):
        g.pop('_login_user', None)
        try:
            return super().open(*a, **k)
        finally:
            g.pop('_login_user', None)
            db.session.remove()


flask_app.test_client_class = IsolatedClient


@pytest.fixture()
def app():
    flask_app.config['TESTING'] = True
    with flask_app.app_context():
        db.session.remove()
        db.drop_all()
        db.create_all()
        yield flask_app
        db.session.remove()


@pytest.fixture()
def seed(app):
    """Synthetic data only: two users, categories, tasks."""
    me = User(username='me', email='me@example.test')
    other = User(username='other', email='other@example.test')
    db.session.add_all([me, other]); db.session.flush()
    work = Category(name='Work', user_id=me.id, color='#0d6efd')
    pers = Category(name='Personal', user_id=me.id, color='#198754')
    ocat = Category(name='Work', user_id=other.id)
    db.session.add_all([work, pers, ocat]); db.session.flush()
    aps = Task(title='APS general', category_id=work.id, user_id=me.id, usage_count=5)
    qb = Task(title='QuickBase admin', category_id=work.id, user_id=me.id)
    home = Task(title='Home stuff', category_id=pers.id, user_id=me.id)
    theirs = Task(title='Other user task', category_id=ocat.id, user_id=other.id)
    db.session.add_all([aps, qb, home, theirs]); db.session.commit()
    return dict(me=me.id, other=other.id, aps=aps.id, qb=qb.id, home=home.id, theirs=theirs.id)


def login(app, user_id):
    """A fresh browser: its own client with its own server-side session row."""
    client = app.test_client()
    user = db.session.get(User, user_id)
    with app.test_request_context('/', headers={'User-Agent': 'pytest-browser'}):
        from flask import session
        session_store.start_session(user, 'pytest-browser')
        token = session[session_store.SESSION_KEY]
    with client.session_transaction() as s:
        s['_user_id'] = str(user_id); s['_fresh'] = True; s[session_store.SESSION_KEY] = token
    return client


def save(client, d, base_revision, changes=None, fields=None, base_fields=None):
    return client.post('/api/daily-plan', json={'date': d, 'base_revision': base_revision,
                       'block_changes': changes or [], 'fields': fields or {}, 'base_fields': base_fields or {}})


def chg(t, task_id=None, notes='', base=None, completed=False):
    return {'start_time': t, 'task_id': task_id, 'notes': notes, 'completed': completed, 'base': base}


HEADERS = ['Date', 'Time Spent (seconds)', 'Number of People', 'Activity', 'Document']


def rt_rows(day_iso, spec, tz_suffix=''):
    """spec: [(HH:MM, seconds, activity, document)] -> RescueTime-style rows."""
    return [[f'{day_iso}T{t}:00{tz_suffix}', secs, 1, act, doc] for t, secs, act, doc in spec]
