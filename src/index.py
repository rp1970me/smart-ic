# FILE_BUILD: bld-20261215T0500Z-f3c9d107 | src/index.py
import json
import math
import re
from datetime import datetime, timezone
from typing import Any

from automation import evaluate_and_apply_ic_control
from config import (
    TELEMETRY_HEARTBEAT_SEC,
    TELEMETRY_HUM_DEADBAND_PCT,
    TELEMETRY_MIN_WRITE_SEC,
    TELEMETRY_TEMP_DEADBAND_C,
)
from storage import (
    append_ic_telemetry_point,
    append_log,
    ensure_base_secrets,
    resolve_effective_window,
    get_active_tz,
    load_all_ic_control_states,
    load_all_ic_devices,
    load_all_ic_regulation_rules,
    load_last_ic_telemetry_point,
    update_ic_device_telemetry,
)
from tuya_client import fetch_ir_ac_status, fetch_tuya_hub_climate
from yandex_oauth import (
    handle_oauth_authorize,
    handle_oauth_authorize_post,
    handle_oauth_token,
    handle_settings,
    parse_request_payload,
    unpack_token,
)
from yandex_ui_api import handle_action, handle_discovery, handle_query, handle_unlink


def _extract_dict(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
            return parsed if isinstance(parsed, dict) else {}
        except Exception:
            return {}
    return {}


def _clean_path(raw: str) -> str:
    s = str(raw or "").strip()
    if not s:
        return "/"
    s = s.split("?", 1)[0].split("#", 1)[0].strip()
    if not s:
        return "/"
    s = re.sub(r"/+", "/", s)
    if not s.startswith("/"):
        s = "/" + s
    if len(s) > 1 and s.endswith("/"):
        s = s.rstrip("/")
    return s or "/"


def _resolve_request_path(event: dict[str, Any]) -> str:
    raw_path = str(event.get("path") or "").strip()
    if raw_path and "{" not in raw_path and "}" not in raw_path:
        return _clean_path(raw_path)

    raw_url = str(event.get("url") or "").strip()
    if raw_url and "{" not in raw_url and "}" not in raw_url:
        return _clean_path(raw_url)

    for container_key in ("pathParams", "params"):
        container = event.get(container_key)
        if isinstance(container, dict):
            proxy_val = str(container.get("proxy") or "").strip().lstrip("/")
            if proxy_val:
                return _clean_path(f"/v1.0/{proxy_val}")

    req_ctx = event.get("requestContext")
    if isinstance(req_ctx, dict):
        http_ctx = req_ctx.get("http")
        if isinstance(http_ctx, dict):
            ctx_path = str(http_ctx.get("path") or "").strip()
            if ctx_path and "{" not in ctx_path and "}" not in ctx_path:
                return _clean_path(ctx_path)

    return "/"


def _resolve_trigger(event: dict[str, Any], body_data: dict[str, Any]) -> str:
    for src in (body_data, event):
        if isinstance(src, dict):
            val = str(src.get("trigger") or src.get("request_type") or "").strip().lower()
            if val in ("cron",):
                return val

    messages = event.get("messages")
    if isinstance(messages, list):
        for msg in messages:
            m = _extract_dict(msg)
            if not m:
                continue
            details = _extract_dict(m.get("details"))
            meta = _extract_dict(m.get("event_metadata"))
            event_type = str(meta.get("event_type") or "")
            if (
                "timer_message" in details
                or event_type.endswith("TimerTrigger")
                or event_type.endswith("TimerMessage")
            ):
                return "cron"

    return ""


def _extract_bearer_token(event: dict[str, Any]) -> str:
    headers = event.get("headers") or {}
    if not isinstance(headers, dict):
        return ""
    low = {str(k).lower(): v for k, v in headers.items()}
    auth = str(low.get("authorization") or "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return auth.strip()


def _format_response(data: dict[str, Any], raw_mode: bool, status_code: int = 200) -> dict[str, Any]:
    if raw_mode:
        return data
    return {
        "statusCode": status_code,
        "headers": {"Content-Type": "application/json"},
        "body": json.dumps(data, ensure_ascii=False),
    }


def _numbers_equal(a: Any, b: Any, eps: float = 1e-4) -> bool:
    if a is None and b is None:
        return True
    if a is None or b is None or isinstance(a, bool) or isinstance(b, bool):
        return False
    try:
        fa = float(a)
        fb = float(b)
    except (TypeError, ValueError):
        return False
    if not (math.isfinite(fa) and math.isfinite(fb)):
        return False
    return abs(fa - fb) <= eps


def _parse_utc_iso(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        s = raw.strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def _should_write_telemetry_point(
    last_pt: dict[str, Any] | None,
    temp_c: float | None,
    hum_pct: float | None,
    assumed_is_on: bool,
    season_mode: str,
    now_utc: datetime,
    window_start_utc: datetime | None = None,
) -> tuple[bool, str]:
    if not last_pt:
        return True, "initial"

    last_dt = _parse_utc_iso(last_pt.get("ts"))
    if last_dt is None:
        return True, "ts_invalid"

    if window_start_utc is not None and last_dt < window_start_utc:
        return True, "window_entry"

    if bool(last_pt.get("assumed_is_on", False)) != bool(assumed_is_on):
        return True, "state_change"
    if str(last_pt.get("season_mode") or "winter") != str(season_mode or "winter"):
        return True, "season_change"

    elapsed_sec = (now_utc - last_dt).total_seconds()
    if elapsed_sec >= max(60, int(TELEMETRY_HEARTBEAT_SEC)):
        return True, "heartbeat"
    if elapsed_sec < max(0, int(TELEMETRY_MIN_WRITE_SEC)):
        return False, "min_interval"

    if temp_c is not None:
        prev_temp = last_pt.get("temperature_c")
        if prev_temp is None or not math.isfinite(float(prev_temp)):
            return True, "temp_appeared"
        if abs(float(temp_c) - float(prev_temp)) + 1e-6 >= float(TELEMETRY_TEMP_DEADBAND_C):
            return True, "temp_deadband"

    if hum_pct is not None:
        prev_hum = last_pt.get("humidity_pct")
        if prev_hum is None or not math.isfinite(float(prev_hum)):
            return True, "hum_appeared"
        if abs(float(hum_pct) - float(prev_hum)) + 1e-6 >= float(TELEMETRY_HUM_DEADBAND_PCT):
            return True, "hum_deadband"

    return False, "deadband_skip"


PASSIVE_TUYA_POLL_INTERVAL_SEC = 600
_PASSIVE_POLL_JITTER_SEC = 30


def _should_poll_passive_tuya(dev: dict[str, Any], now_utc: datetime) -> bool:
    last_dt = _parse_utc_iso(dev.get("updated_at"))
    if last_dt is None:
        return True
    elapsed = (now_utc - last_dt).total_seconds()
    return elapsed >= max(60, PASSIVE_TUYA_POLL_INTERVAL_SEC - _PASSIVE_POLL_JITTER_SEC)


def _sync_hub_climate_reading(
    uid: str,
    dev_id: str,
    sensor_id: str,
    dev: dict[str, Any],
    hub_cache: dict[str, dict[str, Any]],
    now_utc: datetime,
    force_touch: bool = False,
) -> tuple[float | None, float | None, bool, bool, int]:
    if sensor_id not in hub_cache:
        hub_cache[sensor_id] = fetch_tuya_hub_climate(sensor_id, user_id=uid, now_utc=now_utc)
    reading = hub_cache[sensor_id]
    temp_c, hum_pct = reading.get("temperature_c"), reading.get("humidity_pct")
    has_temp = temp_c is not None and math.isfinite(float(temp_c))
    has_hum = hum_pct is not None and math.isfinite(float(hum_pct))
    new_temp = float(temp_c) if has_temp else None
    new_hum = float(hum_pct) if has_hum else None
    updated = 0
    if has_temp or has_hum:
        temp_changed = has_temp and not _numbers_equal(dev.get("temperature_c"), new_temp)
        hum_changed = has_hum and not _numbers_equal(dev.get("humidity_pct"), new_hum)
        if (temp_changed or hum_changed or force_touch) and update_ic_device_telemetry(
            uid,
            dev_id,
            new_temp if (temp_changed or force_touch) else None,
            new_hum if (hum_changed or force_touch) else None,
            wait_timeout=1.5,
        ):
            updated = 1
    return new_temp, new_hum, has_temp, has_hum, updated


def _write_ic_telemetry_if_needed(
    uid: str,
    dev_id: str,
    dev: dict[str, Any],
    ctrl_res: dict[str, Any],
    new_temp: float | None,
    new_hum: float | None,
    win_info: dict[str, Any],
    now_utc: datetime,
) -> int:
    assumed_is_on = bool(ctrl_res.get("assumed_is_on", dev.get("assumed_is_on", False)))
    t_eff = ctrl_res.get("t_eff") if ctrl_res.get("t_eff") is not None else new_temp
    season_mode = str(dev.get("season_mode") or "winter")
    last_pt = load_last_ic_telemetry_point(uid, dev_id, wait_timeout=1.5)
    should_write, write_reason = _should_write_telemetry_point(
        last_pt, t_eff, new_hum, assumed_is_on, season_mode, now_utc, window_start_utc=win_info.get("window_start_utc")
    )
    if should_write and append_ic_telemetry_point(
        uid,
        {
            "device_id": dev_id,
            "device_name": str(dev.get("device_name") or dev_id),
            "ts": now_utc,
            "raw_temp_c": new_temp,
            "temperature_c": t_eff,
            "humidity_pct": new_hum,
            "assumed_is_on": assumed_is_on,
            "fsm_state": str(ctrl_res.get("fsm_state") or "POLL"),
            "season_mode": season_mode,
            "status": write_reason,
        },
        wait_timeout=1.5,
    ):
        return 1
    return 0


def _poll_single_ic_device(
    dev: dict[str, Any],
    rules: dict[tuple[str, str], dict[str, Any]],
    control_states: dict[tuple[str, str], dict[str, Any]],
    hub_cache: dict[str, dict[str, Any]],
    now_utc: datetime,
    now_local: datetime,
) -> dict[str, Any]:
    uid = str(dev.get("user_id") or "").strip()
    dev_id = str(dev.get("device_id") or "").strip()
    sensor_id = str(dev.get("sensor_id") or dev.get("ir_hub_id") or "").strip()
    if not uid or not dev_id or not sensor_id:
        return {"skipped_empty": True}

    rule = rules.get((uid, dev_id)) or {}
    ctrl_state = control_states.get((uid, dev_id)) or {}
    win_info = resolve_effective_window(
        now_local, str(rule.get("window_start") or ""), str(rule.get("window_end") or ""), ctrl_state, now_utc=now_utc
    )
    in_window = bool(win_info["in_window"])
    is_vacation = bool(dev.get("vacation_mode", False))
    auto_enabled = bool(rule.get("auto_enabled", True))
    is_active = in_window and (not is_vacation) and auto_enabled

    if is_active or (sensor_id in hub_cache) or _should_poll_passive_tuya(dev, now_utc):
        new_temp, new_hum, has_temp, has_hum, updated = _sync_hub_climate_reading(
            uid, dev_id, sensor_id, dev, hub_cache, now_utc, force_touch=(not is_active)
        )
    else:
        new_temp, new_hum, has_temp, has_hum, updated = None, None, False, False, 0

    hub_id = str(dev.get("ir_hub_id") or "").strip()
    remote_is_on: bool | None = None
    if hub_id and is_active:
        ac_status = fetch_ir_ac_status(hub_id, dev_id, user_id=uid)
        if ac_status.get("ok") and ac_status.get("is_on") is not None:
            remote_is_on = bool(ac_status.get("is_on"))

    ctrl_res = evaluate_and_apply_ic_control(
        dev=dev, rule=rule, ctrl=ctrl_state, raw_temp_c=new_temp, now_utc=now_utc,
        in_window=in_window, now_local=now_local, remote_is_on=remote_is_on,
        clear_window_override=bool(win_info.get("override_expired")),
    )
    action_inc = 1 if (ctrl_res.get("action") in ("on", "off") and ctrl_res.get("ok")) else 0
    cutoff_inc = 1 if ctrl_res.get("cutoff") else 0

    if bool(dev.get("vacation_mode", False)):
        return {"updated": updated, "action": action_inc, "cutoff": cutoff_inc, "skip": "vacation"}
    if not in_window:
        return {"updated": updated, "action": action_inc, "cutoff": cutoff_inc, "skip": "window"}
    if not bool(rule.get("auto_enabled", True)):
        return {"updated": updated, "action": action_inc, "cutoff": cutoff_inc, "skip": "auto"}
    if not has_temp and not has_hum:
        return {"updated": updated, "action": action_inc, "cutoff": cutoff_inc, "skip": "no_reading"}

    written = _write_ic_telemetry_if_needed(uid, dev_id, dev, ctrl_res, new_temp, new_hum, win_info, now_utc)
    return {"updated": updated, "action": action_inc, "cutoff": cutoff_inc, "written": written, "skip": "" if written else "deadband"}


def _run_cron_telemetry_poll() -> dict[str, Any]:
    ensure_base_secrets()
    devices = load_all_ic_devices(wait_timeout=1.5)
    rules = load_all_ic_regulation_rules(wait_timeout=1.5)
    control_states = load_all_ic_control_states(wait_timeout=1.5)
    hub_cache: dict[str, dict[str, Any]] = {}
    counts = {"updated": 0, "control_actions": 0, "cutoffs": 0, "points_written": 0, "points_skipped": 0, "points_skipped_window": 0, "points_skipped_vacation": 0, "points_skipped_auto": 0}
    now_utc = datetime.now(timezone.utc)
    now_local = now_utc.astimezone(get_active_tz())

    for dev in devices:
        uid = str(dev.get("user_id") or "").strip()
        dev_id = str(dev.get("device_id") or "").strip()
        try:
            res = _poll_single_ic_device(dev, rules, control_states, hub_cache, now_utc, now_local)
            if res.get("skipped_empty"):
                continue
            counts["updated"] += res.get("updated", 0)
            counts["control_actions"] += res.get("action", 0)
            counts["cutoffs"] += res.get("cutoff", 0)
            counts["points_written"] += res.get("written", 0)
            skip = res.get("skip") or ""
            if skip:
                counts["points_skipped"] += 1
                if skip in ("window", "vacation", "auto"):
                    counts[f"points_skipped_{skip}"] += 1
        except Exception as exc:
            counts["points_skipped"] += 1
            append_log(uid, "cron_device_poll_error", {"device_id": dev_id, "error": str(exc)}, level="warn")

    summary = {"ok": True, "mode": "telemetry_poll", "devices_total": len(devices), "hubs_polled": len(hub_cache), **counts}
    append_log("system", "cron_telemetry_poll", summary, level="debug")
    return summary


def _dispatch_smart_home_request(
    req_type: str,
    event: dict[str, Any],
    payload: dict[str, Any],
    context: Any = None,
    raw_mode: bool = False,
) -> dict[str, Any]:
    token = _extract_bearer_token(event)
    if not token and isinstance(payload, dict):
        p_headers = payload.get("headers") or {}
        if isinstance(p_headers, dict):
            auth = str(p_headers.get("authorization") or p_headers.get("Authorization") or "")
            token = auth[7:].strip() if auth.lower().startswith("bearer ") else auth.strip()

    req_headers = {
        str(k).lower(): v
        for k, v in ((event.get("headers") or {}) if isinstance(event.get("headers"), dict) else {}).items()
    }
    if isinstance(payload.get("headers"), dict):
        for k, v in payload["headers"].items():
            req_headers.setdefault(str(k).lower(), v)
    request_id = str(
        req_headers.get("x-request-id") or req_headers.get("request_id") or payload.get("request_id") or ""
    )

    session = unpack_token(token)
    if not session or not session.get("user_id"):
        append_log(
            "anonymous",
            "uya_unauthorized",
            {"req_type": req_type, "request_id": request_id},
            level="debug",
        )
        return _format_response(
            {"request_id": request_id, "error": "unauthorized"},
            raw_mode=raw_mode,
            status_code=401,
        )

    user_id = str(session["user_id"])
    append_log(
        user_id,
        f"uya_request_{req_type}",
        {"request_id": request_id, "payload": payload},
        level="debug",
    )

    if req_type == "discovery":
        res = handle_discovery(user_id=user_id, request_id=request_id, session=session)
    elif req_type == "query":
        res = handle_query(user_id=user_id, request_id=request_id, payload=payload, session=session)
    elif req_type == "action":
        res = handle_action(user_id=user_id, request_id=request_id, payload=payload, session=session)
    elif req_type == "unlink":
        res = handle_unlink(user_id=user_id, request_id=request_id)
    else:
        return _format_response({"request_id": request_id, "error": "not_found"}, raw_mode=raw_mode, status_code=404)

    append_log(
        user_id,
        f"uya_response_{req_type}",
        {"request_id": request_id, "response": res},
        level="debug",
    )
    return _format_response(res, raw_mode=raw_mode, status_code=200)


def handler(event: dict[str, Any], context: Any = None) -> dict[str, Any]:
    if not isinstance(event, dict):
        return {
            "statusCode": 400,
            "headers": {"Content-Type": "application/json"},
            "body": json.dumps({"error": "invalid_event"}),
        }

    ensure_base_secrets()

    path = _resolve_request_path(event)
    method = str(event.get("httpMethod") or "GET").upper()

    if path.startswith("/settings"):
        return handle_settings(event)

    if path.startswith("/oauth/authorize"):
        if method == "POST":
            return handle_oauth_authorize_post(event)
        return handle_oauth_authorize(event)

    if path.startswith("/oauth/token"):
        return handle_oauth_token(event)

    parsed_body, body_ok = parse_request_payload(event, allow_form_qs=False)
    if not body_ok or parsed_body is None:
        return {
            "statusCode": 400,
            "headers": {"Content-Type": "application/json"},
            "body": json.dumps({"error": "invalid_json"}),
        }

    trig = _resolve_trigger(event, parsed_body)
    if trig == "cron":
        res = _run_cron_telemetry_poll()
        return {
            "statusCode": 200,
            "headers": {"Content-Type": "application/json"},
            "body": json.dumps(res, ensure_ascii=False),
        }

    if path == "/v1.0" and method in ("GET", "HEAD"):
        append_log("system", "uya_ping", {"path": path, "method": method}, level="debug")
        return {
            "statusCode": 200,
            "headers": {"Content-Type": "application/json"},
            "body": "" if method == "HEAD" else json.dumps({"status": "ok"}),
        }

    req_type = str(event.get("request_type") or parsed_body.get("request_type") or "").strip().lower()
    if req_type in ("discovery", "query", "action", "unlink"):
        return _dispatch_smart_home_request(req_type, event, parsed_body, context, raw_mode=True)

    if path.startswith("/v1.0/"):
        if path.endswith("/user/devices") and method == "GET":
            return _dispatch_smart_home_request("discovery", event, parsed_body, context, raw_mode=False)
        if path.endswith("/user/devices/query") and method == "POST":
            return _dispatch_smart_home_request("query", event, parsed_body, context, raw_mode=False)
        if path.endswith("/user/devices/action") and method == "POST":
            return _dispatch_smart_home_request("action", event, parsed_body, context, raw_mode=False)
        if path.endswith("/user/unlink") and method == "POST":
            return _dispatch_smart_home_request("unlink", event, parsed_body, context, raw_mode=False)

    append_log(
        "system",
        "http_not_found",
        {
            "method": method,
            "resolved_path": path,
            "raw_path": event.get("path"),
            "raw_url": event.get("url"),
            "path_params": event.get("pathParams"),
        },
        level="debug",
    )
    return {
        "statusCode": 404,
        "headers": {"Content-Type": "application/json"},
        "body": json.dumps({"error": "not_found"}),
    }
# BUILD_END: bld-20261215T0500Z-f3c9d107 | src/index.py | throttle passive tuya polling to 10 min
