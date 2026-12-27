# FILE_BUILD: bld-20261227T1221Z-50064e9d | smart_ic_local_bridge/src/local_auth.py
import base64
import hashlib
import hmac
import html
import json
import os
import secrets
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from config import (
    HA_PUBLIC_URL,
    LOCAL_HTTP_PORT,
    SANDBOX_MODE,
    SANDBOX_REQUIRE_AUTH,
    SECRET_KEY,
    SETTINGS_COOKIE_NAME,
    SETTINGS_TOKEN_TTL_SEC,
)
from utils import apply_ingress_prefix, extract_ingress_path

_EPHEMERAL_SECRET = secrets.token_hex(32)
TRUSTED_INGRESS_IPS = ("172.30.32.2", "127.0.0.1", "::1")


def _get_signing_key() -> bytes:
    key = SECRET_KEY or _EPHEMERAL_SECRET
    return key.encode("utf-8")


def _header_get(headers: dict[str, str] | None, name: str) -> str:
    target = name.lower()
    for k, v in (headers or {}).items():
        if str(k).lower() == target:
            return str(v or "").strip()
    return ""


def is_trusted_ingress_ip(client_ip: str = "") -> bool:
    ip = str(client_ip or "").strip()
    if ip.startswith("::ffff:"):
        ip = ip[7:]
    return ip in TRUSTED_INGRESS_IPS


def is_ingress_request(headers: dict[str, str] | None, client_ip: str = "") -> bool:
    if not is_trusted_ingress_ip(client_ip):
        return False
    if extract_ingress_path(headers or {}):
        return True
    for h_name in ("x-remote-user-id", "x-ingress-path", "x-forwarded-prefix"):
        if _header_get(headers, h_name):
            return True
    return False


def _sign_payload(payload: dict[str, Any]) -> str:
    raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    b64 = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    sig = hmac.new(_get_signing_key(), b64.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{b64}.{sig}"


def _verify_payload(token: str) -> dict[str, Any] | None:
    if not token or "." not in token:
        return None
    b64, sig = token.rsplit(".", 1)
    expected_sig = hmac.new(_get_signing_key(), b64.encode("ascii"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected_sig):
        return None
    pad = "=" * (-len(b64) % 4)
    try:
        raw = base64.urlsafe_b64decode(b64 + pad)
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            return None
        if int(data.get("exp") or 0) < int(time.time()):
            return None
        return data
    except (ValueError, TypeError, json.JSONDecodeError, UnicodeDecodeError):
        return None


def create_session_token(ttl_sec: int = SETTINGS_TOKEN_TTL_SEC) -> str:
    now = int(time.time())
    return _sign_payload({"sub": "ha-user", "iat": now, "exp": now + max(60, int(ttl_sec))})


def verify_session_token(token: str) -> dict[str, Any] | None:
    data = _verify_payload(token)
    if not data or data.get("purpose") == "oauth_state":
        return None
    return data


def create_oauth_state(next_url: str = "/settings", ttl_sec: int = 600) -> str:
    safe_next = str(next_url or "/settings").strip()
    if not safe_next.startswith("/") or safe_next.startswith("//"):
        safe_next = "/settings"
    now = int(time.time())
    return _sign_payload(
        {
            "purpose": "oauth_state",
            "next": safe_next,
            "nonce": secrets.token_hex(8),
            "iat": now,
            "exp": now + max(60, int(ttl_sec)),
        }
    )


def verify_oauth_state(state: str) -> dict[str, Any] | None:
    data = _verify_payload(state)
    if not data or data.get("purpose") != "oauth_state":
        return None
    return data


def parse_cookies(cookie_header: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for part in str(cookie_header or "").split(";"):
        if "=" not in part:
            continue
        k, v = part.split("=", 1)
        out[k.strip()] = v.strip()
    return out


def is_request_authenticated(headers: dict[str, str] | None, client_ip: str = "") -> bool:
    if SANDBOX_MODE and not SANDBOX_REQUIRE_AUTH:
        return True
    if is_ingress_request(headers, client_ip=client_ip):
        return True
    cookie_hdr = _header_get(headers, "cookie")
    cookies = parse_cookies(cookie_hdr)
    tok = cookies.get(SETTINGS_COOKIE_NAME, "")
    return verify_session_token(tok) is not None


def build_auth_cookie_header(token: str, max_age: int = SETTINGS_TOKEN_TTL_SEC) -> str:
    return f"{SETTINGS_COOKIE_NAME}={token}; Path=/; Max-Age={int(max_age)}; HttpOnly; SameSite=Lax"


def build_app_origin(headers: dict[str, str] | None) -> str:
    proto = _header_get(headers, "x-forwarded-proto").split(",")[0].strip().lower()
    if proto not in ("http", "https"):
        proto = "http"
    host = _header_get(headers, "x-forwarded-host").split(",")[0].strip() or _header_get(headers, "host")
    if not host:
        host = f"localhost:{LOCAL_HTTP_PORT}"
    return f"{proto}://{host}"


def resolve_ha_public_base(headers: dict[str, str] | None, ha_public_url: str | None = None) -> str:
    explicit = str(ha_public_url if ha_public_url is not None else (os.environ.get("HA_PUBLIC_URL", "").strip() or HA_PUBLIC_URL)).strip().rstrip("/")
    if explicit:
        if "://" not in explicit:
            explicit = f"https://{explicit}"
        return explicit
    origin = build_app_origin(headers)
    parsed = urllib.parse.urlparse(origin)
    hostname = parsed.hostname or "localhost"
    scheme = parsed.scheme or "http"
    return f"{scheme}://{hostname}:8123"


def build_ha_authorize_url(
    headers: dict[str, str] | None,
    next_url: str = "/settings",
    ha_public_url: str | None = None,
) -> str:
    origin = build_app_origin(headers)
    client_id = f"{origin}/"
    redirect_uri = f"{origin}/auth/callback"
    state = create_oauth_state(next_url=next_url)
    ha_base = resolve_ha_public_base(headers, ha_public_url=ha_public_url)
    qs = urllib.parse.urlencode(
        {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "state": state,
        }
    )
    return f"{ha_base}/auth/authorize?{qs}"


def exchange_ha_auth_code(
    code: str,
    client_id: str,
    ha_base_url: str = "",
    fallback_base_url: str = "",
) -> bool:
    clean_code = str(code or "").strip()
    if not clean_code:
        return False
    primary = str(ha_base_url or os.environ.get("HA_URL", "") or "http://supervisor/core").strip().rstrip("/")
    candidates: list[str] = []
    for cand in (primary, str(fallback_base_url or "").strip().rstrip("/")):
        if cand and cand not in candidates:
            candidates.append(cand)

    body = urllib.parse.urlencode(
        {
            "grant_type": "authorization_code",
            "code": clean_code,
            "client_id": client_id,
        }
    ).encode("utf-8")
    sup_token = (os.environ.get("SUPERVISOR_TOKEN", "").strip() or os.environ.get("HA_TOKEN", "").strip())

    for base in candidates:
        token_url = f"{base}/auth/token"
        headers = {"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"}
        if "supervisor/" in base and sup_token:
            headers["Authorization"] = f"Bearer {sup_token}"
        req = urllib.request.Request(token_url, data=body, method="POST", headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                if resp.status != 200:
                    print(f"[auth] token exchange failed url={token_url} status={resp.status}", file=sys.stderr, flush=True)
                    continue
                data = json.loads(resp.read().decode("utf-8"))
                if isinstance(data, dict) and bool(str(data.get("access_token") or "").strip()):
                    return True
                print(f"[auth] token exchange missing access_token url={token_url}", file=sys.stderr, flush=True)
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", errors="replace")[:200] if exc.fp else ""
            except Exception:
                detail = ""
            print(f"[auth] token exchange HTTP {exc.code} url={token_url} detail={detail}", file=sys.stderr, flush=True)
        except (urllib.error.URLError, ValueError, json.JSONDecodeError, OSError) as exc:
            print(f"[auth] token exchange error url={token_url} err={exc}", file=sys.stderr, flush=True)
    return False


def render_auth_error_page(error_msg: str = "", login_url: str = "/settings", base_path: str = "") -> str:
    err_html = html.escape(error_msg or "Не удалось выполнить вход через Home Assistant.")
    safe_url = html.escape(login_url or "/settings", quote=True)
    page_html = f"""<!DOCTYPE html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>Smart-IC Local — Авторизация</title>
<link rel="icon" type="image/x-icon" href="/favicon.ico">
<style>
  body{{margin:0;background:#f7f8fa;color:#1f2328;font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;
       display:flex;align-items:center;justify-content:center;min-height:100vh;padding:16px;box-sizing:border-box;}}
  .card{{width:100%;max-width:360px;background:#ffffff;border:1px solid #d0d7de;border-radius:12px;padding:24px;
        box-shadow:0 4px 16px rgba(0,0,0,.06);}}
  h1{{margin:0 0 10px 0;font-size:18px;color:#1f2328;}}
  .err{{background:#ffebe9;border:1px solid #ff8182;color:#a40e26;padding:10px 12px;border-radius:8px;margin-bottom:16px;font-size:13px;}}
  a.btn{{display:block;text-align:center;text-decoration:none;width:100%;box-sizing:border-box;padding:10px;border-radius:8px;background:#1f6feb;color:#fff;font-size:14px;font-weight:600;}}
</style>
</head>
<body>
  <div class="card">
    <h1>Smart-IC Local</h1>
    <div class="err">{err_html}</div>
    <a class="btn" href="{safe_url}">Войти через Home Assistant</a>
  </div>
</body>
</html>"""
    return apply_ingress_prefix(page_html, base_path)
# BUILD_END: bld-20261227T1221Z-50064e9d | smart_ic_local_bridge/src/local_auth.py | add supervisor auth header, fallback URL and safe error logging in exchange_ha_auth_code
