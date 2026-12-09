# FILE_BUILD: bld-20261209T1606Z-a4f7c21d | src/yandex_oauth.py
import base64
import hashlib
import hmac
import html
import json
import math
import os
import time
import urllib.parse
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from config import DEFAULT_USER_ID, SECRET_KEY, SUPPORTED_TIMEZONES
from storage import (
    append_log,
    get_active_tz,
    get_active_tz_name,
    get_secret,
    hash_password,
    load_ic_devices,
    load_ic_regulation_rules,
    normalize_hhmm,
    set_secret,
    sync_ic_devices,
    sync_ic_regulation_windows,
)
from tuya_client import list_tuya_ir_hubs_with_acs


def _token_key() -> bytes:
    key = get_secret("smart-ic", "token_secret_key", SECRET_KEY)
    return str(key or SECRET_KEY).encode("utf-8")


def _keystream(salt: bytes, length: int) -> bytes:
    key = _token_key()
    out = bytearray()
    counter = 0
    while len(out) < length:
        block = hmac.new(key, salt + counter.to_bytes(4, "big"), hashlib.sha256).digest()
        out.extend(block)
        counter += 1
    return bytes(out[:length])


def pack_token(payload: dict[str, Any]) -> str:
    raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    salt = os.urandom(16)
    stream = _keystream(salt, len(raw))
    cipher = bytes(a ^ b for a, b in zip(raw, stream))
    mac = hmac.new(_token_key(), salt + cipher, hashlib.sha256).digest()[:16]
    return base64.urlsafe_b64encode(salt + mac + cipher).decode("ascii")


def unpack_token(token: str) -> dict[str, Any] | None:
    if not token:
        return None
    try:
        blob = base64.urlsafe_b64decode(token.strip().encode("ascii"))
        if len(blob) < 33:
            return None
        salt, mac, cipher = blob[:16], blob[16:32], blob[32:]
        expected = hmac.new(_token_key(), salt + cipher, hashlib.sha256).digest()[:16]
        if not hmac.compare_digest(mac, expected):
            return None
        raw = bytes(a ^ b for a, b in zip(cipher, _keystream(salt, len(cipher))))
        data = json.loads(raw.decode("utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def parse_request_payload(
    event: dict[str, Any],
    allow_form_qs: bool = False,
) -> tuple[dict[str, Any] | None, bool]:
    body_raw = event.get("body")
    if body_raw is None or body_raw == "":
        return ({}, True) if allow_form_qs else (dict(event), True)
    if isinstance(body_raw, dict):
        return body_raw, True

    if event.get("isBase64Encoded") and isinstance(body_raw, str):
        try:
            body_raw = base64.b64decode(body_raw.encode("ascii")).decode("utf-8", errors="replace")
        except Exception:
            return None, False

    if isinstance(body_raw, str):
        s = body_raw.strip()
        if not s:
            return ({}, True) if allow_form_qs else (dict(event), True)

        if not allow_form_qs or s.startswith("{") or s.startswith("["):
            try:
                parsed = json.loads(s)
                return (parsed if isinstance(parsed, dict) else {}), True
            except Exception:
                return None, False

        try:
            parsed = {
                k: v[0] if len(v) == 1 else v
                for k, v in urllib.parse.parse_qs(s, keep_blank_values=True).items()
            }
            return parsed, True
        except Exception:
            return None, False

    return ({}, True) if allow_form_qs else (dict(event), True)


def _parse_form_or_json(event: dict[str, Any]) -> dict[str, Any]:
    parsed, ok = parse_request_payload(event, allow_form_qs=True)
    return parsed if (ok and isinstance(parsed, dict)) else {}


def _query_params(event: dict[str, Any]) -> dict[str, str]:
    q = dict(event.get("queryStringParameters") or {})
    raw_url = str(event.get("url") or event.get("path") or "")
    if "?" in raw_url:
        for k, v in urllib.parse.parse_qs(raw_url.split("?", 1)[1]).items():
            q.setdefault(k, v[0])
    return {str(k): str(v) for k, v in q.items()}


def _cookies(event: dict[str, Any]) -> dict[str, str]:
    headers = {str(k).lower(): str(v) for k, v in (event.get("headers") or {}).items()}
    raw = headers.get("cookie") or ""
    out: dict[str, str] = {}
    for part in raw.split(";"):
        if "=" in part:
            k, v = part.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def _resolve_user_id(login: str) -> str:
    if DEFAULT_USER_ID:
        return DEFAULT_USER_ID
    h = hashlib.sha256(login.strip().lower().encode("utf-8")).hexdigest()[:16]
    return f"ic-{h}"


def _verify_login(login: str, password: str) -> bool:
    expected_login = get_secret("smart-ic", "oauth_login", "")
    expected_hash = get_secret("smart-ic", "oauth_password_hash", "")
    if not expected_login or not expected_hash:
        return False
    if login.strip().lower() != expected_login.strip().lower():
        return False
    return hmac.compare_digest(hash_password(password), expected_hash)


def _html_page(title: str, body_html: str, extra_headers: dict[str, str] | None = None) -> dict[str, Any]:
    page = f"""<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{html.escape(title)}</title>
<style>
body{{font-family:-apple-system,BlinkMacSystemFont,Segoe UI,Roboto,sans-serif;max-width:600px;margin:24px auto;padding:0 16px;background:#f7f8fa;color:#1f2328}}
.card{{background:#fff;border:1px solid #d0d7de;border-radius:12px;padding:20px;box-shadow:0 2px 8px rgba(0,0,0,.04)}}
h1{{font-size:20px;margin:0 0 14px}}
h2{{font-size:15px;margin:16px 0 8px;color:#0969da}}
label{{display:block;font-size:13px;font-weight:600;margin:10px 0 4px}}
input[type=text],input[type=password],input[type=number],input[type=time],select{{width:100%;box-sizing:border-box;padding:8px 10px;border:1px solid #d0d7de;border-radius:8px;font-size:14px}}
.hub{{border:1px solid #d0d7de;border-radius:10px;padding:12px;margin:12px 0;background:#f6f8fa}}
.dev{{border:1px solid #e5e8ec;border-radius:8px;padding:10px;margin:8px 0;background:#fff}}
.meta{{font-size:12px;color:#57606a;margin-bottom:6px}}
.row{{display:grid;grid-template-columns:1fr 1fr;gap:8px}}
button{{margin-top:16px;width:100%;padding:11px;border:0;border-radius:8px;background:#1f6feb;color:#fff;font-size:15px;font-weight:600;cursor:pointer}}
button.sec{{background:#6e7781}}
.err{{color:#cf222e;font-size:13px;margin-bottom:10px}}
.ok{{color:#1a7f37;font-size:13px;margin-bottom:10px}}
</style>
</head>
<body><div class="card">{body_html}</div></body>
</html>"""
    headers = {"Content-Type": "text/html; charset=utf-8", **(extra_headers or {})}
    return {"statusCode": 200, "headers": headers, "body": page}


def _parse_temp_offset(raw: Any, fallback: float = 0.0) -> float:
    try:
        num = float(raw)
        if math.isfinite(num):
            return min(10.0, max(-10.0, round(num * 2.0) / 2.0))
    except (TypeError, ValueError):
        pass
    return fallback


def _parse_target_temp(raw: Any, fallback: float = 24.0) -> float:
    try:
        num = float(raw)
        if math.isfinite(num):
            return min(30.0, max(16.0, round(num * 2.0) / 2.0))
    except (TypeError, ValueError):
        pass
    return fallback


def _render_window_fields_html(idx: int, rule: dict[str, Any] | None) -> str:
    win_start = normalize_hhmm((rule or {}).get("window_start"))
    win_end = normalize_hhmm((rule or {}).get("window_end"))
    off_winter = _parse_temp_offset((rule or {}).get("temp_offset_winter_c"), 0.0)
    off_summer = _parse_temp_offset((rule or {}).get("temp_offset_summer_c"), 0.0)
    return f"""<div class="row">
  <div>
    <label>Начало окна регулирования</label>
    <input type="time" name="win_start_{idx}" value="{html.escape(win_start)}">
  </div>
  <div>
    <label>Конец окна регулирования</label>
    <input type="time" name="win_end_{idx}" value="{html.escape(win_end)}">
  </div>
</div>
<div class="meta">Период регулирования (пустые поля = круглосуточно 24/7; поддерживается ночное окно, например 22:00 – 08:00).</div>
<div class="row">
  <div>
    <label>Калибровка Зима (°C)</label>
    <input type="number" name="offset_winter_{idx}" min="-10" max="10" step="0.5" value="{off_winter}">
  </div>
  <div>
    <label>Калибровка Лето (°C)</label>
    <input type="number" name="offset_summer_{idx}" min="-10" max="10" step="0.5" value="{off_summer}">
  </div>
</div>
<div class="meta">Поправка к датчику для расчёта регулирования (T_контура = T_датчика + поправка; на карточке Алисы остаётся реальное значение датчика).</div>"""


def _render_device_selection_blocks(
    hubs: list[dict[str, Any]],
    existing_devices: list[dict[str, Any]],
    rules_by_id: dict[str, dict[str, Any]] | None = None,
    show_window_fields: bool = False,
) -> tuple[str, int]:
    existing_by_id = {str(d.get("device_id") or ""): d for d in existing_devices if d.get("device_id")}
    rules_map = rules_by_id or {}
    seen_ids: set[str] = set()
    idx = 0
    parts: list[str] = []

    for hub in hubs:
        hub_id = str(hub.get("hub_id") or "")
        hub_name = str(hub.get("hub_name") or hub_id)
        acs = hub.get("acs") if isinstance(hub.get("acs"), list) else []

        ac_blocks: list[str] = []
        for ac in acs:
            dev_id = str(ac.get("device_id") or "").strip()
            if not dev_id:
                continue
            seen_ids.add(dev_id)
            prev = existing_by_id.get(dev_id)
            checked = "checked" if prev is not None else ""
            dev_name = str((prev or {}).get("device_name") or ac.get("device_name") or dev_id)
            season = str((prev or {}).get("season_mode") or "winter").lower()
            target_t = _parse_target_temp((prev or {}).get("target_temp_c"), 24.0)
            sensor_id = str((prev or {}).get("sensor_id") or hub_id)
            brand = str(ac.get("brand_name") or "").strip()
            brand_txt = f" | Бренд: {html.escape(brand)}" if brand else ""
            window_html = _render_window_fields_html(idx, rules_map.get(dev_id)) if show_window_fields else ""

            ac_blocks.append(f"""<div class="dev">
<label><input type="checkbox" name="use_{idx}" value="1" {checked}> Добавить в Яндекс Дом</label>
<input type="hidden" name="id_{idx}" value="{html.escape(dev_id)}">
<input type="hidden" name="hub_{idx}" value="{html.escape(hub_id)}">
<input type="hidden" name="sensor_{idx}" value="{html.escape(sensor_id)}">
<div class="meta">ID: <code>{html.escape(dev_id)}</code>{brand_txt}</div>
<label>Название в Яндекс Доме</label>
<input type="text" name="name_{idx}" value="{html.escape(dev_name)}">
<div class="row">
  <div>
    <label>Сезонный режим</label>
    <select name="season_{idx}">
      <option value="winter" {'selected' if season != 'summer' else ''}>Зима (обогрев)</option>
      <option value="summer" {'selected' if season == 'summer' else ''}>Лето (охлаждение)</option>
    </select>
  </div>
  <div>
    <label>Целевая температура (°C)</label>
    <input type="number" name="target_{idx}" min="16" max="30" step="0.5" value="{target_t}">
  </div>
</div>
{window_html}
</div>""")
            idx += 1

        inner = "".join(ac_blocks) if ac_blocks else '<div class="meta">Кондиционеры (infrared_ac) на этом пульте не найдены.</div>'
        parts.append(f"""<div class="hub">
<h2>Пульт: {html.escape(hub_name)}</h2>
<div class="meta">ID пульта / датчика: <code>{html.escape(hub_id)}</code></div>
{inner}
</div>""")

    orphan_blocks: list[str] = []
    for dev_id, prev in existing_by_id.items():
        if dev_id in seen_ids:
            continue
        dev_name = str(prev.get("device_name") or dev_id)
        hub_id = str(prev.get("ir_hub_id") or "")
        sensor_id = str(prev.get("sensor_id") or hub_id)
        season = str(prev.get("season_mode") or "winter").lower()
        target_t = _parse_target_temp(prev.get("target_temp_c"), 24.0)
        window_html = _render_window_fields_html(idx, rules_map.get(dev_id)) if show_window_fields else ""
        orphan_blocks.append(f"""<div class="dev">
<label><input type="checkbox" name="use_{idx}" value="1" checked> Сохранить в Яндекс Доме</label>
<input type="hidden" name="id_{idx}" value="{html.escape(dev_id)}">
<input type="hidden" name="hub_{idx}" value="{html.escape(hub_id)}">
<input type="hidden" name="sensor_{idx}" value="{html.escape(sensor_id)}">
<div class="meta">ID: <code>{html.escape(dev_id)}</code> | Пульт: <code>{html.escape(hub_id or '—')}</code></div>
<label>Название в Яндекс Доме</label>
<input type="text" name="name_{idx}" value="{html.escape(dev_name)}">
<div class="row">
  <div>
    <label>Сезонный режим</label>
    <select name="season_{idx}">
      <option value="winter" {'selected' if season != 'summer' else ''}>Зима (обогрев)</option>
      <option value="summer" {'selected' if season == 'summer' else ''}>Лето (охлаждение)</option>
    </select>
  </div>
  <div>
    <label>Целевая температура (°C)</label>
    <input type="number" name="target_{idx}" min="16" max="30" step="0.5" value="{target_t}">
  </div>
</div>
{window_html}
</div>""")
        idx += 1

    if orphan_blocks:
        parts.append(f"""<div class="hub">
<h2>Сохранённые в БД (не найдены в текущем ответе Tuya)</h2>
{"".join(orphan_blocks)}
</div>""")

    if not parts:
        parts.append('<p>ИК-пульты категории <code>wnykq</code> в проекте Tuya не найдены.</p>')

    return "".join(parts), idx


def _collect_selected_devices(form: dict[str, Any]) -> list[dict[str, Any]]:
    try:
        count = max(0, int(form.get("count") or 0))
    except (TypeError, ValueError):
        count = 0
    selected: list[dict[str, Any]] = []
    for idx in range(count):
        if str(form.get(f"use_{idx}") or "") != "1":
            continue
        dev_id = str(form.get(f"id_{idx}") or "").strip()
        if not dev_id:
            continue
        hub_id = str(form.get(f"hub_{idx}") or "").strip()
        sensor_id = str(form.get(f"sensor_{idx}") or hub_id).strip()
        dev_name = str(form.get(f"name_{idx}") or f"AC {dev_id[:6]}").strip()
        season = str(form.get(f"season_{idx}") or "winter").strip().lower()
        if season not in ("winter", "summer"):
            season = "winter"
        target_t = _parse_target_temp(form.get(f"target_{idx}"), 24.0)
        entry: dict[str, Any] = {
            "device_id": dev_id,
            "device_name": dev_name,
            "ir_hub_id": hub_id,
            "sensor_id": sensor_id,
            "season_mode": season,
            "target_temp_c": target_t,
        }
        if f"win_start_{idx}" in form or f"win_end_{idx}" in form:
            win_start = normalize_hhmm(form.get(f"win_start_{idx}"))
            win_end = normalize_hhmm(form.get(f"win_end_{idx}"))
            if not win_start or not win_end:
                win_start = ""
                win_end = ""
            entry["window_start"] = win_start
            entry["window_end"] = win_end
        if f"offset_winter_{idx}" in form:
            entry["temp_offset_winter_c"] = _parse_temp_offset(form.get(f"offset_winter_{idx}"), 0.0)
        if f"offset_summer_{idx}" in form:
            entry["temp_offset_summer_c"] = _parse_temp_offset(form.get(f"offset_summer_{idx}"), 0.0)
        selected.append(entry)
    return selected


def handle_oauth_authorize(event: dict[str, Any]) -> dict[str, Any]:
    q = _query_params(event)
    redirect_uri = q.get("redirect_uri", "")
    state = q.get("state", "")
    body = f"""<h1>Подключение smart-ic к Яндекс Дому</h1>
<form method="post" action="/oauth/authorize">
<input type="hidden" name="step" value="login">
<input type="hidden" name="redirect_uri" value="{html.escape(redirect_uri)}">
<input type="hidden" name="state" value="{html.escape(state)}">
<label>Логин</label>
<input type="text" name="login" required>
<label>Пароль</label>
<input type="password" name="password" required>
<button type="submit">Найти устройства Tuya</button>
</form>"""
    return _html_page("Авторизация smart-ic", body)


def handle_oauth_authorize_post(event: dict[str, Any]) -> dict[str, Any]:
    form = _parse_form_or_json(event)
    step = str(form.get("step") or "login").strip().lower()
    redirect_uri = str(form.get("redirect_uri") or "")
    state = str(form.get("state") or "")

    if step == "select":
        auth_session = unpack_token(str(form.get("auth_token") or ""))
        if not auth_session or not auth_session.get("user_id"):
            return _html_page("Ошибка сессии", '<div class="err">Сессия авторизации истекла. Вернитесь назад и войдите снова.</div>')
        user_id = str(auth_session["user_id"])
        login = str(auth_session.get("login") or "")
        selected = _collect_selected_devices(form)
        saved_count, deleted_count = sync_ic_devices(user_id, selected, wait_timeout=2.0)
        append_log(
            user_id,
            "oauth_devices_linked",
            {"saved": saved_count, "deleted": deleted_count},
            level="info",
        )
        code = pack_token({"user_id": user_id, "login": login, "ts": int(time.time())})
        if redirect_uri:
            sep = "&" if "?" in redirect_uri else "?"
            loc = f"{redirect_uri}{sep}code={urllib.parse.quote(code)}&state={urllib.parse.quote(state)}"
            return {"statusCode": 302, "headers": {"Location": loc}, "body": ""}
        return _html_page("Готово", f"<h1>Устройства подключены ({saved_count})</h1><p>Код авторизации сформирован.</p>")

    login = str(form.get("login") or form.get("email") or "").strip()
    password = str(form.get("password") or "")
    if not _verify_login(login, password):
        append_log("system", "oauth_login_failed", {"login": login}, level="warn")
        body = f"""<h1>Подключение smart-ic</h1>
<div class="err">Неверный логин или пароль.</div>
<form method="post" action="/oauth/authorize">
<input type="hidden" name="step" value="login">
<input type="hidden" name="redirect_uri" value="{html.escape(redirect_uri)}">
<input type="hidden" name="state" value="{html.escape(state)}">
<label>Логин</label><input type="text" name="login" value="{html.escape(login)}" required>
<label>Пароль</label><input type="password" name="password" required>
<button type="submit">Повторить</button>
</form>"""
        return _html_page("Ошибка входа smart-ic", body)

    user_id = _resolve_user_id(login)
    append_log(user_id, "oauth_authorize_ok", {"login": login}, level="info")
    auth_token = pack_token({"user_id": user_id, "login": login, "ts": int(time.time())})

    hubs = list_tuya_ir_hubs_with_acs(user_id=user_id)
    existing = load_ic_devices(user_id, wait_timeout=1.5)
    blocks_html, total_count = _render_device_selection_blocks(hubs, existing)

    body = f"""<h1>Выбор кондиционеров для Яндекс Дома</h1>
<form method="post" action="/oauth/authorize">
<input type="hidden" name="step" value="select">
<input type="hidden" name="redirect_uri" value="{html.escape(redirect_uri)}">
<input type="hidden" name="state" value="{html.escape(state)}">
<input type="hidden" name="auth_token" value="{html.escape(auth_token)}">
<input type="hidden" name="count" value="{total_count}">
{blocks_html}
<button type="submit">Подключить к Яндекс Дому</button>
</form>"""
    return _html_page("Выбор устройств smart-ic", body)


def handle_oauth_token(event: dict[str, Any]) -> dict[str, Any]:
    form = _parse_form_or_json(event)
    raw_code = str(form.get("code") or form.get("refresh_token") or "")
    session = unpack_token(raw_code)
    if not session or not session.get("user_id"):
        return {
            "statusCode": 400,
            "headers": {"Content-Type": "application/json"},
            "body": json.dumps({"error": "invalid_grant"}),
        }
    user_id = str(session["user_id"])
    access_token = pack_token({"user_id": user_id, "ts": int(time.time())})
    append_log(user_id, "oauth_token_issued", {}, level="debug")
    resp = {
        "access_token": access_token,
        "token_type": "bearer",
        "expires_in": 31536000,
        "refresh_token": access_token,
    }
    return {
        "statusCode": 200,
        "headers": {"Content-Type": "application/json"},
        "body": json.dumps(resp),
    }


def _render_timezone_select(active_tz_name: str) -> str:
    options_list = list(SUPPORTED_TIMEZONES)
    if active_tz_name and active_tz_name not in options_list:
        options_list.insert(0, active_tz_name)
    opts_html = []
    for tz_item in options_list:
        sel = "selected" if tz_item == active_tz_name else ""
        opts_html.append(f'<option value="{html.escape(tz_item)}" {sel}>{html.escape(tz_item)}</option>')
    return "".join(opts_html)


def handle_settings(event: dict[str, Any]) -> dict[str, Any]:
    method = str(event.get("httpMethod") or "GET").upper()
    cookies = _cookies(event)
    auth_cookie = unpack_token(cookies.get("smart_ic_settings_auth", ""))
    form = _parse_form_or_json(event) if method == "POST" else {}

    if method == "POST" and form.get("action") == "logout":
        clear_cookie = "smart_ic_settings_auth=; Path=/; Max-Age=0; HttpOnly; Secure; SameSite=Lax"
        return _html_page(
            "Настройки smart-ic",
            '<h1>Вы вышли из настроек</h1><p><a href="/settings">Войти снова</a></p>',
            {"Set-Cookie": clear_cookie},
        )

    extra_headers: dict[str, str] = {}
    if not auth_cookie or not auth_cookie.get("user_id"):
        if method == "POST" and form.get("action") == "login":
            login = str(form.get("login") or "").strip()
            password = str(form.get("password") or "")
            if not _verify_login(login, password):
                return _html_page(
                    "Вход в настройки smart-ic",
                    """<h1>Настройки smart-ic</h1>
<div class="err">Неверный логин или пароль.</div>
<form method="post" action="/settings">
<input type="hidden" name="action" value="login">
<label>Логин</label><input type="text" name="login" required>
<label>Пароль</label><input type="password" name="password" required>
<button type="submit">Войти</button>
</form>""",
                )
            user_id = _resolve_user_id(login)
            cookie_val = pack_token({"user_id": user_id, "ts": int(time.time())})
            extra_headers["Set-Cookie"] = (
                f"smart_ic_settings_auth={cookie_val}; Path=/; Max-Age=31536000; HttpOnly; Secure; SameSite=Lax"
            )
            auth_cookie = {"user_id": user_id}
        else:
            return _html_page(
                "Вход в настройки smart-ic",
                """<h1>Настройки smart-ic</h1>
<form method="post" action="/settings">
<input type="hidden" name="action" value="login">
<label>Логин</label><input type="text" name="login" required>
<label>Пароль</label><input type="password" name="password" required>
<button type="submit">Войти</button>
</form>""",
            )

    user_id = str(auth_cookie["user_id"])
    notice = ""
    if method == "POST" and form.get("action") == "save":
        req_tz = str(form.get("tz_name") or "").strip()
        tz_msg = ""
        if req_tz and req_tz != get_active_tz_name():
            try:
                ZoneInfo(req_tz)
                if set_secret("smart-ic", "tz_name", req_tz, wait_timeout=1.5):
                    append_log(user_id, "settings_timezone_updated", {"tz_name": req_tz}, level="info")
                    tz_msg = f" Часовой пояс: {html.escape(req_tz)}."
            except Exception:
                pass
        selected = _collect_selected_devices(form)
        saved_count, deleted_count = sync_ic_devices(user_id, selected, wait_timeout=2.0)
        windows_saved = sync_ic_regulation_windows(user_id, selected, wait_timeout=2.0)
        append_log(
            user_id,
            "settings_devices_saved",
            {"saved": saved_count, "deleted": deleted_count, "windows_saved": windows_saved},
            level="info",
        )
        notice = f'<div class="ok">Сохранено устройств: {saved_count}, удалено: {deleted_count}.{tz_msg}</div>'

    active_tz_name = get_active_tz_name()
    now_local = datetime.now(get_active_tz())
    local_time_str = now_local.strftime("%Y-%m-%d %H:%M:%S %Z (UTC%z)")
    tz_options_html = _render_timezone_select(active_tz_name)

    hubs = list_tuya_ir_hubs_with_acs(user_id=user_id)
    existing = load_ic_devices(user_id, wait_timeout=1.5)
    rules_by_id = load_ic_regulation_rules(user_id, wait_timeout=1.5)
    blocks_html, total_count = _render_device_selection_blocks(
        hubs,
        existing,
        rules_by_id=rules_by_id,
        show_window_fields=True,
    )

    body = f"""<h1>Настройки smart-ic</h1>
<p class="meta">Пользователь: <code>{html.escape(user_id)}</code></p>
<p class="meta">Локальное время: <code>{html.escape(local_time_str)}</code></p>
{notice}
<form method="post" action="/settings">
<input type="hidden" name="action" value="save">
<input type="hidden" name="count" value="{total_count}">
<div class="hub">
  <label for="tz_name">Часовой пояс (для логов и окон времени)</label>
  <select id="tz_name" name="tz_name">{tz_options_html}</select>
</div>
{blocks_html}
<button type="submit">Сохранить настройки</button>
</form>
<form method="post" action="/settings">
<input type="hidden" name="action" value="logout">
<button type="submit" class="sec">Выйти</button>
</form>"""
    return _html_page("Настройки smart-ic", body, extra_headers)
# BUILD_END: bld-20261209T1606Z-a4f7c21d | src/yandex_oauth.py | add seasonal temp_offset_winter_c and temp_offset_summer_c fields to /settings
