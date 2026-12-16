# FILE_BUILD: bld-20261216T0932Z-5a6b7c8d | src/yandex_oauth.py
import base64
import binascii
import copy
import hashlib
import hmac
import html
import json
import math
import os
import time
import threading
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from config import (
    DEFAULT_USER_ID,
    HYSTERESIS_MAX_C,
    HYSTERESIS_MIN_C,
    SECRET_KEY,
    SECRET_SCOPE,
    SETTINGS_COOKIE_NAME,
    SETTINGS_TOKEN_TTL_SEC,
    TEMP_MAX_C,
    TEMP_MIN_C,
    TEMP_OFFSET_MAX_C,
    TEMP_OFFSET_MIN_C,
)
from settings_ui import (
    _html_page,
    _parse_target_temp,
    _parse_temp_offset,
    _render_control_tab,
    _render_device_params_tables,
    _render_device_selection_blocks,
    _render_history_tab,
    _render_no_devices_notice,
    _render_profiles_tab,
    _render_timezone_select,
    _select_active_device,
    _toast_html,
)
from storage import (
    append_log,
    apply_ic_room_profile,
    compute_next_window_boundary_utc,
    default_ic_regulation_rule,
    get_active_tz,
    get_active_tz_name,
    get_secret,
    hash_password,
    is_rule_matching_profile,
    load_ic_control_state,
    load_ic_devices,
    load_ic_regulation_rules,
    load_ic_room_profiles,
    load_ic_telemetry_bounds,
    load_ic_telemetry_range,
    normalize_hhmm,
    save_ic_room_profile,
    set_secret,
    sync_ic_devices,
    upsert_ic_control_state,
    upsert_ic_device,
    upsert_ic_regulation_rule,
)
from tuya_client import list_tuya_ir_hubs_with_acs, send_ir_ac_power
from yandex_ui_api import handle_action as uya_handle_action


_EPHEMERAL_TOKEN_KEY = ""


def _token_key() -> bytes:
    global _EPHEMERAL_TOKEN_KEY
    key = get_secret(SECRET_SCOPE, "token_secret_key", SECRET_KEY)
    val = str(key or SECRET_KEY or "").strip()
    if not val:
        if not _EPHEMERAL_TOKEN_KEY:
            _EPHEMERAL_TOKEN_KEY = os.urandom(32).hex()
        val = _EPHEMERAL_TOKEN_KEY
    return val.encode("utf-8")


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
    except (ValueError, TypeError, KeyError, json.JSONDecodeError, binascii.Error, UnicodeDecodeError):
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
        except (ValueError, TypeError, binascii.Error, UnicodeEncodeError):
            return None, False

    if isinstance(body_raw, str):
        s = body_raw.strip()
        if not s:
            return ({}, True) if allow_form_qs else (dict(event), True)

        if not allow_form_qs or s.startswith("{") or s.startswith("["):
            try:
                parsed = json.loads(s)
                return (parsed if isinstance(parsed, dict) else {}), True
            except (json.JSONDecodeError, TypeError, ValueError):
                return None, False

        try:
            parsed = {
                k: v[0] if len(v) == 1 else v
                for k, v in urllib.parse.parse_qs(s, keep_blank_values=True).items()
            }
            return parsed, True
        except (ValueError, TypeError):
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
    expected_login = get_secret(SECRET_SCOPE, "oauth_login", "")
    expected_hash = get_secret(SECRET_SCOPE, "oauth_password_hash", "")
    if not expected_login or not expected_hash:
        return False
    if login.strip().lower() != expected_login.strip().lower():
        return False
    return hmac.compare_digest(hash_password(password), expected_hash)


def _collect_selected_devices(form: dict[str, Any]) -> list[dict[str, Any]]:
    try:
        total = int(form.get("count") or 0)
    except (TypeError, ValueError):
        total = 0
    selected: list[dict[str, Any]] = []
    for idx in range(max(0, total)):
        if str(form.get(f"use_{idx}") or "") != "1":
            continue
        dev_id = str(form.get(f"id_{idx}") or "").strip()
        if not dev_id:
            continue
        item: dict[str, Any] = {
            "device_id": dev_id,
            "ir_hub_id": str(form.get(f"hub_{idx}") or "").strip(),
            "sensor_id": str(form.get(f"sensor_{idx}") or "").strip(),
            "device_name": str(form.get(f"name_{idx}") or dev_id).strip() or dev_id,
        }
        if f"season_{idx}" in form:
            season = str(form.get(f"season_{idx}") or "winter").strip().lower()
            item["season_mode"] = "summer" if season == "summer" else "winter"
        if f"target_{idx}" in form:
            item["target_temp_c"] = _parse_target_temp(form.get(f"target_{idx}"), 24.0)
        if f"win_start_{idx}" in form or f"win_end_{idx}" in form:
            win_s = normalize_hhmm(form.get(f"win_start_{idx}"))
            win_e = normalize_hhmm(form.get(f"win_end_{idx}"))
            if not win_s or not win_e:
                win_s, win_e = "", ""
            item["window_start"] = win_s
            item["window_end"] = win_e
        if f"offset_winter_{idx}" in form:
            item["temp_offset_winter_c"] = _parse_temp_offset(form.get(f"offset_winter_{idx}"), 0.0)
        if f"offset_summer_{idx}" in form:
            item["temp_offset_summer_c"] = _parse_temp_offset(form.get(f"offset_summer_{idx}"), 0.0)
        selected.append(item)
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
<label>Логин</label><input type="text" name="login" required>
<label>Пароль</label><input type="password" name="password" required>
<button type="submit">Найти устройства</button>
</form>"""
    return _html_page("Авторизация smart-ic", body)


def handle_oauth_authorize_post(event: dict[str, Any]) -> dict[str, Any]:
    form = _parse_form_or_json(event)
    step = str(form.get("step") or "login")
    redirect_uri = str(form.get("redirect_uri") or "")
    state = str(form.get("state") or "")

    if step == "login":
        login = str(form.get("login") or "").strip()
        password = str(form.get("password") or "")
        if not _verify_login(login, password):
            body = f"""<h1>Подключение smart-ic</h1>
<div class="err">Неверный логин или пароль.</div>
<form method="post" action="/oauth/authorize">
<input type="hidden" name="step" value="login">
<input type="hidden" name="redirect_uri" value="{html.escape(redirect_uri)}">
<input type="hidden" name="state" value="{html.escape(state)}">
<label>Логин</label><input type="text" name="login" value="{html.escape(login)}" required>
<label>Пароль</label><input type="password" name="password" required>
<button type="submit">Войти</button>
</form>"""
            return _html_page("Авторизация smart-ic", body)

        user_id = _resolve_user_id(login)
        existing = load_ic_devices(user_id, wait_timeout=1.5)
        rules_by_id = load_ic_regulation_rules(user_id, wait_timeout=1.5)
        hubs = list_tuya_ir_hubs_with_acs(user_id=user_id)
        blocks_html, total_count = _render_device_selection_blocks(
            hubs, existing, rules_by_id=rules_by_id, show_window_fields=True
        )
        auth_token = pack_token({"user_id": user_id, "ts": int(time.time())})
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

    session = unpack_token(str(form.get("auth_token") or ""))
    if not session or not session.get("user_id"):
        return _html_page("Ошибка", '<div class="err">Сессия авторизации истекла.</div>')

    user_id = str(session["user_id"])
    selected = _collect_selected_devices(form)
    sync_ic_devices(user_id, selected, wait_timeout=2.0)
    code = pack_token({"user_id": user_id, "ts": int(time.time())})
    sep = "&" if "?" in redirect_uri else "?"
    target = f"{redirect_uri}{sep}code={urllib.parse.quote(code)}&state={urllib.parse.quote(state)}"
    return {"statusCode": 302, "headers": {"Location": target}, "body": ""}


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
    resp = {"access_token": access_token, "token_type": "bearer", "expires_in": SETTINGS_TOKEN_TTL_SEC, "refresh_token": access_token}
    return {"statusCode": 200, "headers": {"Content-Type": "application/json"}, "body": json.dumps(resp)}


def _extract_uya_action_error(res: dict[str, Any] | None) -> tuple[bool, str]:
    if not isinstance(res, dict):
        return False, "нет ответа от обработчика"
    devs = (res.get("payload") or {}).get("devices") if isinstance(res.get("payload"), dict) else None
    if not isinstance(devs, list) or not devs:
        return False, "устройство не найдено"
    caps = devs[0].get("capabilities") if isinstance(devs[0], dict) else None
    if not isinstance(caps, list) or not caps:
        return False, "команда не выполнена"
    for c in caps:
        ar = ((c.get("state") or {}).get("action_result") or {}) if isinstance(c, dict) else {}
        if ar.get("status") != "DONE":
            code = str(ar.get("error_code") or "ERROR")
            msg = str(ar.get("error_message") or "").strip()
            return False, f"{code}: {msg}" if msg else code
    return True, ""


def _load_ico_bytes() -> bytes:
    ico_path = Path(__file__).resolve().parent / "assets" / "smart-ic.ico"
    return ico_path.read_bytes() if ico_path.is_file() else b""


def _serve_pwa_asset(q_params: dict[str, str]) -> dict[str, Any] | None:
    if q_params.get("manifest") == "1":
        manifest = {
            "name": "smart-ic Управление",
            "short_name": "smart-ic",
            "start_url": "/settings?tab=control",
            "scope": "/settings",
            "display": "standalone",
            "background_color": "#f7f8fa",
            "theme_color": "#1f6feb",
            "icons": [
                {"src": "/settings?icon=192", "sizes": "192x192", "type": "image/png", "purpose": "any"},
                {"src": "/settings?icon=512", "sizes": "512x512", "type": "image/png", "purpose": "any"},
            ],
        }
        return {"statusCode": 200, "headers": {"Content-Type": "application/manifest+json; charset=utf-8"}, "body": json.dumps(manifest, ensure_ascii=False)}

    icon_q = q_params.get("icon")
    if icon_q in ("ico", "192", "512", "180"):
        if icon_q == "ico":
            ico_bytes = _load_ico_bytes()
            if not ico_bytes:
                return {"statusCode": 404, "headers": {"Content-Type": "text/plain; charset=utf-8"}, "body": "icon_not_found"}
            return {"statusCode": 200, "headers": {"Content-Type": "image/x-icon", "Cache-Control": "public, max-age=86400"}, "body": base64.b64encode(ico_bytes).decode("ascii"), "isBase64Encoded": True}
        png_name = "smart-ic-512.png" if icon_q == "512" else "smart-ic-192.png"
        png_path = Path(__file__).resolve().parent / "assets" / png_name
        if not png_path.is_file():
            return {"statusCode": 404, "headers": {"Content-Type": "text/plain; charset=utf-8"}, "body": "icon_not_found"}
        return {"statusCode": 200, "headers": {"Content-Type": "image/png", "Cache-Control": "public, max-age=86400"}, "body": base64.b64encode(png_path.read_bytes()).decode("ascii"), "isBase64Encoded": True}

    if q_params.get("sw") == "1":
        sw_js = (
            "self.addEventListener('install', function(){self.skipWaiting();});"
            "self.addEventListener('activate', function(e){e.waitUntil(self.clients.claim());});"
            "self.addEventListener('fetch', function(){});"
        )
        return {"statusCode": 200, "headers": {"Content-Type": "application/javascript; charset=utf-8"}, "body": sw_js}
    return None


def _authenticate_settings_request(
    event: dict[str, Any],
    method: str,
    form: dict[str, Any],
) -> tuple[str | None, dict[str, str], dict[str, Any] | None]:
    if method == "POST" and form.get("action") == "logout":
        clear_cookie = f"{SETTINGS_COOKIE_NAME}=; Path=/; Max-Age=0; HttpOnly; Secure; SameSite=Lax"
        return None, {}, _html_page("Настройки smart-ic", '<h1>Вы вышли из настроек</h1><p><a href="/settings">Войти снова</a></p>', {"Set-Cookie": clear_cookie})

    auth_cookie = unpack_token(_cookies(event).get(SETTINGS_COOKIE_NAME, ""))
    if auth_cookie and auth_cookie.get("user_id"):
        return str(auth_cookie["user_id"]), {}, None

    if method == "POST" and form.get("action") == "login":
        login = str(form.get("login") or "").strip()
        password = str(form.get("password") or "")
        if not _verify_login(login, password):
            return None, {}, _html_page(
                "Вход в настройки smart-ic",
                '<h1>Настройки smart-ic</h1><div class="err">Неверный логин или пароль.</div>'
                '<form method="post" action="/settings"><input type="hidden" name="action" value="login">'
                '<label>Логин</label><input type="text" name="login" required>'
                '<label>Пароль</label><input type="password" name="password" required>'
                '<button type="submit">Войти</button></form>',
            )
        user_id = _resolve_user_id(login)
        cookie_val = pack_token({"user_id": user_id, "ts": int(time.time())})
        return user_id, {"Set-Cookie": f"{SETTINGS_COOKIE_NAME}={cookie_val}; Path=/; Max-Age={SETTINGS_TOKEN_TTL_SEC}; HttpOnly; Secure; SameSite=Lax"}, None

    return None, {}, _html_page(
        "Вход в настройки smart-ic",
        '<h1>Настройки smart-ic</h1><form method="post" action="/settings"><input type="hidden" name="action" value="login">'
        '<label>Логин</label><input type="text" name="login" required>'
        '<label>Пароль</label><input type="password" name="password" required>'
        '<button type="submit">Войти</button></form>',
    )


def _handle_post_save(form: dict[str, Any], user_id: str) -> str:
    req_tz = str(form.get("tz_name") or "").strip()
    tz_msg, tz_err = "", ""
    if req_tz and req_tz != get_active_tz_name():
        try:
            ZoneInfo(req_tz)
            if set_secret(SECRET_SCOPE, "tz_name", req_tz, wait_timeout=1.5):
                append_log(user_id, "settings_timezone_updated", {"tz_name": req_tz}, level="info")
                tz_msg = f" Часовой пояс: {req_tz}."
            else:
                tz_err = " Не удалось сохранить часовой пояс в YDB."
        except (ZoneInfoNotFoundError, KeyError, ValueError):
            tz_err = f" Некорректный часовой пояс: {req_tz}."

    selected = _collect_selected_devices(form)
    saved_count, deleted_count = sync_ic_devices(user_id, selected, wait_timeout=2.0)
    existing_rules_now = load_ic_regulation_rules(user_id, wait_timeout=1.5)
    rules_created = 0
    for item in selected:
        did = str(item.get("device_id") or "").strip()
        if did and did not in existing_rules_now:
            dname = str(item.get("device_name") or did).strip()
            if upsert_ic_regulation_rule(user_id, did, default_ic_regulation_rule(user_id, did, dname), wait_timeout=1.5):
                rules_created += 1
    append_log(user_id, "settings_devices_saved", {"saved": saved_count, "deleted": deleted_count, "rules_created": rules_created}, level="info")
    if tz_err:
        return _toast_html("err", f"Привязки сохранены ({saved_count}), но возникла ошибка:{tz_err}")
    return _toast_html("ok", f"Привязки сохранены (устройств: {saved_count}, удалено: {deleted_count}).{tz_msg}")


def _handle_post_control_cmd(form: dict[str, Any], user_id: str, req_dev_id: str) -> str:
    caps: list[dict[str, Any]] = []
    power_cmd = str(form.get("power_cmd") or "").strip().lower()
    if power_cmd in ("on", "off"):
        caps.append({"type": "devices.capabilities.on_off", "state": {"instance": "on", "value": power_cmd == "on"}})
    if "thermostat_cmd" in form:
        tmode = str(form.get("thermostat_cmd") or "").strip().lower()
        if tmode in ("heat", "cool"):
            caps.append({"type": "devices.capabilities.mode", "state": {"instance": "thermostat", "value": tmode}})
    if "target_cmd" in form:
        caps.append({"type": "devices.capabilities.range", "state": {"instance": "temperature", "value": _parse_target_temp(form.get("target_cmd"), 24.0)}})
    if not caps:
        return _toast_html("err", "Не переданы параметры команды.")
    res = uya_handle_action(user_id=user_id, request_id=f"ui-{int(time.time())}", payload={"payload": {"devices": [{"id": req_dev_id, "capabilities": caps}]}})
    all_done, err_diag = _extract_uya_action_error(res)
    return _toast_html("ok", "Команда выполнена.") if all_done else _toast_html("err", f"Ошибка отправки команды на устройство: {err_diag}.")


def _handle_post_cycle_override(mode_cmd: str, user_id: str, req_dev_id: str, target_dev: dict[str, Any]) -> str:
    rules_now = load_ic_regulation_rules(user_id, wait_timeout=1.5)
    cur_rule = rules_now.get(req_dev_id) or default_ic_regulation_rule(user_id, req_dev_id, str(target_dev.get("device_name") or req_dev_id))
    now_utc = datetime.now(timezone.utc)
    now_local = now_utc.astimezone(get_active_tz())
    until_dt = compute_next_window_boundary_utc(
        now_local, normalize_hhmm(cur_rule.get("window_start")), normalize_hhmm(cur_rule.get("window_end")), "end" if mode_cmd == "cycle_start" else "start"
    )
    if until_dt is None:
        return _toast_html("err", "Для круглосуточного режима (24/7) границы окна не заданы.")
    until_iso = until_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    now_iso = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
    until_hhmm = until_dt.astimezone(get_active_tz()).strftime("%H:%M")
    cur_ctrl = load_ic_control_state(user_id, req_dev_id, wait_timeout=1.5)
    if mode_cmd == "cycle_start":
        new_ctrl = {**cur_ctrl, "fsm_state": "ACTIVE_ON" if bool(target_dev.get("assumed_is_on", False)) else "IDLE_OFF", "hold_until": None, "window_reset_at": now_iso, "window_override_mode": "force_in", "window_override_until": until_iso, "last_reason": "manual_cycle_start"}
        saved_ok = upsert_ic_control_state(user_id, req_dev_id, new_ctrl, wait_timeout=1.5)
        append_log(user_id, "ic_window_override", {"device_id": req_dev_id, "mode": "force_in", "until": until_iso, "ok": saved_ok})
        return _toast_html("ok", f"Цикл запущен досрочно (до {until_hhmm}).") if saved_ok else _toast_html("err", "Ошибка: не удалось сохранить состояние цикла в YDB.")

    off_ok = True
    if bool(target_dev.get("assumed_is_on", False)):
        season_raw = str(target_dev.get("season_mode") or "winter").strip().lower()
        ir_res = send_ir_ac_power(str(target_dev.get("ir_hub_id") or "").strip(), req_dev_id, turn_on=False, season_mode="summer" if season_raw in ("summer", "cool") else "winter", user_id=user_id, timeout=2.0)
        off_ok = bool(ir_res.get("ok"))
        if off_ok:
            target_dev["assumed_is_on"] = False
            upsert_ic_device(user_id, target_dev, wait_timeout=1.5)
    new_ctrl = {**cur_ctrl, "fsm_state": "OUT_OF_WINDOW", "hold_until": None, "hold_started_at": None, "hold_start_temp_c": None, "window_reset_at": None, "window_override_mode": "force_out", "window_override_until": until_iso, "last_reason": "manual_cycle_stop"}
    saved_ok = upsert_ic_control_state(user_id, req_dev_id, new_ctrl, wait_timeout=1.5)
    append_log(user_id, "ic_window_override", {"device_id": req_dev_id, "mode": "force_out", "until": until_iso, "off_ok": off_ok, "ok": saved_ok})
    if saved_ok and off_ok:
        return _toast_html("ok", f"Цикл завершён досрочно (до {until_hhmm}).")
    if saved_ok:
        return _toast_html("err", f"Цикл завершён (до {until_hhmm}), но команда OFF не прошла.")
    return _toast_html("err", "Ошибка: не удалось сохранить завершение цикла в YDB.")


def _handle_post_control_modes(form: dict[str, Any], user_id: str, req_dev_id: str, target_dev: dict[str, Any]) -> str:
    mode_cmd = str(form.get("mode_cmd") or "").strip().lower()
    if mode_cmd in ("vac_on", "vac_off"):
        res_vac = uya_handle_action(user_id=user_id, request_id=f"ui-vac-{int(time.time())}", payload={"payload": {"devices": [{"id": req_dev_id, "capabilities": [{"type": "devices.capabilities.toggle", "state": {"instance": "pause", "value": mode_cmd == "vac_on"}}]}]}})
        vac_done, vac_diag = _extract_uya_action_error(res_vac)
        if not vac_done:
            return _toast_html("err", f"Ошибка переключения режима «Отпуск»: {vac_diag}.")
        return _toast_html("ok", "Режим «Отпуск» включён." if mode_cmd == "vac_on" else "Режим «Отпуск» выключен.")
    if mode_cmd in ("cycle_start", "cycle_stop"):
        return _handle_post_cycle_override(mode_cmd, user_id, req_dev_id, target_dev)
    return _toast_html("err", f"Неизвестная команда режима: {mode_cmd or '—'}.")


def _parse_and_validate_control_params(
    form: dict[str, Any],
    cur_rule: dict[str, Any],
    target_dev: dict[str, Any],
) -> tuple[float, list[str]]:
    raw_ws, raw_we = str(form.get("win_start") or "").strip(), str(form.get("win_end") or "").strip()
    win_s, win_e = normalize_hhmm(raw_ws), normalize_hhmm(raw_we)
    val_errs: list[str] = []
    if (raw_ws and not win_s) or (raw_we and not win_e):
        val_errs.append("некорректный формат времени окна (ожидается HH:MM)")
    elif bool(win_s) != bool(win_e):
        val_errs.append("укажите обе границы окна регулирования или очистите оба поля")
    else:
        cur_rule["window_start"], cur_rule["window_end"] = win_s, win_e

    for off_field, rule_key, off_lbl in (("offset_winter", "temp_offset_winter_c", "калибровка Зима"), ("offset_summer", "temp_offset_summer_c", "калибровка Лето")):
        if off_field in form:
            try:
                ov = float(str(form.get(off_field) or "").strip())
                if math.isfinite(ov) and TEMP_OFFSET_MIN_C <= ov <= TEMP_OFFSET_MAX_C:
                    cur_rule[rule_key] = round(ov, 1)
                else:
                    val_errs.append(f"{off_lbl} должна быть от -10 до 10 °C")
            except (TypeError, ValueError):
                val_errs.append(f"некорректный формат поля «{off_lbl}»")

    if "hysteresis_c" in form:
        try:
            h_val = float(form.get("hysteresis_c") or 0)
            if math.isfinite(h_val) and HYSTERESIS_MIN_C <= h_val <= HYSTERESIS_MAX_C:
                cur_rule["hysteresis_c"] = round(h_val, 2)
            else:
                val_errs.append("гистерезис должен быть от 0.1 до 5.0 °C")
        except (TypeError, ValueError):
            val_errs.append("некорректный формат гистерезиса")

    new_target_t = float(target_dev.get("target_temp_c") or 24.0)
    if "target_temp_c" in form:
        try:
            tv = float(str(form.get("target_temp_c") or "").strip())
            if math.isfinite(tv) and TEMP_MIN_C <= tv <= TEMP_MAX_C:
                new_target_t = round(tv * 2.0) / 2.0
            else:
                val_errs.append("целевая температура должна быть от 16 до 30 °C")
        except (TypeError, ValueError):
            val_errs.append("некорректный формат целевой температуры")
    if "predictive_enabled_present" in form or "predictive_enabled" in form:
        cur_rule["predictive_enabled"] = str(form.get("predictive_enabled") or "").strip().lower() in ("1", "true", "on", "yes")

    int_specs = (
        ("look_ahead_minutes", 0, 60, "горизонт прогноза (look_ahead_minutes)"),
        ("ols_window_minutes", 10, 180, "окно OLS (ols_window_minutes)"),
        ("min_points", 3, 30, "мин. точек (min_points)"),
        ("smooth_points", 1, 10, "сглаживание (smooth_points)"),
        ("min_hold_minutes", 5, 120, "удержание (min_hold_minutes)"),
        ("startup_delay_minutes", 0, 60, "задержка старта (startup_delay_minutes)"),
        ("max_on_minutes", 0, 360, "макс. ON (max_on_minutes)"),
        ("max_off_minutes", 0, 360, "макс. OFF (max_off_minutes)"),
        ("plateau_check_minutes", 0, 180, "проверка плато (plateau_check_minutes)"),
        ("plateau_rest_minutes", 5, 120, "отдых после плато (plateau_rest_minutes)"),
        ("max_retry_count", 0, 10, "лимит повторов (max_retry_count)"),
    )
    for fk, lo, hi, lbl in int_specs:
        if fk in form and str(form.get(fk) or "").strip() != "":
            try:
                iv = int(float(str(form.get(fk) or "").strip()))
                if lo <= iv <= hi:
                    cur_rule[fk] = iv
                else:
                    val_errs.append(f"{lbl} должен быть от {lo} до {hi}")
            except (TypeError, ValueError):
                val_errs.append(f"некорректный формат поля «{lbl}»")

    float_specs = (
        ("min_r2", 0.1, 0.99, 2, "мин. R² (min_r2)"),
        ("min_slope_c_h", 0.05, 5.0, 2, "мин. скорость (min_slope_c_h)"),
        ("overshoot_margin_c", 0.2, 5.0, 2, "запас cut-off (overshoot_margin_c)"),
        ("plateau_slope_c_h", 0.01, 1.0, 2, "порог плато (plateau_slope_c_h)"),
        ("gradient_check_min_delta_c", 0.05, 1.0, 2, "сдвиг градиента (gradient_check_min_delta_c)"),
    )
    for fk, lo, hi, dec, lbl in float_specs:
        if fk in form and str(form.get(fk) or "").strip() != "":
            try:
                fv = float(str(form.get(fk) or "").strip())
                if math.isfinite(fv) and lo <= fv <= hi:
                    cur_rule[fk] = round(fv, dec)
                else:
                    val_errs.append(f"{lbl} должен быть от {lo} до {hi}")
            except (TypeError, ValueError):
                val_errs.append(f"некорректный формат поля «{lbl}»")

    return new_target_t, val_errs


def _handle_post_control_params(form: dict[str, Any], user_id: str, req_dev_id: str, target_dev: dict[str, Any]) -> str:
    rules_now = load_ic_regulation_rules(user_id, wait_timeout=1.5)
    cur_rule = rules_now.get(req_dev_id) or default_ic_regulation_rule(user_id, req_dev_id, str(target_dev.get("device_name") or req_dev_id))
    new_target_t, val_errs = _parse_and_validate_control_params(form, cur_rule, target_dev)
    if val_errs:
        return _toast_html("err", f"Параметры не сохранены: {'; '.join(val_errs)}.")
    rule_ok = upsert_ic_regulation_rule(user_id, req_dev_id, cur_rule, wait_timeout=1.5)
    season_val = str(form.get("season_mode") or target_dev.get("season_mode") or "winter").strip().lower()
    target_dev["season_mode"] = "summer" if season_val == "summer" else "winter"
    target_dev["target_temp_c"] = new_target_t
    dev_ok = upsert_ic_device(user_id, target_dev, wait_timeout=1.5)
    if not rule_ok or not dev_ok:
        failed_parts = [p for p, ok_f in (("правило", rule_ok), ("профиль устройства", dev_ok)) if not ok_f]
        return _toast_html("err", f"Ошибка записи в YDB ({', '.join(failed_parts)}).")
    return _toast_html("ok", "Параметры контура сохранены.")


def _dispatch_settings_post(post_action: str, form: dict[str, Any], user_id: str, req_dev_id: str) -> tuple[str, str]:
    if post_action == "save":
        return "settings", _handle_post_save(form, user_id)
    if post_action not in ("control_cmd", "control_modes", "control_params", "control_apply_profile", "profile_save"):
        return "", ""
    post_tab = "profiles" if post_action in ("control_apply_profile", "profile_save", "control_params") else "control"
    devs_now = load_ic_devices(user_id, wait_timeout=1.5)
    target_dev = next((d for d in devs_now if str(d.get("device_id") or "").strip() == req_dev_id), None)
    if not target_dev:
        return post_tab, _toast_html("err", "Устройство не привязано или не найдено.")
    if post_action == "control_cmd":
        return post_tab, _handle_post_control_cmd(form, user_id, req_dev_id)
    if post_action == "control_modes":
        return post_tab, _handle_post_control_modes(form, user_id, req_dev_id, target_dev)
    if post_action == "control_apply_profile":
        ok, prof_label = apply_ic_room_profile(user_id, req_dev_id, str(form.get("profile_id") or "").strip(), wait_timeout=1.5)
        return post_tab, _toast_html("ok", f"Профиль «{prof_label}» применён.") if ok else _toast_html("err", f"Не удалось применить профиль ({prof_label}).")
    if post_action == "profile_save":
        ok, prof_label, _ = save_ic_room_profile(user_id, req_dev_id, str(form.get("profile_name") or "").strip(), str(form.get("description") or "").strip(), wait_timeout=1.5)
        return post_tab, _toast_html("ok", f"Профиль «{prof_label}» сохранён в БД.") if ok else _toast_html("err", f"Не удалось сохранить профиль ({prof_label}).")
    return post_tab, _handle_post_control_params(form, user_id, req_dev_id, target_dev)



_SETTINGS_CACHE_TTL_SEC = 25.0
_SETTINGS_TABLE_CACHE: dict[tuple[str, str, str], tuple[float, Any]] = {}
_SETTINGS_CACHE_LOCK = threading.Lock()


def _settings_cache_get(kind: str, user_id: str, sub_key: str, loader: Any) -> Any:
    key = (kind, user_id, sub_key)
    now = time.monotonic()
    with _SETTINGS_CACHE_LOCK:
        entry = _SETTINGS_TABLE_CACHE.get(key)
        if entry is not None and (now - entry[0]) < _SETTINGS_CACHE_TTL_SEC:
            return copy.deepcopy(entry[1])
    val = loader()
    with _SETTINGS_CACHE_LOCK:
        _SETTINGS_TABLE_CACHE[key] = (time.monotonic(), copy.deepcopy(val))
    return val


def _invalidate_settings_cache(user_id: str) -> None:
    with _SETTINGS_CACHE_LOCK:
        for k in [k for k in _SETTINGS_TABLE_CACHE if k[1] == user_id]:
            del _SETTINGS_TABLE_CACHE[k]

_TUYA_HUBS_CACHE_TTL_SEC = 90.0
_TUYA_HUBS_CACHE: dict[str, tuple[float, list[dict[str, Any]]]] = {}
_TUYA_HUBS_LOCK = threading.Lock()


def _get_cached_tuya_hubs(user_id: str, force_refresh: bool = False) -> list[dict[str, Any]]:
    now = time.monotonic()
    if not force_refresh:
        with _TUYA_HUBS_LOCK:
            entry = _TUYA_HUBS_CACHE.get(user_id)
            if entry is not None and (now - entry[0]) < _TUYA_HUBS_CACHE_TTL_SEC:
                return list(entry[1])
    hubs = list_tuya_ir_hubs_with_acs(user_id=user_id)
    with _TUYA_HUBS_LOCK:
        _TUYA_HUBS_CACHE[user_id] = (time.monotonic(), list(hubs))
    return hubs


def _render_active_settings_tab(
    active_tab: str,
    user_id: str,
    existing: list[dict[str, Any]],
    req_dev_id: str,
    q_params: dict[str, str],
    active_tz: ZoneInfo,
    active_tz_name: str,
) -> str:
    if active_tab in ("control", "params", "profiles", "history") and not existing:
        return _render_no_devices_notice()
    def _load_rules() -> dict[str, dict[str, Any]]:
        return _settings_cache_get("rules", user_id, "", lambda: load_ic_regulation_rules(user_id, wait_timeout=1.5))

    if active_tab in ("control", "params"):
        _, _, active_dev_id = _select_active_device(existing, req_dev_id)
        with ThreadPoolExecutor(max_workers=2) as pool:
            f_rules = pool.submit(_load_rules)
            f_ctrl = pool.submit(_settings_cache_get, "ctrl", user_id, active_dev_id, lambda: load_ic_control_state(user_id, active_dev_id, wait_timeout=1.5)) if active_dev_id else None
            rules_by_id = f_rules.result()
            ctrl_by_id = {active_dev_id: f_ctrl.result()} if f_ctrl else {}
        if active_tab == "control":
            return _render_control_tab(existing, rules_by_id, ctrl_by_id, req_dev_id)
        return _render_device_params_tables(existing, rules_by_id, ctrl_by_id, active_tz, req_dev_id=req_dev_id)
    if active_tab == "profiles":
        with ThreadPoolExecutor(max_workers=2) as pool:
            f_rules = pool.submit(_load_rules)
            f_prof = pool.submit(_settings_cache_get, "profiles", user_id, "", lambda: load_ic_room_profiles(user_id, wait_timeout=1.5))
            rules_by_id = f_rules.result()
            profiles = f_prof.result()
        return _render_profiles_tab(existing, rules_by_id, user_id, req_dev_id, active_tz, profiles, is_rule_matching_profile)
    if active_tab == "history":
        _, _, active_dev_id = _select_active_device(existing, str(q_params.get("device_id") or ""))
        with ThreadPoolExecutor(max_workers=2) as pool:
            f_rules = pool.submit(_load_rules)
            f_bounds = pool.submit(_settings_cache_get, "bounds", user_id, active_dev_id, lambda: load_ic_telemetry_bounds(user_id, active_dev_id, wait_timeout=1.5)) if active_dev_id else None
            rules_by_id = f_rules.result()
            pre_bounds = f_bounds.result() if f_bounds else (None, None)
        return _render_history_tab(user_id, existing, rules_by_id, q_params, active_tz, load_ic_telemetry_bounds, load_ic_telemetry_range, preloaded_bounds=pre_bounds)

    tz_options_html = _render_timezone_select(active_tz_name)
    force_tuya_refresh = str(q_params.get("refresh") or "").strip() == "1"
    hubs = _get_cached_tuya_hubs(user_id=user_id, force_refresh=force_tuya_refresh)
    blocks_html, total_count = _render_device_selection_blocks(hubs, existing, show_window_fields=False, binding_only=True)
    return f"""<form method="post" action="/settings">
<input type="hidden" name="action" value="save">
<input type="hidden" name="count" value="{total_count}">
<div class="hub">
  <label for="tz_name">Часовой пояс (для логов и окон времени)</label>
  <select id="tz_name" name="tz_name">{tz_options_html}</select>
</div>
{blocks_html}
<button type="submit">Сохранить настройки</button>
</form>"""


def handle_settings(event: dict[str, Any]) -> dict[str, Any]:
    q_params = _query_params(event)
    pwa_resp = _serve_pwa_asset(q_params)
    if pwa_resp is not None:
        return pwa_resp

    method = str(event.get("httpMethod") or "GET").upper()
    form = _parse_form_or_json(event) if method == "POST" else {}
    user_id, extra_headers, auth_resp = _authenticate_settings_request(event, method, form)
    if auth_resp is not None or not user_id:
        return auth_resp

    req_dev_id = str(q_params.get("device_id") or form.get("device_id") or "").strip()
    post_tab, notice = ("", "")
    if method == "POST":
        post_tab, notice = _dispatch_settings_post(str(form.get("action") or "").strip(), form, user_id, req_dev_id)
        _invalidate_settings_cache(user_id)
    elif str(q_params.get("refresh") or "").strip() == "1":
        _invalidate_settings_cache(user_id)

    raw_tab = post_tab or str(q_params.get("tab") or "").strip().lower()
    active_tab = raw_tab if raw_tab in ("control", "params", "profiles", "history", "settings") else "settings"
    active_tz_name = get_active_tz_name()
    active_tz = get_active_tz()
    local_time_str = datetime.now(active_tz).strftime("%Y-%m-%d %H:%M:%S %Z (UTC%z)")
    existing = _settings_cache_get("devices", user_id, "", lambda: load_ic_devices(user_id, wait_timeout=1.5))
    dev_suffix = f"&device_id={urllib.parse.quote(req_dev_id)}" if req_dev_id else ""

    tabs_html = (
        '<div class="tabs">'
        f'<a class="tab {"active" if active_tab == "control" else ""}" href="/settings?tab=control{dev_suffix}">Управление</a>'
        f'<a class="tab{" active" if active_tab == "params" else ""}" data-pwa-hide="1" href="/settings?tab=params{dev_suffix}">Параметры</a>'
        f'<a class="tab{" active" if active_tab == "profiles" else ""}" data-pwa-hide="1" href="/settings?tab=profiles{dev_suffix}">Профили</a>'
        f'<a class="tab {"active" if active_tab == "history" else ""}" href="/settings?tab=history{dev_suffix}">История</a>'
        '<a class="tab ' + ("active" if active_tab == "settings" else "") + '" href="/settings">Настройки</a>'
        '</div>'
    )
    main_html = _render_active_settings_tab(active_tab, user_id, existing, req_dev_id, q_params, active_tz, active_tz_name)
    body = f"""<h1>Настройки smart-ic</h1>
<p class="meta">Пользователь: <code>{html.escape(user_id)}</code></p>
<p class="meta">Локальное время: <code>{html.escape(local_time_str)}</code></p>
{tabs_html}
{notice}
{main_html}
<form class="logout-form" method="post" action="/settings">
<input type="hidden" name="action" value="logout">
<button type="submit" class="sec">Выйти</button>
</form>"""
    return _html_page("Настройки smart-ic", body, extra_headers)
# BUILD_END: bld-20261216T0932Z-5a6b7c8d | src/yandex_oauth.py | parse and validate Advanced predictor/cycle/plateau params
