import os
from pathlib import Path

_env_path = Path(__file__).parent / '.env'
if _env_path.exists():
    from dotenv import load_dotenv
    load_dotenv(_env_path)

import uuid
import hashlib
import time
import json
import re
from datetime import datetime, timedelta
from functools import wraps

from flask import (Flask, render_template, request, redirect, url_for,
                   session, jsonify, send_from_directory)
from werkzeug.utils import secure_filename

from core.db import (query_db, execute_db, execute_db_transaction,
                     logger, USE_PG, get_db, put_db)
from core import ai as ai_module
from core import notify as notify_module
from core import config as app_config

app = Flask(__name__)
app.jinja_env.variable_start_string = '[['
app.jinja_env.variable_end_string = ']]'
app.secret_key = os.environ.get('SECRET_KEY', 'diet-tracker-secret-key-2024')

UPLOAD_FOLDER = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'static', 'uploads')
os.makedirs(UPLOAD_FOLDER, exist_ok=True)
app.config['UPLOAD_FOLDER'] = UPLOAD_FOLDER
app.config['MAX_CONTENT_LENGTH'] = 16 * 1024 * 1024

ALLOWED_EXTENSIONS = {'jpg', 'jpeg', 'png', 'gif', 'webp'}

LOGIN_RATE_LIMIT = {}
LOGIN_RATE_LOCK = __import__('threading').Lock()


import time as _time_mod

_api_req_start = {}

@app.before_request
def _log_api_before():
    if request.path.startswith('/api/'):
        _api_req_start[request._get_current_object()] = _time_mod.time()
        if request.is_json:
            try:
                body = request.get_json(silent=True) or {}
                safe_body = {k: v for k, v in body.items() if k not in ('password', 'password_hash', 'security_answer', 'api_key', 'token')}
                logger.info(f'API >> {request.method} {request.path} params={dict(request.args)} body={safe_body}')
            except Exception:
                logger.info(f'API >> {request.method} {request.path} params={dict(request.args)}')
        else:
            logger.info(f'API >> {request.method} {request.path} params={dict(request.args)}')

@app.after_request
def _log_api_after(response):
    if request.path.startswith('/api/'):
        start = _api_req_start.pop(request._get_current_object(), None)
        duration = f'{(_time_mod.time() - start):.2f}s' if start else '?'
        if response.content_type and 'json' in response.content_type:
            try:
                resp_data = response.get_json(silent=True)
                if isinstance(resp_data, dict):
                    safe_resp = {k: v for k, v in resp_data.items() if k not in ('password_hash', 'security_answer', 'token')}
                    logger.info(f'API << {request.method} {request.path} {response.status_code} {duration} resp={safe_resp}')
                else:
                    logger.info(f'API << {request.method} {request.path} {response.status_code} {duration} items={len(resp_data) if resp_data else 0}')
            except Exception:
                logger.info(f'API << {request.method} {request.path} {response.status_code} {duration}')
        else:
            logger.info(f'API << {request.method} {request.path} {response.status_code} {duration}')
    return response
def _hash_password(password):
    import hashlib
    import secrets
    salt = secrets.token_hex(16)
    hashed = hashlib.pbkdf2_hmac('sha256', password.encode('utf-8'), salt.encode('utf-8'), 100000)
    return f'{salt}:{hashed.hex()}'


def _verify_password(password, stored_hash):
    if ':' in stored_hash:
        salt, hashed = stored_hash.split(':', 1)
        check = hashlib.pbkdf2_hmac('sha256', password.encode('utf-8'), salt.encode('utf-8'), 100000)
        return check.hex() == hashed
    legacy = hashlib.sha256(password.encode('utf-8')).hexdigest()
    return legacy == stored_hash


def _current_username():
    return session.get('admin_user', '')


def _is_admin():
    return bool(session.get('is_admin', False))


def admin_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if not _is_admin():
            return jsonify({'ok': False, 'error': '未授权'}), 401
        return f(*args, **kwargs)
    return decorated


def _check_login_rate(ip):
    now = time.time()
    with LOGIN_RATE_LOCK:
        if ip in LOGIN_RATE_LIMIT:
            attempts, first_time = LOGIN_RATE_LIMIT[ip]
            if now - first_time > 300:
                LOGIN_RATE_LIMIT[ip] = (1, now)
                return True
            if attempts >= 10:
                return False
            LOGIN_RATE_LIMIT[ip] = (attempts + 1, first_time)
        else:
            LOGIN_RATE_LIMIT[ip] = (1, now)
    return True


def allowed_file(filename):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in ALLOWED_EXTENSIONS


def _delete_image_file(filename):
    if not filename:
        return
    filepath = os.path.join(UPLOAD_FOLDER, filename)
    try:
        if os.path.exists(filepath):
            os.remove(filepath)
    except Exception:
        pass


def _delete_record_images(record_id):
    imgs = query_db('SELECT filename FROM images WHERE record_id = ?', (record_id,))
    for img in (imgs or []):
        _delete_image_file(img['filename'])


def _delete_member_images(member_id):
    records = query_db('SELECT id FROM records WHERE member_id = ?', (member_id,))
    for r in (records or []):
        _delete_record_images(r['id'])


# ──── Routes ────

@app.route('/')
def index():
    date = request.args.get('date', datetime.now().strftime('%Y-%m-%d'))
    members = query_db('SELECT * FROM members ORDER BY sort_order, id')
    custom_meals = query_db('SELECT id, date, meal_key FROM custom_meals WHERE date != ?', ('__default__',))
    records = query_db('SELECT * FROM records WHERE date = ?', (date,))
    images = query_db('SELECT * FROM images WHERE record_id IN (SELECT id FROM records WHERE date = ?)', (date,))
    img_map = {}
    for img in (images or []):
        img_map.setdefault(img['record_id'], []).append(img)
    result = []
    for r in (records or []):
        result.append({**r, 'images': img_map.get(r['id'], [])})
    return render_template('index.html', date=date, members=members,
                           custom_meals=custom_meals, records=result)


@app.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        ip = request.remote_addr
        if not _check_login_rate(ip):
            return render_template('login.html', error='登录尝试过多，请5分钟后再试')
        username = request.form.get('username', '')
        password = request.form.get('password', '')
        admin = query_db('SELECT * FROM admins WHERE username = ?', (username,), one=True)
        if admin and _verify_password(password, admin['password_hash']):
            session['is_admin'] = True
            session['admin_user'] = username
            LOGIN_RATE_LIMIT.pop(ip, None)
            return redirect(url_for('index'))
        return render_template('login.html', error='用户名或密码错误')
    return render_template('login.html')


@app.route('/logout')
def logout():
    session.pop('is_admin', None)
    session.pop('admin_user', None)
    return redirect(url_for('index'))


@app.route('/api/members', methods=['GET'])
def get_members():
    members = query_db('SELECT * FROM members ORDER BY sort_order, id')
    return jsonify(members or [])


@app.route('/api/members', methods=['POST'])
@admin_required
def add_member():
    data = request.get_json() or {}
    name = data.get('name', '').strip()
    color = data.get('color', '').strip()
    if not name:
        return jsonify({'ok': False, 'error': '名称不能为空'}), 400
    notify_token = data.get('notify_token', '').strip()
    try:
        execute_db('INSERT INTO members (name, color, notify_token) VALUES (?, ?, ?)', (name, color, notify_token))
        return jsonify({'ok': True})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 400


@app.route('/api/members/<int:mid>', methods=['POST'])
@admin_required
def update_member(mid):
    data = request.get_json() or {}
    name = data.get('name', '').strip()
    color = data.get('color', '').strip()
    sort_order = data.get('sort_order')
    if not name:
        return jsonify({'ok': False, 'error': '名称不能为空'}), 400
    notify_token = data.get('notify_token', '').strip()
    try:
        if sort_order is not None:
            execute_db('UPDATE members SET name=?, color=?, sort_order=?, notify_token=? WHERE id=?', (name, color, sort_order, notify_token, mid))
        else:
            execute_db('UPDATE members SET name=?, color=?, notify_token=? WHERE id=?', (name, color, notify_token, mid))
        return jsonify({'ok': True})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 400


@app.route('/api/members/<int:mid>', methods=['DELETE'])
@admin_required
def delete_member(mid):
    _delete_member_images(mid)
    execute_db('DELETE FROM members WHERE id = ?', (mid,))
    return jsonify({'ok': True})


@app.route('/api/custom-meals', methods=['GET'])
def get_custom_meals():
    date = request.args.get('date', '')
    if date:
        rows = query_db('SELECT id, date, meal_key FROM custom_meals WHERE (date = ? OR date = ?) AND date != ? ORDER BY id', (date, '__default__', '__default__'))
    else:
        rows = query_db('SELECT id, date, meal_key FROM custom_meals WHERE date != ? ORDER BY id', ('__default__',))
    return jsonify(rows or [])


@app.route('/api/custom-meals', methods=['POST'])
def add_custom_meal():
    data = request.get_json() or {}
    date = data.get('date', '').strip()
    meal_key = data.get('meal_key', '').strip()
    if not meal_key:
        return jsonify({'ok': False, 'error': '餐次名称不能为空'}), 400
    try:
        execute_db('INSERT INTO custom_meals (date, meal_key) VALUES (?, ?)', (date, meal_key))
        return jsonify({'ok': True})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 400


@app.route('/api/custom-meals/<int:cmid>', methods=['DELETE'])
def delete_custom_meal(cmid):
    meal = query_db('SELECT id, date, meal_key FROM custom_meals WHERE id = ?', (cmid,), one=True)
    if meal:
        records = query_db('SELECT id FROM records WHERE date = ? AND meal_key = ?', (meal['date'], meal['meal_key']))
        for r in (records or []):
            _delete_record_images(r['id'])
    execute_db('DELETE FROM custom_meals WHERE id = ?', (cmid,))
    return jsonify({'ok': True})


@app.route('/api/custom-meals/<int:cmid>', methods=['POST'])
def update_custom_meal(cmid):
    data = request.get_json() or {}
    meal_key = data.get('meal_key', '').strip()
    if not meal_key:
        return jsonify({'ok': False, 'error': '餐次名称不能为空'}), 400
    try:
        old = query_db('SELECT date, meal_key FROM custom_meals WHERE id = ?', (cmid,), one=True)
        if old and old['meal_key'] != meal_key:
            execute_db('UPDATE records SET meal_key = ? WHERE date = ? AND meal_key = ?',
                       (meal_key, old['date'], old['meal_key']))
        execute_db('UPDATE custom_meals SET meal_key = ? WHERE id = ?', (meal_key, cmid))
        return jsonify({'ok': True})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 400


@app.route('/api/records', methods=['GET'])
def get_records():
    date = request.args.get('date', '')
    member_id = request.args.get('member_id', '')
    conditions = []
    params = []
    if date:
        conditions.append('date = ?')
        params.append(date)
    if member_id:
        conditions.append('member_id = ?')
        params.append(member_id)
    where = ' AND '.join(conditions) if conditions else '1=1'
    rows = query_db(f'SELECT * FROM records WHERE {where} ORDER BY date DESC', params)
    if not rows:
        return jsonify([])
    record_ids = [r['id'] for r in rows]
    placeholders = ','.join(['?'] * len(record_ids))
    all_images = query_db(f'SELECT * FROM images WHERE record_id IN ({placeholders})', record_ids)
    img_map = {}
    for img in (all_images or []):
        img_map.setdefault(img['record_id'], []).append(img)
    result = []
    for r in rows:
        result.append({**r, 'images': img_map.get(r['id'], [])})
    return jsonify(result)


@app.route('/api/records', methods=['POST'])
def save_record():
    data = request.get_json() or {}
    date = data.get('date', '').strip()
    meal_key = data.get('meal_key', '').strip()
    content = data.get('content', '').strip()
    calories = data.get('calories', 0)
    original_calories = data.get('original_calories', 0)
    people_count = data.get('people_count', 1)
    member_id = data.get('member_id')
    if not date or not meal_key or not member_id:
        return jsonify({'ok': False, 'error': '参数不完整'}), 400
    try:
        existing = query_db('SELECT id FROM records WHERE date = ? AND meal_key = ? AND member_id = ?',
                            (date, meal_key, member_id), one=True)
        if existing:
            execute_db('UPDATE records SET content = ?, calories = ?, original_calories = ?, people_count = ? WHERE id = ?',
                       (content, calories, original_calories, people_count, existing['id']))
            return jsonify({'ok': True, 'id': existing['id']})
        else:
            rid = execute_db('INSERT INTO records (date, meal_key, member_id, content, calories, original_calories, people_count) VALUES (?, ?, ?, ?, ?, ?, ?)',
                             (date, meal_key, member_id, content, calories, original_calories, people_count))
            return jsonify({'ok': True, 'id': rid})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 400


@app.route('/api/records/<int:rid>', methods=['DELETE'])
def delete_record(rid):
    _delete_record_images(rid)
    execute_db('DELETE FROM records WHERE id = ?', (rid,))
    return jsonify({'ok': True})


@app.route('/api/images', methods=['POST'])
def upload_image():
    if 'file' not in request.files:
        return jsonify({'ok': False, 'error': '没有文件'}), 400
    file = request.files['file']
    if file.filename == '':
        return jsonify({'ok': False, 'error': '没有选择文件'}), 400
    if not allowed_file(file.filename):
        return jsonify({'ok': False, 'error': '不支持的文件类型，仅允许 jpg/jpeg/png/gif/webp'}), 400
    record_id = request.form.get('record_id')
    if not record_id:
        return jsonify({'ok': False, 'error': '缺少 record_id'}), 400
    ext = file.filename.rsplit('.', 1)[1].lower()
    filename = f'{uuid.uuid4().hex}.{ext}'
    filepath = os.path.join(app.config['UPLOAD_FOLDER'], filename)
    file.save(filepath)
    try:
        rid = execute_db('INSERT INTO images (record_id, filename) VALUES (?, ?)', (record_id, filename))
        return jsonify({'ok': True, 'id': rid, 'filename': filename})
    except Exception as e:
        if os.path.exists(filepath):
            os.remove(filepath)
        return jsonify({'ok': False, 'error': str(e)}), 400


@app.route('/api/images/<int:imgid>', methods=['DELETE'])
def delete_image(imgid):
    img = query_db('SELECT filename FROM images WHERE id = ?', (imgid,), one=True)
    if img:
        _delete_image_file(img['filename'])
    execute_db('DELETE FROM images WHERE id = ?', (imgid,))
    return jsonify({'ok': True})


@app.route('/api/exercises', methods=['GET'])
def get_exercises():
    date = request.args.get('date', '')
    start = request.args.get('start', '')
    end = request.args.get('end', '')
    member_id = request.args.get('member_id', '')
    conditions = []
    params = []
    if date:
        conditions.append('date = ?')
        params.append(date)
    if start:
        conditions.append('date >= ?')
        params.append(start)
    if end:
        conditions.append('date <= ?')
        params.append(end)
    if member_id:
        conditions.append('member_id = ?')
        params.append(member_id)
    where = ' AND '.join(conditions) if conditions else '1=1'
    rows = query_db(f'SELECT * FROM exercises WHERE {where} ORDER BY date DESC', params)
    return jsonify(rows or [])


@app.route('/api/exercises', methods=['POST'])
def save_exercise():
    data = request.get_json() or {}
    date = data.get('date', '').strip()
    content = data.get('content', '').strip()
    calories_burned = data.get('calories_burned', 0)
    member_id = data.get('member_id')
    if not date or not member_id:
        return jsonify({'ok': False, 'error': '参数不完整'}), 400
    try:
        eid = execute_db('INSERT INTO exercises (date, member_id, content, calories_burned) VALUES (?, ?, ?, ?)',
                         (date, member_id, content, calories_burned))
        return jsonify({'ok': True, 'id': eid})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 400


@app.route('/api/exercises/<int:eid>', methods=['DELETE'])
def delete_exercise(eid):
    execute_db('DELETE FROM exercises WHERE id = ?', (eid,))
    return jsonify({'ok': True})


@app.route('/api/exercises/<int:eid>', methods=['POST'])
def update_exercise(eid):
    data = request.get_json() or {}
    content = data.get('content', '').strip()
    calories_burned = data.get('calories_burned', 0)
    try:
        execute_db('UPDATE exercises SET content = ?, calories_burned = ? WHERE id = ?', (content, calories_burned, eid))
        return jsonify({'ok': True})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 400


@app.route('/api/ai/recognize', methods=['POST'])
def ai_recognize():
    data = request.get_json() or {}
    record_id = data.get('record_id')
    if not record_id:
        return jsonify({'ok': False, 'error': '缺少 record_id'}), 400
    return ai_module.stream_recognize_food_image(record_id, app.config['UPLOAD_FOLDER'])


@app.route('/api/ai/recognize-text', methods=['POST'])
def ai_recognize_text():
    data = request.get_json() or {}
    content = data.get('content', '').strip()
    record_id = data.get('record_id')
    if not content:
        return jsonify({'ok': False, 'error': '内容不能为空'}), 400
    return ai_module.stream_recognize_food_text(content, record_id)


@app.route('/api/ai/recognize-exercise', methods=['POST'])
def ai_recognize_exercise():
    data = request.get_json() or {}
    content = data.get('content', '').strip()
    exercise_id = data.get('exercise_id')
    if not content:
        return jsonify({'ok': False, 'error': '内容不能为空'}), 400
    return ai_module.stream_recognize_exercise(content, exercise_id)


@app.route('/api/ai/recognize-content', methods=['POST'])
def ai_recognize_content():
    data = request.get_json() or {}
    record_id = data.get('record_id')
    if not record_id:
        return jsonify({'ok': False, 'error': '缺少 record_id'}), 400
    return ai_module.stream_recognize_food_content(record_id, app.config['UPLOAD_FOLDER'])


@app.route('/api/ai/config', methods=['GET'])
def get_ai_config():
    return jsonify({
        'provider': ai_module.AI_PROVIDER,
        'model': ai_module.AI_MODEL,
        'available_providers': {k: list(v['models'].keys()) for k, v in app_config.AI_PROVIDERS.items()},
    })


@app.route('/api/ai/config', methods=['POST'])
def set_ai_config():
    global ai_module
    data = request.get_json() or {}
    provider = data.get('provider', '').strip()
    model = data.get('model', '').strip()
    if provider and provider in app_config.AI_PROVIDERS:
        ai_module.AI_PROVIDER = provider
        _provider_cfg = app_config.AI_PROVIDERS[provider]
        ai_module.AI_API_KEY = os.environ.get('AI_API_KEY', '') or _provider_cfg.get('api_key', '')
        ai_module.AI_BASE_URL = os.environ.get('AI_BASE_URL', '') or _provider_cfg.get('base_url', '')
    if model:
        ai_module.AI_MODEL = model
    return jsonify({'ok': True})


@app.route('/api/calories-daily', methods=['GET'])
def calories_daily():
    start_date = request.args.get('start', '') or request.args.get('start_date', '')
    end_date = request.args.get('end', '') or request.args.get('end_date', '')
    member_id = request.args.get('member_id', '')
    conditions = []
    params = []
    if start_date:
        conditions.append('r.date >= ?')
        params.append(start_date)
    if end_date:
        conditions.append('r.date <= ?')
        params.append(end_date)
    if member_id:
        conditions.append('r.member_id = ?')
        params.append(member_id)
    where = ' AND '.join(conditions) if conditions else '1=1'
    rows = query_db(f'''
        SELECT r.date, r.member_id, m.name, m.color, m.sort_order,
               SUM(r.calories) as total_calories
        FROM records r
        JOIN members m ON r.member_id = m.id
        WHERE {where}
        GROUP BY r.date, r.member_id
        ORDER BY r.date, m.sort_order
    ''', params)

    exercise_conditions = []
    exercise_params = []
    if start_date:
        exercise_conditions.append('e.date >= ?')
        exercise_params.append(start_date)
    if end_date:
        exercise_conditions.append('e.date <= ?')
        exercise_params.append(end_date)
    if member_id:
        exercise_conditions.append('e.member_id = ?')
        exercise_params.append(member_id)
    exercise_where = ' AND '.join(exercise_conditions) if exercise_conditions else '1=1'
    exercises = query_db(f'''
        SELECT e.date, e.member_id, SUM(e.calories_burned) as total_burned
        FROM exercises e
        WHERE {exercise_where}
        GROUP BY e.date, e.member_id
    ''', exercise_params)

    burned_map = {}
    for e in (exercises or []):
        burned_map[(e['date'], e['member_id'])] = e['total_burned']

    result = []
    for r in (rows or []):
        burned = burned_map.get((r['date'], r['member_id']), 0)
        result.append({**r, 'total_burned': burned, 'net_calories': r['total_calories'] - burned})
    return jsonify(result)


@app.route('/api/stats', methods=['GET'])
def get_stats():
    member_id = request.args.get('member_id', '')
    days = int(request.args.get('days', 30))
    end_date = datetime.now().strftime('%Y-%m-%d')
    start_date = (datetime.now() - timedelta(days=days)).strftime('%Y-%m-%d')

    conditions = ['r.date >= ?', 'r.date <= ?']
    params = [start_date, end_date]
    if member_id:
        conditions.append('r.member_id = ?')
        params.append(member_id)
    where = ' AND '.join(conditions)

    rows = query_db(f'''
        SELECT r.date, SUM(r.calories) as total_calories
        FROM records r
        WHERE {where}
        GROUP BY r.date
        ORDER BY r.date
    ''', params)

    exercise_conditions = ['e.date >= ?', 'e.date <= ?']
    exercise_params = [start_date, end_date]
    if member_id:
        exercise_conditions.append('e.member_id = ?')
        exercise_params.append(member_id)
    exercise_where = ' AND '.join(exercise_conditions)

    exercises = query_db(f'''
        SELECT e.date, SUM(e.calories_burned) as total_burned
        FROM exercises e
        WHERE {exercise_where}
        GROUP BY e.date
    ''', exercise_params)

    burned_map = {}
    for e in (exercises or []):
        burned_map[e['date']] = e['total_burned']

    result = []
    for r in (rows or []):
        burned = burned_map.get(r['date'], 0)
        result.append({'date': r['date'], 'total_calories': r['total_calories'], 'total_burned': burned})
    return jsonify(result)


@app.route('/api/admin/status', methods=['GET'])
def admin_status():
    return jsonify({'is_admin': _is_admin(), 'username': _current_username()})



@app.route('/api/admin/login', methods=['POST'])
def admin_login():
    data = request.get_json() or {}
    username = data.get('username', '').strip()
    password = data.get('password', '')
    if not username or not password:
        return jsonify({'ok': False, 'error': '用户名和密码不能为空'}), 400
    ip = request.remote_addr
    if not _check_login_rate(ip):
        return jsonify({'ok': False, 'error': '登录尝试过多，请5分钟后再试'}), 429
    admin = query_db('SELECT * FROM admins WHERE username = ?', (username,), one=True)
    if not admin or not _verify_password(password, admin['password_hash']):
        return jsonify({'ok': False, 'error': '用户名或密码错误'}), 401
    session['is_admin'] = True
    session['admin_user'] = username
    LOGIN_RATE_LIMIT.pop(ip, None)
    return jsonify({'ok': True, 'username': username})


@app.route('/api/admin/logout', methods=['POST'])
def admin_logout():
    session.pop('is_admin', None)
    session.pop('admin_user', None)
    return jsonify({'ok': True})

@app.route('/api/admin/check_exists', methods=['GET'])
def admin_check_exists():
    admin_count = query_db('SELECT COUNT(*) as cnt FROM admins', one=True)
    return jsonify({'exists': admin_count and admin_count['cnt'] > 0})

@app.route('/api/admin/change-password', methods=['POST'])
@admin_required
def change_password():
    data = request.get_json() or {}
    old_password = data.get('old_password', '')
    new_password = data.get('new_password', '')
    if not old_password or not new_password:
        return jsonify({'ok': False, 'error': '参数不完整'}), 400
    admin = query_db('SELECT * FROM admins WHERE username = ?', (_current_username(),), one=True)
    if not admin or not _verify_password(old_password, admin['password_hash']):
        return jsonify({'ok': False, 'error': '旧密码错误'}), 400
    new_hash = _hash_password(new_password)
    execute_db('UPDATE admins SET password_hash = ? WHERE id = ?', (new_hash, admin['id']))
    return jsonify({'ok': True})


@app.route('/api/admin/reset_password', methods=['POST'])
def reset_password():
    data = request.get_json() or {}
    username = data.get('username', '').strip()
    security_answer = data.get('security_answer', '').strip()
    new_password = data.get('new_password', '').strip()
    if not username or not new_password:
        return jsonify({'ok': False, 'error': '参数不完整'}), 400
    admin = query_db('SELECT * FROM admins WHERE username = ?', (username,), one=True)
    if not admin:
        return jsonify({'ok': False, 'error': '用户不存在'}), 404
    if admin.get('security_answer') and admin['security_answer'] != security_answer:
        return jsonify({'ok': False, 'error': '安全问题答案错误'}), 400
    new_hash = _hash_password(new_password)
    execute_db('UPDATE admins SET password_hash = ? WHERE id = ?', (new_hash, admin['id']))
    return jsonify({'ok': True})


@app.route('/api/admin/get_security_question', methods=['POST'])
def get_security_question():
    data = request.get_json() or {}
    username = data.get('username', '').strip()
    if not username:
        return jsonify({'ok': False, 'error': '用户名不能为空'}), 400
    admin = query_db('SELECT security_question FROM admins WHERE username = ?', (username,), one=True)
    if not admin:
        return jsonify({'ok': False, 'error': '用户不存在'}), 404
    return jsonify({'ok': True, 'security_question': admin.get('security_question', '')})


@app.route('/api/admin/setup', methods=['POST'])
def setup_admin():
    admin_count = query_db('SELECT COUNT(*) as cnt FROM admins', one=True)
    if admin_count and admin_count['cnt'] > 0:
        return jsonify({'ok': False, 'error': '管理员已存在'}), 400
    data = request.get_json() or {}
    username = data.get('username', '').strip()
    password = data.get('password', '').strip()
    security_question = data.get('security_question', '').strip()
    security_answer = data.get('security_answer', '').strip()
    if not username or not password:
        return jsonify({'ok': False, 'error': '用户名和密码不能为空'}), 400
    password_hash = _hash_password(password)
    try:
        execute_db('INSERT INTO admins (username, password_hash, security_question, security_answer) VALUES (?, ?, ?, ?)',
                   (username, password_hash, security_question, security_answer))
        session['is_admin'] = True
        session['admin_user'] = username
        return jsonify({'ok': True, 'username': username})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 400


@app.route('/api/export', methods=['GET'])
@admin_required
def export_data():
    data = {
        'members': query_db('SELECT * FROM members ORDER BY id') or [],
        'custom_meals': query_db('SELECT * FROM custom_meals ORDER BY id') or [],
        'records': query_db('SELECT * FROM records ORDER BY id') or [],
        'images': query_db('SELECT * FROM images ORDER BY id') or [],
        'exercises': query_db('SELECT * FROM exercises ORDER BY id') or [],
        'admins': query_db('SELECT id, username, security_question, security_answer FROM admins ORDER BY id') or [],
    }
    return jsonify(data)


@app.route('/api/import', methods=['POST'])
@admin_required
def import_data():
    data = request.get_json() or {}
    if not data:
        return jsonify({'ok': False, 'error': '无数据'}), 400

    sql_list = []

    for m in (data.get('members') or []):
        sql_list.append(('INSERT OR IGNORE INTO members (id, name, sort_order, color) VALUES (?, ?, ?, ?)',
                         (m.get('id'), m.get('name'), m.get('sort_order', 0), m.get('color', ''))))

    for cm in (data.get('custom_meals') or []):
        sql_list.append(('INSERT OR IGNORE INTO custom_meals (id, date, meal_key) VALUES (?, ?, ?)',
                         (cm.get('id'), cm.get('date'), cm.get('meal_key'))))

    for r in (data.get('records') or []):
        sql_list.append(('INSERT OR IGNORE INTO records (id, date, meal_key, member_id, content, calories) VALUES (?, ?, ?, ?, ?, ?)',
                         (r.get('id'), r.get('date'), r.get('meal_key'), r.get('member_id'), r.get('content', ''), r.get('calories', 0))))

    for i in (data.get('images') or []):
        sql_list.append(('INSERT OR IGNORE INTO images (id, record_id, filename) VALUES (?, ?, ?)',
                         (i.get('id'), i.get('record_id'), i.get('filename'))))

    for e in (data.get('exercises') or []):
        sql_list.append(('INSERT OR IGNORE INTO exercises (id, date, member_id, content, calories_burned) VALUES (?, ?, ?, ?, ?)',
                         (e.get('id'), e.get('date'), e.get('member_id'), e.get('content', ''), e.get('calories_burned', 0))))

    for a in (data.get('admins') or []):
        sql_list.append(('INSERT OR IGNORE INTO admins (id, username, security_question, security_answer) VALUES (?, ?, ?, ?)',
                         (a.get('id'), a.get('username'), a.get('security_question', ''), a.get('security_answer', ''))))

    try:
        execute_db_transaction(sql_list)
        return jsonify({'ok': True})
    except Exception as e:
        logger.error(f'Import failed: {e}')
        return jsonify({'ok': False, 'error': str(e)}), 500


@app.route('/api/default-meals', methods=['GET'])
def get_default_meals():
    rows = query_db('SELECT id, meal_key FROM custom_meals WHERE date = ?', ('__default__',))
    return jsonify(rows or [])


@app.route('/api/reminders', methods=['GET'])
def get_reminders():
    rows = query_db('SELECT * FROM reminder_settings ORDER BY id')
    return jsonify(rows or [])


@app.route('/api/reminders', methods=['POST'])
def save_reminder():
    data = request.get_json() or {}
    meal_key = data.get('meal_key', '').strip()
    remind_time = data.get('remind_time', 9)
    enabled = data.get('enabled', 0)
    if not meal_key:
        return jsonify({'ok': False, 'error': '餐次名称不能为空'}), 400
    try:
        existing = query_db('SELECT id FROM reminder_settings WHERE meal_key = ?', (meal_key,), one=True)
        if existing:
            execute_db('UPDATE reminder_settings SET remind_time = ?, enabled = ? WHERE id = ?',
                       (remind_time, enabled, existing['id']))
        else:
            execute_db('INSERT INTO reminder_settings (meal_key, remind_time, enabled) VALUES (?, ?, ?)',
                       (meal_key, remind_time, enabled))
        return jsonify({'ok': True})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 400


@app.route('/api/reminders/<int:rid>', methods=['DELETE'])
def delete_reminder(rid):
    execute_db('DELETE FROM reminder_settings WHERE id = ?', (rid,))
    return jsonify({'ok': True})


@app.route('/api/reminders/test', methods=['POST'])
def test_reminder():
    data = request.get_json() or {}
    member_id = data.get('member_id')
    title = '[测试] 饮食记录提醒'
    content = '这是一条测试通知，如果你收到了说明推送配置正确！'
    if member_id:
        member = query_db('SELECT * FROM members WHERE id = ?', (member_id,), one=True)
        if not member:
            return jsonify({'ok': False, 'error': '成员不存在'}), 404
        notify_token = (member.get('notify_token') or '').strip()
        if not notify_token:
            return jsonify({'ok': False, 'error': f'{member["name"]} 未填写推送令牌'}), 400
        success = notify_module.send_notification_to_user(title, content, notify_token)
        if success:
            return jsonify({'ok': True, 'msg': f'已向 {member["name"]} 发送测试通知'})
        return jsonify({'ok': False, 'error': f'向 {member["name"]} 发送失败，请检查推送令牌'}), 400
    success = notify_module.send_notification(title, content)
    if success:
        return jsonify({'ok': True, 'msg': '群组通知发送成功'})
    return jsonify({'ok': False, 'error': '通知发送失败，请检查推送配置'}), 400


@app.route('/api/reminders/status', methods=['GET'])
def reminder_status():
    return jsonify({
        'configured': notify_module.is_notify_configured(),
        'provider': notify_module.NOTIFY_PROVIDER,
    })


_reminder_sent_cache = {}
_reminder_cache_lock = __import__('threading').Lock()


def _reminder_check_job():
    from datetime import datetime
    today = datetime.now().strftime('%Y-%m-%d')
    cache_key = today

    with _reminder_cache_lock:
        already_sent = set(_reminder_sent_cache.get(cache_key, set()))

    sent_meals = notify_module.check_reminders(skip_meals=already_sent)

    with _reminder_cache_lock:
        for meal in sent_meals:
            _reminder_sent_cache.setdefault(cache_key, set()).add(meal)
        old_keys = [k for k in _reminder_sent_cache if k != cache_key]
        for k in old_keys:
            del _reminder_sent_cache[k]


def _start_reminder_scheduler():
    import threading
    from datetime import datetime

    def _get_next_check_seconds():
        now = datetime.now()
        now_min = now.hour * 60 + now.minute
        today = now.strftime('%Y-%m-%d')
        settings = query_db('SELECT meal_key, remind_time FROM reminder_settings WHERE enabled = 1')
        if not settings:
            return 3600

        with _reminder_cache_lock:
            already_sent = set(_reminder_sent_cache.get(today, set()))

        future_times = []
        for s in settings:
            meal_key = s['meal_key']
            t = s['remind_time'] or 9
            try:
                t = int(t)
            except (ValueError, TypeError):
                t = 9
            if meal_key in already_sent:
                continue
            ct = t * 60 + 1
            if now_min < ct:
                future_times.append(ct)

        if future_times:
            future_times.sort()
            return (future_times[0] - now_min) * 60 - now.second

        all_times = []
        for s in settings:
            t = s['remind_time'] or 9
            try:
                t = int(t)
            except (ValueError, TypeError):
                t = 9
            all_times.append(t * 60 + 1)
        all_times.sort()
        return 86400 - now_min * 60 - now.second + all_times[0] * 60

    def run():
        import time
        while True:
            try:
                seconds = _get_next_check_seconds()
                if seconds > 60:
                    logger.info(f'Next reminder check in {seconds // 60} min')
                time.sleep(max(seconds, 1))
                _reminder_check_job()
                time.sleep(120)
            except Exception as e:
                logger.error(f'Reminder check error: {e}')
                time.sleep(600)

    t = threading.Thread(target=run, daemon=True)
    t.start()
    logger.info('Reminder scheduler started (checks at each remind time, once per meal per day)')


_start_reminder_scheduler()


@app.route('/api/health', methods=['GET'])
def health():
    return jsonify({'ok': True, 'app': 'diet-tracker', 'time': datetime.now().strftime('%Y-%m-%d %H:%M:%S')})


if __name__ == '__main__':
    debug = os.environ.get('FLASK_DEBUG', '0') == '1'
    app.run(debug=debug, host='0.0.0.0', port=int(os.environ.get('PORT', 5000)))
