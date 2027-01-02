# FILE_BUILD: bld-20270102T1022Z-5c7e1a9d | smart_ic_local_bridge/src/runner.py
import argparse
import base64
import contextlib
import json
import os
import signal
import sys
import threading
import time
import urllib.parse
from datetime import datetime, time as dt_time, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from automation import _resolve_outdoor_temp, apply_manual_command, poll_room_sensors_cycle, run_cron_cycle
from config import ADDON_VERSION, CRON_INTERVAL_SEC, LOCAL_DB_PATH, LOCAL_HTTP_HOST, LOCAL_HTTP_PORT, SANDBOX_MODE
from ha_client import DeviceGateway
from local_auth import (
    build_app_origin,
    build_auth_cookie_header,
    build_ha_authorize_url,
    create_session_token,
    exchange_ha_auth_code,
    extract_controller_token,
    is_request_authenticated,
    parse_ed25519_pubkey,
    render_auth_error_page,
    resolve_ha_public_base,
    verify_controller_request,
    verify_oauth_state,
)
from local_storage import (
    StateStore,
    append_log,
    default_ic_regulation_rule,
    device_row_to_ui_dict,
    get_daily_log_health,
    read_raw_log_text,
    read_recent_logs,
    resolve_calendar_season,
    resolve_effective_window,
    resolve_host_id,
    resolve_instance_info,
    resolve_instance_uuid,
    resolve_runtime_mode,
)
from report import build_logs_filename, build_markdown_report, build_report_filename, build_rooms_telemetry_report
from utils import extract_ingress_path, normalize_hhmm, parse_utc_dt
from validator import validate_room_settings
from settings_ui import render_room_sensor_day_svg
from web_ui import handle_settings_get, handle_settings_post

ASSETS_DIR = Path(__file__).resolve().parent / "assets"
PROCESS_STARTED_MONO = time.monotonic()

_LISTEN_PORTS_CACHE: dict[str, Any] = {"ts": 0.0, "ports": None}


def resolve_listen_ports(*, force_refresh: bool = False) -> list[str]:
    base_port = int(LOCAL_HTTP_PORT)
    out = [str(base_port)]
    sup_token = os.environ.get("SUPERVISOR_TOKEN", "").strip()
    if not sup_token:
        return out
    now_m = time.monotonic()
    if not force_refresh and _LISTEN_PORTS_CACHE["ports"] is not None and (now_m - float(_LISTEN_PORTS_CACHE["ts"])) < 60.0:
        return list(_LISTEN_PORTS_CACHE["ports"])
    try:
        import urllib.request
        req = urllib.request.Request(
            "http://supervisor/addons/self/info",
            headers={"Authorization": f"Bearer {sup_token}", "Accept": "application/json"},
            method="GET",
        )
        with urllib.request.urlopen(req, timeout=1.5) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
        parsed = json.loads(raw)
        data = parsed.get("data") if isinstance(parsed, dict) and isinstance(parsed.get("data"), dict) else parsed
        net = data.get("network") if isinstance(data, dict) else None
        if isinstance(net, dict):
            key = f"{base_port}/tcp"
            ext_val = net.get(key)
            if ext_val is None:
                for k, v in net.items():
                    if str(k).split("/")[0].strip() == str(base_port) and v is not None:
                        ext_val = v
                        break
            if ext_val is not None:
                try:
                    ext_int = int(ext_val)
                    if 1 <= ext_int <= 65535:
                        mapping = f"{base_port}:{ext_int}"
                        if mapping not in out:
                            out.append(mapping)
                except (TypeError, ValueError) as exc:
                    append_log("resolve_listen_ports_item_error", {"value": str(ext_val), "error": str(exc)}, level="debug")
    except Exception as exc:
        append_log("resolve_listen_ports_error", {"error": str(exc)}, level="debug")
    _LISTEN_PORTS_CACHE["ts"] = now_m
    _LISTEN_PORTS_CACHE["ports"] = list(out)
    return out



def _build_manifest_json(base_path: str = "") -> str:
    bp = str(base_path or "").strip().rstrip("/")
    return json.dumps(
        {
            "name": "Smart-IC Local",
            "short_name": "Smart-IC",
            "start_url": f"{bp}/settings?tab=control",
            "display": "standalone",
            "background_color": "#f7f8fa",
            "theme_color": "#1f6feb",
            "icons": [
                {"src": f"{bp}/smart-ic-192.png", "sizes": "192x192", "type": "image/png"},
                {"src": f"{bp}/smart-ic-512.png", "sizes": "512x512", "type": "image/png"},
            ],
        },
        ensure_ascii=False,
    )


_SW_JS = (
    "self.addEventListener('install', () => self.skipWaiting());\n"
    "self.addEventListener('activate', (e) => e.waitUntil(self.clients.claim()));\n"
)


def _json_response(data: Any, status_code: int = 200) -> dict[str, Any]:
    return {
        "statusCode": status_code,
        "headers": {"Content-Type": "application/json; charset=utf-8"},
        "body": json.dumps(data, ensure_ascii=False),
    }


def _asset_response(filename: str, content_type: str, cache_control: str = "public, max-age=86400") -> dict[str, Any]:
    fp = ASSETS_DIR / filename
    if not fp.exists():
        return {"statusCode": 404, "headers": {"Content-Type": "text/plain"}, "body": "Not found"}
    raw = fp.read_bytes()
    return {
        "statusCode": 200,
        "headers": {"Content-Type": content_type, "Cache-Control": cache_control},
        "body": base64.b64encode(raw).decode("ascii"),
        "isBase64Encoded": True,
    }


def dispatch_http_request(
    store: StateStore,
    gateway: DeviceGateway,
    method: str,
    path: str,
    query_params: dict[str, str] | None = None,
    headers: dict[str, str] | None = None,
    body_text: str = "",
    cron_status: dict[str, Any] | None = None,
    client_ip: str = "",
) -> dict[str, Any]:
    m = str(method or "GET").upper()
    clean_path = "/" + str(path or "/").strip().lstrip("/")
    q = query_params or {}
    hdrs = headers or {}
    base_path = extract_ingress_path(hdrs)

    if clean_path == "/":
        return {
            "statusCode": 302,
            "headers": {"Location": f"{base_path}/settings", "Content-Type": "text/plain; charset=utf-8"},
            "body": "",
        }

    if clean_path == "/health":
        db_ok = store.health_check()
        ha_ok: bool | None = False
        ha_target = ""
        ha_error = ""
        try:
            if hasattr(gateway, "ping_status") and "ping" not in getattr(gateway, "__dict__", {}):
                ping_res = gateway.ping_status(timeout=2.5)
                ha_ok = ping_res.get("ha_ok")
                ha_target = str(ping_res.get("ha_target") or "")
                ha_error = str(ping_res.get("ha_error") or "")
            else:
                ha_ok = bool(gateway.ping())
        except Exception as exc:
            ha_ok = False
            ha_error = str(exc)[:140]
        rooms_cnt = len(store.list_device_states())
        cs = cron_status or {}
        inst_info = resolve_instance_info(store, gateway, fetch_ha=bool(ha_ok))
        return _json_response(
            {
                "ok": bool(db_ok),
                "db_ok": db_ok,
                "ha_ok": ha_ok,
                "ha_target": ha_target,
                "ha_error": ha_error,
                "service_type": "smart_ic",
                "appliance_type": "air_conditioner",
                "uptime_sec": max(0, int(time.monotonic() - PROCESS_STARTED_MONO)),
                "version": ADDON_VERSION,
                "instance_uuid": resolve_instance_uuid(store.db_path),
                "host_id": resolve_host_id(store.db_path),
                "runtime_mode": resolve_runtime_mode(),
                "listen_port": int(LOCAL_HTTP_PORT),
                "listen_ports": resolve_listen_ports(),
                "instance_name": inst_info["instance_name"],
                "ha_location_name": inst_info["ha_location_name"],
                "rooms": rooms_cnt,
                "last_cron_at": cs.get("last_cron_at"),
                "last_cron_ok": cs.get("last_cron_ok"),
                "sandbox": bool(getattr(gateway, "sandbox_mode", SANDBOX_MODE)),
            },
            status_code=200 if db_ok else 503,
        )

    if clean_path == "/manifest.json":
        return {"statusCode": 200, "headers": {"Content-Type": "application/manifest+json; charset=utf-8"}, "body": _build_manifest_json(base_path)}
    if clean_path == "/sw.js":
        return {"statusCode": 200, "headers": {"Content-Type": "application/javascript; charset=utf-8"}, "body": _SW_JS}
    if clean_path in ("/favicon.ico", "/smart-ic.ico"):
        return _asset_response("smart-ic.ico", "image/x-icon")
    if clean_path == "/smart-ic-192.png":
        return _asset_response("smart-ic-192.png", "image/png")
    if clean_path == "/smart-ic-512.png":
        return _asset_response("smart-ic-512.png", "image/png")
    if clean_path == "/assets/app.css":
        return _asset_response("app.css", "text/css; charset=utf-8", cache_control="no-cache")
    if clean_path == "/assets/app.js":
        return _asset_response("app.js", "application/javascript; charset=utf-8", cache_control="no-cache")

    if clean_path == "/auth/callback" and m == "GET":
        code = str(q.get("code") or "").strip()
        state = str(q.get("state") or "").strip()
        st_data = verify_oauth_state(state)
        if not code or st_data is None:
            login_url = build_ha_authorize_url(hdrs, next_url="/settings")
            return {
                "statusCode": 401,
                "headers": {"Content-Type": "text/html; charset=utf-8"},
                "body": render_auth_error_page("Некорректный или устаревший ответ авторизации Home Assistant.", login_url=login_url, base_path=base_path),
            }
        client_id = f"{build_app_origin(hdrs)}/"
        if not exchange_ha_auth_code(code, client_id, ha_base_url=getattr(gateway, "ha_url", ""), fallback_base_url=resolve_ha_public_base(hdrs)):
            login_url = build_ha_authorize_url(hdrs, next_url=str(st_data.get("next") or "/settings"))
            return {
                "statusCode": 401,
                "headers": {"Content-Type": "text/html; charset=utf-8"},
                "body": render_auth_error_page("Home Assistant отклонил код авторизации.", login_url=login_url, base_path=base_path),
            }
        next_url = str(st_data.get("next") or "/settings")
        return {
            "statusCode": 302,
            "headers": {
                "Location": f"{base_path}{next_url}",
                "Set-Cookie": build_auth_cookie_header(create_session_token()),
                "Content-Type": "text/plain; charset=utf-8",
            },
            "body": "",
        }

    if clean_path == "/auth/handoff" and m == "GET":
        ticket = str(q.get("ticket") or "").strip()
        consumed = store.consume_handoff_ticket(ticket)
        if not consumed:
            return {
                "statusCode": 401,
                "headers": {"Content-Type": "text/html; charset=utf-8"},
                "body": render_auth_error_page("Одноразовая ссылка входа недействительна или истекла.", login_url=f"{base_path}/settings", base_path=base_path),
            }
        return {
            "statusCode": 302,
            "headers": {
                "Location": f"{base_path}/settings",
                "Set-Cookie": build_auth_cookie_header(create_session_token()),
                "Content-Type": "text/plain; charset=utf-8",
            },
            "body": "",
        }

    if clean_path == "/settings":
        if m == "POST":
            return handle_settings_post(store, gateway, body_text, q, hdrs, client_ip=client_ip)
        return handle_settings_get(store, gateway, q, hdrs, cron_status=cron_status, client_ip=client_ip)

    if clean_path.startswith("/api/v1/"):
        inst_uuid = resolve_instance_uuid(store.db_path)
        if clean_path == "/api/v1/auth/pair" and m == "POST":
            try:
                payload = json.loads(body_text) if body_text.strip() else {}
            except (json.JSONDecodeError, TypeError, ValueError):
                return _json_response({"ok": False, "error": "invalid_json"}, status_code=400)
            if not isinstance(payload, dict):
                return _json_response({"ok": False, "error": "invalid_json"}, status_code=400)
            ok_code, code_err = store.verify_and_consume_pair_code(str(payload.get("code") or ""))
            if not ok_code:
                append_log("controller_pair_failed", {"reason": code_err, "client_ip": client_ip}, level="warn")
                return _json_response({"ok": False, "error": code_err}, status_code=403)
            kid = str(payload.get("kid") or "").strip()
            pub_b64 = str(payload.get("pubkey_b64") or "").strip()
            label = str(payload.get("label") or "Climate Superadmin").strip()
            try:
                parse_ed25519_pubkey(pub_b64)
            except Exception as exc:
                return _json_response({"ok": False, "error": f"invalid_pubkey: {exc}"}, status_code=400)
            ctrl = store.upsert_trusted_controller(
                kid=kid,
                pubkey_b64=pub_b64,
                allowed_cidrs=payload.get("allowed_cidrs"),
                label=label,
                controller_ip=client_ip,
            )
            append_log("controller_paired", {"kid": kid, "label": label, "client_ip": client_ip})
            return _json_response(
                {
                    "ok": True,
                    "instance_uuid": inst_uuid,
                    "host_id": resolve_host_id(store.db_path),
                    "runtime_mode": resolve_runtime_mode(),
                    "controller": ctrl,
                }
            )

        if clean_path == "/api/v1/auth/handoff" and m == "POST":
            ok_ctrl, reason, meta = verify_controller_request(store, hdrs, client_ip, inst_uuid)
            if not ok_ctrl:
                append_log("controller_auth_failed", {"path": clean_path, "reason": reason, "client_ip": client_ip, **(meta or {})}, level="warn")
                sc = 403 if reason == "ip_not_allowed" else 401
                return _json_response({"ok": False, "error": reason}, status_code=sc)
            ticket = store.create_handoff_ticket(str((meta or {}).get("kid") or ""), ttl_sec=30)
            return _json_response({"ok": True, "ticket": ticket, "ttl_sec": 30, "instance_uuid": inst_uuid})

        ctrl_token = extract_controller_token(hdrs)
        if ctrl_token:
            if clean_path not in ("/api/v1/settings/backup", "/api/v1/settings/restore", "/api/v1/logs", "/api/v1/rooms", "/api/v1/report"):
                return _json_response({"ok": False, "error": "forbidden_endpoint_for_controller"}, status_code=403)
            ok_ctrl, reason, meta = verify_controller_request(store, hdrs, client_ip, inst_uuid)
            if not ok_ctrl:
                append_log("controller_auth_failed", {"path": clean_path, "reason": reason, "client_ip": client_ip, **(meta or {})}, level="warn")
                sc = 403 if reason == "ip_not_allowed" else 401
                return _json_response({"ok": False, "error": reason}, status_code=sc)
        elif not is_request_authenticated(hdrs, client_ip=client_ip):
            return _json_response({"ok": False, "error": "unauthorized"}, status_code=401)
        if clean_path == "/api/v1/rooms" and m == "GET":
            tz = store.get_active_tz()
            now_utc = datetime.now(timezone.utc)
            cal_season = resolve_calendar_season(now_utc.astimezone(tz), store.get_season_config()) or ""
            remotes_by_alias = {str(rm.get("remote_alias") or ""): rm for rm in store.list_remotes()}
            acs_by_alias = {str(ac.get("ac_alias") or ""): ac for ac in store.list_air_conditioners()}
            rooms = []
            for r in store.list_device_states():
                d = device_row_to_ui_dict(r)
                did = str(d.get("device_id") or "").strip()
                dname = str(d.get("device_name") or did)
                ctrl = store.get_control_state(did) or {}
                rule = store.get_regulation_rule(did) or default_ic_regulation_rule(did, dname)
                win_info = resolve_effective_window(
                    now_utc.astimezone(tz),
                    normalize_hhmm(rule.get("window_start")),
                    normalize_hhmm(rule.get("window_end")),
                    ctrl,
                    now_utc=now_utc,
                    manual_run=bool(rule.get("manual_run", False)),
                )
                ov_label = ""
                if win_info.get("override_active") and win_info.get("override_until"):
                    ov_dt = parse_utc_dt(win_info["override_until"])
                    ov_hhmm = ov_dt.astimezone(tz).strftime("%H:%M") if ov_dt else ""
                    if ov_hhmm:
                        ov_prefix = "Досрочный старт до" if win_info.get("override_mode") == "force_in" else "Досрочный стоп до"
                        ov_label = f"{ov_prefix} {ov_hhmm}"
                rem_al = str(d.get("remote_alias") or "").strip()
                ac_al = str(d.get("ac_alias") or "").strip()
                rem_obj = remotes_by_alias.get(rem_al) or {}
                ac_obj = acs_by_alias.get(ac_al) or {}
                em = d.get("entity_mapping") if isinstance(d.get("entity_mapping"), dict) else {}
                d["control_state"] = {
                    "fsm_state": str(ctrl.get("fsm_state") or "IDLE_OFF"),
                    "last_reason": str(ctrl.get("last_reason") or ""),
                    "hold_until": ctrl.get("hold_until"),
                    "pending_window_off": bool(ctrl.get("pending_window_off", False)),
                    "last_slope_c_h": ctrl.get("last_slope_c_h"),
                    "last_predicted_temp_c": ctrl.get("last_predicted_temp_c"),
                    "window_end_reached_at": ctrl.get("window_end_reached_at"),
                    "window_exit_handled_at": ctrl.get("window_exit_handled_at"),
                    "window_exit_status": str(ctrl.get("window_exit_status") or ""),
                }
                d["rule"] = {
                    "window_start": str(rule.get("window_start") or ""),
                    "window_end": str(rule.get("window_end") or ""),
                    "manual_run": bool(rule.get("manual_run", False)),
                    "auto_enabled": bool(rule.get("auto_enabled", True)),
                    "predictive_enabled": bool(rule.get("predictive_enabled", True)),
                    "hysteresis_c": rule.get("hysteresis_c"),
                }
                d["cal_season"] = cal_season
                d["override_label"] = ov_label
                d["log_health"] = get_daily_log_health(tz, device_id=did, room_alias=d.get("room_alias"))
                d["components"] = {
                    "remote_alias": rem_al,
                    "remote_name": str(rem_obj.get("remote_name") or rem_al),
                    "remote_entity": str(em.get("remote_entity") or rem_obj.get("remote_entity") or ""),
                    "ac_alias": ac_al,
                    "ac_name": str(ac_obj.get("ac_name") or ac_al),
                    "ir_vendor": str(ac_obj.get("ir_vendor") or d.get("ir_vendor") or ""),
                    "temperature_sensor": str(em.get("temperature_sensor") or rem_obj.get("temperature_sensor") or ""),
                    "humidity_sensor": str(em.get("humidity_sensor") or rem_obj.get("humidity_sensor") or ""),
                }
                rooms.append(d)
            rooms_catalog = store.list_rooms()
            types_by_key = {str(st.get("type_key") or ""): st for st in store.list_sensor_types()}
            latest_tel = store.list_latest_room_sensor_telemetry()
            room_sensors = []
            for s in store.list_room_sensors():
                sid = str(s.get("sensor_id") or "")
                st_key = str(s.get("sensor_type") or "")
                t_obj = types_by_key.get(st_key, {})
                lat = latest_tel.get(sid) or {}
                room_sensors.append({
                    **s,
                    "unit": str(t_obj.get("unit") or ""),
                    "type_label": str(t_obj.get("label") or st_key),
                    "last_ts": lat.get("ts"),
                    "last_value_num": lat.get("value_num"),
                    "last_value_text": lat.get("value_text"),
                    "last_status": str(lat.get("status") or ""),
                })
            w_cfg = store.get_weather_config()
            w_src = str(w_cfg.get("source") or "none").strip().lower()
            weather_info = None
            if w_src != "none":
                w_eid = str(w_cfg.get("entity_id") or "").strip()
                states_by_id: dict[str, dict[str, Any]] = {}
                if w_src in ("sensor", "weather") and w_eid:
                    try:
                        st_list = gateway.get_states() or []
                        states_by_id = {str(s.get("entity_id") or ""): s for s in st_list if isinstance(s, dict) and s.get("entity_id")}
                    except Exception as exc:
                        append_log("rooms_weather_fetch_failed", {"error": str(exc)}, level="debug")
                        states_by_id = {}
                out_t = _resolve_outdoor_temp(w_cfg, states_by_id)
                w_state = ""
                if w_src == "weather" and w_eid and w_eid in states_by_id:
                    w_state = str(states_by_id[w_eid].get("state") or "").strip()
                weather_info = {
                    "source": w_src,
                    "entity_id": w_eid,
                    "outdoor_temp_c": out_t,
                    "weather_state": w_state,
                    "safety_enabled": bool(w_cfg.get("safety_enabled", False)),
                    "safety_blocked": bool(w_cfg.get("safety_blocked", False)),
                }
            return _json_response({
                "ok": True,
                "rooms": rooms,
                "rooms_catalog": rooms_catalog,
                "room_sensors": room_sensors,
                "weather": weather_info,
            })
        if clean_path == "/api/v1/ha/devices" and m == "GET":
            try:
                cat = gateway.list_available_devices()
                return _json_response({"ok": True, **cat})
            except Exception as exc:
                return _json_response({"ok": False, "error": str(exc)}, status_code=502)
        if clean_path.startswith("/api/v1/rooms/") and clean_path.endswith("/validate") and m == "GET":
            parts = clean_path.split("/")
            room_id = parts[4] if len(parts) >= 6 else ""
            res = validate_room_settings(store, gateway, room_id)
            return _json_response(res)
        if clean_path.startswith("/api/v1/rooms/") and clean_path.endswith("/command") and m == "POST":
            parts = clean_path.split("/")
            room_id = parts[4] if len(parts) >= 6 else ""
            try:
                payload = json.loads(body_text) if body_text.strip() else {}
            except (json.JSONDecodeError, TypeError, ValueError):
                return _json_response({"ok": False, "error": "invalid_json"}, status_code=400)
            if not isinstance(payload, dict):
                return _json_response({"ok": False, "error": "invalid_json"}, status_code=400)
            res = apply_manual_command(
                store,
                gateway,
                room_id,
                turn_on=payload.get("turn_on"),
                season_mode=payload.get("season_mode"),
                target_temp_c=payload.get("target_temp_c"),
                vacation_mode=payload.get("vacation_mode"),
            )
            return _json_response(res, status_code=200 if res.get("ok") else 400)
        if clean_path == "/api/v1/settings/backup" and m == "GET":
            backup_body = store.export_all_settings_backup()
            dl = str(q.get("download") or "").strip().lower()
            if dl in ("1", "true", "yes"):
                return {
                    "statusCode": 200,
                    "headers": {
                        "Content-Type": "application/json; charset=utf-8",
                        "Content-Disposition": 'attachment; filename="smart_ic_settings_backup.json"',
                    },
                    "body": backup_body,
                }
            return {
                "statusCode": 200,
                "headers": {"Content-Type": "application/json; charset=utf-8"},
                "body": backup_body,
            }
        if clean_path == "/api/v1/settings/restore" and m == "POST":
            preserve = str(q.get("preserve_instance_name") or "1").strip().lower() not in ("0", "false", "no")
            try:
                counts = store.import_all_settings_backup(body_text, preserve_instance_name=preserve)
                return _json_response({"ok": True, "counts": counts})
            except Exception as exc:
                return _json_response({"ok": False, "error": str(exc)}, status_code=400)
        if clean_path == "/api/v1/profiles/backup" and m == "GET":
            backup_body = store.export_room_profiles_backup()
            dl = str(q.get("download") or "").strip().lower()
            if dl in ("1", "true", "yes"):
                return {
                    "statusCode": 200,
                    "headers": {
                        "Content-Type": "application/json; charset=utf-8",
                        "Content-Disposition": 'attachment; filename="smart_ic_profiles_backup.json"',
                    },
                    "body": backup_body,
                }
            return {
                "statusCode": 200,
                "headers": {"Content-Type": "application/json; charset=utf-8"},
                "body": backup_body,
            }
        if clean_path == "/api/v1/profiles/restore" and m == "POST":
            try:
                cnt = store.restore_room_profiles(body_text)
                return _json_response({"ok": True, "count": cnt})
            except Exception as exc:
                return _json_response({"ok": False, "error": str(exc)}, status_code=400)
        if clean_path == "/api/v1/cron/run" and m == "POST":
            res = run_cron_cycle(store, gateway)
            if cron_status is not None:
                cron_status["last_cron_at"] = res.get("ts")
                cron_status["last_cron_ok"] = bool(res.get("ok"))
            return _json_response(res, status_code=200 if res.get("ok") else 500)
        if clean_path == "/api/v1/rooms/poll" and m == "POST":
            res = poll_room_sensors_cycle(store, gateway)
            return _json_response(res, status_code=200 if res.get("ok") else 500)
        if clean_path == "/api/v1/rooms/sensor_telemetry" and m == "GET":
            sid = str(q.get("sensor_id") or "").strip()
            rs = store.get_room_sensor(sid)
            if not rs:
                return _json_response({"ok": False, "error": "sensor_not_found"}, status_code=404)
            tz = store.get_active_tz()
            today = datetime.now(timezone.utc).astimezone(tz).date()
            start_local = datetime.combine(today, dt_time(0, 0), tzinfo=tz)
            end_local = start_local + timedelta(days=1)
            pts = store.query_room_sensor_telemetry_range(
                start_local.astimezone(timezone.utc),
                end_local.astimezone(timezone.utc),
                sensor_id=sid,
            )
            types_by_key = {str(st.get("type_key") or ""): st for st in store.list_sensor_types()}
            t_obj = types_by_key.get(str(rs.get("sensor_type") or ""), {})
            unit = str(t_obj.get("unit") or "")
            t_lbl = str(t_obj.get("label") or rs.get("sensor_type") or "")
            room_obj = store.get_room(str(rs.get("room_alias") or "")) or {}
            svg_html, stats = render_room_sensor_day_svg(pts, start_local, end_local, tz, unit=unit)
            return _json_response(
                {
                    "ok": True,
                    "date": today.strftime("%Y-%m-%d"),
                    "sensor": {
                        "sensor_id": sid,
                        "entity_id": str(rs.get("entity_id") or ""),
                        "ha_name": str(rs.get("ha_name") or rs.get("entity_id") or ""),
                        "sensor_type": str(rs.get("sensor_type") or ""),
                        "type_label": t_lbl,
                        "unit": unit,
                        "room_alias": str(rs.get("room_alias") or ""),
                        "room_name": str(room_obj.get("room_name") or rs.get("room_alias") or ""),
                    },
                    "stats": stats,
                    "svg": svg_html,
                }
            )
        if clean_path == "/api/v1/rooms/report" and m == "GET":
            dl = str(q.get("download") or "").strip().lower()
            date_str = str(q.get("date") or "").strip()
            inst_name = resolve_instance_info(store, gateway)["instance_name"]
            md_body = build_rooms_telemetry_report(store, date_str=date_str, instance_name=inst_name)
            safe_date = date_str or "today"
            fname = f"smart-ic_rooms_{safe_date}.md"
            if dl in ("1", "true", "yes"):
                return {
                    "statusCode": 200,
                    "headers": {
                        "Content-Type": "text/markdown; charset=utf-8",
                        "Content-Disposition": f'attachment; filename="{fname}"',
                    },
                    "body": md_body,
                }
            return {
                "statusCode": 200,
                "headers": {"Content-Type": "text/markdown; charset=utf-8"},
                "body": md_body,
            }
        if clean_path == "/api/v1/report" and m == "GET":
            dl = str(q.get("download") or "").strip().lower()
            try:
                hours_n = int(q.get("hours") or 24)
            except (TypeError, ValueError):
                hours_n = 24
            try:
                tail_n = int(q.get("tail") or 200)
            except (TypeError, ValueError):
                tail_n = 200
            dev_filter = str(q.get("device_id") or "").strip()
            fname = build_report_filename(store)
            inst_name = resolve_instance_info(store, gateway)["instance_name"]
            md_body = build_markdown_report(store, hours=hours_n, log_tail=tail_n, device_id=dev_filter, instance_name=inst_name)
            if dl in ("1", "true", "yes"):
                return {
                    "statusCode": 200,
                    "headers": {
                        "Content-Type": "text/markdown; charset=utf-8",
                        "Content-Disposition": f'attachment; filename="{fname}"',
                    },
                    "body": md_body,
                }
            return {
                "statusCode": 200,
                "headers": {
                    "Content-Type": "text/plain; charset=utf-8",
                    "Content-Disposition": f'inline; filename="{fname}"',
                },
                "body": md_body,
            }
        if clean_path == "/api/v1/logs" and m == "GET":
            dl = str(q.get("download") or "").strip().lower()
            if dl in ("1", "true", "yes"):
                return {
                    "statusCode": 200,
                    "headers": {
                        "Content-Type": "application/x-ndjson; charset=utf-8",
                        "Content-Disposition": f'attachment; filename="{build_logs_filename(store)}"',
                    },
                    "body": read_raw_log_text(),
                }
            try:
                tail_n = int(q.get("tail") or 200)
            except (TypeError, ValueError):
                tail_n = 200
            entries = read_recent_logs(tail=tail_n)
            return _json_response({"ok": True, "count": len(entries), "entries": entries})
        return _json_response({"ok": False, "error": "not_found"}, status_code=404)

    return {"statusCode": 404, "headers": {"Content-Type": "text/plain; charset=utf-8"}, "body": "Not found"}


_IGNORED_SOCKET_ERRORS = (ConnectionResetError, BrokenPipeError, ConnectionAbortedError)


class _QuietThreadingHTTPServer(ThreadingHTTPServer):
    def handle_error(self, request: Any, client_address: Any) -> None:
        _, exc, _ = sys.exc_info()
        if isinstance(exc, _IGNORED_SOCKET_ERRORS):
            return
        super().handle_error(request, client_address)


def make_http_handler(
    store: StateStore,
    gateway: DeviceGateway,
    cron_status: dict[str, Any],
) -> type[BaseHTTPRequestHandler]:
    class LocalRequestHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _handle(self, method: str) -> None:
            parsed = urllib.parse.urlparse(self.path)
            q_raw = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
            q_params = {k: v[0] if v else "" for k, v in q_raw.items()}
            hdrs = {k: v for k, v in self.headers.items()}
            raw_cl = str(self.headers.get("Content-Length", "0") or "0").strip()
            try:
                content_len = int(raw_cl)
            except ValueError:
                with contextlib.suppress(_IGNORED_SOCKET_ERRORS):
                    self.send_response(400)
                    self.end_headers()
                    self.wfile.write(b"Invalid Content-Length")
                return
            if content_len < 0 or content_len > 10 * 1024 * 1024:
                with contextlib.suppress(_IGNORED_SOCKET_ERRORS):
                    self.send_response(413)
                    self.end_headers()
                    self.wfile.write(b"Payload Too Large")
                return
            body_text = ""
            if content_len > 0:
                try:
                    body_text = self.rfile.read(content_len).decode("utf-8", errors="replace")
                except _IGNORED_SOCKET_ERRORS:
                    return

            try:
                res = dispatch_http_request(
                    store=store,
                    gateway=gateway,
                    method=method,
                    path=parsed.path,
                    query_params=q_params,
                    headers=hdrs,
                    body_text=body_text,
                    cron_status=cron_status,
                    client_ip=str(self.client_address[0] or "") if self.client_address else "",
                )
                status = int(res.get("statusCode", 200))
                self.send_response(status)
                for hk, hv in (res.get("headers") or {}).items():
                    self.send_header(str(hk), str(hv))
                self.end_headers()
                body = res.get("body", "")
                if res.get("isBase64Encoded"):
                    self.wfile.write(base64.b64decode(body))
                elif isinstance(body, bytes):
                    self.wfile.write(body)
                else:
                    self.wfile.write(str(body).encode("utf-8"))
            except _IGNORED_SOCKET_ERRORS:
                return
            finally:
                store.close_thread_connection()

        def do_GET(self) -> None:
            self._handle("GET")

        def do_POST(self) -> None:
            self._handle("POST")

    return LocalRequestHandler


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Smart-IC Local Runner")
    parser.add_argument("--once", action="store_true", help="Run a single cron cycle and exit")
    args = parser.parse_args(argv)

    store = StateStore(LOCAL_DB_PATH)
    gateway = DeviceGateway()
    if args.once:
        try:
            res = run_cron_cycle(store, gateway)
            print(json.dumps(res, ensure_ascii=False))
        finally:
            store.close()
        return

    cron_status: dict[str, Any] = {"last_cron_at": None, "last_cron_ok": None}
    cron_lock = threading.Lock()
    stop_event = threading.Event()

    def _cron_loop() -> None:
        while not stop_event.is_set():
            with cron_lock:
                try:
                    res = run_cron_cycle(store, gateway)
                    cron_status["last_cron_at"] = res.get("ts")
                    cron_status["last_cron_ok"] = bool(res.get("ok"))
                except Exception as exc:
                    cron_status["last_cron_ok"] = False
                    append_log("cron_loop_error", {"error": str(exc)}, level="error")
            stop_event.wait(CRON_INTERVAL_SEC)

    def _room_sensors_loop() -> None:
        while not stop_event.is_set():
            try:
                poll_room_sensors_cycle(store, gateway)
            except Exception as exc:
                append_log("room_sensors_loop_error", {"error": str(exc)}, level="error")
            stop_event.wait(CRON_INTERVAL_SEC)

    cron_thread = threading.Thread(target=_cron_loop, name="smart-ic-cron", daemon=True)
    cron_thread.start()
    room_sensors_thread = threading.Thread(target=_room_sensors_loop, name="smart-ic-room-sensors", daemon=True)
    room_sensors_thread.start()

    handler_cls = make_http_handler(store, gateway, cron_status)
    server = _QuietThreadingHTTPServer((LOCAL_HTTP_HOST, LOCAL_HTTP_PORT), handler_cls)

    def _shutdown(_signum: int, _frame: Any) -> None:
        stop_event.set()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)

    append_log("smart_ic_local_started", {"host": LOCAL_HTTP_HOST, "port": LOCAL_HTTP_PORT, "cron_sec": CRON_INTERVAL_SEC, "sandbox": bool(gateway.sandbox_mode)})
    try:
        server.serve_forever()
    finally:
        stop_event.set()
        server.server_close()
        cron_thread.join(timeout=15.0)
        room_sensors_thread.join(timeout=15.0)
        store.close()
        append_log("smart_ic_local_stopped", {})


if __name__ == "__main__":
    main()
# BUILD_END: bld-20270102T1022Z-5c7e1a9d | smart_ic_local_bridge/src/runner.py | include weather info in GET /api/v1/rooms
