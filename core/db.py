import os
import sqlite3
import logging
import threading

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

LOG_DIR = os.path.join(BASE_DIR, 'logs')
os.makedirs(LOG_DIR, exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(message)s',
    handlers=[
        logging.FileHandler(os.path.join(LOG_DIR, 'diet.log'), encoding='utf-8'),
        logging.StreamHandler()
    ]
)
logger = logging.getLogger(__name__)

DATABASE_URL = os.environ.get('DATABASE_URL')
USE_PG = bool(DATABASE_URL)

_pg_pool = None
_pg_pool_lock = threading.Lock()


def _get_pg_pool():
    global _pg_pool
    if _pg_pool is not None:
        return _pg_pool
    with _pg_pool_lock:
        if _pg_pool is not None:
            return _pg_pool
        import psycopg2
        import psycopg2.extras
        import psycopg2.pool
        _pg_pool = psycopg2.pool.ThreadedConnectionPool(
            minconn=1, maxconn=10, dsn=DATABASE_URL
        )
        return _pg_pool


if USE_PG:
    import psycopg2
    import psycopg2.extras

    def get_db():
        return _get_pg_pool().getconn()

    def put_db(conn):
        try:
            _get_pg_pool().putconn(conn)
        except Exception:
            pass

    def init_db():
        conn = get_db()
        cur = conn.cursor()
        cur.execute('''
            CREATE TABLE IF NOT EXISTS members (
                id SERIAL PRIMARY KEY,
                name VARCHAR NOT NULL UNIQUE,
                sort_order INTEGER DEFAULT 0,
                color VARCHAR DEFAULT ''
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
                calories INTEGER DEFAULT 0,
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
        cur.execute('''
            CREATE TABLE IF NOT EXISTS exercises (
                id SERIAL PRIMARY KEY,
                date VARCHAR NOT NULL,
                member_id INTEGER NOT NULL REFERENCES members(id) ON DELETE CASCADE,
                content TEXT DEFAULT '',
                calories_burned INTEGER DEFAULT 0
            )
        ''')
        cur.execute('''
            CREATE TABLE IF NOT EXISTS admins (
                id SERIAL PRIMARY KEY,
                username VARCHAR NOT NULL UNIQUE,
                password_hash VARCHAR NOT NULL,
                security_question VARCHAR DEFAULT '',
                security_answer VARCHAR DEFAULT ''
            )
        ''')
        cur.execute('''
            CREATE TABLE IF NOT EXISTS reminder_settings (
                id SERIAL PRIMARY KEY,
                meal_key VARCHAR NOT NULL UNIQUE,
                remind_time INTEGER DEFAULT 9,
                enabled INTEGER DEFAULT 0
            )
        ''')
        cur.execute('CREATE INDEX IF NOT EXISTS idx_records_date ON records(date)')
        cur.execute('CREATE INDEX IF NOT EXISTS idx_records_member ON records(member_id)')
        cur.execute('CREATE INDEX IF NOT EXISTS idx_records_date_meal ON records(date, meal_key)')
        cur.execute('CREATE INDEX IF NOT EXISTS idx_exercises_date ON exercises(date)')
        cur.execute('CREATE INDEX IF NOT EXISTS idx_exercises_member ON exercises(member_id)')
        cur.execute('CREATE INDEX IF NOT EXISTS idx_images_record ON images(record_id)')
        default_meals = [('早餐', 0), ('午餐', 1), ('晚餐', 2)]
        for name, order in default_meals:
            cur.execute(
                'INSERT INTO custom_meals (date, meal_key) VALUES (%s, %s) ON CONFLICT DO NOTHING',
                ('__default__', name)
            )
        default_reminders = [('早餐', 10, 1), ('午餐', 14, 1), ('晚餐', 20, 1)]
        for meal_key, remind_time, enabled in default_reminders:
            cur.execute(
                'INSERT INTO reminder_settings (meal_key, remind_time, enabled) VALUES (%s, %s, %s) ON CONFLICT DO NOTHING',
                (meal_key, remind_time, enabled)
            )
        conn.commit()
        cur.close()
        put_db(conn)

else:
    DB_PATH = os.path.join(BASE_DIR, 'diet.db')

    def get_db():
        conn = sqlite3.connect(DB_PATH)
        conn.row_factory = sqlite3.Row
        return conn

    def put_db(conn):
        try:
            conn.close()
        except Exception:
            pass

    def init_db():
        conn = get_db()
        conn.executescript('''
            CREATE TABLE IF NOT EXISTS members (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                sort_order INTEGER DEFAULT 0,
                color TEXT DEFAULT ''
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
                calories INTEGER DEFAULT 0,
                FOREIGN KEY (member_id) REFERENCES members(id),
                UNIQUE(date, meal_key, member_id)
            );
            CREATE TABLE IF NOT EXISTS images (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                record_id INTEGER NOT NULL,
                filename TEXT NOT NULL,
                FOREIGN KEY (record_id) REFERENCES records(id) ON DELETE CASCADE
            );
            CREATE TABLE IF NOT EXISTS exercises (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                date TEXT NOT NULL,
                member_id INTEGER NOT NULL,
                content TEXT DEFAULT '',
                calories_burned INTEGER DEFAULT 0,
                FOREIGN KEY (member_id) REFERENCES members(id)
            );
            CREATE TABLE IF NOT EXISTS admins (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL,
                security_question TEXT DEFAULT '',
                security_answer TEXT DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS reminder_settings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                meal_key TEXT NOT NULL UNIQUE,
                remind_time INTEGER DEFAULT 9,
                enabled INTEGER DEFAULT 0
            );
        ''')
        conn.commit()
        conn.executescript('''
            CREATE INDEX IF NOT EXISTS idx_records_date ON records(date);
            CREATE INDEX IF NOT EXISTS idx_records_member ON records(member_id);
            CREATE INDEX IF NOT EXISTS idx_records_date_meal ON records(date, meal_key);
            CREATE INDEX IF NOT EXISTS idx_exercises_date ON exercises(date);
            CREATE INDEX IF NOT EXISTS idx_exercises_member ON exercises(member_id);
            CREATE INDEX IF NOT EXISTS idx_images_record ON images(record_id);
        ''')
        default_reminders = [('早餐', 10, 1), ('午餐', 14, 1), ('晚餐', 20, 1)]
        for meal_key, remind_time, enabled in default_reminders:
            try:
                conn.execute(
                    'INSERT OR IGNORE INTO reminder_settings (meal_key, remind_time, enabled) VALUES (?, ?, ?)',
                    (meal_key, remind_time, enabled)
                )
            except Exception:
                pass
        conn.commit()
        conn.close()


init_db()

if not USE_PG:
    _migrations = [
        'ALTER TABLE records ADD COLUMN calories INTEGER DEFAULT 0',
        'ALTER TABLE members ADD COLUMN color TEXT DEFAULT ""',
        'ALTER TABLE admins ADD COLUMN security_question TEXT DEFAULT ""',
        'ALTER TABLE admins ADD COLUMN security_answer TEXT DEFAULT ""',
        'ALTER TABLE members ADD COLUMN notify_token TEXT DEFAULT ""',
        'ALTER TABLE records ADD COLUMN original_calories INTEGER DEFAULT 0',
        'ALTER TABLE records ADD COLUMN people_count INTEGER DEFAULT 1',
    ]
    for sql in _migrations:
        try:
            conn = get_db()
            conn.execute(sql)
            conn.commit()
            conn.close()
        except Exception:
            pass


def _adapt_sql(sql):
    if USE_PG:
        return sql.replace('?', '%s')
    return sql


def query_db(sql, params=(), one=False):
    conn = get_db()
    try:
        if USE_PG:
            cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
            cur.execute(_adapt_sql(sql), params)
            if one:
                result = cur.fetchone()
            else:
                result = cur.fetchall()
            cur.close()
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
                if one:
                    return dict(rows[0]) if rows else None
                return [dict(r) for r in rows]
            else:
                last_id = cur.lastrowid
                conn.commit()
                return last_id
    finally:
        put_db(conn)


def execute_db(sql, params=()):
    conn = get_db()
    try:
        cur = conn.cursor()
        if USE_PG:
            cur.execute(_adapt_sql(sql), params)
            if 'RETURNING' in sql.upper():
                result = cur.fetchone()
                conn.commit()
                cur.close()
                return result
            conn.commit()
            cur.close()
            return None
        else:
            cur.execute(sql, params)
            last_id = cur.lastrowid
            conn.commit()
            cur.close()
            return last_id
    finally:
        put_db(conn)


def execute_db_transaction(sql_params_list):
    conn = get_db()
    try:
        cur = conn.cursor()
        for sql, params in sql_params_list:
            if USE_PG:
                cur.execute(_adapt_sql(sql), params)
            else:
                cur.execute(sql, params)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()
        put_db(conn)
