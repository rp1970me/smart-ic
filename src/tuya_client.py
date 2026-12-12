# FILE_BUILD: bld-20261212T1040Z-3e8b5c14 | src/tuya_client.py
import hashlib
import hmac
import json
import math
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from typing import Any

from config import SENSOR_MAX_AGE_SEC, TUYA_API_BASE, TUYA_CLIENT_ID, TUYA_SECRET
from storage import append_log, get_secret

_TUYA_TOKEN_LOCK = threading.Lock()
_TUYA_TOKEN_CACHE: dict[str, Any] = {"token": "", "expires_at": 0.0}


def _tuya_creds() -> tuple[str, str, str]:
    api_base = get_secret("tuya", "api_base", TUYA_API_BASE).rstrip("/")
    client_id = get_secret("tuya", "client_id", TUYA_CLIENT_ID).strip()
    client_secret = get_secret("tuya", "client_secret", TUYA_SECRET)
    return api_base or "https://openapi.tuyaeu.com", client_id, client_secret


def _http_json(
    url: str,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    body: dict[str, Any] | None = None,
    timeout: float = 4.0,
) -> tuple[int, Any]:
    req_headers = {"Accept": "application/json", **(headers or {})}
    data_bytes = None
    if body is not None:
        req_headers.setdefault("Content-Type", "application/json")
        data_bytes = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data_bytes, headers=req_headers, method=method.upper())
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
        try:
            parsed = json.loads(raw) if raw.strip() else {"error": raw}
        except Exception:
            parsed = {"error": raw or str(exc)}
        return exc.code, parsed
    except Exception as exc:
        return 0, {"error": str(exc)}


def _tuya_sign(
    client_id: str,
    client_secret: str,
    method: str,
    path_with_query: str,
    body_str: str,
    access_token: str = "",
) -> dict[str, str]:
    t = str(int(time.time() * 1000))
    content_hash = hashlib.sha256(body_str.encode("utf-8")).hexdigest()
    string_to_sign = f"{method.upper()}\n{content_hash}\n\n{path_with_query}"
    sign_str = f"{client_id}{access_token}{t}{string_to_sign}"
    sign = hmac.new(
        client_secret.encode("utf-8"),
        sign_str.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest().upper()
    headers = {
        "client_id": client_id,
        "sign": sign,
        "t": t,
        "sign_method": "HMAC-SHA256",
    }
    if access_token:
        headers["access_token"] = access_token
    return headers


def get_tuya_token(force_refresh: bool = False, timeout: float = 4.0) -> str:
    api_base, client_id, client_secret = _tuya_creds()
    if not client_id or not client_secret:
        return ""
    now = time.time()
    with _TUYA_TOKEN_LOCK:
        if not force_refresh and _TUYA_TOKEN_CACHE.get("token") and now < float(_TUYA_TOKEN_CACHE.get("expires_at", 0)) - 300:
            return str(_TUYA_TOKEN_CACHE["token"])

        path = "/v1.0/token?grant_type=1"
        headers = _tuya_sign(client_id, client_secret, "GET", path, "", access_token="")
        status, data = _http_json(f"{api_base}{path}", method="GET", headers=headers, timeout=timeout)
        if status == 200 and isinstance(data, dict) and data.get("success") and isinstance(data.get("result"), dict):
            res = data["result"]
            token = str(res.get("access_token") or "")
            expire_sec = float(res.get("expire_time") or 7200)
            if token:
                _TUYA_TOKEN_CACHE["token"] = token
                _TUYA_TOKEN_CACHE["expires_at"] = now + expire_sec
                return token
        append_log(
            "system",
            "tuya_token_error",
            {"status": status, "code": data.get("code") if isinstance(data, dict) else None, "msg": data.get("msg") if isinstance(data, dict) else None},
            level="warn",
        )
        return ""


def tuya_request(path_with_query: str, method: str = "GET", body: dict[str, Any] | None = None, timeout: float = 4.0) -> dict[str, Any]:
    api_base, client_id, client_secret = _tuya_creds()
    token = get_tuya_token(force_refresh=False, timeout=timeout)
    if not token or not client_id or not client_secret:
        return {}
    body_str = json.dumps(body, ensure_ascii=False) if body is not None else ""
    headers = _tuya_sign(client_id, client_secret, method, path_with_query, body_str, access_token=token)
    status, data = _http_json(f"{api_base}{path_with_query}", method=method, headers=headers, body=body, timeout=timeout)
    code = data.get("code") if isinstance(data, dict) else None
    if status == 401 or code in (1010, "1010"):
        token = get_tuya_token(force_refresh=True, timeout=timeout)
        if not token:
            return {}
        headers = _tuya_sign(client_id, client_secret, method, path_with_query, body_str, access_token=token)
        status, data = _http_json(f"{api_base}{path_with_query}", method=method, headers=headers, body=body, timeout=timeout)
    if status != 200 or not isinstance(data, dict):
        append_log(
            "system",
            "tuya_http_error",
            {"path": path_with_query, "status": status},
            level="warn",
        )
        return {}
    return data


def _extract_devices_list(resp: dict[str, Any]) -> list[dict[str, Any]]:
    res = resp.get("result")
    if isinstance(res, list):
        return [d for d in res if isinstance(d, dict)]
    if isinstance(res, dict):
        for key in ("list", "devices", "items", "records"):
            arr = res.get(key)
            if isinstance(arr, list):
                return [d for d in arr if isinstance(d, dict)]
    return []


def _extract_properties_list(resp: dict[str, Any]) -> list[dict[str, Any]]:
    res = resp.get("result")
    if isinstance(res, list):
        return [p for p in res if isinstance(p, dict)]
    if isinstance(res, dict):
        for key in ("properties", "list", "items", "status"):
            arr = res.get(key)
            if isinstance(arr, list):
                return [p for p in arr if isinstance(p, dict)]
    return []


def _fetch_all_tuya_devices(page_size: int = 10, max_pages: int = 20) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    all_devices: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    last_id = ""
    pages = 0
    last_success = True
    last_code: Any = None
    last_msg: Any = None

    for _ in range(max_pages):
        params: dict[str, str] = {"page_size": str(page_size)}
        if last_id:
            params["last_id"] = last_id
        qs = urllib.parse.urlencode(sorted(params.items()))
        resp = tuya_request(f"/v2.0/cloud/thing/device?{qs}", method="GET")
        pages += 1

        if not resp:
            last_success = False
            last_msg = "empty_response"
            break

        last_success = bool(resp.get("success"))
        last_code = resp.get("code")
        last_msg = resp.get("msg")
        if not last_success:
            break

        batch = _extract_devices_list(resp)
        if not batch:
            break

        new_last_id = ""
        for d in batch:
            dev_id = str(d.get("id") or d.get("devId") or "").strip()
            if dev_id:
                new_last_id = dev_id
                if dev_id not in seen_ids:
                    seen_ids.add(dev_id)
                    all_devices.append(d)

        if len(batch) < page_size or not new_last_id or new_last_id == last_id:
            break
        last_id = new_last_id

    meta = {
        "pages": pages,
        "success": last_success,
        "code": last_code,
        "msg": last_msg,
    }
    return all_devices, meta


def _fetch_device_detail(device_id: str) -> dict[str, Any]:
    dev_id = str(device_id or "").strip()
    if not dev_id:
        return {}
    resp = tuya_request(f"/v2.0/cloud/thing/{urllib.parse.quote(dev_id)}", method="GET")
    res = resp.get("result")
    return res if isinstance(res, dict) else {}


def _resolve_hub_display_name(item: dict[str, Any], detail: dict[str, Any], hub_id: str) -> str:
    for candidate in (
        detail.get("custom_name"),
        detail.get("customName"),
        item.get("custom_name"),
        item.get("customName"),
        detail.get("name"),
        item.get("name"),
    ):
        val = str(candidate or "").strip()
        if val:
            return val
    return f"IR Hub {hub_id[:6]}"


def _is_ac_remote(item: dict[str, Any]) -> bool:
    cat = str(item.get("category") or "").strip().lower()
    cat_id = str(item.get("category_id") or "").strip()
    cat_name = str(item.get("category_name") or "").strip().lower()
    if cat == "infrared_ac" or cat_id == "5":
        return True
    if "air" in cat_name or "ac" in cat_name or "кондиц" in cat_name:
        return True
    return False


def _parse_tuya_prop_time_sec(raw_time: Any) -> float | None:
    if raw_time is None or isinstance(raw_time, bool):
        return None
    try:
        t_val = float(raw_time)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(t_val) or t_val <= 0:
        return None
    return t_val / 1000.0 if t_val > 1e11 else t_val


def fetch_tuya_hub_climate(
    hub_id: str,
    user_id: str = "system",
    timeout: float = 4.0,
    now_utc: datetime | None = None,
    max_age_sec: int = SENSOR_MAX_AGE_SEC,
) -> dict[str, Any]:
    clean_id = str(hub_id or "").strip()
    if not clean_id:
        return {"temperature_c": None, "humidity_pct": None, "ok": False, "is_online": None, "is_stale": False}

    resp = tuya_request(f"/v2.0/cloud/thing/{urllib.parse.quote(clean_id)}/shadow/properties", method="GET", timeout=timeout)
    props = _extract_properties_list(resp)
    ok = bool(isinstance(resp, dict) and resp.get("success"))
    resp_code = resp.get("code") if isinstance(resp, dict) else None
    resp_msg = resp.get("msg") if isinstance(resp, dict) else None

    append_log(
        user_id,
        "tuya_v2_hub_properties_raw",
        {
            "hub_id": clean_id,
            "success": ok,
            "code": resp_code,
            "msg": resp_msg,
            "count": len(props),
            "properties": props,
        },
        level="debug",
    )

    if not ok:
        append_log(
            user_id,
            "tuya_v2_hub_properties_error",
            {"hub_id": clean_id, "code": resp_code, "msg": resp_msg},
            level="warn",
        )
        return {"temperature_c": None, "humidity_pct": None, "ok": False, "is_online": None, "is_stale": False}

    temp_val: float | None = None
    hum_val: float | None = None
    temp_time_sec: float | None = None
    temp_exact = False
    hum_exact = False

    for item in props:
        code = str(item.get("code") or item.get("dp_code") or "").strip().lower()
        if not code or "calibration" in code or "offset" in code or "alarm" in code:
            continue
        raw_val = item.get("value")
        if raw_val is None or isinstance(raw_val, bool):
            continue
        try:
            num = float(raw_val)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(num):
            continue

        is_exact_temp = code in ("temp_current", "va_temperature", "temperature")
        if is_exact_temp or ("temp" in code and temp_val is None):
            scaled = num / 10.0 if abs(num) > 80.0 else num
            if math.isfinite(scaled) and -50.0 <= scaled <= 80.0:
                if is_exact_temp or not temp_exact:
                    temp_val = round(scaled, 2)
                    temp_time_sec = _parse_tuya_prop_time_sec(item.get("time"))
                    if is_exact_temp:
                        temp_exact = True
            continue

        is_exact_hum = code in ("humidity_value", "va_humidity", "humidity")
        if is_exact_hum or (("humidity" in code or "hum" in code) and hum_val is None):
            scaled = num / 10.0 if num > 100.0 else num
            if math.isfinite(scaled) and 0.0 <= scaled <= 100.0:
                if is_exact_hum or not hum_exact:
                    hum_val = round(scaled, 2)
                    if is_exact_hum:
                        hum_exact = True

    now_ts = now_utc.astimezone(timezone.utc).timestamp() if now_utc is not None else time.time()
    sensor_age_sec: float | None = None
    if temp_time_sec is not None:
        sensor_age_sec = max(0.0, round(now_ts - temp_time_sec, 1))

    eff_max_age = max(0, int(max_age_sec))
    is_online: bool | None = None
    if (temp_val is not None or hum_val is not None) and (
        sensor_age_sec is None or (eff_max_age > 0 and sensor_age_sec > max(60, eff_max_age // 2))
    ):
        detail = _fetch_device_detail(clean_id)
        if isinstance(detail, dict) and detail.get("is_online") is not None:
            is_online = bool(detail.get("is_online"))

    if is_online is False:
        append_log(
            user_id,
            "tuya_hub_offline",
            {
                "hub_id": clean_id,
                "is_online": False,
                "sensor_age_sec": sensor_age_sec,
                "raw_temp_c": temp_val,
            },
            level="warn",
        )
        return {
            "temperature_c": None,
            "humidity_pct": None,
            "ok": False,
            "is_online": False,
            "is_stale": True,
            "sensor_age_sec": sensor_age_sec,
        }

    if sensor_age_sec is not None and eff_max_age > 0 and sensor_age_sec > eff_max_age:
        append_log(
            user_id,
            "tuya_hub_sensor_stale",
            {
                "hub_id": clean_id,
                "sensor_age_sec": sensor_age_sec,
                "max_age_sec": eff_max_age,
                "is_online": is_online,
                "raw_temp_c": temp_val,
            },
            level="warn",
        )
        return {
            "temperature_c": None,
            "humidity_pct": None,
            "ok": False,
            "is_online": is_online,
            "is_stale": True,
            "sensor_age_sec": sensor_age_sec,
        }

    return {
        "temperature_c": temp_val,
        "humidity_pct": hum_val,
        "ok": True,
        "is_online": is_online,
        "is_stale": False,
        "sensor_age_sec": sensor_age_sec,
    }


def list_tuya_ir_hubs_with_acs(user_id: str = "system") -> list[dict[str, Any]]:
    all_devices, meta = _fetch_all_tuya_devices(page_size=10, max_pages=20)

    append_log(
        user_id,
        "tuya_v2_devices_raw",
        {
            "success": meta.get("success"),
            "code": meta.get("code"),
            "msg": meta.get("msg"),
            "pages": meta.get("pages"),
            "count": len(all_devices),
            "devices": [
                {
                    "id": d.get("id") or d.get("devId"),
                    "name": d.get("name") or d.get("customName"),
                    "custom_name": d.get("custom_name") or d.get("customName"),
                    "category": d.get("category"),
                    "product_id": d.get("product_id"),
                    "product_name": d.get("product_name"),
                    "is_online": d.get("is_online"),
                    "sub": d.get("sub"),
                }
                for d in all_devices
            ],
        },
        level="debug",
    )

    hubs: list[dict[str, Any]] = []
    for d in all_devices:
        cat = str(d.get("category") or "").strip().lower()
        hub_id = str(d.get("id") or d.get("devId") or "").strip()
        if not hub_id or cat != "wnykq":
            continue

        has_custom = bool(str(d.get("custom_name") or d.get("customName") or "").strip())
        detail = {} if has_custom else _fetch_device_detail(hub_id)
        hub_name = _resolve_hub_display_name(d, detail, hub_id)
        raw_online = detail.get("is_online") if detail.get("is_online") is not None else d.get("is_online")
        is_online = True if raw_online is None else bool(raw_online)

        rem_resp = tuya_request(f"/v2.0/infrareds/{urllib.parse.quote(hub_id)}/remotes", method="GET")
        remotes_raw = _extract_devices_list(rem_resp)

        append_log(
            user_id,
            "tuya_v2_ir_remotes_raw",
            {
                "hub_id": hub_id,
                "hub_name": hub_name,
                "success": rem_resp.get("success"),
                "code": rem_resp.get("code"),
                "msg": rem_resp.get("msg"),
                "count": len(remotes_raw),
                "remotes": remotes_raw,
            },
            level="debug",
        )

        acs: list[dict[str, Any]] = []
        for r in remotes_raw:
            if not _is_ac_remote(r):
                continue
            rem_id = str(r.get("remote_id") or r.get("id") or "").strip()
            if not rem_id:
                continue
            rem_name = str(r.get("remote_name") or r.get("name") or f"AC {rem_id[:6]}").strip()
            acs.append(
                {
                    "device_id": rem_id,
                    "device_name": rem_name,
                    "ir_hub_id": hub_id,
                    "sensor_id": hub_id,
                    "category_id": str(r.get("category_id") or ""),
                    "brand_name": str(r.get("brand_name") or ""),
                }
            )

        hubs.append(
            {
                "hub_id": hub_id,
                "hub_name": hub_name,
                "is_online": is_online,
                "acs": acs,
            }
        )

    return hubs


def send_ir_ac_power(
    hub_id: str,
    remote_id: str,
    turn_on: bool,
    season_mode: str = "winter",
    user_id: str = "system",
    timeout: float = 2.0,
) -> dict[str, Any]:
    clean_hub = str(hub_id or "").strip()
    clean_remote = str(remote_id or "").strip()
    if not clean_hub or not clean_remote:
        append_log(
            user_id,
            "tuya_v2_ir_ac_command_error",
            {"hub_id": clean_hub, "remote_id": clean_remote, "error": "missing_ir_ids"},
            level="warn",
        )
        return {"ok": False, "error": "missing_ir_ids"}

    mode_norm = str(season_mode or "winter").strip().lower()
    if turn_on:
        body: dict[str, Any] = {"code": "power", "value": 1}
        endpoint = "command"
    else:
        body = {"power": 0}
        endpoint = "scenes/command"

    path = (
        f"/v2.0/infrareds/{urllib.parse.quote(clean_hub)}"
        f"/air-conditioners/{urllib.parse.quote(clean_remote)}/{endpoint}"
    )
    resp = tuya_request(path, method="POST", body=body, timeout=timeout)
    ok = bool(isinstance(resp, dict) and resp.get("success"))
    code = resp.get("code") if isinstance(resp, dict) else None
    msg = resp.get("msg") if isinstance(resp, dict) else None

    append_log(
        user_id,
        "tuya_v2_ir_ac_command",
        {
            "hub_id": clean_hub,
            "remote_id": clean_remote,
            "turn_on": bool(turn_on),
            "season_mode": mode_norm,
            "endpoint": endpoint,
            "payload": body,
            "ok": ok,
            "code": code,
            "msg": msg,
        },
        level="info" if ok else "warn",
    )
    return {"ok": ok, "code": code, "msg": msg, "payload": body}
def _parse_ir_ac_power(raw_power: Any) -> bool | None:
    if raw_power is None:
        return None
    if isinstance(raw_power, bool):
        return raw_power
    if isinstance(raw_power, (int, float)):
        if not math.isfinite(float(raw_power)):
            return None
        if float(raw_power) == 1.0:
            return True
        if float(raw_power) == 0.0:
            return False
        return None
    s = str(raw_power).strip().lower()
    if s in ("1", "true", "on"):
        return True
    if s in ("0", "false", "off"):
        return False
    return None


def fetch_ir_ac_status(
    hub_id: str,
    remote_id: str,
    user_id: str = "system",
    timeout: float = 2.5,
) -> dict[str, Any]:
    clean_hub = str(hub_id or "").strip()
    clean_remote = str(remote_id or "").strip()
    if not clean_hub or not clean_remote:
        return {"ok": False, "is_on": None, "code": None, "msg": "missing_ir_ids"}

    path = (
        f"/v2.0/infrareds/{urllib.parse.quote(clean_hub)}"
        f"/remotes/{urllib.parse.quote(clean_remote)}/ac/status"
    )
    resp = tuya_request(path, method="GET", timeout=timeout)
    ok = bool(isinstance(resp, dict) and resp.get("success"))
    code = resp.get("code") if isinstance(resp, dict) else None
    msg = resp.get("msg") if isinstance(resp, dict) else None
    res = resp.get("result") if isinstance(resp, dict) else None
    is_on = _parse_ir_ac_power(res.get("power")) if ok and isinstance(res, dict) else None

    append_log(
        user_id,
        "tuya_v2_ir_ac_status_raw",
        {
            "hub_id": clean_hub,
            "remote_id": clean_remote,
            "ok": ok,
            "is_on": is_on,
            "code": code,
            "msg": msg,
            "result": res if isinstance(res, dict) else None,
        },
        level="debug",
    )
    if (not ok) or (is_on is None):
        append_log(
            user_id,
            "tuya_v2_ir_ac_status_error",
            {
                "hub_id": clean_hub,
                "remote_id": clean_remote,
                "ok": ok,
                "is_on": is_on,
                "code": code,
                "msg": msg,
            },
            level="warn",
        )
    return {"ok": ok, "is_on": is_on, "code": code, "msg": msg}
# BUILD_END: bld-20261212T1040Z-3e8b5c14 | src/tuya_client.py | add hub online/staleness checks and warn logging for Tuya read errors
