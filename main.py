import os
import uuid
from flask import Flask, request, jsonify, send_from_directory
import sqlite3

app = Flask(__name__)
app.config['UPLOAD_FOLDER'] = os.path.join(app.static_folder, 'uploads')
os.makedirs(app.config['UPLOAD_FOLDER'], exist_ok=True)

DATABASE_URL = os.environ.get('DATABASE_URL')
USE_PG = bool(DATABASE_URL)

if USE_PG:
    import psycopg2
    import psycopg2.extras

    def get_db():
        conn = psycopg2.connect(DATABASE_URL)
        conn.autocommit = False
        return conn

    def init_db():
        conn = get_db()
        cur = conn.cursor()
        cur.execute('''
            CREATE TABLE IF NOT EXISTS members (
                id SERIAL PRIMARY KEY,
                name VARCHAR NOT NULL UNIQUE,
                sort_order INTEGER DEFAULT 0
            )
        ''')
        cur.execute('''
            CREATE TABLE IF NOT EXISTS custom_meals (
                id SERIAL PRIMARY KEY,
                date VARCHAR NOT NULL,
                meal_key VARCHAR NOT NULL,
                UNIQUE(date, meal_key)
            )
        ''')
        cur.execute('''
            CREATE TABLE IF NOT EXISTS records (
                id SERIAL PRIMARY KEY,
                date VARCHAR NOT NULL,
                meal_key VARCHAR NOT NULL,
                member_id INTEGER NOT NULL REFERENCES members(id) ON DELETE CASCADE,
                content TEXT DEFAULT '',
                UNIQUE(date, meal_key, member_id)
            )
        ''')
        cur.execute('''
            CREATE TABLE IF NOT EXISTS images (
                id SERIAL PRIMARY KEY,
                record_id INTEGER NOT NULL REFERENCES records(id) ON DELETE CASCADE,
                filename VARCHAR NOT NULL
            )
        ''')
        default_meals = [('早餐', 0), ('午餐', 1), ('晚餐', 2)]
        for name, order in default_meals:
            cur.execute(
                'INSERT INTO custom_meals (date, meal_key) VALUES (%s, %s) ON CONFLICT DO NOTHING',
                ('__default__', name)
            )
        conn.commit()
        cur.close()
        conn.close()

else:
    DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'diet.db')

    def get_db():
        conn = sqlite3.connect(DB_PATH)
        conn.row_factory = sqlite3.Row
        return conn

    def init_db():
        conn = get_db()
        conn.executescript('''
            CREATE TABLE IF NOT EXISTS members (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                sort_order INTEGER DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS custom_meals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                date TEXT NOT NULL,
                meal_key TEXT NOT NULL,
                UNIQUE(date, meal_key)
            );
            CREATE TABLE IF NOT EXISTS records (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                date TEXT NOT NULL,
                meal_key TEXT NOT NULL,
                member_id INTEGER NOT NULL,
                content TEXT DEFAULT '',
                FOREIGN KEY (member_id) REFERENCES members(id),
                UNIQUE(date, meal_key, member_id)
            );
            CREATE TABLE IF NOT EXISTS images (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                record_id INTEGER NOT NULL,
                filename TEXT NOT NULL,
                FOREIGN KEY (record_id) REFERENCES records(id) ON DELETE CASCADE
            );
        ''')
        conn.commit()
        conn.close()


init_db()


def query_db(sql, params=(), one=False):
    conn = get_db()
    if USE_PG:
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute(sql.replace('?', '%s'), params)
        if one:
            result = cur.fetchone()
        else:
            result = cur.fetchall()
        cur.close()
        conn.close()
        if result is None:
            return None
        if one:
            return dict(result)
        return [dict(r) for r in result]
    else:
        cur = conn.cursor()
        cur.execute(sql, params)
        if sql.strip().upper().startswith('SELECT'):
            rows = cur.fetchall()
            conn.close()
            if one:
                return dict(rows[0]) if rows else None
            return [dict(r) for r in rows]
        else:
            last_id = cur.lastrowid
            conn.commit()
            conn.close()
            return last_id


def execute_db(sql, params=()):
    conn = get_db()
    cur = conn.cursor()
    if USE_PG:
        cur.execute(sql.replace('?', '%s'), params)
        if 'RETURNING' in sql.upper():
            result = cur.fetchone()
            conn.commit()
            cur.close()
            conn.close()
            return result
        conn.commit()
        cur.close()
        conn.close()
        return None
    else:
        cur.execute(sql, params)
        last_id = cur.lastrowid
        conn.commit()
        cur.close()
        conn.close()
        return last_id


@app.route('/')
def index():
    return send_from_directory('templates', 'index.html')


@app.route('/api/members', methods=['GET'])
def get_members():
    rows = query_db('SELECT id, name, sort_order FROM members ORDER BY sort_order')
    return jsonify(rows)


@app.route('/api/members', methods=['POST'])
def add_member():
    data = request.get_json()
    name = data.get('name', '').strip()
    if not name:
        return jsonify({'error': '名字不能为空'}), 400
    try:
        if USE_PG:
            result = execute_db(
                'INSERT INTO members (name, sort_order) VALUES (%s, (SELECT COALESCE(MAX(sort_order),0)+1 FROM members)) RETURNING id, sort_order',
                (name,)
            )
            return jsonify({'id': result[0], 'name': name, 'sort_order': result[1]}), 201
        else:
            max_order = query_db('SELECT MAX(sort_order) as m FROM members', one=True)
            sort_order = (max_order['m'] or 0) + 1 if max_order and max_order['m'] is not None else 1
            mid = execute_db(
                'INSERT INTO members (name, sort_order) VALUES (?, ?)',
                (name, sort_order)
            )
            return jsonify({'id': mid, 'name': name, 'sort_order': sort_order}), 201
    except Exception:
        return jsonify({'error': '该成员已存在'}), 400


@app.route('/api/members/<int:member_id>', methods=['DELETE'])
def delete_member(member_id):
    execute_db('DELETE FROM members WHERE id = ?', (member_id,))
    return jsonify({'ok': True})


@app.route('/api/custom_meals', methods=['GET'])
def get_custom_meals():
    start = request.args.get('start', '')
    end = request.args.get('end', '')
    if USE_PG:
        sql = 'SELECT id, date, meal_key FROM custom_meals WHERE date != %s'
        params = ['__default__']
        if start:
            sql += ' AND date >= %s'
            params.append(start)
        if end:
            sql += ' AND date <= %s'
            params.append(end)
        sql += ' ORDER BY date, id'
    else:
        sql = 'SELECT id, date, meal_key FROM custom_meals WHERE 1=1'
        params = []
        if start:
            sql += ' AND date >= ?'
            params.append(start)
        if end:
            sql += ' AND date <= ?'
            params.append(end)
        sql += ' ORDER BY date, id'
    rows = query_db(sql, params)
    return jsonify(rows)


@app.route('/api/custom_meals', methods=['POST'])
def add_custom_meal():
    data = request.get_json()
    date = data.get('date', '').strip()
    meal_key = data.get('meal_key', '').strip()
    if not date or not meal_key:
        return jsonify({'error': '参数不完整'}), 400
    try:
        if USE_PG:
            result = execute_db(
                'INSERT INTO custom_meals (date, meal_key) VALUES (%s, %s) RETURNING id',
                (date, meal_key)
            )
            return jsonify({'id': result[0], 'date': date, 'meal_key': meal_key}), 201
        else:
            cm_id = execute_db(
                'INSERT INTO custom_meals (date, meal_key) VALUES (?, ?)',
                (date, meal_key)
            )
            return jsonify({'id': cm_id, 'date': date, 'meal_key': meal_key}), 201
    except Exception:
        return jsonify({'error': '该餐次当天已存在'}), 400


@app.route('/api/custom_meals/<int:cm_id>', methods=['DELETE'])
def delete_custom_meal(cm_id):
    row = query_db('SELECT date, meal_key FROM custom_meals WHERE id = ?', (cm_id,), one=True)
    if row:
        record_rows = query_db(
            'SELECT id FROM records WHERE date = ? AND meal_key = ?',
            (row['date'], row['meal_key'])
        )
        for r in record_rows:
            imgs = query_db('SELECT filename FROM images WHERE record_id = ?', (r['id'],))
            for img in imgs:
                filepath = os.path.join(app.config['UPLOAD_FOLDER'], img['filename'])
                if os.path.exists(filepath):
                    os.remove(filepath)
            execute_db('DELETE FROM images WHERE record_id = ?', (r['id'],))
        execute_db('DELETE FROM records WHERE date = ? AND meal_key = ?', (row['date'], row['meal_key']))
        execute_db('DELETE FROM custom_meals WHERE id = ?', (cm_id,))
    return jsonify({'ok': True})


@app.route('/api/records', methods=['GET'])
def get_records():
    start = request.args.get('start', '')
    end = request.args.get('end', '')
    keyword = request.args.get('keyword', '').strip()
    if USE_PG:
        sql = '''
            SELECT r.id, r.date, r.content, r.meal_key, r.member_id,
                   m.name as member_name
            FROM records r
            JOIN members m ON r.member_id = m.id
            WHERE 1=1
        '''
        params = []
        if start:
            sql += ' AND r.date >= %s'
            params.append(start)
        if end:
            sql += ' AND r.date <= %s'
            params.append(end)
        if keyword:
            sql += ' AND r.content LIKE %s'
            params.append(f'%{keyword}%')
        sql += ' ORDER BY r.date, r.meal_key, m.sort_order'
    else:
        sql = '''
            SELECT r.id, r.date, r.content, r.meal_key, r.member_id,
                   m.name as member_name
            FROM records r
            JOIN members m ON r.member_id = m.id
            WHERE 1=1
        '''
        params = []
        if start:
            sql += ' AND r.date >= ?'
            params.append(start)
        if end:
            sql += ' AND r.date <= ?'
            params.append(end)
        if keyword:
            sql += ' AND r.content LIKE ?'
            params.append(f'%{keyword}%')
        sql += ' ORDER BY r.date, r.meal_key, m.sort_order'
    rows = query_db(sql, params)
    result = []
    for r in rows:
        imgs = query_db('SELECT id, filename FROM images WHERE record_id = ?', (r['id'],))
        result.append({**r, 'images': imgs})
    return jsonify(result)


@app.route('/api/records', methods=['POST'])
def save_record():
    data = request.get_json()
    date = data.get('date', '').strip()
    meal_key = data.get('meal_key', '').strip()
    member_id = data.get('member_id')
    content = data.get('content', '')
    if not date or not meal_key or not member_id:
        return jsonify({'error': '参数不完整'}), 400
    if USE_PG:
        execute_db('''
            INSERT INTO records (date, meal_key, member_id, content)
            VALUES (%s, %s, %s, %s)
            ON CONFLICT (date, meal_key, member_id)
            DO UPDATE SET content = EXCLUDED.content
        ''', (date, meal_key, member_id, content))
        row = query_db(
            'SELECT id FROM records WHERE date=%s AND meal_key=%s AND member_id=%s',
            (date, meal_key, member_id), one=True
        )
        return jsonify({'id': row['id'], 'date': date, 'content': content})
    else:
        execute_db('''
            INSERT INTO records (date, meal_key, member_id, content)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(date, meal_key, member_id)
            DO UPDATE SET content = excluded.content
        ''', (date, meal_key, member_id, content))
        row = query_db(
            'SELECT id FROM records WHERE date=? AND meal_key=? AND member_id=?',
            (date, meal_key, member_id), one=True
        )
        return jsonify({'id': row['id'], 'date': date, 'content': content})


@app.route('/api/records/<int:record_id>/images', methods=['POST'])
def upload_image(record_id):
    if 'file' not in request.files:
        return jsonify({'error': '没有文件'}), 400
    file = request.files['file']
    if not file.filename:
        return jsonify({'error': '文件名为空'}), 400
    ext = os.path.splitext(file.filename)[1]
    filename = f'{uuid.uuid4().hex}{ext}'
    filepath = os.path.join(app.config['UPLOAD_FOLDER'], filename)
    file.save(filepath)
    if USE_PG:
        result = execute_db(
            'INSERT INTO images (record_id, filename) VALUES (%s, %s) RETURNING id',
            (record_id, filename)
        )
        return jsonify({'id': result[0], 'filename': filename}), 201
    else:
        img_id = execute_db(
            'INSERT INTO images (record_id, filename) VALUES (?, ?)',
            (record_id, filename)
        )
        return jsonify({'id': img_id, 'filename': filename}), 201


@app.route('/api/images/<int:image_id>', methods=['DELETE'])
def delete_image(image_id):
    row = query_db('SELECT filename FROM images WHERE id = ?', (image_id,), one=True)
    if row:
        filepath = os.path.join(app.config['UPLOAD_FOLDER'], row['filename'])
        if os.path.exists(filepath):
            os.remove(filepath)
        execute_db('DELETE FROM images WHERE id = ?', (image_id,))
    return jsonify({'ok': True})


@app.route('/uploads/<filename>')
def uploaded_file(filename):
    return send_from_directory(app.config['UPLOAD_FOLDER'], filename)


if __name__ == '__main__':
    app.run(debug=True, host='0.0.0.0', port=5000)