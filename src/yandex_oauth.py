# FILE_BUILD: bld-20261210T1204Z-8d3f1a62 | src/yandex_oauth.py
import base64
import hashlib
import hmac
import html
import json
import math
import os
import time
import urllib.parse
from datetime import date, datetime, time as dt_time, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from config import DEFAULT_USER_ID, SECRET_KEY, SUPPORTED_TIMEZONES
from storage import (
    append_log,
    get_active_tz,
    get_active_tz_name,
    get_secret,
    hash_password,
    load_ic_control_state,
    load_ic_devices,
    load_ic_regulation_rules,
    load_ic_telemetry_bounds,
    load_ic_telemetry_range,
    normalize_hhmm,
    resolve_seasonal_temp_offset,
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
input[type=text],input[type=password],input[type=number],input[type=time],input[type=date],select{{width:100%;box-sizing:border-box;padding:8px 10px;border:1px solid #d0d7de;border-radius:8px;font-size:14px}}
.hub{{border:1px solid #d0d7de;border-radius:10px;padding:12px;margin:12px 0;background:#f6f8fa}}
.dev{{border:1px solid #e5e8ec;border-radius:8px;padding:10px;margin:8px 0;background:#fff}}
.meta{{font-size:12px;color:#57606a;margin-bottom:6px}}
.row{{display:grid;grid-template-columns:1fr 1fr;gap:8px}}
button{{margin-top:16px;width:100%;padding:11px;border:0;border-radius:8px;background:#1f6feb;color:#fff;font-size:15px;font-weight:600;cursor:pointer}}
button.sec{{background:#6e7781}}
.err{{color:#cf222e;font-size:13px;margin-bottom:10px}}
.ok{{color:#1a7f37;font-size:13px;margin-bottom:10px}}
.tabs{{display:flex;gap:8px;margin:12px 0 14px;border-bottom:1px solid #d0d7de;padding-bottom:8px}}
.tab{{font-size:13px;font-weight:600;padding:6px 12px;border-radius:6px;text-decoration:none;color:#57606a;background:#f6f8fa;border:1px solid #d0d7de}}
.tab.active{{color:#fff;background:#1f6feb;border-color:#1f6feb}}
.tbl-wrap{{overflow-x:auto}}
.ptbl{{width:100%;border-collapse:collapse;margin:8px 0 16px;font-size:11px;line-height:1.35}}
.ptbl th,.ptbl td{{border:1px solid #d0d7de;padding:4px 6px;text-align:left;vertical-align:top}}
.ptbl th{{background:#f6f8fa;font-size:11px;font-weight:600}}
.ptbl tr.sec td{{background:#f0f3f6;font-weight:600;font-size:10.5px;color:#24292f}}
.ptbl code{{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:10.5px;white-space:nowrap}}
.ptbl td.val{{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:10.5px;white-space:nowrap}}
.ptbl td.desc{{font-size:11px;color:#424a53;word-break:break-word}}
.hist-box{{border:1px solid #d0d7de;border-radius:10px;padding:12px;margin:10px 0 14px;background:#f6f8fa}}
.hist-sub{{font-size:11.5px;color:#57606a;margin:4px 0 10px}}
.hist-chart-wrap{{border:1px solid #d0d7de;border-radius:10px;padding:8px;background:#fff;margin-bottom:10px}}
.hist-legend{{display:flex;flex-wrap:wrap;gap:10px;font-size:10.5px;color:#57606a;margin:6px 4px 2px}}
.hist-legend span{{display:inline-flex;align-items:center;gap:4px}}
.leg-sw{{display:inline-block;width:10px;height:10px;border-radius:2px}}
.hist-stats{{display:grid;grid-template-columns:repeat(4,1fr);gap:8px;margin-top:8px}}
@media (max-width:520px){{.hist-stats{{grid-template-columns:repeat(2,1fr)}}}}
.stat-card{{border:1px solid #d0d7de;border-radius:8px;padding:8px 10px;background:#f6f8fa}}
.stat-lbl{{font-size:10px;color:#57606a;margin-bottom:2px}}
.stat-val{{font-size:13px;font-weight:700;color:#1f2328}}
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



def _fmt_num(val: Any, suffix: str = "", signed: bool = False, digits: int = 2) -> str:
    if val is None or isinstance(val, bool):
        return "—"
    try:
        num = float(val)
    except Exception:
        return "—"
    if not math.isfinite(num):
        return "—"
    if digits == 0:
        txt = f"{int(round(num)):+d}" if signed else f"{int(round(num))}"
    else:
        fmt = f"{{:{'+' if signed else ''}.{digits}f}}"
        txt = fmt.format(num).rstrip("0").rstrip(".")
        if txt in ("", "-", "+"):
            txt = "0"
    return f"{txt}{suffix}"


def _fmt_bool(val: Any) -> str:
    if val is None:
        return "—"
    return "true" if bool(val) else "false"


def _fmt_local_ts(ts_iso: Any, tz: ZoneInfo) -> str:
    s = str(ts_iso or "").strip()
    if not s:
        return "—"
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            return s
        return dt.astimezone(tz).strftime("%Y-%m-%d %H:%M:%S %Z")
    except Exception:
        return s


def _render_device_params_tables(
    devices: list[dict[str, Any]],
    rules_by_id: dict[str, dict[str, Any]],
    ctrl_by_id: dict[str, dict[str, Any]],
    active_tz: ZoneInfo,
) -> str:
    if not devices:
        return '<p class="meta">Нет подключённых устройств.</p>'

    ordered = sorted(
        devices,
        key=lambda d: (str(d.get("device_name") or "").lower(), str(d.get("device_id") or "")),
    )
    chunks: list[str] = []
    for dev in ordered:
        dev_id = str(dev.get("device_id") or "").strip()
        dev_name = str(dev.get("device_name") or dev_id or "Устройство").strip()
        rule = rules_by_id.get(dev_id) or {}
        ctrl = ctrl_by_id.get(dev_id) or {}

        win_start = normalize_hhmm(rule.get("window_start"))
        win_end = normalize_hhmm(rule.get("window_end"))
        win_str = f"{win_start} – {win_end}" if (win_start and win_end) else "24/7"

        raw_t = _fmt_num(dev.get("temperature_c"), " °C", digits=1)
        raw_h = _fmt_num(dev.get("humidity_pct"), "%", digits=0)
        sensor_str = f"{raw_t} / {raw_h}"

        startup_min = rule.get("startup_delay_minutes", 0)
        min_hold = rule.get("min_hold_minutes", 15)
        try:
            hold_on_total = int(min_hold or 15) + max(0, int(startup_min or 0))
        except Exception:
            hold_on_total = 15

        rows: list[tuple[str, str, str, bool]] = [
            ("Профиль устройства (ic_devices)", "", "", True),
            ("season_mode", str(dev.get("season_mode") or "winter"), "Сезонный режим (winter / summer)", False),
            ("target_temp_c", _fmt_num(dev.get("target_temp_c"), " °C", digits=1), "Целевая температура из Алисы", False),
            ("vacation_mode", _fmt_bool(dev.get("vacation_mode", False)), "Режим «Отпуск» (блокировка автоматики)", False),
            ("assumed_is_on", _fmt_bool(dev.get("assumed_is_on", False)), "Текущее предполагаемое состояние питания", False),
            ("temperature_c / humidity_pct", sensor_str, "Последние показания датчика (без поправки)", False),
            ("Контур и калибровка (ic_regulation_rules)", "", "", True),
            ("auto_enabled", _fmt_bool(rule.get("auto_enabled", True)), "Включено ли автоматическое регулирование", False),
            ("hysteresis_c", _fmt_num(rule.get("hysteresis_c", 1.0), " °C", digits=2), "Полуширина коридора комфорта (T_target ± hysteresis)", False),
            ("overshoot_margin_c", _fmt_num(rule.get("overshoot_margin_c", 2.0), " °C", digits=2), "Запас до жёсткого аварийного отключения (cut-off)", False),
            ("temp_offset_winter_c", _fmt_num(rule.get("temp_offset_winter_c", 0.0), " °C", signed=True, digits=2), "Поправка к датчику зимой (T_eff = T_raw + offset)", False),
            ("temp_offset_summer_c", _fmt_num(rule.get("temp_offset_summer_c", 0.0), " °C", signed=True, digits=2), "Поправка к датчику летом", False),
            ("window_start / window_end", win_str, "Разрешённое окно работы (пустые поля = 24/7)", False),
            ("Удержание и разгон инвертора", "", "", True),
            ("min_hold_minutes", _fmt_num(min_hold, " мин", digits=0), "Базовый охранный интервал (для OFF и основа ON)", False),
            ("startup_delay_minutes", _fmt_num(startup_min, " мин", digits=0), f"Доп. задержка разгона при ON (итого ON: {hold_on_total} мин)", False),
            ("Ограничение циклов и детектор плато", "", "", True),
            ("max_on_minutes", _fmt_num(rule.get("max_on_minutes", 0), " мин", digits=0), "Макс. непрерывная работа ON (0 — выключено)", False),
            ("max_off_minutes", _fmt_num(rule.get("max_off_minutes", 0), " мин", digits=0), "Макс. пауза OFF внутри окна (0 — выключено)", False),
            ("plateau_check_minutes", _fmt_num(rule.get("plateau_check_minutes", 0), " мин", digits=0), "Мин. время ON до проверки теплового плато (0 — выкл.)", False),
            ("plateau_slope_c_h", _fmt_num(rule.get("plateau_slope_c_h", 0.08), " °C/ч", digits=2), "Порог скорости, ниже которого фиксируется плато", False),
            ("plateau_rest_minutes", _fmt_num(rule.get("plateau_rest_minutes", 30), " мин", digits=0), "Принудительная пауза после фиксации плато", False),
            ("OLS-предиктор", "", "", True),
            ("predictive_enabled", _fmt_bool(rule.get("predictive_enabled", True)), "Упреждающее выключение по линейной регрессии dT/dt", False),
            ("ols_window_minutes", _fmt_num(rule.get("ols_window_minutes", 30), " мин", digits=0), "Окно истории из ic_telemetry_points для тренда", False),
            ("look_ahead_minutes", _fmt_num(rule.get("look_ahead_minutes", 15), " мин", digits=0), "Горизонт прогноза температуры вперёд", False),
            ("min_r2", _fmt_num(rule.get("min_r2", 0.6), "", digits=2), "Мин. достоверность тренда (R²) для предиктора", False),
            ("min_slope_c_h", _fmt_num(rule.get("min_slope_c_h", 0.2), " °C/ч", digits=2), "Мин. скорость изменения T для учёта прогноза", False),
            ("min_points / smooth_points", f"{_fmt_num(rule.get('min_points', 5), digits=0)} / {_fmt_num(rule.get('smooth_points', 3), digits=0)}", "Мин. точек в окне / окно сглаживания", False),
            ("Контроль команд", "", "", True),
            ("gradient_check_min_delta_c", _fmt_num(rule.get("gradient_check_min_delta_c", 0.1), " °C", digits=2), "Мин. сдвиг T за hold для подтверждения реакции", False),
            ("max_retry_count", _fmt_num(rule.get("max_retry_count", 3), "", digits=0), "Лимит повторов при отсутствии реакции", False),
            ("Текущее состояние (ic_control_state)", "", "", True),
            ("fsm_state", str(ctrl.get("fsm_state") or "—"), "Текущее состояние конечного автомата", False),
            ("hold_until", _fmt_local_ts(ctrl.get("hold_until"), active_tz), "Время окончания активного удержания (hold)", False),
            ("last_slope_c_h", _fmt_num(ctrl.get("last_slope_c_h"), " °C/ч", signed=True, digits=2), "Последняя оценённая скорость изменения T", False),
            ("last_predicted_temp_c", _fmt_num(ctrl.get("last_predicted_temp_c"), " °C", digits=2), "Последняя прогнозная T на горизонте", False),
            ("last_reason", str(ctrl.get("last_reason") or "—"), "Причина последнего перехода или решения", False),
        ]

        tr_html: list[str] = []
        for var_name, val_str, desc_str, is_sec in rows:
            if is_sec:
                tr_html.append(f'<tr class="sec"><td colspan="3">{html.escape(var_name)}</td></tr>')
            else:
                tr_html.append(
                    f'<tr><td><code>{html.escape(var_name)}</code></td>'
                    f'<td class="val">{html.escape(val_str)}</td>'
                    f'<td class="desc">{html.escape(desc_str)}</td></tr>'
                )

        chunks.append(
            f'<h2>{html.escape(dev_name)} (<code>{html.escape(dev_id)}</code>)</h2>'
            '<div class="tbl-wrap"><table class="ptbl">'
            '<thead><tr><th>Переменная</th><th>Значение</th><th>Описание</th></tr></thead>'
            f'<tbody>{"".join(tr_html)}</tbody>'
            '</table></div>'
        )
    return "".join(chunks)



def _parse_hhmm_tuple(hhmm: str) -> tuple[int, int] | None:
    s = normalize_hhmm(hhmm)
    if not s:
        return None
    try:
        hh, mm = s.split(":")
        return int(hh), int(mm)
    except Exception:
        return None


def _telemetry_dt_to_interval_date(local_dt: datetime, win_start: str, win_end: str) -> date:
    st = _parse_hhmm_tuple(win_start)
    en = _parse_hhmm_tuple(win_end)
    if st and en and st > en:
        start_t = dt_time(st[0], st[1])
        if local_dt.time() >= start_t:
            return local_dt.date() + timedelta(days=1)
    return local_dt.date()


def _interval_bounds_for_date(
    target_date: date,
    win_start: str,
    win_end: str,
    active_tz: ZoneInfo,
) -> tuple[datetime, datetime, str]:
    st = _parse_hhmm_tuple(win_start)
    en = _parse_hhmm_tuple(win_end)
    if st and en:
        if st > en:
            start_local = datetime.combine(target_date - timedelta(days=1), dt_time(st[0], st[1]), tzinfo=active_tz)
            end_local = datetime.combine(target_date, dt_time(en[0], en[1]), tzinfo=active_tz)
        elif st < en:
            start_local = datetime.combine(target_date, dt_time(st[0], st[1]), tzinfo=active_tz)
            end_local = datetime.combine(target_date, dt_time(en[0], en[1]), tzinfo=active_tz)
        else:
            start_local = datetime.combine(target_date, dt_time(0, 0), tzinfo=active_tz)
            end_local = start_local + timedelta(days=1)
    else:
        start_local = datetime.combine(target_date, dt_time(0, 0), tzinfo=active_tz)
        end_local = start_local + timedelta(days=1)
    label = f"{start_local.strftime('%Y-%m-%d %H:%M')} — {end_local.strftime('%Y-%m-%d %H:%M')}"
    return start_local, end_local, label


def _render_history_svg(
    points: list[dict[str, Any]],
    start_local: datetime,
    end_local: datetime,
    active_tz: ZoneInfo,
    target_temp: float,
    hyst: float,
    temp_offset: float,
) -> tuple[str, dict[str, str]]:
    w, h = 560.0, 215.0
    ml, mr, mt, mb = 36.0, 12.0, 14.0, 26.0
    pw = w - ml - mr
    ph = h - mt - mb

    t_effs: list[float] = []
    local_pts: list[tuple[datetime, float, bool]] = []
    for pt in points:
        eff_t = pt.get("temperature_c")
        if eff_t is not None and not isinstance(eff_t, bool) and math.isfinite(float(eff_t)):
            t_eff = round(float(eff_t), 2)
        else:
            raw_t = pt.get("raw_temp_c")
            if raw_t is None or isinstance(raw_t, bool) or not math.isfinite(float(raw_t)):
                continue
            t_eff = round(float(raw_t) + temp_offset, 2)
        dt_loc = pt["ts"].astimezone(active_tz)
        is_on = bool(pt.get("assumed_is_on", False))
        t_effs.append(t_eff)
        local_pts.append((dt_loc, t_eff, is_on))

    band_low = target_temp - hyst
    band_high = target_temp + hyst
    all_vals = t_effs + [band_low, band_high, target_temp]
    y_min = math.floor((min(all_vals) - 0.3) * 2.0) / 2.0
    y_max = math.ceil((max(all_vals) + 0.3) * 2.0) / 2.0
    if y_max <= y_min:
        y_max = y_min + 1.0

    total_sec = max(60.0, (end_local - start_local).total_seconds())

    def sx(dt_val: datetime) -> float:
        ratio = (dt_val - start_local).total_seconds() / total_sec
        ratio = max(0.0, min(1.0, ratio))
        return ml + ratio * pw

    def sy(temp_val: float) -> float:
        ratio = (temp_val - y_min) / (y_max - y_min)
        return mt + (1.0 - ratio) * ph

    svg_parts: list[str] = [
        f'<svg viewBox="0 0 {int(w)} {int(h)}" width="100%" style="display:block;height:auto" role="img" aria-label="График температуры">',
        f'<rect x="{ml}" y="{mt}" width="{pw}" height="{ph}" fill="#fafbfc" stroke="#e1e4e8" stroke-width="1"/>',
    ]

    # ON intervals shading
    for idx, (dt_loc, _, is_on) in enumerate(local_pts):
        if not is_on:
            continue
        x1 = sx(dt_loc)
        if idx + 1 < len(local_pts):
            dt_next = min(end_local, local_pts[idx + 1][0])
        else:
            dt_next = min(end_local, dt_loc + timedelta(minutes=10))
        x2 = sx(dt_next)
        if x2 > x1:
            svg_parts.append(
                f'<rect x="{x1:.1f}" y="{mt:.1f}" width="{x2 - x1:.1f}" height="{ph:.1f}" fill="#dbeafe" opacity="0.75"/>'
            )

    # Comfort corridor band
    y_bh = sy(band_high)
    y_bl = sy(band_low)
    svg_parts.append(
        f'<rect x="{ml:.1f}" y="{y_bh:.1f}" width="{pw:.1f}" height="{max(1.0, y_bl - y_bh):.1f}" fill="#dcfce7" opacity="0.65"/>'
    )

    # Horizontal grid & Y labels (step 0.5 C)
    y_tick = y_min
    while y_tick <= y_max + 1e-6:
        yy = sy(y_tick)
        svg_parts.append(
            f'<line x1="{ml:.1f}" y1="{yy:.1f}" x2="{ml + pw:.1f}" y2="{yy:.1f}" stroke="#e5e8ec" stroke-width="0.8"/>'
        )
        svg_parts.append(
            f'<text x="{ml - 4:.1f}" y="{yy + 3:.1f}" text-anchor="end" font-size="9.5" fill="#57606a">{y_tick:.1f}</text>'
        )
        y_tick += 0.5

    # X axis ticks (5 ticks)
    for step_i in range(5):
        frac = step_i / 4.0
        dt_tick = start_local + timedelta(seconds=total_sec * frac)
        xx = ml + pw * frac
        svg_parts.append(
            f'<line x1="{xx:.1f}" y1="{mt:.1f}" x2="{xx:.1f}" y2="{mt + ph:.1f}" stroke="#eef1f4" stroke-width="0.8"/>'
        )
        anchor = "start" if step_i == 0 else ("end" if step_i == 4 else "middle")
        svg_parts.append(
            f'<text x="{xx:.1f}" y="{mt + ph + 15:.1f}" text-anchor="{anchor}" font-size="9.5" fill="#57606a">{dt_tick.strftime("%H:%M")}</text>'
        )

    # Target line
    y_tgt = sy(target_temp)
    svg_parts.append(
        f'<line x1="{ml:.1f}" y1="{y_tgt:.1f}" x2="{ml + pw:.1f}" y2="{y_tgt:.1f}" stroke="#16a34a" stroke-width="1.3" stroke-dasharray="4,3"/>'
    )

    # Temperature polyline & dots
    if local_pts:
        poly_coords = " ".join(f"{sx(dt_loc):.1f},{sy(t_eff):.1f}" for dt_loc, t_eff, _ in local_pts)
        svg_parts.append(
            f'<polyline fill="none" stroke="#1d4ed8" stroke-width="2" stroke-linejoin="round" stroke-linecap="round" points="{poly_coords}"/>'
        )
        for dt_loc, t_eff, _ in local_pts:
            svg_parts.append(
                f'<circle cx="{sx(dt_loc):.1f}" cy="{sy(t_eff):.1f}" r="2.2" fill="#1d4ed8"/>'
            )

    svg_parts.append("</svg>")

    n_pts = len(local_pts)
    if n_pts > 0:
        in_corr = sum(1 for _, t_eff, _ in local_pts if band_low - 1e-6 <= t_eff <= band_high + 1e-6)
        on_cnt = sum(1 for _, _, is_on in local_pts if is_on)
        stats = {
            "minmax": f"{min(t_effs):.1f} / {max(t_effs):.1f} °C",
            "corridor": f"{round(100.0 * in_corr / n_pts)}%",
            "on_pct": f"{round(100.0 * on_cnt / n_pts)}%",
            "count": str(n_pts),
        }
    else:
        stats = {"minmax": "—", "corridor": "—", "on_pct": "—", "count": "0"}

    return "".join(svg_parts), stats


def _render_history_tab(
    user_id: str,
    devices: list[dict[str, Any]],
    rules_by_id: dict[str, dict[str, Any]],
    q_params: dict[str, str],
    active_tz: ZoneInfo,
) -> str:
    if not devices:
        return '<p class="meta">Нет подключённых устройств для отображения истории.</p>'

    ordered = sorted(
        devices,
        key=lambda d: (str(d.get("device_name") or "").lower(), str(d.get("device_id") or "")),
    )
    req_dev_id = str(q_params.get("device_id") or "").strip()
    selected_dev = next((d for d in ordered if str(d.get("device_id") or "").strip() == req_dev_id), ordered[0])
    dev_id = str(selected_dev.get("device_id") or "").strip()
    rule = rules_by_id.get(dev_id) or {}
    win_start = normalize_hhmm(rule.get("window_start"))
    win_end = normalize_hhmm(rule.get("window_end"))

    min_ts, max_ts = load_ic_telemetry_bounds(user_id, dev_id, wait_timeout=1.5)
    min_date_obj = _telemetry_dt_to_interval_date(min_ts.astimezone(active_tz), win_start, win_end) if min_ts else None
    max_date_obj = _telemetry_dt_to_interval_date(max_ts.astimezone(active_tz), win_start, win_end) if max_ts else None

    default_date = max_date_obj or datetime.now(active_tz).date()
    req_date_str = str(q_params.get("date") or "").strip()
    selected_date = default_date
    if req_date_str:
        try:
            parsed_d = date.fromisoformat(req_date_str)
            if min_date_obj and parsed_d < min_date_obj:
                parsed_d = min_date_obj
            if max_date_obj and parsed_d > max_date_obj:
                parsed_d = max_date_obj
            selected_date = parsed_d
        except ValueError:
            selected_date = default_date

    start_local, end_local, interval_label = _interval_bounds_for_date(
        selected_date, win_start, win_end, active_tz
    )
    points = load_ic_telemetry_range(
        user_id,
        dev_id,
        start_local.astimezone(timezone.utc),
        end_local.astimezone(timezone.utc),
        wait_timeout=2.0,
    )

    season_mode = str(selected_dev.get("season_mode") or "winter")
    temp_offset = resolve_seasonal_temp_offset(rule, season_mode)
    target_temp = _parse_target_temp(selected_dev.get("target_temp_c"), 24.0)
    try:
        hyst = float(rule.get("hysteresis_c") if rule.get("hysteresis_c") is not None else 1.0)
        if not math.isfinite(hyst) or hyst <= 0:
            hyst = 1.0
    except Exception:
        hyst = 1.0

    dev_options = []
    for d in ordered:
        did = str(d.get("device_id") or "").strip()
        dname = str(d.get("device_name") or did or "Устройство").strip()
        sel = "selected" if did == dev_id else ""
        dev_options.append(f'<option value="{html.escape(did)}" {sel}>{html.escape(dname)}</option>')

    min_attr = f' min="{min_date_obj.isoformat()}"' if min_date_obj else ""
    max_attr = f' max="{max_date_obj.isoformat()}"' if max_date_obj else ""

    filter_html = f"""<form method="get" action="/settings" class="hist-box">
<input type="hidden" name="tab" value="history">
<div class="row">
  <div>
    <label for="hist_dev" style="margin-top:0">Кондиционер</label>
    <select id="hist_dev" name="device_id" onchange="this.form.submit()">{"".join(dev_options)}</select>
  </div>
  <div>
    <label for="hist_date" style="margin-top:0">Дата интервала</label>
    <input type="date" id="hist_date" name="date" value="{selected_date.isoformat()}"{min_attr}{max_attr} onchange="this.form.submit()">
  </div>
</div>
<noscript><button type="submit" style="margin-top:8px">Показать</button></noscript>
</form>"""

    win_desc = f"{win_start}–{win_end}" if (win_start and win_end) else "24/7"
    sub_html = (
        f'<div class="hist-sub">Интервал: <code>{html.escape(interval_label)}</code> '
        f'(окно {html.escape(win_desc)}, цель {target_temp:.1f} ± {hyst:.2f} °C, поправка {temp_offset:+.2f} °C)</div>'
    )

    if not points:
        chart_html = '<div class="hist-chart-wrap"><p class="meta" style="margin:12px 4px">Нет данных телеметрии за выбранный интервал.</p></div>'
        stats = {"minmax": "—", "corridor": "—", "on_pct": "—", "count": "0"}
    else:
        svg_html, stats = _render_history_svg(
            points, start_local, end_local, active_tz, target_temp, hyst, temp_offset
        )
        chart_html = (
            '<div class="hist-chart-wrap">'
            f'{svg_html}'
            '<div class="hist-legend">'
            '<span><i class="leg-sw" style="background:#1d4ed8"></i>T_eff (°C)</span>'
            '<span><i class="leg-sw" style="background:#16a34a"></i>Цель</span>'
            '<span><i class="leg-sw" style="background:#dcfce7;border:1px solid #86efac"></i>Коридор</span>'
            '<span><i class="leg-sw" style="background:#dbeafe;border:1px solid #93c5fd"></i>Работа ON</span>'
            '</div></div>'
        )

    stats_html = (
        '<div class="hist-stats">'
        f'<div class="stat-card"><div class="stat-lbl">T_eff мин / макс</div><div class="stat-val">{html.escape(stats["minmax"])}</div></div>'
        f'<div class="stat-card"><div class="stat-lbl">В коридоре</div><div class="stat-val">{html.escape(stats["corridor"])}</div></div>'
        f'<div class="stat-card"><div class="stat-lbl">Работа ON</div><div class="stat-val">{html.escape(stats["on_pct"])}</div></div>'
        f'<div class="stat-card"><div class="stat-lbl">Точек</div><div class="stat-val">{html.escape(stats["count"])}</div></div>'
        '</div>'
    )
    return filter_html + sub_html + chart_html + stats_html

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

    q_params = _query_params(event)
    raw_tab = str(q_params.get("tab") or "").strip().lower() if method != "POST" else "settings"
    active_tab = raw_tab if raw_tab in ("params", "history") else "settings"

    active_tz_name = get_active_tz_name()
    active_tz = get_active_tz()
    now_local = datetime.now(active_tz)
    local_time_str = now_local.strftime("%Y-%m-%d %H:%M:%S %Z (UTC%z)")

    tabs_html = (
        '<div class="tabs">'
        f'<a class="tab {"active" if active_tab == "settings" else ""}" href="/settings">Настройки</a>'
        f'<a class="tab {"active" if active_tab == "params" else ""}" href="/settings?tab=params">Параметры</a>'
        f'<a class="tab {"active" if active_tab == "history" else ""}" href="/settings?tab=history">История</a>'
        '</div>'
    )

    existing = load_ic_devices(user_id, wait_timeout=1.5)
    rules_by_id = load_ic_regulation_rules(user_id, wait_timeout=1.5)

    if active_tab == "params":
        ctrl_by_id: dict[str, dict[str, Any]] = {}
        for d in existing:
            did = str(d.get("device_id") or "").strip()
            if did:
                ctrl_by_id[did] = load_ic_control_state(user_id, did, wait_timeout=1.5)
        main_html = _render_device_params_tables(existing, rules_by_id, ctrl_by_id, active_tz)
    elif active_tab == "history":
        main_html = _render_history_tab(user_id, existing, rules_by_id, q_params, active_tz)
    else:
        tz_options_html = _render_timezone_select(active_tz_name)
        hubs = list_tuya_ir_hubs_with_acs(user_id=user_id)
        blocks_html, total_count = _render_device_selection_blocks(
            hubs,
            existing,
            rules_by_id=rules_by_id,
            show_window_fields=True,
        )
        main_html = f"""<form method="post" action="/settings">
<input type="hidden" name="action" value="save">
<input type="hidden" name="count" value="{total_count}">
<div class="hub">
  <label for="tz_name">Часовой пояс (для логов и окон времени)</label>
  <select id="tz_name" name="tz_name">{tz_options_html}</select>
</div>
{blocks_html}
<button type="submit">Сохранить настройки</button>
</form>"""

    body = f"""<h1>Настройки smart-ic</h1>
<p class="meta">Пользователь: <code>{html.escape(user_id)}</code></p>
<p class="meta">Локальное время: <code>{html.escape(local_time_str)}</code></p>
{tabs_html}
{notice}
{main_html}
<form method="post" action="/settings">
<input type="hidden" name="action" value="logout">
<button type="submit" class="sec">Выйти</button>
</form>"""
    return _html_page("Настройки smart-ic", body, extra_headers)
# BUILD_END: bld-20261210T1204Z-8d3f1a62 | src/yandex_oauth.py | avoid double temp_offset on temperature_c in /settings?tab=history chart
