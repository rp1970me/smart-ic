# FILE_BUILD: bld-20261231T1210Z-7b2e4d9a | smart_ic_local_bridge/src/local_auth.py
import base64
import hashlib
import hmac
import html
import ipaddress
import json
import os
import secrets
import socket
import struct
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
    resolve_or_create_secret_key,
)
from utils import apply_ingress_prefix, extract_ingress_path

_EPHEMERAL_SECRET = secrets.token_hex(32)
TRUSTED_INGRESS_IPS = ("172.30.32.2", "127.0.0.1", "::1")


def _get_signing_key() -> bytes:
    key = SECRET_KEY or resolve_or_create_secret_key() or _EPHEMERAL_SECRET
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
    origin = build_app_origin(headers)
    parsed = urllib.parse.urlparse(origin)
    hostname = parsed.hostname or "localhost"
    scheme = parsed.scheme or "http"
    explicit = str(ha_public_url if ha_public_url is not None else (os.environ.get("HA_PUBLIC_URL", "").strip() or HA_PUBLIC_URL)).strip().rstrip("/")
    if explicit:
        if "://" not in explicit:
            explicit = f"{scheme}://{explicit}"
        return explicit
    return f"{scheme}://{hostname}"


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
                    tok = str(data.get("access_token") or "").strip()
                    admin_ok = verify_ha_user_is_admin(base, tok)
                    if admin_ok is False:
                        print(f"[auth] user is not in system-admin group url={token_url}", file=sys.stderr, flush=True)
                        return False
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


def _ws_recv_frame(sock: socket.socket) -> str | None:
    hdr = sock.recv(2)
    if len(hdr) < 2:
        return None
    length = hdr[1] & 0x7F
    if length == 126:
        ext = sock.recv(2)
        if len(ext) < 2:
            return None
        length = struct.unpack("!H", ext)[0]
    elif length == 127:
        ext = sock.recv(8)
        if len(ext) < 8:
            return None
        length = struct.unpack("!Q", ext)[0]
    chunks: list[bytes] = []
    rem = length
    while rem > 0:
        chunk = sock.recv(min(4096, rem))
        if not chunk:
            break
        chunks.append(chunk)
        rem -= len(chunk)
    return b"".join(chunks).decode("utf-8", errors="replace")


def _ws_send_frame(sock: socket.socket, text: str) -> None:
    payload = text.encode("utf-8")
    mask_key = os.urandom(4)
    header = bytearray([0x81])
    n = len(payload)
    if n < 126:
        header.append(0x80 | n)
    elif n < 65536:
        header.append(0x80 | 126)
        header.extend(struct.pack("!H", n))
    else:
        header.append(0x80 | 127)
        header.extend(struct.pack("!Q", n))
    header.extend(mask_key)
    masked = bytes(b ^ mask_key[i % 4] for i, b in enumerate(payload))
    sock.sendall(bytes(header) + masked)


def verify_ha_user_is_admin(ha_base_url: str, access_token: str, timeout: float = 5.0) -> bool | None:
    parsed = urllib.parse.urlparse(str(ha_base_url or "").strip())
    host = parsed.hostname
    if not host or not access_token:
        return None
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    ws_path = f"{parsed.path.rstrip('/')}/api/websocket"
    try:
        raw_sock = socket.create_connection((host, port), timeout=timeout)
        sock = raw_sock
        if parsed.scheme == "https":
            import ssl
            sock = ssl.create_default_context().wrap_socket(raw_sock, server_hostname=host)
        with sock:
            sock.settimeout(timeout)
            key = base64.b64encode(os.urandom(16)).decode("ascii")
            req = (
                f"GET {ws_path} HTTP/1.1\r\n"
                f"Host: {host}:{port}\r\n"
                f"Upgrade: websocket\r\n"
                f"Connection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {key}\r\n"
                f"Sec-WebSocket-Version: 13\r\n\r\n"
            )
            sock.sendall(req.encode("ascii"))
            buf = b""
            while b"\r\n\r\n" not in buf and len(buf) < 8192:
                ch = sock.recv(1024)
                if not ch:
                    return None
                buf += ch
            if b"101" not in buf.split(b"\r\n", 1)[0]:
                return None
            _ws_recv_frame(sock)
            _ws_send_frame(sock, json.dumps({"type": "auth", "access_token": access_token}))
            auth_res = json.loads(_ws_recv_frame(sock) or "{}")
            if auth_res.get("type") != "auth_ok":
                return False
            _ws_send_frame(sock, json.dumps({"id": 1, "type": "auth/current_user"}))
            user_res = json.loads(_ws_recv_frame(sock) or "{}")
            if not user_res.get("success"):
                return None
            result = user_res.get("result") or {}
            groups = result.get("group_ids")
            if isinstance(groups, list):
                return "system-admin" in groups
            if "is_admin" in result:
                return bool(result.get("is_admin"))
            return None
    except Exception:
        return None


def _b64url_decode(raw: str) -> bytes:
    s = str(raw or "").strip()
    pad = "=" * (-len(s) % 4)
    return base64.urlsafe_b64decode(s + pad)


def parse_ed25519_pubkey(pubkey_b64: str) -> Any:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    raw = _b64url_decode(pubkey_b64)
    if len(raw) != 32:
        raise ValueError("Ed25519 public key must be 32 bytes")
    return Ed25519PublicKey.from_public_bytes(raw)


def is_ip_in_cidrs(client_ip: str, cidrs: list[dict[str, Any]]) -> bool:
    ip_str = str(client_ip or "").strip()
    if ip_str.startswith("::ffff:"):
        ip_str = ip_str[7:]
    if not ip_str:
        return False
    try:
        ip_obj = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    for entry in cidrs or []:
        if not isinstance(entry, dict) or not entry.get("enabled", False):
            continue
        c_str = str(entry.get("cidr") or "").strip()
        if not c_str:
            continue
        try:
            net = ipaddress.ip_network(c_str, strict=False)
            if ip_obj in net:
                return True
        except ValueError:
            continue
    return False


def extract_controller_token(headers: dict[str, str] | None) -> str:
    auth_hdr = _header_get(headers, "authorization")
    if auth_hdr.lower().startswith("bearer "):
        return auth_hdr[7:].strip()
    return _header_get(headers, "x-superadmin-token")


def verify_controller_request(
    store: Any,
    headers: dict[str, str] | None,
    client_ip: str,
    instance_uuid: str,
) -> tuple[bool, str, dict[str, Any] | None]:
    token = extract_controller_token(headers)
    if not token:
        return False, "missing_token", None
    parts = token.split(".")
    if len(parts) != 3:
        return False, "malformed_token", None
    h_b64, p_b64, s_b64 = parts
    try:
        hdr = json.loads(_b64url_decode(h_b64).decode("utf-8"))
        payload = json.loads(_b64url_decode(p_b64).decode("utf-8"))
        sig_bytes = _b64url_decode(s_b64)
    except Exception:
        return False, "invalid_token_encoding", None
    if not isinstance(hdr, dict) or not isinstance(payload, dict):
        return False, "invalid_token_payload", None
    if hdr.get("alg") != "EdDSA":
        return False, "unsupported_alg", None
    kid = str(hdr.get("kid") or "").strip()
    if not kid:
        return False, "missing_kid", None

    now_ts = int(time.time())
    iat = int(payload.get("iat") or 0)
    exp = int(payload.get("exp") or 0)
    if exp < now_ts or iat > now_ts + 30 or (exp - iat) > 120:
        return False, "token_expired", {"kid": kid}
    aud = str(payload.get("aud") or "").strip()
    if not instance_uuid or aud != instance_uuid:
        return False, "aud_mismatch", {"kid": kid}
    jti = str(payload.get("jti") or "").strip()
    if not jti:
        return False, "missing_jti", {"kid": kid}

    ctrl = store.get_trusted_controller(kid)
    if not ctrl:
        return False, "unknown_kid", {"kid": kid}
    if ctrl.get("expires_at"):
        try:
            from datetime import datetime, timezone
            exp_dt = datetime.fromisoformat(str(ctrl["expires_at"]).replace("Z", "+00:00"))
            if exp_dt < datetime.now(timezone.utc):
                return False, "controller_expired", {"kid": kid}
        except ValueError as exc:
            from local_storage import append_log
            append_log("controller_expires_parse_error", {"kid": kid, "error": str(exc)}, level="debug")

    if not is_ip_in_cidrs(client_ip, ctrl.get("allowed_cidrs") or []):
        return False, "ip_not_allowed", {"kid": kid, "client_ip": client_ip}

    try:
        pub = parse_ed25519_pubkey(ctrl["pubkey_b64"])
        pub.verify(sig_bytes, f"{h_b64}.{p_b64}".encode("ascii"))
    except Exception:
        return False, "bad_signature", {"kid": kid}

    if not store.consume_jti(jti, exp):
        return False, "jti_replay", {"kid": kid}

    return True, "ok", {"kid": kid, "label": ctrl.get("label") or ""}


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
# BUILD_END: bld-20261231T1210Z-7b2e4d9a | smart_ic_local_bridge/src/local_auth.py | log controller expires_at parse errors
