# FILE_BUILD: bld-20261213T1930Z-4d75fb6f | src/yandex_ui_api.py
from datetime import datetime, timedelta, timezone
import math
from typing import Any

from storage import (
    append_log,
    resolve_effective_window,
    get_active_tz,
    load_ic_control_state,
    load_ic_devices,
    load_ic_regulation_rules,
    resolve_seasonal_temp_offset,
    upsert_ic_control_state,
    upsert_ic_device,
)
from tuya_client import fetch_tuya_hub_climate, send_ir_ac_power

_UYA_ID_PREFIX = "ic:"
_TEMP_MIN_C = 16.0
_TEMP_MAX_C = 30.0
_TEMP_STEP_C = 0.5
_DEFAULT_TARGET_TEMP_C = 24.0


def _is_valid_number(val: Any, positive_only: bool = False) -> bool:
    if val is None or isinstance(val, bool):
        return False
    try:
        num = float(val)
        if not math.isfinite(num):
            return False
        if positive_only and num <= 0:
            return False
        return True
    except (TypeError, ValueError):
        return False


def _safe_float(val: Any, fallback: float) -> float:
    if _is_valid_number(val, positive_only=False):
        return float(val)
    return fallback


def _safe_int(val: Any, fallback: int) -> int:
    if val is None or isinstance(val, bool):
        return fallback
    try:
        return int(val)
    except (TypeError, ValueError):
        return fallback


def _to_uya_id(device_id: str) -> str:
    clean = str(device_id or "").strip()
    if not clean:
        return ""
    if clean.startswith(_UYA_ID_PREFIX):
        return clean
    return f"{_UYA_ID_PREFIX}{clean}"


def _from_uya_id(external_id: str) -> str:
    clean = str(external_id or "").strip()
    if clean.startswith(_UYA_ID_PREFIX):
        return clean[len(_UYA_ID_PREFIX) :]
    return clean


def _normalize_target_temp(val: Any) -> float:
    if not _is_valid_number(val, positive_only=False):
        return _DEFAULT_TARGET_TEMP_C
    num = float(val)
    clamped = max(_TEMP_MIN_C, min(_TEMP_MAX_C, num))
    return round(round(clamped / _TEMP_STEP_C) * _TEMP_STEP_C, 1)


def _season_to_uya_mode(season_mode: Any) -> str:
    raw = str(season_mode or "winter").strip().lower()
    return "cool" if raw in ("summer", "cool") else "heat"


def build_yandex_devices(devices: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for dev in devices:
        if not isinstance(dev, dict):
            continue
        raw_id = str(dev.get("device_id") or dev.get("id") or "").strip()
        internal_id = _from_uya_id(raw_id)
        if not internal_id:
            continue
        raw_name = str(dev.get("device_name") or f"AC {internal_id[:6]}").strip()
        if raw_name.lower().startswith(("умный ", "smart ")):
            display_name = raw_name
        else:
            display_name = f"Умный {raw_name}"
        out.append(
            {
                "id": _to_uya_id(internal_id),
                "name": display_name,
                "type": "devices.types.thermostat.ac",
                "capabilities": [
                    {
                        "type": "devices.capabilities.on_off",
                        "retrievable": True,
                        "reportable": True,
                    },
                    {
                        "type": "devices.capabilities.range",
                        "retrievable": True,
                        "reportable": True,
                        "parameters": {
                            "instance": "temperature",
                            "unit": "unit.temperature.celsius",
                            "random_access": True,
                            "range": {
                                "min": _TEMP_MIN_C,
                                "max": _TEMP_MAX_C,
                                "precision": _TEMP_STEP_C,
                            },
                        },
                    },
                    {
                        "type": "devices.capabilities.mode",
                        "retrievable": True,
                        "reportable": True,
                        "parameters": {
                            "instance": "thermostat",
                            "modes": [
                                {"value": "heat"},
                                {"value": "cool"},
                            ],
                        },
                    },
                    {
                        "type": "devices.capabilities.toggle",
                        "retrievable": True,
                        "reportable": True,
                        "parameters": {
                            "instance": "pause",
                        },
                    },
                ],
                "properties": [
                    {
                        "type": "devices.properties.float",
                        "retrievable": True,
                        "reportable": True,
                        "parameters": {"instance": "temperature", "unit": "unit.temperature.celsius"},
                    },
                    {
                        "type": "devices.properties.float",
                        "retrievable": True,
                        "reportable": True,
                        "parameters": {"instance": "humidity", "unit": "unit.percent"},
                    },
                ],
            }
        )
    return out


def handle_discovery(
    user_id: str,
    request_id: str,
    session: dict[str, Any] | None = None,
) -> dict[str, Any]:
    devices = load_ic_devices(user_id, wait_timeout=1.5)
    yandex_devices = build_yandex_devices(devices)
    append_log(
        user_id,
        "uya_discovery",
        {"request_id": request_id, "devices_count": len(yandex_devices)},
        level="debug",
    )
    return {
        "request_id": request_id,
        "payload": {
            "user_id": user_id,
            "devices": yandex_devices,
        },
    }


def handle_query(
    user_id: str,
    request_id: str,
    payload: dict[str, Any],
    session: dict[str, Any] | None = None,
) -> dict[str, Any]:
    devices = load_ic_devices(user_id, wait_timeout=1.5)
    by_id = {str(d["device_id"]): d for d in devices if d.get("device_id")}

    req_payload = payload.get("payload") if isinstance(payload.get("payload"), dict) else payload
    req_devices = req_payload.get("devices") if isinstance(req_payload.get("devices"), list) else []
    target_ext_ids = [str(d.get("id")).strip() for d in req_devices if isinstance(d, dict) and d.get("id")]
    if not target_ext_ids:
        target_ext_ids = [_to_uya_id(k) for k in by_id.keys()]

    out_devices: list[dict[str, Any]] = []
    for ext_id in target_ext_ids:
        internal_id = _from_uya_id(ext_id)
        dev = by_id.get(internal_id)
        if not dev:
            out_devices.append({"id": ext_id, "error_code": "DEVICE_NOT_FOUND"})
            continue

        is_on = bool(dev.get("assumed_is_on", False))
        target_temp = _normalize_target_temp(dev.get("target_temp_c"))
        thermostat_mode = _season_to_uya_mode(dev.get("season_mode"))
        vacation_on = bool(dev.get("vacation_mode", False))

        caps: list[dict[str, Any]] = [
            {"type": "devices.capabilities.on_off", "state": {"instance": "on", "value": is_on}},
            {"type": "devices.capabilities.range", "state": {"instance": "temperature", "value": target_temp}},
            {"type": "devices.capabilities.mode", "state": {"instance": "thermostat", "value": thermostat_mode}},
            {"type": "devices.capabilities.toggle", "state": {"instance": "pause", "value": vacation_on}},
        ]

        props: list[dict[str, Any]] = []
        if _is_valid_number(dev.get("temperature_c"), positive_only=False):
            props.append(
                {
                    "type": "devices.properties.float",
                    "state": {"instance": "temperature", "value": float(dev["temperature_c"])},
                }
            )
        if _is_valid_number(dev.get("humidity_pct"), positive_only=False):
            props.append(
                {
                    "type": "devices.properties.float",
                    "state": {"instance": "humidity", "value": float(dev["humidity_pct"])},
                }
            )

        item: dict[str, Any] = {"id": ext_id, "capabilities": caps}
        if props:
            item["properties"] = props
        out_devices.append(item)

    append_log(
        user_id,
        "uya_query",
        {"request_id": request_id, "requested_ids": target_ext_ids, "found": len(out_devices)},
        level="debug",
    )
    return {
        "request_id": request_id,
        "payload": {"devices": out_devices},
    }


def handle_action(
    user_id: str,
    request_id: str,
    payload: dict[str, Any],
    session: dict[str, Any] | None = None,
) -> dict[str, Any]:
    devices = load_ic_devices(user_id, wait_timeout=1.5)
    by_id = {str(d["device_id"]): dict(d) for d in devices if d.get("device_id")}

    req_payload = payload.get("payload") if isinstance(payload.get("payload"), dict) else payload
    req_devices = req_payload.get("devices") if isinstance(req_payload.get("devices"), list) else []

    rules_cache: dict[str, dict[str, Any]] | None = None
    out_devices: list[dict[str, Any]] = []
    recorded_cmds: list[dict[str, Any]] = []
    now_utc = datetime.now(timezone.utc)

    for item in req_devices:
        if not isinstance(item, dict):
            continue
        ext_id = str(item.get("id") or "").strip()
        if not ext_id:
            continue
        internal_id = _from_uya_id(ext_id)
        dev = by_id.get(internal_id)
        if not dev:
            out_devices.append({"id": ext_id, "error_code": "DEVICE_NOT_FOUND"})
            continue

        caps_in = item.get("capabilities") if isinstance(item.get("capabilities"), list) else []
        cap_meta: list[list[Any]] = []
        has_valid_change = False
        desired_power: bool | None = None
        power_cap_idx: int | None = None
        vacation_action: str | None = None
        vacation_cap_idx: int | None = None

        for cap in caps_in:
            if not isinstance(cap, dict):
                continue
            cap_type = str(cap.get("type") or "")
            st = cap.get("state") if isinstance(cap.get("state"), dict) else {}
            instance = str(st.get("instance") or "")
            val = st.get("value")
            err: str | None = None

            if cap_type == "devices.capabilities.on_off" and instance == "on":
                if isinstance(val, bool):
                    desired_power = val
                    power_cap_idx = len(cap_meta)
                else:
                    err = "INVALID_VALUE"
            elif cap_type == "devices.capabilities.range" and instance == "temperature":
                if _is_valid_number(val, positive_only=False):
                    dev["target_temp_c"] = _normalize_target_temp(val)
                    has_valid_change = True
                else:
                    err = "INVALID_VALUE"
            elif cap_type == "devices.capabilities.mode" and instance == "thermostat":
                mode_val = str(val or "").strip().lower()
                if mode_val == "heat":
                    dev["season_mode"] = "winter"
                    has_valid_change = True
                elif mode_val == "cool":
                    dev["season_mode"] = "summer"
                    has_valid_change = True
                else:
                    err = "INVALID_VALUE"
            elif cap_type == "devices.capabilities.toggle" and instance == "pause":
                if isinstance(val, bool):
                    dev["vacation_mode"] = val
                    has_valid_change = True
                    vacation_action = "enter" if val else "exit"
                    vacation_cap_idx = len(cap_meta)
                else:
                    err = "INVALID_VALUE"
            else:
                err = "INVALID_ACTION"

            cap_meta.append([cap_type, instance, val, err])

        ir_sent_info: dict[str, Any] | None = None
        pause_resume_info: dict[str, Any] | None = None
        ctrl_patch: dict[str, Any] | None = None
        season_raw = str(dev.get("season_mode") or "winter").strip().lower()
        season_mode = "summer" if season_raw in ("summer", "cool") else "winter"
        hub_id = str(dev.get("ir_hub_id") or "").strip()

        if desired_power is not None:
            ir_res = send_ir_ac_power(
                hub_id,
                internal_id,
                turn_on=desired_power,
                season_mode=season_mode,
                user_id=user_id,
                timeout=2.0,
            )
            ir_sent_info = {
                "ok": bool(ir_res.get("ok")),
                "turn_on": desired_power,
                "code": ir_res.get("code"),
                "reason": "manual_on_off",
            }
            if ir_res.get("ok"):
                dev["assumed_is_on"] = desired_power
                has_valid_change = True
                if rules_cache is None:
                    rules_cache = load_ic_regulation_rules(user_id, wait_timeout=1.5)
                rule = rules_cache.get(internal_id) or {}
                min_hold_min = max(1, _safe_int(rule.get("min_hold_minutes"), 15))
                startup_delay_min = max(0, _safe_int(rule.get("startup_delay_minutes"), 5)) if desired_power else 0
                temp_offset = resolve_seasonal_temp_offset(rule, season_mode)
                cur_temp_raw = dev.get("temperature_c")
                start_temp_c = (
                    round(float(cur_temp_raw) + temp_offset, 2)
                    if _is_valid_number(cur_temp_raw, positive_only=False)
                    else None
                )
                now_iso = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
                hold_until_iso = (now_utc + timedelta(minutes=min_hold_min + startup_delay_min)).strftime("%Y-%m-%dT%H:%M:%SZ")
                ctrl_patch = {
                    "fsm_state": "ACTIVE_HOLD_ON" if desired_power else "HOLD_OFF",
                    "hold_until": hold_until_iso,
                    "hold_started_at": now_iso,
                    "hold_start_temp_c": start_temp_c,
                    "window_reset_at": now_iso,
                    "retry_count": 0,
                    "command_mismatch": False,
                    "last_reason": "manual_on" if desired_power else "manual_off",
                }
            elif power_cap_idx is not None:
                cap_meta[power_cap_idx][3] = "DEVICE_UNREACHABLE"
        elif vacation_action == "enter":
            if bool(dev.get("assumed_is_on", False)):
                ir_res = send_ir_ac_power(
                    hub_id,
                    internal_id,
                    turn_on=False,
                    season_mode=season_mode,
                    user_id=user_id,
                    timeout=2.0,
                )
                ir_sent_info = {
                    "ok": bool(ir_res.get("ok")),
                    "turn_on": False,
                    "code": ir_res.get("code"),
                    "reason": "vacation_enter_off",
                }
                if ir_res.get("ok"):
                    dev["assumed_is_on"] = False
                elif vacation_cap_idx is not None:
                    cap_meta[vacation_cap_idx][3] = "DEVICE_UNREACHABLE"
            else:
                ir_sent_info = {"ok": True, "turn_on": False, "skipped": "already_off", "reason": "vacation_enter_off"}
            ctrl_patch = {
                "fsm_state": "VACATION",
                "hold_until": None,
                "hold_started_at": None,
                "hold_start_temp_c": None,
                "retry_count": 0,
                "command_mismatch": False,
                "last_reason": "vacation_enter",
            }
        elif vacation_action == "exit":
            if rules_cache is None:
                rules_cache = load_ic_regulation_rules(user_id, wait_timeout=1.5)
            rule = rules_cache.get(internal_id) or {}
            now_local = now_utc.astimezone(get_active_tz())
            cur_ctrl = load_ic_control_state(user_id, internal_id, wait_timeout=1.5)
            win_info = resolve_effective_window(
                now_local,
                str(rule.get("window_start") or ""),
                str(rule.get("window_end") or ""),
                cur_ctrl,
                now_utc=now_utc,
            )
            in_window = bool(win_info["in_window"])
            auto_enabled = bool(rule.get("auto_enabled", True))
            if not in_window or not auto_enabled:
                pause_resume_info = {
                    "in_window": in_window,
                    "auto_enabled": auto_enabled,
                    "action": "skipped_outside_window_or_auto_disabled",
                }
                ctrl_patch = {
                    "fsm_state": "OUT_OF_WINDOW" if not in_window else ("ACTIVE_ON" if dev.get("assumed_is_on") else "IDLE_OFF"),
                    "hold_until": None,
                    "hold_started_at": None,
                    "hold_start_temp_c": None,
                    "retry_count": 0,
                    "command_mismatch": False,
                    "last_reason": "vacation_exit_skipped",
                }
            else:
                sensor_id = str(dev.get("sensor_id") or hub_id).strip()
                reading = (
                    fetch_tuya_hub_climate(sensor_id, user_id=user_id, timeout=1.5)
                    if sensor_id
                    else {"temperature_c": None, "humidity_pct": None, "ok": False}
                )
                temp_raw = reading.get("temperature_c")
                hum_raw = reading.get("humidity_pct")
                has_temp = _is_valid_number(temp_raw, positive_only=False)
                has_hum = _is_valid_number(hum_raw, positive_only=False)
                if has_temp:
                    dev["temperature_c"] = float(temp_raw)
                if has_hum:
                    dev["humidity_pct"] = float(hum_raw)

                if not has_temp:
                    pause_resume_info = {
                        "in_window": True,
                        "auto_enabled": True,
                        "sensor_ok": False,
                        "action": "sensor_unavailable",
                    }
                    append_log(
                        user_id,
                        "vacation_exit_sensor_unavailable",
                        {"device_id": internal_id, "sensor_id": sensor_id},
                        level="warn",
                    )
                else:
                    temp_c = float(temp_raw)
                    temp_offset = resolve_seasonal_temp_offset(rule, season_mode)
                    hysteresis = max(0.0, _safe_float(rule.get("hysteresis_c"), 1.0))
                    target_temp = _safe_float(dev.get("target_temp_c"), _DEFAULT_TARGET_TEMP_C)
                    t_eff = round(temp_c + temp_offset, 2)
                    if season_mode == "summer":
                        need_on = t_eff >= (target_temp + hysteresis)
                    else:
                        need_on = t_eff <= (target_temp - hysteresis)

                    pause_resume_info = {
                        "in_window": True,
                        "auto_enabled": True,
                        "sensor_ok": True,
                        "temp_c": temp_c,
                        "temp_offset_c": temp_offset,
                        "t_eff": t_eff,
                        "target_temp_c": target_temp,
                        "hysteresis_c": hysteresis,
                        "season_mode": season_mode,
                        "need_on": need_on,
                    }
                    if need_on and not bool(dev.get("assumed_is_on", False)):
                        ir_res = send_ir_ac_power(
                            hub_id,
                            internal_id,
                            turn_on=True,
                            season_mode=season_mode,
                            user_id=user_id,
                            timeout=1.5,
                        )
                        ir_sent_info = {
                            "ok": bool(ir_res.get("ok")),
                            "turn_on": True,
                            "code": ir_res.get("code"),
                            "reason": "vacation_exit_auto_on",
                        }
                        if ir_res.get("ok"):
                            dev["assumed_is_on"] = True
                            min_hold_min = max(1, _safe_int(rule.get("min_hold_minutes"), 15))
                            startup_delay_min = max(0, _safe_int(rule.get("startup_delay_minutes"), 5))
                            now_iso = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
                            hold_until_iso = (now_utc + timedelta(minutes=min_hold_min + startup_delay_min)).strftime("%Y-%m-%dT%H:%M:%SZ")
                            ctrl_patch = {
                                "fsm_state": "ACTIVE_HOLD_ON",
                                "hold_until": hold_until_iso,
                                "hold_started_at": now_iso,
                                "hold_start_temp_c": t_eff,
                                "window_reset_at": now_iso,
                                "retry_count": 0,
                                "command_mismatch": False,
                                "last_reason": "vacation_exit_auto_on",
                            }
                    else:
                        ctrl_patch = {
                            "fsm_state": "ACTIVE_ON" if dev.get("assumed_is_on") else "IDLE_OFF",
                            "hold_until": None,
                            "hold_started_at": None,
                            "hold_start_temp_c": None,
                            "retry_count": 0,
                            "command_mismatch": False,
                            "last_reason": "vacation_exit_standby",
                        }

        saved = upsert_ic_device(user_id, dev, wait_timeout=1.5) if has_valid_change else True
        if saved and ctrl_patch is not None:
            upsert_ic_control_state(user_id, internal_id, ctrl_patch, wait_timeout=1.5)

        caps_out: list[dict[str, Any]] = []
        for c_type, inst, _, err in cap_meta:
            if err:
                action_res = {"status": "ERROR", "error_code": err}
            elif not saved:
                action_res = {"status": "ERROR", "error_code": "INTERNAL_ERROR"}
            else:
                action_res = {"status": "DONE"}
            caps_out.append(
                {
                    "type": c_type,
                    "state": {"instance": inst, "action_result": action_res},
                }
            )

        out_devices.append({"id": ext_id, "capabilities": caps_out})
        recorded_cmds.append(
            {
                "device_id": internal_id,
                "external_id": ext_id,
                "capabilities": [{"type": t, "instance": i, "value": v, "error": e} for t, i, v, e in cap_meta],
                "saved_to_ydb": saved,
                "mode": "tuya_ir_v2" if ir_sent_info is not None else "ydb_only",
                **({"ir": ir_sent_info} if ir_sent_info is not None else {}),
                **({"pause_resume": pause_resume_info} if pause_resume_info is not None else {}),
            }
        )

    append_log(
        user_id,
        "uya_action",
        {"request_id": request_id, "commands": recorded_cmds},
        level="debug",
    )
    return {
        "request_id": request_id,
        "payload": {"devices": out_devices},
    }


def handle_unlink(user_id: str, request_id: str) -> dict[str, Any]:
    append_log(user_id, "uya_unlink", {"request_id": request_id}, level="info")
    return {"request_id": request_id}
# BUILD_END: bld-20261213T1930Z-4d75fb6f | src/yandex_ui_api.py | import load_ic_control_state for vacation exit and drop unused import
