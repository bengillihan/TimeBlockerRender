import os
import logging
import pytz
import secrets
from pathlib import Path
from datetime import datetime, timedelta
from functools import wraps
from flask import Flask, render_template, jsonify, request, redirect, url_for, flash, session, send_from_directory
from flask_sqlalchemy import SQLAlchemy
from flask_login import LoginManager, current_user, login_required, login_user, logout_user
from sqlalchemy import text, func, case
from sqlalchemy.orm import selectinload
from sqlalchemy.orm.attributes import set_committed_value
from cache_utils import init_cache, cached, invalidate_cache, get_paginated_results
from dateutil.rrule import rrule, rrulestr

# Detect hosted environments: Railway sets RAILWAY_ENVIRONMENT_NAME, Render sets RENDER
IS_RAILWAY = bool(os.environ.get('RAILWAY_ENVIRONMENT_NAME'))
IS_RENDER = bool(os.environ.get('RENDER'))
IS_PRODUCTION = IS_RAILWAY or IS_RENDER

# Configure logging with production-specific settings
if IS_PRODUCTION:
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s %(levelname)s [%(name)s] %(message)s',
        datefmt='%Y-%m-%d %H:%M:%S'
    )
else:
    logging.basicConfig(level=logging.DEBUG)
logger = logging.getLogger(__name__)
logger.info("Starting TimeBlocker application...")

# Configure timezone
pacific_tz = pytz.timezone('America/Los_Angeles')

app = Flask(__name__)
session_secret = os.environ.get("SESSION_SECRET")
if not session_secret:
    if IS_PRODUCTION:
        raise ValueError("SESSION_SECRET environment variable is required in production")
    session_secret = "dev-secret-key"
app.secret_key = session_secret

# Database configuration with error handling
try:
    database_url = os.environ.get("DATABASE_URL")
    if not database_url:
        logger.error("DATABASE_URL environment variable not set")
        raise ValueError("DATABASE_URL is required")
    
    # Log only the host so credentials never reach the logs
    logger.info(f"Database URL configured for host: {database_url.rsplit('@', 1)[-1].split('/', 1)[0]}")
    
    if database_url and database_url.startswith("postgresql://"):
        database_url = database_url.replace("postgresql://", "postgresql+psycopg2://", 1)
        logger.info("Converted postgresql:// to postgresql+psycopg2://")

    app.config["SQLALCHEMY_DATABASE_URI"] = database_url
    app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
    logger.info("Database configuration completed")
except Exception as e:
    logger.error(f"Database configuration failed: {str(e)}")
    raise
# Optimize for hosted free tier constraints
if IS_PRODUCTION:
    # Production optimizations (single sync worker needs one connection)
    app.config["SQLALCHEMY_ENGINE_OPTIONS"] = {
        "pool_recycle": 180,  # More aggressive connection recycling
        "pool_pre_ping": True,
        "pool_size": 1,  # Minimal connections for free tier
        "max_overflow": 0,  # No overflow connections
        "pool_timeout": 10,  # Shorter timeout
        "connect_args": {
            "client_encoding": "utf8",
            "application_name": "timeblocker_railway" if IS_RAILWAY else "timeblocker_render",
            "connect_timeout": 5,
            "options": "-c default_transaction_isolation=read\\ committed"
        },
        "echo": False,
    }
else:
    # Default configuration for other environments
    app.config["SQLALCHEMY_ENGINE_OPTIONS"] = {
        "pool_recycle": 300,
        "pool_pre_ping": True,
        "pool_size": 2,
        "max_overflow": 1,
        "pool_timeout": 20,
        "connect_args": {
            "client_encoding": "utf8",
            "application_name": "timeblocker_replit",
            "connect_timeout": 10,
            "options": "-c default_transaction_isolation=read\\ committed"
        },
        "echo": False,
    }

# Import db from models after app is created
from models import db

# Initialize extensions
db.init_app(app)

# Import model classes after db initialization
from models import User, DailyPlan, Priority, TimeBlock, Category, Task, DayTemplate, Role, TaskComment, UserSession, NOTES_MAX_LENGTH
import sessions as session_store
import plan_sync
import rescuetime

login_manager = LoginManager()
login_manager.init_app(app)
login_manager.login_view = 'login'

# Initialize cache
init_cache(app)

# Set session lifetime (8 hours) for better user experience
# The browser cookie lives as long as the longest server-side session; real expiry is enforced
# server-side per session (see sessions.py), so each browser expires/revokes independently.
app.config['PERMANENT_SESSION_LIFETIME'] = session_store.ABSOLUTE_LIFETIME
app.config['SESSION_COOKIE_HTTPONLY'] = True
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
app.config['SESSION_COOKIE_SECURE'] = bool(os.environ.get('RAILWAY_ENVIRONMENT_NAME'))

COMMON_PROBE_PREFIXES = (
    '/wp-',
    '/wp/',
    '/wp-admin',
    '/wp-content',
    '/wp-includes',
    '/.well-known/',
    '/plugins/',
    '/Assets/',
    '/public/',
    '/.vscode/',
)

COMMON_PROBE_EXACT_PATHS = {
    '/about.php',
    '/admin-footer.php',
    '/ajax.php',
    '/callback.php',
    '/edit.php',
    '/file.php',
    '/filemanager.php',
    '/install.php',
    '/lock.php',
    '/plugin.php',
    '/readme.php',
    '/robots.txt',
    '/sftp-config.json',
    '/user.php',
}


def wants_json_response():
    if request.path.startswith('/api/'):
        return True

    best = request.accept_mimetypes.best_match(['application/json', 'text/html'])
    return best == 'application/json' and (
        request.accept_mimetypes['application/json'] >= request.accept_mimetypes['text/html']
    )


def is_noise_404(path, user_agent=''):
    normalized_path = (path or '').lower()
    normalized_agent = (user_agent or '').lower()

    if normalized_path == '/favicon.ico':
        return False

    if normalized_path.endswith('.php'):
        return True

    if normalized_path in COMMON_PROBE_EXACT_PATHS:
        return True

    if any(normalized_path.startswith(prefix.lower()) for prefix in COMMON_PROBE_PREFIXES):
        return True

    return 'bot' in normalized_agent and normalized_path in {'/robots.txt'}

from google_auth import google_auth
app.register_blueprint(google_auth)
from telegram_bot import telegram
app.register_blueprint(telegram)

# Set session to permanent but with defined lifetime
@app.before_request
def make_session_permanent():
    session.permanent = True

@app.errorhandler(404)
def not_found(error):
    path = request.path
    user_agent = request.headers.get('User-Agent', '')

    if is_noise_404(path, user_agent):
        logger.info("Ignoring noisy 404 probe for path=%s", path)
    else:
        logger.warning("404 not found for path=%s", path)

    if wants_json_response():
        return jsonify({
            'error': 'Resource not found',
            'message': 'The requested resource was not found',
            'url': request.url,
            'timestamp': datetime.now(pacific_tz).isoformat()
        }), 404

    return (
        "<!doctype html><html><head><title>404 Not Found</title></head>"
        "<body><h1>404 Not Found</h1><p>The requested page could not be found.</p></body></html>",
        404,
        {'Content-Type': 'text/html; charset=utf-8'}
    )

@app.errorhandler(500)
def internal_error(error):
    logger.error(f"Internal server error: {str(error)}")
    logger.error(f"Request URL: {request.url}")
    logger.error(f"Request method: {request.method}")
    import traceback
    logger.error(f"Traceback: {traceback.format_exc()}")
    db.session.rollback()
    return jsonify({
        'error': 'Internal server error',
        'message': 'Please try again later',
        'timestamp': datetime.now(pacific_tz).isoformat()
    }), 500

@app.errorhandler(502)
def bad_gateway(error):
    logger.error(f"Bad gateway error: {str(error)}")
    return jsonify({
        'error': 'Service temporarily unavailable',
        'message': 'The server is experiencing issues. Please try again in a few minutes.',
        'timestamp': datetime.now(pacific_tz).isoformat()
    }), 502

@app.before_request
def session_management():
    """Each browser has its own server-side session; others are unaffected by this one's expiry/logout."""
    if current_user.is_authenticated:
        if not session_store.validate_and_touch(current_user.id):
            logout_user()
            session.pop(session_store.SESSION_KEY, None)
            if request.path.startswith('/api/') or wants_json_response():
                return jsonify({'error': 'Session expired or revoked. Please sign in again.'}), 401
            flash('Your session has expired. Please sign in again.', 'info')
            return redirect(url_for('login'))

# Ensure database connections are properly closed after each request
@app.teardown_request
def cleanup_request(exception=None):
    db.session.close()
    if exception:
        db.session.rollback()
        logger.error(f"Request exception: {str(exception)}")


@app.route('/robots.txt')
def robots_txt():
    content = "User-agent: *\nDisallow:\n"
    return app.response_class(content, mimetype='text/plain')


@app.route('/favicon.ico')
def favicon():
    favicon_dir = Path(app.root_path) / 'static' / 'favicon'
    return send_from_directory(favicon_dir, 'favicon.png', mimetype='image/png')

@login_manager.user_loader
def load_user(user_id):
    return User.query.get(int(user_id))

def create_default_categories(user):
    # No default categories - users create their own
    pass

def get_current_pacific_date():
    return datetime.now(pacific_tz).date()

def with_blocks_and_tasks(query):
    """Eager-load time blocks with their tasks and categories, avoiding a query per block."""
    return query.options(
        selectinload(DailyPlan.time_blocks).selectinload(TimeBlock.task).selectinload(Task.category)
    )

def get_daily_plans_in_range(start_date, end_date):
    """Load the current user's daily plans in a date range with blocks, tasks and categories."""
    return with_blocks_and_tasks(DailyPlan.query.filter(
        DailyPlan.user_id == current_user.id,
        DailyPlan.date >= start_date,
        DailyPlan.date <= end_date
    )).all()

@app.route('/')
def index():
    if not current_user.is_authenticated:
        return redirect(url_for('login'))

    # Convert date parameter to Pacific time if provided, otherwise use current Pacific time
    date_param = request.args.get('date')
    if date_param:
        date = datetime.strptime(date_param, '%Y-%m-%d').date()
    else:
        date = get_current_pacific_date()

    daily_plan = with_blocks_and_tasks(DailyPlan.query.filter_by(
        user_id=current_user.id,
        date=date
    )).first()

    # Get user's preferred start and end times, or use defaults
    day_start = current_user.day_start_time or datetime.strptime('09:00', '%H:%M').time()
    day_end = current_user.day_end_time or datetime.strptime('17:00', '%H:%M').time()

    # Get categories and their tasks for the time block selector
    # Order categories to prioritize Work category first, then by name
    categories = Category.query.filter_by(user_id=current_user.id).order_by(
        case((Category.name == 'Work', 0), else_=1),
        Category.name
    ).all()
    
    # Order each category's tasks by usage frequency (most used first), then by title,
    # loading all of them in one query instead of one per category
    user_tasks = Task.query.filter_by(user_id=current_user.id).order_by(
        Task.usage_count.desc().nullslast(),
        Task.title
    ).all()
    tasks_by_category = {}
    for task in user_tasks:
        tasks_by_category.setdefault(task.category_id, []).append(task)
    for category in categories:
        # Set without change tracking so the session doesn't treat this as an edit
        set_committed_value(category, 'tasks', tasks_by_category.get(category.id, []))
    

    
    # Get all open tasks for the open tasks section, sorted by due date
    all_open_tasks = Task.query.filter(
        Task.user_id == current_user.id,
        Task.completed == False
    ).order_by(
        Task.due_date.asc().nullslast(),  # Due date ascending, nulls last
        Task.priority.desc()
    ).all()
    
    # Get all roles for filtering
    from models import Role
    all_roles = db.session.query(Role).filter(Role.user_id == current_user.id).all()



    # Initialize empty lists/dicts for data
    time_blocks = []
    category_stats = {}
    total_minutes = 0
    priorities = []
    brain_dump = ''
    productivity_rating = 0

    if daily_plan:
        # Load priorities
        priorities = [{
            'content': p.content,
            'completed': p.completed
        } for p in daily_plan.priorities]

        # Load brain dump and rating
        brain_dump = daily_plan.brain_dump or ''
        productivity_rating = daily_plan.productivity_rating or 0

        # Process time blocks and calculate statistics
        for block in daily_plan.time_blocks:
            time_blocks.append({
                'start_time': block.start_time.strftime('%H:%M'),
                'task_id': block.task_id,
                'completed': block.completed,
                'notes': block.notes,
                'source': block.source or 'manual'
            })

            if block.task_id:
                task = block.task
                if task:
                    # Calculate minutes (each block is 15 minutes)
                    minutes = 15
                    total_minutes += minutes

                    # Update category statistics
                    if task.category_id not in category_stats:
                        category_stats[task.category_id] = {
                            'name': task.category.name,
                            'color': task.category.color,
                            'minutes': 0,
                        }
                    category_stats[task.category_id]['minutes'] += minutes


    # Format date for display in Pacific time
    formatted_date = date.strftime('%Y-%m-%d')


    return render_template('index.html', 
                         daily_plan=daily_plan, 
                         date=formatted_date, 
                         categories=categories,
                         time_blocks=time_blocks,
                         category_stats=category_stats,
                         total_minutes=total_minutes,
                         priorities=priorities,
                         brain_dump=brain_dump,
                         productivity_rating=productivity_rating,
                         day_start=day_start,
                         day_end=day_end,
                         all_open_tasks=all_open_tasks,
                         all_roles=all_roles,
                         today=date,
                         plan_snapshot=plan_sync.snapshot(daily_plan),
                         notes_max=NOTES_MAX_LENGTH,
                         rescuetime_configured=bool(os.environ.get('RESCUETIME_API_KEY')))

@app.route('/login')
def login():
    return render_template('login.html')

@app.route('/tasks')
@login_required
def tasks():
    categories = Category.query.filter_by(user_id=current_user.id).all()
    return render_template('tasks.html', categories=categories)

@app.route('/task-dashboard')
@login_required
def task_dashboard():
    """Enhanced task dashboard with robust tracking features"""
    categories = Category.query.filter_by(user_id=current_user.id).all()
    return render_template('task_dashboard.html', categories=categories)

@app.route('/api/categories', methods=['GET', 'POST'])
@login_required
def manage_categories():
    # Handle GET request (Fetch all categories)
    if request.method == 'GET':
        categories = Category.query.filter_by(user_id=current_user.id).all()
        return jsonify([{
            'id': c.id, 
            'name': c.name, 
            'color': c.color
        } for c in categories])

    # Handle POST request (Add new category)
    name = request.json.get('name')
    color = request.json.get('color', '#6c757d')
    if not name:
        return jsonify({'error': 'Category name is required'}), 400

    category = Category(name=name, color=color, user_id=current_user.id)
    db.session.add(category)
    db.session.commit()
    return jsonify({'id': category.id, 'name': category.name, 'color': category.color})

@app.route('/api/categories/<int:category_id>', methods=['PUT', 'DELETE'])
@login_required
def category_operations(category_id):
    category = Category.query.filter_by(id=category_id, user_id=current_user.id).first_or_404()

    if request.method == 'DELETE':
        # Delete all tasks in the category
        Task.query.filter_by(category_id=category.id).delete()
        db.session.delete(category)
        db.session.commit()
        return '', 204

    data = request.json
    category.name = data.get('name', category.name)
    category.color = data.get('color', category.color)
    db.session.commit()
    return jsonify({
        'id': category.id,
        'name': category.name,
        'color': category.color
    })

@app.route('/api/tasks', methods=['GET', 'POST'])
@login_required
def manage_tasks():
    if request.method == 'GET':
        # Get query parameters for filtering
        status = request.args.get('status')
        priority = request.args.get('priority')
        role_id = request.args.get('role_id')
        category_id = request.args.get('category_id')
        overdue_only = request.args.get('overdue') == 'true'
        
        query = Task.query.filter_by(user_id=current_user.id)
        
        if status:
            query = query.filter(Task.status == status)
        if priority:
            query = query.filter(Task.priority == priority)
        if role_id:
            query = query.filter(Task.role_id == role_id)
        if category_id:
            query = query.filter(Task.category_id == category_id)
        if overdue_only:
            query = query.filter(Task.due_date < datetime.utcnow(), Task.completed == False)
        
        tasks = query.order_by(Task.created_at.desc()).all()
        
        return jsonify([{
            'id': task.id,
            'title': task.title,
            'description': task.description,
            'category_id': task.category_id,
            'category_name': task.category.name,
            'category_color': task.category.color,
            'due_date': task.due_date.isoformat() if task.due_date else None,
            'status': task.status,
            'status_color': task.get_status_color(),
            'role_id': task.role_id,
            'role_name': task.assigned_role.name if task.assigned_role else None,
            'is_recurring': task.is_recurring,
            'recurrence_rule': task.recurrence_rule,
            'priority': task.priority,
            'priority_color': task.get_priority_color(),
            'completed': task.completed,
            'completed_at': task.completed_at.isoformat() if task.completed_at else None,
            'estimated_minutes': task.estimated_minutes,
            'actual_minutes': task.actual_minutes,
            'total_time_spent': task.get_total_time_spent(),
            'notes': task.notes,
            'tags': task.tags or [],
            'dependencies': task.dependencies or [],
            'progress_percentage': task.progress_percentage,
            'last_worked_on': task.last_worked_on.isoformat() if task.last_worked_on else None,
            'parent_task_id': task.parent_task_id,
            'subtask_count': len(task.subtasks),
            'is_overdue': task.is_overdue(),
            'created_at': task.created_at.isoformat()
        } for task in tasks])

    data = request.json
    # Validate required fields
    if not data.get('title') or not data.get('category_id'):
        return jsonify({'error': 'Title and category are required'}), 400

    try:
        # Parse due_date if provided
        due_date = None
        if data.get('due_date'):
            due_date = datetime.fromisoformat(data['due_date'].replace('Z', '+00:00'))
        
        task = Task(
            title=data['title'],
            description=data.get('description', ''),
            category_id=data['category_id'],
            user_id=current_user.id,
            due_date=due_date,
            status=data.get('status', 'pending'),
            role_id=data.get('role_id'),
            is_recurring=data.get('is_recurring', False),
            recurrence_rule=data.get('recurrence_rule'),
            priority=data.get('priority', 'medium'),
            estimated_minutes=data.get('estimated_minutes'),
            notes=data.get('notes', ''),
            tags=data.get('tags', []),
            dependencies=data.get('dependencies', []),
            parent_task_id=data.get('parent_task_id')
        )
        db.session.add(task)
        db.session.commit()

        return jsonify({
            'id': task.id,
            'title': task.title,
            'description': task.description,
            'category_id': task.category_id,
            'category_name': task.category.name,
            'category_color': task.category.color,
            'due_date': task.due_date.isoformat() if task.due_date else None,
            'status': task.status,
            'status_color': task.get_status_color(),
            'role_id': task.role_id,
            'is_recurring': task.is_recurring,
            'recurrence_rule': task.recurrence_rule,
            'priority': task.priority,
            'priority_color': task.get_priority_color(),
            'completed': task.completed,
            'estimated_minutes': task.estimated_minutes,
            'notes': task.notes,
            'tags': task.tags or [],
            'dependencies': task.dependencies or [],
            'progress_percentage': task.progress_percentage,
            'parent_task_id': task.parent_task_id,
            'created_at': task.created_at.isoformat()
        })
    except Exception as e:
        db.session.rollback()
        logger.error(f"Error creating task: {str(e)}")
        return jsonify({'error': 'Failed to create task'}), 500

@app.route('/api/tasks/<int:task_id>', methods=['PUT', 'DELETE'])
@login_required
def task_operations(task_id):
    task = Task.query.filter_by(id=task_id, user_id=current_user.id).first_or_404()

    if request.method == 'DELETE':
        db.session.delete(task)
        db.session.commit()
        return '', 204

    data = request.json
    
    # Update basic fields
    task.title = data.get('title', task.title)
    task.description = data.get('description', task.description)
    task.category_id = data.get('category_id', task.category_id)
    
    # Update enhanced tracking fields
    if 'due_date' in data:
        task.due_date = datetime.fromisoformat(data['due_date'].replace('Z', '+00:00')) if data['due_date'] else None
    
    task.status = data.get('status', task.status)
    task.role_id = data.get('role_id', task.role_id)
    task.is_recurring = data.get('is_recurring', task.is_recurring)
    task.recurrence_rule = data.get('recurrence_rule', task.recurrence_rule)
    task.priority = data.get('priority', task.priority)
    task.estimated_minutes = data.get('estimated_minutes', task.estimated_minutes)
    task.actual_minutes = data.get('actual_minutes', task.actual_minutes)
    task.notes = data.get('notes', task.notes)
    task.tags = data.get('tags', task.tags)
    task.dependencies = data.get('dependencies', task.dependencies)
    task.progress_percentage = data.get('progress_percentage', task.progress_percentage)
    task.parent_task_id = data.get('parent_task_id', task.parent_task_id)
    
    # Handle completion status
    if 'completed' in data:
        task.completed = data['completed']
        if data['completed'] and not task.completed_at:
            task.completed_at = datetime.utcnow()
            task.status = 'completed'
        elif not data['completed']:
            task.completed_at = None
            if task.status == 'completed':
                task.status = 'pending'
    
    # Update last worked on timestamp if task is being modified
    task.last_worked_on = datetime.utcnow()
    
    db.session.commit()
    
    return jsonify({
        'id': task.id,
        'title': task.title,
        'description': task.description,
        'category_id': task.category_id,
        'category_name': task.category.name,
        'category_color': task.category.color,
        'due_date': task.due_date.isoformat() if task.due_date else None,
        'status': task.status,
        'status_color': task.get_status_color(),
        'role_id': task.role_id,
        'role_name': task.assigned_role.name if task.assigned_role else None,
        'is_recurring': task.is_recurring,
        'recurrence_rule': task.recurrence_rule,
        'priority': task.priority,
        'priority_color': task.get_priority_color(),
        'completed': task.completed,
        'completed_at': task.completed_at.isoformat() if task.completed_at else None,
        'estimated_minutes': task.estimated_minutes,
        'actual_minutes': task.actual_minutes,
        'total_time_spent': task.get_total_time_spent(),
        'notes': task.notes,
        'tags': task.tags or [],
        'dependencies': task.dependencies or [],
        'progress_percentage': task.progress_percentage,
        'last_worked_on': task.last_worked_on.isoformat() if task.last_worked_on else None,
        'parent_task_id': task.parent_task_id,
        'subtask_count': len(task.subtasks),
        'is_overdue': task.is_overdue(),
        'created_at': task.created_at.isoformat()
    })

# Role Management API Endpoints
@app.route('/api/roles', methods=['GET', 'POST'])
@login_required
def manage_roles():
    if request.method == 'GET':
        roles = Role.query.filter_by(user_id=current_user.id).order_by(Role.created_at.desc()).all()
        return jsonify([{
            'id': role.id,
            'name': role.name,
            'color': role.color,
            'description': role.description,
            'task_count': len(role.tasks),
            'created_at': role.created_at.isoformat()
        } for role in roles])
    
    data = request.json
    if not data.get('name'):
        return jsonify({'error': 'Role name is required'}), 400
    
    try:
        role = Role(
            name=data['name'],
            color=data.get('color', '#6c757d'),
            description=data.get('description', ''),
            user_id=current_user.id
        )
        db.session.add(role)
        db.session.commit()
        
        return jsonify({
            'id': role.id,
            'name': role.name,
            'color': role.color,
            'description': role.description,
            'task_count': 0,
            'created_at': role.created_at.isoformat()
        })
    except Exception as e:
        db.session.rollback()
        logger.error(f"Error creating role: {str(e)}")
        return jsonify({'error': 'Failed to create role'}), 500

@app.route('/api/roles/<int:role_id>', methods=['PUT', 'DELETE'])
@login_required
def role_operations(role_id):
    role = Role.query.filter_by(id=role_id, user_id=current_user.id).first_or_404()
    
    if request.method == 'DELETE':
        # Update tasks to remove role assignment before deleting role
        Task.query.filter_by(role_id=role.id).update({'role_id': None})
        db.session.delete(role)
        db.session.commit()
        return '', 204
    
    data = request.json
    role.name = data.get('name', role.name)
    role.color = data.get('color', role.color)
    role.description = data.get('description', role.description)
    db.session.commit()
    
    return jsonify({
        'id': role.id,
        'name': role.name,
        'color': role.color,
        'description': role.description,
        'task_count': len(role.tasks),
        'created_at': role.created_at.isoformat()
    })

# Task Analytics and Reporting Endpoints
@app.route('/api/tasks/analytics')
@login_required
def task_analytics():
    """Get task analytics and statistics"""
    tasks = Task.query.filter_by(user_id=current_user.id).all()
    
    analytics = {
        'total_tasks': len(tasks),
        'completed_tasks': len([t for t in tasks if t.completed]),
        'pending_tasks': len([t for t in tasks if t.status == 'pending']),
        'in_progress_tasks': len([t for t in tasks if t.status == 'in_progress']),
        'blocked_tasks': len([t for t in tasks if t.status == 'blocked']),
        'overdue_tasks': len([t for t in tasks if t.is_overdue()]),
        'priority_breakdown': {
            'urgent': len([t for t in tasks if t.priority == 'urgent']),
            'high': len([t for t in tasks if t.priority == 'high']),
            'medium': len([t for t in tasks if t.priority == 'medium']),
            'low': len([t for t in tasks if t.priority == 'low'])
        },
        'total_estimated_hours': sum([t.estimated_minutes or 0 for t in tasks]) / 60,
        'total_actual_hours': sum([t.actual_minutes or 0 for t in tasks]) / 60,
        'total_tracked_hours': sum([t.get_total_time_spent() for t in tasks]) / 60,
        'completion_rate': (len([t for t in tasks if t.completed]) / len(tasks) * 100) if tasks else 0
    }
    
    return jsonify(analytics)

@app.route('/api/tasks/<int:task_id>/comments', methods=['GET', 'POST'])
@login_required
def task_comments(task_id):
    task = Task.query.filter_by(id=task_id, user_id=current_user.id).first_or_404()
    
    if request.method == 'GET':
        comments = TaskComment.query.filter_by(task_id=task_id).order_by(TaskComment.created_at.desc()).all()
        return jsonify([{
            'id': comment.id,
            'content': comment.content,
            'created_at': comment.created_at.isoformat()
        } for comment in comments])
    
    data = request.json
    if not data.get('content'):
        return jsonify({'error': 'Comment content is required'}), 400
    
    try:
        comment = TaskComment(
            task_id=task_id,
            user_id=current_user.id,
            content=data['content']
        )
        db.session.add(comment)
        db.session.commit()
        
        return jsonify({
            'id': comment.id,
            'content': comment.content,
            'created_at': comment.created_at.isoformat()
        })
    except Exception as e:
        db.session.rollback()
        logger.error(f"Error creating comment: {str(e)}")
        return jsonify({'error': 'Failed to create comment'}), 500

@app.route('/api/tasks/<int:task_id>/progress', methods=['PUT'])
@login_required
def update_task_progress(task_id):
    task = Task.query.filter_by(id=task_id, user_id=current_user.id).first_or_404()
    
    data = request.json
    progress = data.get('progress_percentage', 0)
    
    if not 0 <= progress <= 100:
        return jsonify({'error': 'Progress must be between 0 and 100'}), 400
    
    task.progress_percentage = progress
    task.last_worked_on = datetime.utcnow()
    
    # Auto-update status based on progress
    if progress == 0:
        task.status = 'pending'
    elif progress == 100:
        task.status = 'completed'
        task.completed = True
        task.completed_at = datetime.utcnow()
    elif progress > 0:
        task.status = 'in_progress'
    
    db.session.commit()
    
    return jsonify({
        'id': task.id,
        'progress_percentage': task.progress_percentage,
        'status': task.status,
        'last_worked_on': task.last_worked_on.isoformat()
    })

@app.route('/api/daily-plan/backup', methods=['GET'])
@login_required
def get_daily_plan_backup():
    """Get backup data for a specific date."""
    date_str = request.args.get('date')
    if not date_str:
        return jsonify({'error': 'Date parameter required'}), 400
    
    try:
        date = datetime.strptime(date_str, '%Y-%m-%d').date()
        
        # Get all daily plans for the last 7 days for potential recovery
        end_date = date
        start_date = date - timedelta(days=6)
        
        daily_plans = DailyPlan.query.filter(
            DailyPlan.user_id == current_user.id,
            DailyPlan.date >= start_date,
            DailyPlan.date <= end_date
        ).order_by(DailyPlan.date.desc()).all()
        
        backup_data = []
        for plan in daily_plans:
            plan_data = {
                'date': plan.date.strftime('%Y-%m-%d'),
                'updated_at': plan.updated_at.isoformat(),
                'priorities': [{'content': p.content, 'completed': p.completed} for p in plan.priorities],
                'time_blocks': [{
                    'start_time': block.start_time.strftime('%H:%M'),
                    'task_id': block.task_id,
                    'notes': block.notes
                } for block in plan.time_blocks],
                'brain_dump': plan.brain_dump,
                'productivity_rating': plan.productivity_rating
            }
            backup_data.append(plan_data)
        
        return jsonify({'success': True, 'backup_data': backup_data})
        
    except Exception as e:
        logger.error(f"Error getting backup data: {str(e)}")
        return jsonify({'success': False, 'error': 'Failed to get backup data'}), 500

@app.route('/api/restore-today-plan', methods=['POST'])
@login_required
def restore_today_plan():
    """Restore today's plan from existing database data."""
    try:
        today = get_current_pacific_date()
        
        # Find existing daily plan for today
        daily_plan = DailyPlan.query.filter_by(
            user_id=current_user.id,
            date=today
        ).first()
        
        if not daily_plan:
            return jsonify({'success': False, 'message': 'No plan found for today'})
        
        # Count existing data
        priorities_count = len(daily_plan.priorities)
        time_blocks_count = len([b for b in daily_plan.time_blocks if b.task_id])
        
        if priorities_count == 0 and time_blocks_count == 0:
            return jsonify({'success': False, 'message': 'No data to restore'})
        
        # The data is already in the database, just return success
        # The page will reload and display the existing data
        return jsonify({
            'success': True,
            'priorities_count': priorities_count,
            'time_blocks_count': time_blocks_count,
            'message': f'Found {priorities_count} priorities and {time_blocks_count} scheduled blocks'
        })
        
    except Exception as e:
        logger.error(f"Error restoring today's plan: {str(e)}")
        return jsonify({'success': False, 'error': 'Failed to restore plan'}), 500


@app.route('/api/daily-plan', methods=['POST'])
@login_required
def save_daily_plan():
    """Revision-checked save of only the blocks/fields the client changed (see plan_sync.py)."""
    data = request.get_json(silent=True) or {}
    try:
        date = datetime.strptime(data.get('date', ''), '%Y-%m-%d').date()
    except ValueError:
        return jsonify({'error': 'Invalid or missing date'}), 400
    try:
        result, status = plan_sync.apply_save(current_user.id, date, data)
    except plan_sync.SaveError as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), e.status
    except Exception:
        db.session.rollback()
        logger.exception("Error saving daily plan")
        return jsonify({'error': 'Failed to save'}), 500
    result['last_saved'] = datetime.now(pacific_tz).strftime('%Y-%m-%d %H:%M:%S')
    return jsonify(result), status


@app.route('/api/daily-plan/carry-over', methods=['POST'])
@login_required
def carry_over_priorities():
    """Append incomplete priorities to another day without touching anything else there."""
    data = request.get_json(silent=True) or {}
    try:
        date = datetime.strptime(data.get('date', ''), '%Y-%m-%d').date()
    except ValueError:
        return jsonify({'error': 'Invalid or missing date'}), 400
    try:
        plan = plan_sync.get_or_create_plan(current_user.id, date)
        have = {p.content.strip() for p in plan.priorities}
        order = len(plan.priorities)
        added = 0
        for p in data.get('priorities') or []:
            c = (p.get('content') or '').strip()[:200]
            if c and c not in have:
                db.session.add(Priority(daily_plan_id=plan.id, content=c, order=order, completed=False))
                have.add(c); order += 1; added += 1
        db.session.flush()
        if added:
            plan_sync.bump_revision(plan, plan.revision or 0)
        db.session.commit()
        return jsonify({'status': 'success', 'added': added})
    except Exception:
        db.session.rollback()
        logger.exception('carry-over failed')
        return jsonify({'error': 'Failed to carry over priorities'}), 500


# ---------------------------------------------------------------- RescueTime import (on demand)

@app.route('/api/import/rescuetime/preview', methods=['POST'])
@login_required
def rescuetime_preview():
    """Preview only: reads RescueTime (or an uploaded CSV export), writes nothing."""
    try:
        if request.files.get('csv'):
            day = datetime.strptime(request.form.get('date', ''), '%Y-%m-%d').date()
            headers, rows = rescuetime.parse_csv(request.files['csv'].read(rescuetime.MAX_CSV_BYTES + 1).decode('utf-8-sig', 'replace'))
        else:
            body = request.get_json(silent=True) or {}
            day = datetime.strptime(body.get('date', ''), '%Y-%m-%d').date()
            headers, rows = rescuetime.fetch_rows(day)
        return jsonify({'success': True, 'preview': rescuetime.build_preview(current_user.id, day, headers, rows)})
    except ValueError:
        return jsonify({'success': False, 'error': 'Choose a valid date.'}), 400
    except rescuetime.ImportError_ as e:
        return jsonify({'success': False, 'error': str(e)}), 502
    except Exception:
        logger.exception('RescueTime preview failed')
        return jsonify({'success': False, 'error': 'Import preview failed.'}), 500


@app.route('/api/import/rescuetime/apply', methods=['POST'])
@login_required
def rescuetime_apply():
    """Write the selected slots into blank slots only; never overwrites; re-running adds nothing."""
    body = request.get_json(silent=True) or {}
    try:
        day = datetime.strptime(body.get('date', ''), '%Y-%m-%d').date()
        result = rescuetime.apply_import(current_user.id, day, body.get('items') or [])
        snap = plan_sync.snapshot(DailyPlan.query.filter_by(user_id=current_user.id, date=day).first())
        return jsonify({'success': True, **result, 'blocks': snap['blocks']})
    except ValueError:
        return jsonify({'success': False, 'error': 'Choose a valid date.'}), 400
    except plan_sync.SaveError as e:
        db.session.rollback()
        return jsonify({'success': False, 'error': str(e)}), e.status
    except Exception:
        db.session.rollback()
        logger.exception('RescueTime apply failed')
        return jsonify({'success': False, 'error': 'Import failed.'}), 500


@app.route('/api/import/rescuetime/personal-projects', methods=['GET', 'POST'])
@login_required
def rescuetime_personal_projects():
    """The user's own list of personal project names the import should leave out."""
    from models import ImportExclusion
    if request.method == 'POST':
        try:
            rescuetime.add_exclusion(current_user.id, (request.get_json(silent=True) or {}).get('name'))
        except rescuetime.ImportError_ as e:
            return jsonify({'success': False, 'error': str(e)}), 400
    rows = ImportExclusion.query.filter_by(user_id=current_user.id).order_by(ImportExclusion.name).all()
    return jsonify({'success': True, 'projects': [{'id': r.id, 'name': r.name} for r in rows]})


@app.route('/api/import/rescuetime/personal-projects/<int:exclusion_id>', methods=['DELETE'])
@login_required
def rescuetime_delete_personal_project(exclusion_id):
    from models import ImportExclusion
    row = ImportExclusion.query.filter_by(id=exclusion_id, user_id=current_user.id).first()
    if not row:
        return jsonify({'success': False, 'error': 'Not found'}), 404
    db.session.delete(row)
    db.session.commit()
    return jsonify({'success': True})


# ---------------------------------------------------------------- sessions (per-browser, revocable)

@app.route('/api/sessions', methods=['GET'])
@login_required
def list_sessions():
    cur = session_store.current_session_row(current_user.id)
    return jsonify({'sessions': [{
        'id': r.id, 'label': r.label, 'created_at': r.created_at.isoformat() + 'Z',
        'last_seen_at': r.last_seen_at.isoformat() + 'Z', 'expires_at': r.expires_at.isoformat() + 'Z',
        'current': bool(cur and cur.id == r.id)} for r in session_store.list_active(current_user.id)]})


@app.route('/api/sessions/<int:session_id>/revoke', methods=['POST'])
@login_required
def revoke_session(session_id):
    if not session_store.revoke_by_id(current_user.id, session_id):
        return jsonify({'error': 'Session not found'}), 404
    return jsonify({'success': True})

# Personal targets for this work log (not payroll). Informational only; nothing fills time to meet them.
WEEKLY_TARGET_HOURS = 30
ROLLING_30_TARGET_HOURS = 130


def _normalize_note(note):
    return ' '.join((note or '').split())


def build_summary_overview(user_id, today, period_start):
    """Week-to-date, last 7 days, last 30 days (+targets), top categories and project notes.

    Hours = 15 minutes per block that has a task. Blocks imported from RescueTime are counted
    in the totals but also reported separately as ESTIMATES. PTO is reported separately and is
    never added to logged hours.
    """
    week_start = today - timedelta(days=today.weekday())          # Monday (Pacific)
    last7_start = today - timedelta(days=6)
    last30_start = today - timedelta(days=29)
    earliest = min(week_start, last7_start, last30_start, period_start)

    rows = db.session.query(
        DailyPlan.date, TimeBlock.notes, TimeBlock.source, Task.id, Task.title,
        Category.id, Category.name, Category.color
    ).join(TimeBlock, TimeBlock.daily_plan_id == DailyPlan.id
    ).join(Task, Task.id == TimeBlock.task_id
    ).join(Category, Category.id == Task.category_id
    ).filter(DailyPlan.user_id == user_id, Task.user_id == user_id,
             DailyPlan.date >= earliest, DailyPlan.date <= today).all()

    windows = {'week_to_date': (week_start, today), 'last_7': (last7_start, today),
               'last_30': (last30_start, today), 'period': (period_start, today)}
    totals = {k: {'minutes': 0, 'imported_minutes': 0} for k in windows}
    cats, notes = {}, {}
    for d, note, source, tid, ttitle, cid, cname, ccolor in rows:
        imported = (source == 'rescuetime')
        for k, (a, b) in windows.items():
            if a <= d <= b:
                totals[k]['minutes'] += 15
                if imported:
                    totals[k]['imported_minutes'] += 15
        if period_start <= d <= today:
            c = cats.setdefault(cid, {'name': cname, 'color': ccolor, 'minutes': 0, 'imported_minutes': 0})
            c['minutes'] += 15
            c['imported_minutes'] += 15 if imported else 0
            n = _normalize_note(note)
            if n:
                e = notes.setdefault(n.lower(), {'note': n, 'minutes': 0, 'imported_minutes': 0,
                                                 'category': cname, 'color': ccolor})
                e['minutes'] += 15
                e['imported_minutes'] += 15 if imported else 0

    pto = {}
    for k, (a, b) in windows.items():
        pto[k] = float(db.session.query(db.func.coalesce(db.func.sum(DailyPlan.pto_hours), 0)).filter(
            DailyPlan.user_id == user_id, DailyPlan.date >= a, DailyPlan.date <= b).scalar() or 0)

    def hrs(m):
        return round(m / 60, 2)

    overview = {
        'week_start': week_start, 'today': today, 'last7_start': last7_start, 'last30_start': last30_start,
        'weekly_target': WEEKLY_TARGET_HOURS, 'rolling_target': ROLLING_30_TARGET_HOURS,
        'windows': {k: {'hours': hrs(v['minutes']), 'imported_hours': hrs(v['imported_minutes']),
                        'manual_hours': hrs(v['minutes'] - v['imported_minutes']), 'pto_hours': pto[k]}
                    for k, v in totals.items()},
    }
    top_categories = sorted(cats.values(), key=lambda c: -c['minutes'])[:8]
    top_notes = sorted(notes.values(), key=lambda n: -n['minutes'])[:12]
    return overview, top_categories, top_notes


@app.route('/summary')
@login_required
def summary():
    # Get the date range parameters
    period = request.args.get('period', '7')  # Default to 7 days
    days = int(period)
    end_date = datetime.now(pacific_tz).date()
    start_date = end_date - timedelta(days=days-1)

    # Query for all daily plans in the date range
    daily_plans = get_daily_plans_in_range(start_date, end_date)

    # Initialize statistics dictionaries
    category_stats = {}
    task_stats = {}
    daily_category_breakdown = {}
    total_minutes = 0

    # Get all dates in range for consistent daily breakdown
    all_dates = []
    current_date = start_date
    while current_date <= end_date:
        all_dates.append(current_date)
        current_date += timedelta(days=1)

    # Calculate statistics
    for plan in daily_plans:
        plan_date = plan.date
        if plan_date not in daily_category_breakdown:
            daily_category_breakdown[plan_date] = {}
            
        for block in plan.time_blocks:
            if block.task_id:
                task = block.task
                if task:
                    # Each block is 15 minutes
                    minutes = 15
                    total_minutes += minutes

                    # Update task statistics
                    if task.id not in task_stats:
                        task_stats[task.id] = {
                            'title': task.title,
                            'minutes': 0,
                            'category_id': task.category_id,
                            'category_name': task.category.name,
                            'category_color': task.category.color
                        }
                    task_stats[task.id]['minutes'] += minutes

                    # Update category statistics
                    if task.category_id not in category_stats:
                        category_stats[task.category_id] = {
                            'name': task.category.name,
                            'color': task.category.color,
                            'minutes': 0,
                            'days_used': set()
                        }
                    category_stats[task.category_id]['minutes'] += minutes
                    category_stats[task.category_id]['days_used'].add(plan.date)

                    # Update daily category breakdown
                    if task.category_id not in daily_category_breakdown[plan_date]:
                        daily_category_breakdown[plan_date][task.category_id] = {
                            'name': task.category.name,
                            'color': task.category.color,
                            'minutes': 0
                        }
                    daily_category_breakdown[plan_date][task.category_id]['minutes'] += minutes

    # Calculate average daily/weekly/monthly hours for categories
    num_weeks = max(days / 7, 1)
    num_months = max(days / 30, 1)
    for cat_stats in category_stats.values():
        days_used = len(cat_stats['days_used'])
        cat_stats['avg_daily_minutes'] = cat_stats['minutes'] / (days_used if days_used > 0 else 1)
        cat_stats['avg_weekly_minutes'] = cat_stats['minutes'] / num_weeks
        cat_stats['avg_monthly_minutes'] = cat_stats['minutes'] / num_months
        del cat_stats['days_used']  # Remove set before passing to template

    avg_weekly_total = total_minutes / num_weeks
    avg_monthly_total = total_minutes / num_months

    # Prepare daily breakdown for template (convert to list format)
    daily_breakdown_list = []
    for date in sorted(all_dates, reverse=True):  # Most recent first
        day_data = {
            'date': date,
            'categories': daily_category_breakdown.get(date, {}),
            'total_minutes': sum(cat['minutes'] for cat in daily_category_breakdown.get(date, {}).values())
        }
        daily_breakdown_list.append(day_data)

    # For longer periods, aggregate by week
    weekly_breakdown_list = []
    if days > 30:
        from collections import OrderedDict
        weekly_data = OrderedDict()
        for date in sorted(all_dates):
            week_start = date - timedelta(days=date.weekday())
            if week_start not in weekly_data:
                weekly_data[week_start] = {'categories': {}, 'total_minutes': 0}
            day_cats = daily_category_breakdown.get(date, {})
            for cat_id, cat_info in day_cats.items():
                if cat_id not in weekly_data[week_start]['categories']:
                    weekly_data[week_start]['categories'][cat_id] = {
                        'name': cat_info['name'],
                        'color': cat_info['color'],
                        'minutes': 0
                    }
                weekly_data[week_start]['categories'][cat_id]['minutes'] += cat_info['minutes']
                weekly_data[week_start]['total_minutes'] += cat_info['minutes']
        for week_start in sorted(weekly_data.keys(), reverse=True):
            week_end = week_start + timedelta(days=6)
            weekly_breakdown_list.append({
                'week_start': week_start,
                'week_end': week_end,
                'categories': weekly_data[week_start]['categories'],
                'total_minutes': weekly_data[week_start]['total_minutes']
            })

    overview, top_categories, top_notes = build_summary_overview(current_user.id, end_date, start_date)

    return render_template('summary.html',
                         overview=overview, top_categories=top_categories, top_notes=top_notes,
                         days=days,
                         start_date=start_date,
                         end_date=end_date,
                         category_stats=category_stats,
                         task_stats=task_stats,
                         total_minutes=total_minutes,
                         avg_weekly_total=avg_weekly_total,
                         avg_monthly_total=avg_monthly_total,
                         daily_breakdown=daily_breakdown_list,
                         weekly_breakdown=weekly_breakdown_list)



@app.route('/health')
@app.route('/health-check')
def health_check():
    """Lightweight liveness probe for Railway startup and routing."""
    return jsonify({
        'status': 'healthy',
        'timestamp': datetime.now(pacific_tz).isoformat()
    })


@app.route('/ready')
def readiness_check():
    """Deeper readiness probe that verifies database connectivity."""
    try:
        db.session.execute(text('SELECT 1'))
        nylas_configured = bool(os.environ.get('NYLAS_CLIENT_ID') and os.environ.get('NYLAS_CLIENT_SECRET'))
        return jsonify({
            'status': 'ready',
            'database': 'connected',
            'nylas_configured': nylas_configured,
            'timestamp': datetime.now(pacific_tz).isoformat()
        })
    except Exception as e:
        logger.error(f"Readiness check failed: {str(e)}")
        return jsonify({
            'status': 'unready',
            'error': str(e),
            'timestamp': datetime.now(pacific_tz).isoformat()
        }), 500


# Navigation links functionality removed - simplified navigation

@app.route('/api/templates', methods=['POST'])
@login_required
def save_template():
    """Save the current day's plan as a template."""
    data = request.json
    template_name = data.get('name')

    if not template_name:
        return jsonify({'error': 'Template name is required'}), 400

    existing_template = DayTemplate.query.filter_by(
        name=template_name, 
        user_id=current_user.id
    ).first()

    if existing_template:
        return jsonify({'error': 'Template with this name already exists'}), 400

    new_template = DayTemplate(
        name=template_name,
        user_id=current_user.id,
        priorities=data.get('priorities', []),
        time_blocks=data.get('time_blocks', [])
    )
    db.session.add(new_template)
    db.session.commit()

    return jsonify({'message': 'Template saved successfully'}), 200

@app.route('/api/templates', methods=['GET'])
@login_required
def get_templates():
    """Fetch all saved templates for the user."""
    templates = DayTemplate.query.filter_by(user_id=current_user.id).all()
    return jsonify([{
        'id': t.id, 
        'name': t.name,
        'created_at': t.created_at.isoformat()
    } for t in templates])

@app.route('/api/templates/<int:template_id>', methods=['GET'])
@login_required
def get_template(template_id):
    """Retrieve a specific template's details."""
    template = DayTemplate.query.filter_by(
        id=template_id, 
        user_id=current_user.id
    ).first_or_404()

    return jsonify({
        'id': template.id,
        'name': template.name,
        'priorities': template.priorities,
        'time_blocks': template.time_blocks
    })

@app.route('/api/templates/<int:template_id>', methods=['DELETE'])
@login_required
def delete_template(template_id):
    """Delete a saved template."""
    template = DayTemplate.query.filter_by(
        id=template_id, 
        user_id=current_user.id
    ).first_or_404()

    db.session.delete(template)
    db.session.commit()
    return jsonify({'message': 'Template deleted successfully'}), 200

@app.route('/api/apply-template', methods=['POST'])
@login_required
def apply_template():
    """Apply a saved template to a selected date."""
    data = request.json
    template_id = data.get('template_id')
    date_str = data.get('date')

    if not template_id or not date_str:
        return jsonify({'error': 'Template ID and date are required'}), 400

    template = DayTemplate.query.filter_by(
        id=template_id, 
        user_id=current_user.id
    ).first_or_404()

    # Convert date string to date object
    try:
        date = datetime.strptime(date_str, '%Y-%m-%d').date()
    except ValueError:
        return jsonify({'error': 'Invalid date format'}), 400

    # Check if there's already a daily plan for this date
    daily_plan = DailyPlan.query.filter_by(
        user_id=current_user.id, 
        date=date
    ).first()

    if not daily_plan:
        daily_plan = DailyPlan(user_id=current_user.id, date=date)
        db.session.add(daily_plan)

    db.session.flush()
    # Clear existing priorities and time blocks (explicit, confirmed user action)
    Priority.query.filter_by(daily_plan_id=daily_plan.id).delete()
    TimeBlock.query.filter_by(daily_plan_id=daily_plan.id).delete()

    # Apply template priorities
    for i, priority_data in enumerate(template.priorities or []):
        if priority_data.get('content', '').strip():
            priority = Priority(
                daily_plan_id=daily_plan.id,
                content=priority_data['content'],
                order=i,
                completed=False  # Start fresh with uncompleted priorities
            )
            db.session.add(priority)

    # Apply template time blocks
    for block_data in template.time_blocks or []:
        if block_data.get('start_time'):
            time_block = TimeBlock(
                daily_plan_id=daily_plan.id,
                start_time=datetime.strptime(block_data['start_time'], '%H:%M').time(),
                end_time=datetime.strptime(block_data['end_time'], '%H:%M').time(),
                task_id=block_data.get('task_id'),
                completed=False,  # Start fresh with uncompleted blocks
                notes=(block_data.get('notes') or '')[:NOTES_MAX_LENGTH]
            )
            db.session.add(time_block)

    try:
        db.session.flush()
        plan_sync.bump_revision(daily_plan, daily_plan.revision or 0)  # stale tabs must now conflict
        db.session.commit()
        return jsonify({'message': 'Template applied successfully'}), 200
    except Exception as e:
        db.session.rollback()
        logger.error(f"Error applying template: {str(e)}")
        return jsonify({'error': 'Failed to apply template'}), 500

def generate_embed_token(user_id):
    """Generate a secure token for embedded views."""
    token = secrets.token_urlsafe(32)
    # Store token in session with expiry (180 days)
    if 'embed_tokens' not in session:
        session['embed_tokens'] = {}
    session['embed_tokens'][token] = {
        'user_id': user_id,
        'expires': (datetime.utcnow() + timedelta(days=180)).timestamp()
    }
    return token

def validate_embed_token(token):
    """Validate an embed token and return the associated user_id."""
    if not token or 'embed_tokens' not in session:
        return None

    token_data = session['embed_tokens'].get(token)
    if not token_data:
        return None

    # Check if token has expired
    if datetime.utcnow().timestamp() > token_data['expires']:
        del session['embed_tokens'][token]
        return None

    return token_data['user_id']

def embed_auth_required(f):
    """Decorator for routes that need embed authentication."""
    @wraps(f)
    def decorated_function(*args, **kwargs):
        token = request.args.get('token')
        user_id = validate_embed_token(token)
        if not user_id:
            return jsonify({'error': 'Invalid or expired token'}), 401

        user = User.query.get(user_id)
        if not user:
            return jsonify({'error': 'User not found'}), 404

        # Log in the user for this request
        login_user(user)
        return f(*args, **kwargs)
    return decorated_function

@app.route('/embed/generate_token')
@login_required
def generate_embed_token_route():
    """Generate a new embed token for the current user."""
    token = generate_embed_token(current_user.id)
    return jsonify({'token': token})

@app.route('/embed/<path:subpath>')
@embed_auth_required
def embedded_view(subpath):
    """Handle embedded views with token authentication."""
    if subpath == 'tasks':
        return render_template('tasks.html', 
                            categories=Category.query.filter_by(user_id=current_user.id).all(),
                            embedded=True)
    else:
        return 'Invalid embed path', 404


# Add these routes after the existing routes
@app.route('/time-preferences')
@login_required
def time_preferences():
    """Show time preferences page."""
    return render_template('time_preferences.html')

@app.route('/api/seven-day-stats', methods=['GET'])
@login_required
def get_seven_day_stats():
    """Get 7-day time statistics for the current user, ending on the specified date."""
    try:
        # Get the end date from the request, default to today if not provided
        date_str = request.args.get('date')
        if date_str:
            end_date = datetime.strptime(date_str, '%Y-%m-%d').date()
        else:
            end_date = datetime.now(pacific_tz).date()

        # Calculate date range for the 7 days ending on end_date
        start_date = end_date - timedelta(days=6)
        
        # Query for all daily plans in the date range
        daily_plans = get_daily_plans_in_range(start_date, end_date)
        
        # Initialize statistics
        total_minutes = 0
        aps_minutes = 0
        category_stats = {}
        
        # Calculate statistics from time blocks and PTO hours
        for plan in daily_plans:
            # Add PTO hours to Work category if any exist
            if plan.pto_hours and plan.pto_hours > 0:
                pto_minutes = plan.pto_hours * 60
                total_minutes += pto_minutes
                aps_minutes += pto_minutes  # PTO counts toward Work hours
                
                # Add to Work category stats
                if 'Work' not in category_stats:
                    category_stats['Work'] = {
                        'name': 'Work',
                        'color': '#007bff',  # Default blue color for Work
                        'minutes': 0
                    }
                category_stats['Work']['minutes'] += pto_minutes
            
            for block in plan.time_blocks:
                if block.task_id:
                    task = block.task
                    if task and task.category:
                        # Each block is 15 minutes
                        minutes = 15
                        total_minutes += minutes
                        
                        # Check if this is APS/Work category
                        if task.category.name.lower() in ['aps', 'work']:
                            aps_minutes += minutes
                        
                        # Update category statistics
                        category_name = task.category.name
                        if category_name not in category_stats:
                            category_stats[category_name] = {
                                'name': category_name,
                                'color': task.category.color,
                                'minutes': 0
                            }
                        category_stats[category_name]['minutes'] += minutes
        
        # Calculate progress percentage for Work goal (32 hours = 1920 minutes)
        work_goal_minutes = 32 * 60  # 32 hours in minutes
        aps_progress_percentage = min((aps_minutes / work_goal_minutes) * 100, 100) if work_goal_minutes > 0 else 0
        
        return jsonify({
            'success': True,
            'total_hours': round(total_minutes / 60, 1),
            'work_hours': round(aps_minutes / 60, 1),  # Changed from aps_hours to work_hours
            'work_progress_percentage': round(aps_progress_percentage, 1),  # Changed from aps_progress_percentage
            'category_stats': list(category_stats.values()),
            'date_range': {
                'start': start_date.strftime('%Y-%m-%d'),
                'end': end_date.strftime('%Y-%m-%d')
            }
        })
        
    except Exception as e:
        logger.error(f"Error fetching 7-day stats: {str(e)}")
        return jsonify({
            'success': False,
            'error': 'Failed to fetch 7-day statistics'
        }), 500

@app.route('/api/time-preferences', methods=['POST'])
@login_required
def update_time_preferences():
    """Update user's time preferences."""
    data = request.json
    try:
        # Parse and validate the times
        start_time = datetime.strptime(data['day_start_time'], '%H:%M').time()
        end_time = datetime.strptime(data['day_end_time'], '%H:%M').time()
        split_time = datetime.strptime(data['day_split_time'], '%H:%M').time()

        # Update user preferences
        current_user.day_start_time = start_time
        current_user.day_end_time = end_time
        current_user.day_split_time = split_time
        
        # Update work hour goals if provided
        if 'weekly_work_goal' in data:
            weekly_goal = float(data['weekly_work_goal'])
            if 1 <= weekly_goal <= 168:
                current_user.weekly_work_goal = weekly_goal
        
        if 'monthly_work_goal' in data:
            monthly_goal = float(data['monthly_work_goal'])
            if 1 <= monthly_goal <= 744:
                current_user.monthly_work_goal = monthly_goal
        
        # Update extra blocks if provided
        if 'extra_blocks' in data:
            extra_blocks = int(data['extra_blocks'])
            if 0 <= extra_blocks <= 20:
                current_user.extra_blocks = extra_blocks
        
        db.session.commit()

        return jsonify({'message': 'Preferences updated successfully'})
    except Exception as e:
        logger.error(f"Error updating time preferences: {str(e)}")
        return jsonify({'error': 'Failed to update preferences'}), 500

# Enhanced Time Tracking Analytics
@app.route('/api/time-analytics', methods=['GET'])
@login_required
def get_time_analytics():
    """Get comprehensive time tracking analytics"""
    # Get date range from request
    days = int(request.args.get('days', 30))
    end_date = datetime.now(pacific_tz).date()
    start_date = end_date - timedelta(days=days)
    
    # Query daily plans in range
    daily_plans = get_daily_plans_in_range(start_date, end_date)
    
    analytics = {
        'total_hours': 0,
        'productive_hours': 0,
        'category_breakdown': {},
        'daily_patterns': {},
        'weekly_patterns': {},
        'most_productive_hours': {},
        'completion_rates': {},
        'time_distribution': {}
    }
    
    # Calculate analytics
    for plan in daily_plans:
        day_total = 0
        for block in plan.time_blocks:
            if block.task_id and block.completed:
                minutes = 15
                analytics['total_hours'] += minutes / 60
                day_total += minutes / 60
                
                # Get task and category info
                task = block.task
                if task:
                    category_name = task.category.name
                    
                    # Category breakdown
                    if category_name not in analytics['category_breakdown']:
                        analytics['category_breakdown'][category_name] = {
                            'hours': 0,
                            'color': task.category.color,
                            'completion_rate': 0,
                            'total_blocks': 0,
                            'completed_blocks': 0
                        }
                    
                    analytics['category_breakdown'][category_name]['hours'] += minutes / 60
                    analytics['category_breakdown'][category_name]['total_blocks'] += 1
                    analytics['category_breakdown'][category_name]['completed_blocks'] += 1
                    
                    # Hourly productivity
                    hour = block.start_time.hour
                    if hour not in analytics['most_productive_hours']:
                        analytics['most_productive_hours'][hour] = 0
                    analytics['most_productive_hours'][hour] += 1
        
        # Daily patterns
        day_name = plan.date.strftime('%A')
        if day_name not in analytics['daily_patterns']:
            analytics['daily_patterns'][day_name] = {'total_hours': 0, 'days_counted': 0}
        analytics['daily_patterns'][day_name]['total_hours'] += day_total
        analytics['daily_patterns'][day_name]['days_counted'] += 1
    
    # Calculate averages and percentages
    for category in analytics['category_breakdown'].values():
        if category['total_blocks'] > 0:
            category['completion_rate'] = (category['completed_blocks'] / category['total_blocks']) * 100
    
    for day in analytics['daily_patterns'].values():
        if day['days_counted'] > 0:
            day['average_hours'] = day['total_hours'] / day['days_counted']
    
    return jsonify(analytics)

@app.route('/api/productivity-insights', methods=['GET'])
@login_required
def get_productivity_insights():
    """Get personalized productivity insights"""
    # Get user's most productive times
    productive_hours = get_productive_hours(current_user.id)
    
    # Get category performance
    categories = Category.query.filter_by(user_id=current_user.id).all()
    category_performance = []
    
    for category in categories:
        tasks = Task.query.filter_by(category_id=category.id, user_id=current_user.id).all()
        completed_tasks = [t for t in tasks if t.completed]
        
        category_performance.append({
            'name': category.name,
            'color': category.color,
            'total_tasks': len(tasks),
            'completed_tasks': len(completed_tasks),
            'completion_rate': (len(completed_tasks) / len(tasks) * 100) if tasks else 0,
            'avg_time_spent': sum(t.get_total_time_spent() for t in tasks) / len(tasks) if tasks else 0
        })
    
    # Get time estimation accuracy
    tasks_with_estimates = Task.query.filter(
        Task.user_id == current_user.id,
        Task.estimated_minutes.isnot(None),
        Task.actual_minutes.isnot(None),
        Task.completed == True
    ).all()
    
    estimation_accuracy = 0
    if tasks_with_estimates:
        total_error = 0
        for task in tasks_with_estimates:
            error = abs(task.actual_minutes - task.estimated_minutes) / task.estimated_minutes
            total_error += error
        estimation_accuracy = (1 - (total_error / len(tasks_with_estimates))) * 100
    
    insights = {
        'productive_hours': productive_hours,
        'category_performance': category_performance,
        'estimation_accuracy': estimation_accuracy,
        'recommendations': generate_productivity_recommendations(productive_hours, category_performance)
    }
    
    return jsonify(insights)

def generate_productivity_recommendations(productive_hours, category_performance):
    """Generate personalized productivity recommendations"""
    recommendations = []
    
    # Find most productive hours
    if productive_hours:
        best_hours = sorted(productive_hours.items(), key=lambda x: x[1], reverse=True)[:3]
        recommendations.append({
            'type': 'optimal_timing',
            'title': 'Schedule Important Tasks During Your Peak Hours',
            'description': f'You\'re most productive at {", ".join([f"{h}:00" for h, _ in best_hours])}. Schedule your most important tasks during these times.',
            'priority': 'high'
        })
    
    # Category recommendations
    low_performing = [cat for cat in category_performance if cat['completion_rate'] < 50]
    if low_performing:
        recommendations.append({
            'type': 'category_focus',
            'title': 'Focus on Improving Completion Rates',
            'description': f'Consider breaking down tasks in {", ".join([cat["name"] for cat in low_performing])} into smaller, more manageable pieces.',
            'priority': 'medium'
        })
    
    return recommendations

@app.route('/api/work-hour-settings', methods=['POST'])
@login_required
def update_work_hour_settings():
    """Update user's work hour goals"""
    try:
        data = request.get_json()
        weekly_goal = float(data.get('weekly_goal', 32))
        monthly_goal = float(data.get('monthly_goal', 140))
        
        # Validate goals
        if weekly_goal < 1 or weekly_goal > 168:
            return jsonify({'success': False, 'message': 'Weekly goal must be between 1 and 168 hours'})
        if monthly_goal < 1 or monthly_goal > 744:
            return jsonify({'success': False, 'message': 'Monthly goal must be between 1 and 744 hours'})
        
        # Update user goals
        current_user.weekly_work_goal = weekly_goal
        current_user.monthly_work_goal = monthly_goal
        db.session.commit()
        
        return jsonify({'success': True})
        
    except Exception as e:
        app.logger.error(f"Error updating work hour settings: {str(e)}")
        return jsonify({'success': False, 'message': 'Failed to update work hour settings'})

@app.route('/api/work-hour-stats')
@login_required
def get_work_hour_stats():
    """Get work hour statistics for progress bars - tracks multiple categories"""
    try:
        from datetime import datetime, timedelta
        
        # Get the date from the request parameter, or use current date if not provided
        date_str = request.args.get('date')
        if date_str:
            end_date = datetime.strptime(date_str, '%Y-%m-%d').date()
        else:
            end_date = get_current_pacific_date()
        
        # Calculate date ranges
        seven_days_ago = end_date - timedelta(days=6)
        thirty_days_ago = end_date - timedelta(days=29)
        
        # Calculate work week (Monday to Sunday)
        # Find the Monday of the current week
        days_since_monday = end_date.weekday()  # Monday = 0, Sunday = 6
        work_week_start = end_date - timedelta(days=days_since_monday)
        work_week_end = end_date
        
        # Categories to track (Work, Consulting, Church, Personal)
        tracked_categories = ['Work', 'Consulting', 'Church', 'Personal']
        
        # Get all user categories
        user_categories = Category.query.filter_by(user_id=current_user.id).all()
        category_map = {cat.name: cat for cat in user_categories}
        
        # Count 15-minute blocks per category for all three ranges in one query.
        # The 30-day range contains both the 7-day range and the work week.
        tracked_ids = [category_map[name].id for name in tracked_categories if name in category_map]
        block_counts = {}
        if tracked_ids:
            rows = db.session.query(
                Task.category_id,
                func.count(case((DailyPlan.date >= seven_days_ago, 1))),
                func.count(TimeBlock.id),
                func.count(case((DailyPlan.date >= work_week_start, 1)))
            ).select_from(TimeBlock).join(DailyPlan).join(Task).filter(
                DailyPlan.user_id == current_user.id,
                DailyPlan.date.between(thirty_days_ago, end_date),
                Task.category_id.in_(tracked_ids)
            ).group_by(Task.category_id).all()
            block_counts = {row[0]: row[1:] for row in rows}
        
        # Initialize stats structure
        category_stats = {}
        
        for cat_name in tracked_categories:
            category = category_map.get(cat_name)
            if category:
                seven_day_blocks, thirty_day_blocks, work_week_blocks = block_counts.get(category.id, (0, 0, 0))
                category_stats[cat_name.lower()] = {
                    'name': cat_name,
                    'color': category.color,
                    'seven_day': round(seven_day_blocks * 15 / 60, 1),
                    'thirty_day': round(thirty_day_blocks * 15 / 60, 1),
                    'work_week': round(work_week_blocks * 15 / 60, 1)
                }
            else:
                category_stats[cat_name.lower()] = {
                    'name': cat_name,
                    'color': '#6c757d',
                    'seven_day': 0,
                    'thirty_day': 0,
                    'work_week': 0
                }
        
        # Add PTO hours to Work category for all three periods in one query
        seven_day_pto, thirty_day_pto, work_week_pto = (value or 0 for value in db.session.query(
            func.sum(case((DailyPlan.date >= seven_days_ago, DailyPlan.pto_hours))),
            func.sum(DailyPlan.pto_hours),
            func.sum(case((DailyPlan.date >= work_week_start, DailyPlan.pto_hours)))
        ).filter(
            DailyPlan.user_id == current_user.id,
            DailyPlan.date.between(thirty_days_ago, end_date)
        ).one())
        
        # Add PTO to work hours
        if 'work' in category_stats:
            category_stats['work']['seven_day'] = round(category_stats['work']['seven_day'] + seven_day_pto, 1)
            category_stats['work']['thirty_day'] = round(category_stats['work']['thirty_day'] + thirty_day_pto, 1)
            category_stats['work']['work_week'] = round(category_stats['work']['work_week'] + work_week_pto, 1)
        
        # For backward compatibility, also include the old format
        work_stats = category_stats.get('work', {})
        
        return jsonify({
            'success': True,
            'seven_day_work': work_stats.get('seven_day', 0),
            'thirty_day_work': work_stats.get('thirty_day', 0),
            'weekly_goal': current_user.weekly_work_goal or 32,
            'monthly_goal': current_user.monthly_work_goal or 140,
            'category_stats': category_stats,
            'work_week_start': work_week_start.strftime('%Y-%m-%d'),
            'work_week_end': work_week_end.strftime('%Y-%m-%d')
        })
        
    except Exception as e:
        app.logger.error(f"Error getting work hour stats: {str(e)}")
        return jsonify({'success': False, 'message': 'Failed to get work hour statistics'})

@app.route('/admin-dashboard')
@login_required
def admin_dashboard():
    # Security check: ensure only admins can access
    if not current_user.is_admin:
        flash('You do not have permission to access the admin dashboard.', 'danger')
        return redirect(url_for('index'))
    return render_template('admin_dashboard.html')

import schema_migrations
with app.app_context():
    schema_migrations.run(db, NOTES_MAX_LENGTH)

if __name__ == '__main__':
    with app.app_context():
        print("✅ Database ready")
    app.run(debug=False)

@app.route('/analytics')
@login_required
def analytics():
    """Analytics dashboard page"""
    # Get all roles for the analytics page
    all_roles = Role.query.filter_by(user_id=current_user.id).all()
    
    return render_template('analytics.html', all_roles=all_roles)
