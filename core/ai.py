import os
import re
import json
import base64
import threading
import urllib.request

from . import config as app_config
from .db import query_db, execute_db, logger, USE_PG

AI_PROVIDER = os.environ.get('AI_PROVIDER', '') or app_config.AI_PROVIDER
AI_MODEL = os.environ.get('AI_MODEL', '') or app_config.AI_MODEL
_provider_cfg = app_config.AI_PROVIDERS.get(AI_PROVIDER, {})
AI_API_KEY = os.environ.get('AI_API_KEY', '') or _provider_cfg.get('api_key', '')
AI_BASE_URL = os.environ.get('AI_BASE_URL', '') or _provider_cfg.get('base_url', '')

_available_models = _provider_cfg.get('models', {})
if _available_models and AI_MODEL not in _available_models:
    print(f'鈿狅笍 璀﹀憡: 妯″瀷 "{AI_MODEL}" 涓嶅湪 {AI_PROVIDER} 鐨勫彲鐢ㄦā鍨嬪垪琛ㄤ腑')
    print(f'   鍙敤妯″瀷: {", ".join(_available_models.keys())}')

_ai_semaphore = threading.Semaphore(3)

ALLOWED_EXTENSIONS = {'.jpg', '.jpeg', '.png', '.gif', '.webp'}


def _extract_calories(text):
    logger.info(f'[_extract_calories] 输入文本: {text}')
    m = re.search(r'总卡路里\s*[:：]\s*(\d+)', text)
    if m:
        logger.info(f'[_extract_calories] 匹配规则"总卡路里", 提取到: {m.group(1)}')
        return int(m.group(1))
    m = re.search(r'(?:总计|合计|共)\s*[:：]?\s*(\d+)', text)
    if m:
        logger.info(f'[_extract_calories] 匹配规则"总计/合计/共", 提取到: {m.group(1)}')
        return int(m.group(1))
    m = re.search(r'=\s*(\d+)\s*kcal', text, re.IGNORECASE)
    if m:
        logger.info(f'[_extract_calories] 匹配规则"=数字kcal"(求和行), 提取到: {m.group(1)}')
        return int(m.group(1))
    bold_kcals = re.findall(r'\*\*(\d+)\s*kcal\*\*', text, re.IGNORECASE)
    if bold_kcals:
        result = int(bold_kcals[-1])
        logger.info(f'[_extract_calories] 匹配规则"**数字kcal**"取最后一个(非加总), 各项: {bold_kcals}, 提取到: {result}')
        return result
    all_kcals = re.findall(r'(\d+)\s*kcal', text, re.IGNORECASE)
    if all_kcals:
        result = int(all_kcals[-1])
        logger.info(f'[_extract_calories] 匹配规则"数字+kcal"取最后一个, 所有匹配: {all_kcals}, 提取到: {result}')
        return result
    m = re.search(r'(?:calories?|kcal)\s*[:：]?\s*(\d+)', text, re.IGNORECASE)
    if m:
        logger.info(f'[_extract_calories] 匹配规则"calories/kcal+数字", 提取到: {m.group(1)}')
        return int(m.group(1))
    nums = [int(s) for s in re.findall(r'\d+', text)]
    result = nums[-1] if nums else 0
    logger.info(f'[_extract_calories] 所有规则未匹配, 文本中所有数字: {nums}, 取最后一个作为卡路里: {result}')
    return result


def _build_payload(model, messages, max_tokens=1024, stream=False):
    payload = {
        'model': model,
        'messages': messages,
        'max_tokens': max_tokens,
        'stream': stream,
    }
    if 'qwen3' in model:
        payload['enable_thinking'] = False
    return payload


def _call_ai_stream(base_url, api_key, model, payload, extract_cal=True):
    payload_stream = _build_payload(model, payload['messages'], payload.get('max_tokens', 1024), stream=True)
    req = urllib.request.Request(
        base_url,
        data=json.dumps(payload_stream).encode(),
        headers={'Content-Type': 'application/json', 'Authorization': f'Bearer {api_key}'}
    )
    full_text = ''
    with urllib.request.urlopen(req, timeout=120) as resp:
        for line in resp:
            line = line.decode('utf-8').strip()
            if not line.startswith('data: '):
                continue
            data_str = line[6:]
            if data_str == '[DONE]':
                break
            try:
                chunk = json.loads(data_str)
                choices = chunk.get('choices', [])
                if not choices:
                    continue
                delta = choices[0].get('delta') or {}
                content = delta.get('content', '') or ''
                if content:
                    full_text += content
                    yield content
            except (json.JSONDecodeError, KeyError, IndexError, TypeError):
                continue
    logger.info(f'[_call_ai_stream] AI完整返回文本: {full_text}')
    if extract_cal:
        cal = _extract_calories(full_text)
        logger.info(f'[_call_ai_stream] 提取到卡路里: {cal}')
        yield f'\n__CAL__:{cal}'


def _encode_image(filepath):
    if not os.path.exists(filepath):
        return None
    ext = os.path.splitext(filepath)[1].lower()
    if ext not in ALLOWED_EXTENSIONS:
        return None
    with open(filepath, 'rb') as f:
        img_b64 = base64.b64encode(f.read()).decode()
    mime = {'.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.png': 'image/png', '.gif': 'image/gif', '.webp': 'image/webp'}.get(ext, 'image/jpeg')
    return {'type': 'image_url', 'image_url': {'url': f'data:{mime};base64,{img_b64}'}}


def stream_recognize_food_image(record_id, upload_folder):
    from .prompts import get_food_image_prompt
    from flask import Response

    imgs = query_db('SELECT filename FROM images WHERE record_id = ?', (record_id,))
    if not imgs:
        return jsonify_safe({'calories': 0, 'status': 'done'})

    filepaths = []
    for img in imgs:
        filepath = os.path.join(upload_folder, img['filename'])
        if os.path.exists(filepath):
            filepaths.append(filepath)
    if not filepaths:
        return jsonify_safe({'calories': 0, 'status': 'done'})

    image_contents = []
    for fp in filepaths:
        img = _encode_image(fp)
        if img:
            image_contents.append(img)

    prompt = get_food_image_prompt(len(image_contents))
    payload = {
        'model': AI_MODEL,
        'messages': [{'role': 'user', 'content': [{'type': 'text', 'text': prompt}] + image_contents}],
    }

    def generate():
        acquired = _ai_semaphore.acquire(timeout=120)
        if not acquired:
            yield f'data: {json.dumps({"type": "error", "content": "AI绻佸繖锛岃绋嶅悗閲嶈瘯"})}\n\n'
            return
        try:
            cal = 0
            for chunk in _call_ai_stream(AI_BASE_URL, AI_API_KEY, AI_MODEL, payload):
                if chunk.startswith('\n__CAL__:'):
                    cal = int(chunk.split(':')[1])
                else:
                    yield f'data: {json.dumps({"type": "text", "content": chunk})}\n\n'
            if cal > 0:
                execute_db('UPDATE records SET calories = ? WHERE id = ?', (cal, record_id))
            yield f'data: {json.dumps({"type": "done", "calories": cal})}\n\n'
        except Exception as e:
            yield f'data: {json.dumps({"type": "error", "content": str(e)})}\n\n'
        finally:
            _ai_semaphore.release()

    return Response(generate(), mimetype='text/event-stream', headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'})


def stream_recognize_food_text(content, record_id=None):
    from .prompts import get_food_text_prompt
    from flask import Response

    prompt = get_food_text_prompt(content)
    payload = {
        'model': AI_MODEL,
        'messages': [{'role': 'user', 'content': prompt}],
        'max_tokens': 2048,
    }

    def generate():
        acquired = _ai_semaphore.acquire(timeout=120)
        if not acquired:
            yield f'data: {json.dumps({"type": "error", "content": "AI绻佸繖锛岃绋嶅悗閲嶈瘯"})}\n\n'
            return
        try:
            cal = 0
            for chunk in _call_ai_stream(AI_BASE_URL, AI_API_KEY, AI_MODEL, payload):
                if chunk.startswith('\n__CAL__:'):
                    cal = int(chunk.split(':')[1])
                else:
                    yield f'data: {json.dumps({"type": "text", "content": chunk})}\n\n'
            if cal > 0 and record_id:
                execute_db('UPDATE records SET calories = ? WHERE id = ?', (cal, record_id))
            yield f'data: {json.dumps({"type": "done", "calories": cal})}\n\n'
        except Exception as e:
            yield f'data: {json.dumps({"type": "error", "content": str(e)})}\n\n'
        finally:
            _ai_semaphore.release()

    return Response(generate(), mimetype='text/event-stream', headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'})


def stream_recognize_exercise(content, exercise_id=None):
    from .prompts import get_exercise_prompt
    from flask import Response

    prompt = get_exercise_prompt(content)
    payload = {
        'model': AI_MODEL,
        'messages': [{'role': 'user', 'content': prompt}],
    }

    def generate():
        acquired = _ai_semaphore.acquire(timeout=120)
        if not acquired:
            yield f'data: {json.dumps({"type": "error", "content": "AI绻佸繖锛岃绋嶅悗閲嶈瘯"})}\n\n'
            return
        try:
            cal = 0
            for chunk in _call_ai_stream(AI_BASE_URL, AI_API_KEY, AI_MODEL, payload):
                if chunk.startswith('\n__CAL__:'):
                    cal = int(chunk.split(':')[1])
                else:
                    yield f'data: {json.dumps({"type": "text", "content": chunk})}\n\n'
            if cal > 0 and exercise_id:
                execute_db('UPDATE exercises SET calories_burned = ? WHERE id = ?', (cal, exercise_id))
            yield f'data: {json.dumps({"type": "done", "calories_burned": cal})}\n\n'
        except Exception as e:
            yield f'data: {json.dumps({"type": "error", "content": str(e)})}\n\n'
        finally:
            _ai_semaphore.release()

    return Response(generate(), mimetype='text/event-stream', headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'})


def stream_recognize_food_content(record_id, upload_folder):
    from .prompts import get_food_content_prompt
    from flask import Response

    imgs = query_db('SELECT filename FROM images WHERE record_id = ?', (record_id,))
    if not imgs:
        return jsonify_safe({'content': '', 'status': 'done'})

    filepaths = []
    for img in imgs:
        filepath = os.path.join(upload_folder, img['filename'])
        if os.path.exists(filepath):
            filepaths.append(filepath)
    if not filepaths:
        return jsonify_safe({'content': '', 'status': 'done'})

    image_contents = []
    for fp in filepaths:
        img = _encode_image(fp)
        if img:
            image_contents.append(img)

    prompt = get_food_content_prompt(len(image_contents))
    payload = {
        'model': AI_MODEL,
        'messages': [{'role': 'user', 'content': [{'type': 'text', 'text': prompt}] + image_contents}],
        'max_tokens': 1024,
    }

    def generate():
        acquired = _ai_semaphore.acquire(timeout=120)
        if not acquired:
            yield f'data: {json.dumps({"type": "error", "content": "AI绻佸繖锛岃绋嶅悗閲嶈瘯"})}\n\n'
            return
        try:
            full_text = ''
            for chunk in _call_ai_stream(AI_BASE_URL, AI_API_KEY, AI_MODEL, payload, extract_cal=False):
                if chunk.startswith('\n__CAL__:'):
                    continue
                else:
                    full_text += chunk
                    yield f'data: {json.dumps({"type": "text", "content": chunk})}\n\n'
            yield f'data: {json.dumps({"type": "done", "content": full_text.strip()})}\n\n'
        except Exception as e:
            yield f'data: {json.dumps({"type": "error", "content": str(e)})}\n\n'
        finally:
            _ai_semaphore.release()

    return Response(generate(), mimetype='text/event-stream', headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'})


def jsonify_safe(data):
    from flask import jsonify
    return jsonify(data)
