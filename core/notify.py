import os
import json
import urllib.request
from .db import logger

NOTIFY_PROVIDER = os.environ.get('NOTIFY_PROVIDER', 'pushplus')
PUSHPLUS_TOKEN = os.environ.get('PUSHPLUS_TOKEN', '')
PUSHPLUS_TOPIC = os.environ.get('PUSHPLUS_TOPIC', '')
SITE_URL = os.environ.get('SITE_URL', '').rstrip('/')


def _send_pushplus(title, content, topic='', to=''):
    url = 'https://www.pushplus.plus/send'
    data = {
        'token': PUSHPLUS_TOKEN,
        'title': title,
        'content': content,
        'template': 'html',
    }
    if topic:
        data['topic'] = topic
    if to:
        data['to'] = to
    payload = json.dumps(data).encode()
    req = urllib.request.Request(url, data=payload, headers={'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            result = json.loads(resp.read().decode())
            code = result.get('code', -1)
            if code == 200:
                return True
            else:
                logger.warning(f'PushPlus failed: {result}')
                return False
    except Exception as e:
        logger.error(f'PushPlus error: {e}')
        return False


def send_notification(title, content=''):
    if not PUSHPLUS_TOKEN:
        logger.info('PushPlus token not configured')
        return False
    if PUSHPLUS_TOPIC:
        return _send_pushplus(title, content, topic=PUSHPLUS_TOPIC)
    return _send_pushplus(title, content)


def is_notify_configured():
    return bool(PUSHPLUS_TOKEN)


def send_notification_to_user(title, content, to_token):
    if not PUSHPLUS_TOKEN:
        logger.info('PushPlus token not configured')
        return False
    if not to_token:
        return False
    return _send_pushplus(title, content, to=to_token)


def _is_record_empty(record_id):
    from .db import query_db
    row = query_db(
        'SELECT r.content FROM records r LEFT JOIN images i ON i.record_id = r.id WHERE r.id = ?',
        (record_id,), one=True
    )
    if not row:
        return True
    has_text = bool(row.get('content') and row['content'].strip())
    imgs = query_db('SELECT id FROM images WHERE record_id = ?', (record_id,))
    has_image = len(imgs) > 0
    return not (has_text or has_image)


def check_reminders(skip_meals=None):
    from .db import query_db
    from datetime import datetime

    today = datetime.now().strftime('%Y-%m-%d')
    now_hour = datetime.now().hour

    settings = query_db('SELECT * FROM reminder_settings WHERE enabled = 1')
    if not settings:
        return []

    sent = []
    for s in settings:
        meal_key = s['meal_key']
        if skip_meals and meal_key in skip_meals:
            continue

        remind_time = s.get('remind_time') or 9
        try:
            remind_time = int(remind_time)
        except (ValueError, TypeError):
            remind_time = 9

        if now_hour < remind_time:
            continue

        members = query_db('SELECT * FROM members ORDER BY sort_order, id')
        if not members:
            continue

        missing_members = []
        for m in members:
            record = query_db(
                'SELECT id FROM records WHERE date = ? AND meal_key = ? AND member_id = ?',
                (today, meal_key, m['id']), one=True
            )
            if not record:
                missing_members.append(m)
            elif _is_record_empty(record['id']):
                missing_members.append(m)

        if missing_members:
            all_missing = len(missing_members) == len(members)
            link_html = ''
            if SITE_URL:
                link_html = f'<p><a href="{SITE_URL}" style="display:inline-block;padding:8px 20px;background:#007aff;color:#fff;border-radius:8px;text-decoration:none;font-size:14px;">📝 点击填写</a></p>'
            any_success = False
            for m in missing_members:
                title = f'{meal_key}未填写提醒'
                content = f'''<div style="font-size:16px;line-height:1.8;">
<div><span style="display:inline-block;vertical-align:middle;">🍽️</span><span style="display:inline-block;vertical-align:middle;"> <b>{m["name"]}</b>，你的【<b>{meal_key}</b>】尚未记录</span></div>
<div><span style="display:inline-block;vertical-align:middle;">⏰</span><span style="display:inline-block;vertical-align:middle;"> 请尽快填写！</span></div>
{link_html}
</div>'''
                notify_token = (m.get('notify_token') or '').strip()
                if notify_token:
                    success = send_notification_to_user(title, content, notify_token)
                    if success:
                        any_success = True
                    else:
                        logger.warning(f'Failed to send reminder for {meal_key} to {m["name"]}')
                elif all_missing:
                    success = send_notification(title, content)
                    if success:
                        any_success = True
                    else:
                        logger.warning(f'Failed to send group reminder for {meal_key}')
            if any_success:
                sent.append(meal_key)

    return sent