# FILE_BUILD: bld-20261231T1210Z-7b2e4d9a | smart_ic_local_bridge/src/automation_sensors.py
import math
import statistics
from datetime import datetime, timedelta, timezone
from typing import Any

from automation_exec import (
    _ControlRun,
    _evaluate_weather_safety_block,
    _send_ic_command_and_commit,
    _to_iso_or_none,
)
from ha_client import DeviceGateway
from local_storage import StateStore, append_log
from utils import parse_utc_dt as _parse_utc_dt, safe_float as _safe_float, safe_int as _safe_int


def _read_room_sensor_series(
    store: StateStore,
    sensor: dict[str, Any],
    states_by_id: dict[str, dict[str, Any]] | None,
    now_utc: datetime,
    lookback_min: int,
) -> tuple[float | None, list[tuple[datetime, float]]]:
    sid = str(sensor.get("sensor_id") or "").strip()
    eid = str(sensor.get("entity_id") or "").strip()
    cur_val: float | None = None
    if isinstance(states_by_id, dict) and eid in states_by_id:
        raw_st = (states_by_id.get(eid) or {}).get("state")
        if raw_st is not None and not isinstance(raw_st, bool):
            s_low = str(raw_st).strip().lower()
            if s_low not in ("", "unavailable", "unknown", "none", "null", "nan"):
                v = _safe_float(raw_st, float("nan"))
                if math.isfinite(v):
                    cur_val = v

    start_utc = now_utc - timedelta(minutes=max(10, int(lookback_min)))
    pts_raw = store.query_room_sensor_telemetry_range(start_utc, now_utc, sensor_id=sid)
    series: list[tuple[datetime, float]] = []
    for pt in pts_raw:
        if str(pt.get("status") or "ok") != "ok":
            continue
        v_raw = pt.get("value_num")
        if v_raw is None or isinstance(v_raw, bool):
            continue
        vf = _safe_float(v_raw, float("nan"))
        dt = _parse_utc_dt(pt.get("ts"))
        if dt is not None and math.isfinite(vf):
            series.append((dt, vf))

    if cur_val is not None:
        if not series or abs((now_utc - series[-1][0]).total_seconds()) > 5.0:
            series.append((now_utc, cur_val))
    elif series:
        age_sec = (now_utc - series[-1][0]).total_seconds()
        if age_sec <= 1200.0:
            cur_val = series[-1][1]
    return cur_val, series


def _smooth_median_series(
    series: list[tuple[datetime, float]],
    smooth_samples: int,
) -> list[tuple[datetime, float]]:
    n = max(1, min(5, int(smooth_samples)))
    if n <= 1 or not series:
        return list(series)
    out: list[tuple[datetime, float]] = []
    for idx, (dt, _) in enumerate(series):
        win = sorted(v for _, v in series[max(0, idx - n + 1) : idx + 1])
        mid = len(win) // 2
        if len(win) % 2 == 1:
            med = win[mid]
        else:
            med = (win[mid - 1] + win[mid]) / 2.0
        out.append((dt, round(float(med), 3)))
    return out


def _evaluate_room_sensors_guard(
    run: _ControlRun,
    hold_active: bool,
    prev_reason: str = "",
) -> dict[str, Any] | None:
    ctx = run.ctx
    room_alias = str(ctx["dev"].get("room_alias") or "").strip()
    t_eff = ctx["t_eff"]
    if not room_alias or t_eff is None:
        return None
    sensors = [
        s for s in run.store.list_room_sensors(room_alias)
        if s.get("enabled") and str(s.get("sensor_type") or "") == "temperature"
    ]
    if not sensors:
        return None

    is_summer = ctx["season_mode"] == "summer"
    cutoff_thr = (
        round(ctx["target_temp"] - ctx["hyst"] - ctx["margin"], 2)
        if is_summer
        else round(ctx["target_temp"] + ctx["hyst"] + ctx["margin"], 2)
    )
    diverged_fallback_sensor: dict[str, Any] | None = None

    for s in sensors:
        rules = s.get("rules") if isinstance(s.get("rules"), dict) else {}
        mode = str(rules.get("mode") or "monitor").strip().lower()
        if mode not in ("guard", "fallback"):
            continue
        diff_thr = _safe_float(rules.get("diff_threshold_c"), 2.5)
        conf_min = max(5, _safe_int(rules.get("confirm_minutes"), 30))
        conf_samples = max(1, _safe_int(rules.get("confirm_samples"), 3))
        smooth_samples = max(1, min(5, _safe_int(rules.get("smooth_samples"), 3)))
        em_cutoff = bool(rules.get("emergency_cutoff", False))

        aux_raw, raw_series = _read_room_sensor_series(
            run.store, s, run.states_by_id, run.now_utc, max(conf_min + 10, (conf_samples + smooth_samples) * 10, 30),
        )
        if aux_raw is None or not raw_series:
            continue
        series = _smooth_median_series(raw_series, smooth_samples)
        aux_val = series[-1][1]

        # 1. Divergence check (primary vs smoothed room sensor)
        diff_now = abs(float(t_eff) - float(aux_val))
        if diff_now >= diff_thr:
            win_start = run.now_utc - timedelta(minutes=conf_min)
            in_win_pts = [(dt, v) for dt, v in series if dt >= win_start]
            confirmed_div = False
            if len(in_win_pts) >= 2:
                span_min = (in_win_pts[-1][0] - in_win_pts[0][0]).total_seconds() / 60.0
                if span_min >= max(0.0, conf_min - 5.0) and all(abs(float(t_eff) - v) >= diff_thr for _, v in in_win_pts):
                    confirmed_div = True
            elif conf_min <= 5 and len(in_win_pts) >= 1:
                confirmed_div = True
            if confirmed_div:
                append_log(
                    "ic_room_sensor_divergence",
                    {
                        "device_id": ctx["dev_id"],
                        "device_name": ctx["dev_name"],
                        "room_alias": room_alias,
                        "sensor_id": s.get("sensor_id"),
                        "entity_id": s.get("entity_id"),
                        "primary_temp_c": t_eff,
                        "aux_temp_c": aux_val,
                        "diff_c": round(diff_now, 2),
                        "threshold_c": diff_thr,
                    },
                    level="warn",
                )
                if mode == "fallback" and diverged_fallback_sensor is None:
                    diverged_fallback_sensor = s

        # 2. Optional emergency cutoff if smoothed auxiliary sensor persistently breaches ceiling
        if em_cutoff and (ctx["assumed_is_on"] or (not hold_active)):
            recent = [v for _, v in series[-conf_samples:]]
            if len(recent) >= conf_samples:
                breached = all((v <= cutoff_thr) if is_summer else (v >= cutoff_thr) for v in recent)
                if breached:
                    res = _send_ic_command_and_commit(
                        run,
                        turn_on=False,
                        fsm_state="CUTOFF_HOLD_OFF",
                        reason="room_sensor_emergency_cutoff",
                        start_hold=True,
                    )
                    append_log(
                        "ic_room_sensor_emergency_cutoff",
                        {
                            "device_id": ctx["dev_id"],
                            "device_name": ctx["dev_name"],
                            "room_alias": room_alias,
                            "sensor_id": s.get("sensor_id"),
                            "entity_id": s.get("entity_id"),
                            "aux_temp_c": aux_val,
                            "cutoff_threshold_c": cutoff_thr,
                            "ok": res.get("ok"),
                        },
                        level="warn",
                    )
                    res["cutoff"] = True
                    return res

    if diverged_fallback_sensor is not None:
        return _evaluate_room_sensor_fallback(
            run,
            hold_active,
            prev_reason,
            fb_sensor_override=diverged_fallback_sensor,
            divergence_active=True,
        )
    return None


def _evaluate_room_sensor_fallback(
    run: _ControlRun,
    hold_active: bool,
    prev_reason: str,
    *,
    fb_sensor_override: dict[str, Any] | None = None,
    divergence_active: bool = False,
) -> dict[str, Any] | None:
    ctx, after = run.ctx, run.after
    room_alias = str(ctx["dev"].get("room_alias") or "").strip()
    if not room_alias:
        return None
    if not divergence_active and ctx["t_eff"] is not None:
        return None
    if fb_sensor_override is not None:
        fb_sensor = fb_sensor_override
    else:
        sensors = [
            s for s in run.store.list_room_sensors(room_alias)
            if s.get("enabled") and str(s.get("sensor_type") or "") == "temperature"
        ]
        fb_sensor = next(
            (s for s in sensors if str((s.get("rules") or {}).get("mode") or "") == "fallback"),
            None,
        )
    if fb_sensor is None:
        return None

    rules = fb_sensor.get("rules") if isinstance(fb_sensor.get("rules"), dict) else {}
    smooth_samples = max(1, min(5, _safe_int(rules.get("smooth_samples"), 3)))
    aux_raw, raw_series = _read_room_sensor_series(
        run.store, fb_sensor, run.states_by_id, run.now_utc, max(30, smooth_samples * 10),
    )
    if aux_raw is None or not raw_series:
        return None

    sm_series = _smooth_median_series(raw_series, smooth_samples)
    fb_temp = float(sm_series[-1][1])

    is_summer = ctx["season_mode"] == "summer"
    low_thr = round(ctx["target_temp"] - ctx["hyst"], 2)
    high_thr = round(ctx["target_temp"] + ctx["hyst"], 2)
    cutoff_thr = round(low_thr - ctx["margin"], 2) if is_summer else round(high_thr + ctx["margin"], 2)
    cutoff_hit = (fb_temp <= cutoff_thr) if is_summer else (fb_temp >= cutoff_thr)

    if cutoff_hit and (ctx["assumed_is_on"] or (not hold_active)):
        res = _send_ic_command_and_commit(
            run, turn_on=False, fsm_state="CUTOFF_HOLD_OFF", reason="room_fallback_emergency_cutoff", start_hold=True,
        )
        append_log(
            "ic_room_fallback_decision",
            {
                "device_id": ctx["dev_id"], "room_alias": room_alias, "sensor_id": fb_sensor.get("sensor_id"),
                "action": "off", "reason": "room_fallback_emergency_cutoff", "fb_temp_c": fb_temp, "ok": res.get("ok"),
            },
            level="warn",
        )
        res["cutoff"] = True
        return res

    if hold_active:
        after["fsm_state"] = "ACTIVE_HOLD_ON" if ctx["assumed_is_on"] else ("CUTOFF_HOLD_OFF" if after["fsm_state"] == "CUTOFF_HOLD_OFF" else "HOLD_OFF")
        after["last_reason"] = "room_fallback_hold"
        run.commit_if_needed()
        return {"action": "none", "ok": True, "assumed_is_on": ctx["assumed_is_on"], "fsm_state": after["fsm_state"], "reason": "room_fallback_hold", "t_eff": None, "fb_temp_c": fb_temp}

    if ctx["assumed_is_on"] and ctx["max_on_min"] > 0 and run.phase_elapsed_min is not None and run.phase_elapsed_min >= ctx["max_on_min"]:
        res = _send_ic_command_and_commit(
            run, turn_on=False, fsm_state="HOLD_OFF", reason="room_fallback_max_on_off", start_hold=True,
        )
        append_log(
            "ic_room_fallback_decision",
            {
                "device_id": ctx["dev_id"], "room_alias": room_alias, "sensor_id": fb_sensor.get("sensor_id"),
                "action": "off", "reason": "room_fallback_max_on_off", "fb_temp_c": fb_temp, "ok": res.get("ok"),
            },
            level="info",
        )
        return res

    need_off = (fb_temp <= low_thr) if is_summer else (fb_temp >= high_thr)
    need_on = (fb_temp >= high_thr) if is_summer else (fb_temp <= low_thr)

    if ctx["assumed_is_on"] and need_off:
        res = _send_ic_command_and_commit(
            run, turn_on=False, fsm_state="HOLD_OFF", reason="room_fallback_off", start_hold=True,
        )
        append_log(
            "ic_room_fallback_decision",
            {
                "device_id": ctx["dev_id"], "room_alias": room_alias, "sensor_id": fb_sensor.get("sensor_id"),
                "action": "off", "reason": "room_fallback_off", "fb_temp_c": fb_temp, "ok": res.get("ok"),
            },
            level="info",
        )
        return res

    if (not ctx["assumed_is_on"]) and need_on:
        s_blk, _ = _evaluate_weather_safety_block(run.store, run.states_by_id)
        if s_blk:
            after["fsm_state"] = "IDLE_OFF"
            after["last_reason"] = "compressor_blocked_weather"
            run.commit_if_needed()
            return {"action": "none", "ok": True, "assumed_is_on": False, "fsm_state": "IDLE_OFF", "reason": "compressor_blocked_weather", "t_eff": None, "fb_temp_c": fb_temp}
        res = _send_ic_command_and_commit(
            run, turn_on=True, fsm_state="ACTIVE_HOLD_ON", reason="room_fallback_on", start_hold=True,
        )
        append_log(
            "ic_room_fallback_decision",
            {
                "device_id": ctx["dev_id"], "room_alias": room_alias, "sensor_id": fb_sensor.get("sensor_id"),
                "action": "on", "reason": "room_fallback_on", "fb_temp_c": fb_temp, "ok": res.get("ok"),
            },
            level="info",
        )
        return res

    after["fsm_state"] = "ACTIVE_ON" if ctx["assumed_is_on"] else "IDLE_OFF"
    after["last_reason"] = "room_fallback_deadband"
    run.commit_if_needed()
    return {"action": "none", "ok": True, "assumed_is_on": ctx["assumed_is_on"], "fsm_state": after["fsm_state"], "reason": "room_fallback_deadband", "t_eff": None, "fb_temp_c": fb_temp}


def poll_room_sensors_cycle(
    store: StateStore,
    gateway: DeviceGateway,
    *,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    utc_now = now_utc or datetime.now(timezone.utc)
    ts_iso = _to_iso_or_none(utc_now)
    active_sensors = [s for s in store.list_room_sensors() if s.get("enabled")]
    if not active_sensors:
        return {"ok": True, "ts": ts_iso, "polled": 0, "written": 0}

    try:
        raw_states = gateway.get_states()
    except Exception as exc:
        append_log("room_sensors_poll_error", {"error": str(exc)}, level="error")
        return {"ok": False, "ts": ts_iso, "polled": len(active_sensors), "written": 0, "error": str(exc)}

    states_by_id: dict[str, dict[str, Any]] = {}
    for st in raw_states or []:
        if isinstance(st, dict) and st.get("entity_id"):
            states_by_id[str(st["entity_id"])] = st

    types_by_key = {str(st.get("type_key") or ""): st for st in store.list_sensor_types()}
    rows: list[dict[str, Any]] = []
    for s in active_sensors:
        eid = str(s.get("entity_id") or "").strip()
        stype = str(s.get("sensor_type") or "").strip()
        st_obj = states_by_id.get(eid)
        raw_state = str((st_obj or {}).get("state") or "").strip()
        low_state = raw_state.lower()
        avail = isinstance(st_obj, dict) and low_state not in ("", "unavailable", "unknown", "none", "null", "nan")
        val_num: float | None = None
        val_text: str | None = None
        status = "unavailable"
        if avail:
            status = "ok"
            t_meta = types_by_key.get(stype) or {}
            vkind = str(t_meta.get("value_kind") or "float").lower()
            if vkind in ("float", "int"):
                try:
                    num = float(raw_state)
                    if math.isfinite(num):
                        val_num = num
                    else:
                        status = "unavailable"
                except (TypeError, ValueError):
                    val_text = raw_state
            else:
                val_text = raw_state

        s_rules = s.get("rules") if isinstance(s.get("rules"), dict) else {}
        record_tel = True
        if stype in ("co2", "humidity"):
            record_tel = bool(s_rules.get("record_telemetry", True))
            if bool(s_rules.get("log_unsafe", False)) and val_num is not None:
                s_min = s_rules.get("safe_min")
                s_max = s_rules.get("safe_max")
                below = (s_min is not None and math.isfinite(float(s_min)) and val_num < float(s_min))
                above = (s_max is not None and math.isfinite(float(s_max)) and val_num > float(s_max))
                if below or above:
                    append_log(
                        "ic_room_sensor_unsafe",
                        {
                            "room_alias": s.get("room_alias"),
                            "sensor_id": s.get("sensor_id"),
                            "entity_id": eid,
                            "sensor_type": stype,
                            "value": val_num,
                            "safe_min": s_min,
                            "safe_max": s_max,
                            "breach": "below_min" if below else "above_max",
                        },
                        level="warn",
                    )

        if record_tel:
            rows.append(
                {
                    "sensor_id": s.get("sensor_id"),
                    "room_alias": s.get("room_alias"),
                    "sensor_type": stype,
                    "ts": ts_iso,
                    "value_num": val_num,
                    "value_text": val_text,
                    "status": status,
                }
            )

    written = store.append_room_sensor_telemetry_batch(rows, now_utc=utc_now)
    append_log("room_sensors_poll_ok", {"polled": len(active_sensors), "written": written}, level="debug")
    return {"ok": True, "ts": ts_iso, "polled": len(active_sensors), "written": written}

# BUILD_END: bld-20261231T1210Z-7b2e4d9a | smart_ic_local_bridge/src/automation_sensors.py | extract room sensors guard, fallback and polling cycle
