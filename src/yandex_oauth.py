# FILE_BUILD: bld-20261207T1248Z-5e2a7c91 | src/yandex_oauth.py
import base64
import hashlib
import hmac
import html
import json
import os
import time
import urllib.parse
from typing import Any

from config import DEFAULT_USER_ID, SECRET_KEY
from storage import (
    append_log,
    get_secret,
    hash_password,
    load_ic_devices,
)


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
body{{font-family:-apple-system,BlinkMacSystemFont,Segoe UI,Roboto,sans-serif;max-width:560px;margin:24px auto;padding:0 16px;background:#f7f8fa;color:#1f2328}}
.card{{background:#fff;border:1px solid #d0d7de;border-radius:12px;padding:20px;box-shadow:0 2px 8px rgba(0,0,0,.04)}}
h1{{font-size:20px;margin:0 0 16px}}
label{{display:block;font-size:13px;font-weight:600;margin:12px 0 4px}}
input[type=text],input[type=password]{{width:100%;box-sizing:border-box;padding:9px 10px;border:1px solid #d0d7de;border-radius:8px;font-size:14px}}
.dev{{border:1px solid #e5e8ec;border-radius:10px;padding:12px;margin:12px 0;background:#fbfcfd}}
button{{margin-top:16px;width:100%;padding:11px;border:0;border-radius:8px;background:#1f6feb;color:#fff;font-size:15px;font-weight:600;cursor:pointer}}
button.sec{{background:#6e7781}}
.err{{color:#cf222e;font-size:13px;margin-bottom:10px}}
</style>
</head>
<body><div class="card">{body_html}</div></body>
</html>"""
    headers = {"Content-Type": "text/html; charset=utf-8", **(extra_headers or {})}
    return {"statusCode": 200, "headers": headers, "body": page}


def handle_oauth_authorize(event: dict[str, Any]) -> dict[str, Any]:
    q = _query_params(event)
    redirect_uri = q.get("redirect_uri", "")
    state = q.get("state", "")
    body = f"""<h1>Подключение smart-ic к Яндекс Дому</h1>
<form method="post" action="/oauth/authorize">
<input type="hidden" name="redirect_uri" value="{html.escape(redirect_uri)}">
<input type="hidden" name="state" value="{html.escape(state)}">
<label>Логин</label>
<input type="text" name="login" required>
<label>Пароль</label>
<input type="password" name="password" required>
<button type="submit">Подключить</button>
</form>"""
    return _html_page("Авторизация smart-ic", body)


def handle_oauth_authorize_post(event: dict[str, Any]) -> dict[str, Any]:
    form = _parse_form_or_json(event)
    redirect_uri = str(form.get("redirect_uri") or "")
    state = str(form.get("state") or "")
    login = str(form.get("login") or form.get("email") or "").strip()
    password = str(form.get("password") or "")

    if not _verify_login(login, password):
        append_log("system", "oauth_login_failed", {"login": login}, level="warn")
        body = f"""<h1>Подключение smart-ic</h1>
<div class="err">Неверный логин или пароль.</div>
<form method="post" action="/oauth/authorize">
<input type="hidden" name="redirect_uri" value="{html.escape(redirect_uri)}">
<input type="hidden" name="state" value="{html.escape(state)}">
<label>Логин</label><input type="text" name="login" value="{html.escape(login)}" required>
<label>Пароль</label><input type="password" name="password" required>
<button type="submit">Повторить</button>
</form>"""
        return _html_page("Ошибка входа smart-ic", body)

    user_id = _resolve_user_id(login)
    append_log(user_id, "oauth_authorize_ok", {"login": login}, level="info")
    code = pack_token({"user_id": user_id, "login": login, "ts": int(time.time())})

    if redirect_uri:
        sep = "&" if "?" in redirect_uri else "?"
        loc = f"{redirect_uri}{sep}code={urllib.parse.quote(code)}&state={urllib.parse.quote(state)}"
        return {"statusCode": 302, "headers": {"Location": loc}, "body": ""}
    return _html_page("Готово", "<h1>Авторизация smart-ic выполнена</h1><p>Код сформирован.</p>")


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
    devices = load_ic_devices(user_id, wait_timeout=1.5)
    blocks = []
    for d in devices:
        blocks.append(
            f"""<div class="dev">
<strong>{html.escape(d.get("device_name") or d.get("device_id") or "")}</strong>
<div>ID: {html.escape(d.get("device_id") or "")}</div>
<div>Режим: {html.escape(d.get("season_mode") or "winter")} | Уставка: {html.escape(str(d.get("target_temp_c") or "—"))} °C</div>
<div>Vacation: {html.escape(str(bool(d.get("vacation_mode", False))))}</div>
</div>"""
        )

    body = f"""<h1>Устройства smart-ic</h1>
<p>Пользователь: <code>{html.escape(user_id)}</code></p>
{''.join(blocks) if blocks else '<p>В таблице ic_devices пока нет устройств.</p>'}
<form method="post" action="/settings">
<input type="hidden" name="action" value="logout">
<button type="submit" class="sec">Выйти</button>
</form>"""
    return _html_page("Настройки smart-ic", body, extra_headers)
# BUILD_END: bld-20261207T1248Z-5e2a7c91 | src/yandex_oauth.py | OAuth 2.0 and settings handlers backed by base_secrets
