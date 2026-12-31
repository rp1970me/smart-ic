# FILE_BUILD: bld-20261231T1030Z-4d8e2b1f | smart_ic_local_bridge/src/automation.py
import json
import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from config import DEFAULT_TARGET_TEMP_C
from ha_client import DeviceGateway
from local_storage import (
    StateStore,
    append_log,
    compute_window_status,
    default_ic_regulation_rule,
    resolve_calendar_season,
    resolve_seasonal_temp_offset,
)
from utils import (
    normalize_hhmm,
    normalize_target_temp,
    parse_utc_dt as _parse_utc_dt,
    safe_float as _safe_float,
    safe_int as _safe_int,
)


def _to_iso_or_none(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _smooth_temp_points(
    points: list[tuple[datetime, float]],
    window: int = 3,
) -> list[tuple[datetime, float]]:
    w = max(1, int(window))
    if w <= 1 or len(points) < w:
        return list(points)
    out: list[tuple[datetime, float]] = []
    for idx in range(len(points)):
        start = max(0, idx - w + 1)
        chunk = points[start : idx + 1]
        avg_val = sum(val for _, val in chunk) / len(chunk)
        out.append((points[idx][0], avg_val))
    return out


def _compute_ols_trend(
    points: list[tuple[datetime, float]],
    min_points: int = 5,
) -> tuple[float | None, float | None, int]:
    n = len(points)
    if n < max(3, int(min_points)):
        return None, None, n
    t0 = points[0][0]
    xs = [(ts - t0).total_seconds() / 3600.0 for ts, _ in points]
    ys = [float(val) for _, val in points]
    x_mean = sum(xs) / n
    y_mean = sum(ys) / n
    s_xx = sum((x - x_mean) ** 2 for x in xs)
    if s_xx <= 1e-9:
        return None, None, n
    s_xy = sum((x - x_mean) * (y - y_mean) for x, y in zip(xs, ys))
    slope = s_xy / s_xx
    intercept = y_mean - slope * x_mean
    ss_tot = sum((y - y_mean) ** 2 for y in ys)
    if ss_tot <= 1e-9:
        r2 = 0.0
    else:
        ss_res = sum((y - (intercept + slope * x)) ** 2 for x, y in zip(xs, ys))
        r2 = max(0.0, 1.0 - ss_res / ss_tot)
    if not (math.isfinite(slope) and math.isfinite(r2)):
        return None, None, n
    return slope, r2, n


def _build_ctrl_snapshot(ctrl: dict[str, Any] | None) -> dict[str, Any]:
    src = ctrl if isinstance(ctrl, dict) else {}
    return {
        "fsm_state": str(src.get("fsm_state") or "IDLE_OFF"),
        "hold_until": src.get("hold_until"),
        "hold_started_at": src.get("hold_started_at"),
        "hold_start_temp_c": src.get("hold_start_temp_c"),
        "retry_count": _safe_int(src.get("retry_count"), 0),
        "command_mismatch": bool(src.get("command_mismatch", False)),
        "window_reset_at": src.get("window_reset_at"),
        "window_override_mode": src.get("window_override_mode"),
        "window_override_until": src.get("window_override_until"),
        "last_slope_c_h": src.get("last_slope_c_h"),
        "last_r2": src.get("last_r2"),
        "last_predicted_temp_c": src.get("last_predicted_temp_c"),
        "last_reason": str(src.get("last_reason") or ""),
        "pending_window_off": bool(src.get("pending_window_off", False)),
        "remote_unavailable_since": src.get("remote_unavailable_since"),
    }


def _ctrl_changed(before: dict[str, Any], after: dict[str, Any]) -> bool:
    for key in (
        "fsm_state",
        "hold_until",
        "hold_started_at",
        "retry_count",
        "command_mismatch",
        "window_reset_at",
        "window_override_mode",
        "window_override_until",
        "last_reason",
        "pending_window_off",
        "remote_unavailable_since",
    ):
        if before.get(key) != after.get(key):
            return True
    for num_key in ("hold_start_temp_c", "last_slope_c_h", "last_r2", "last_predicted_temp_c"):
        b_v = before.get(num_key)
        a_v = after.get(num_key)
        if b_v is None and a_v is None:
            continue
        if b_v is None or a_v is None:
            return True
        try:
            if abs(float(b_v) - float(a_v)) > 1e-3:
                return True
        except (TypeError, ValueError):
            return True
    return False


def _check_command_reaction(
    *,
    dev_id: str,
    dev_name: str,
    season_mode: str,
    assumed_is_on: bool,
    t_eff: float,
    start_temp_c: float,
    min_delta_c: float,
    hold_started_at: str | None,
    hold_until: str | None,
) -> tuple[bool, str | None, float]:
    delta = round(t_eff - start_temp_c, 2)
    mismatch_reason: str | None = None
    if season_mode == "summer":
        if assumed_is_on and delta > -min_delta_c:
            mismatch_reason = "summer_on_no_drop"
        elif (not assumed_is_on) and delta < -min_delta_c:
            mismatch_reason = "summer_off_still_dropping"
    else:
        if assumed_is_on and delta < min_delta_c:
            mismatch_reason = "winter_on_no_rise"
        elif (not assumed_is_on) and delta > min_delta_c:
            mismatch_reason = "winter_off_still_rising"

    if mismatch_reason:
        append_log(
            "ic_command_no_reaction",
            {
                "device_id": dev_id,
                "device_name": dev_name,
                "season_mode": season_mode,
                "assumed_is_on": assumed_is_on,
                "start_temp_c": start_temp_c,
                "current_temp_c": t_eff,
                "delta_c": delta,
                "min_delta_c": min_delta_c,
                "hold_started_at": hold_started_at,
                "hold_until": hold_until,
                "reason": mismatch_reason,
            },
            level="warn",
        )
        return True, mismatch_reason, delta

    return False, None, delta


def _compute_retry_backoff_minutes(retry_attempt: int, base_minutes: int, max_minutes: int = 60) -> int:
    attempt = max(1, int(retry_attempt))
    base = max(1, int(base_minutes))
    cap = max(base, int(max_minutes))
    return min(cap, base * (2 ** (attempt - 1)))


def _in_window_close_grace(now_local: datetime, window_end: str, grace_minutes: int) -> bool:
    end_norm = normalize_hhmm(window_end)
    if not end_norm or int(grace_minutes) <= 0:
        return False
    try:
        hh, mm = end_norm.split(":", 1)
        end_min = int(hh) * 60 + int(mm)
    except (ValueError, TypeError):
        return False
    now_min = now_local.hour * 60 + now_local.minute
    elapsed = (now_min - end_min) % 1440
    return 0 <= elapsed < int(grace_minutes)


def _resolve_device_ir_payload(dev: dict[str, Any], turn_on: bool, season_mode: str) -> tuple[str, str, str, str]:
    """Returns (ir_device_name, command_name, pronto_hex, b64_code)."""
    ir_dev = str(dev.get("ir_device_name") or "").strip()
    if not turn_on:
        cmd_name = "off"
        pronto = str(dev.get("ir_pronto_off") or "").strip()
        b64 = str(dev.get("ir_b64_off") or "").strip()
    elif season_mode == "summer":
        cmd_name = "on_summer"
        pronto = str(dev.get("ir_pronto_summer") or "").strip()
        b64 = str(dev.get("ir_b64_summer") or "").strip()
    else:
        cmd_name = "on_winter"
        pronto = str(dev.get("ir_pronto_winter") or "").strip()
        b64 = str(dev.get("ir_b64_winter") or "").strip()

    cmd_modes = dev.get("ir_cmd_modes")
    if not isinstance(cmd_modes, dict):
        try:
            cmd_modes = json.loads(dev.get("ir_cmd_modes_json") or "{}")
        except (TypeError, ValueError, json.JSONDecodeError):
            cmd_modes = {}
    btn_mode = str((cmd_modes or {}).get(cmd_name) or "").strip().lower()
    if not btn_mode:
        btn_mode = "manual" if (pronto or b64) else str(dev.get("ir_mode") or "existing").strip().lower()
    if btn_mode in ("existing", "learn"):
        return ir_dev, cmd_name, "", ""
    return ir_dev, cmd_name, pronto, b64


def _parse_ic_control_params(
    dev: dict[str, Any],
    rule: dict[str, Any] | None,
    raw_temp_c: float | None,
    remote_entity: str = "",
) -> dict[str, Any]:
    dev_id = str(dev.get("device_id") or "").strip()
    dev_name = str(dev.get("device_name") or dev_id).strip()
    season_raw = str(dev.get("season_mode") or "winter").strip().lower()
    season_mode = "summer" if season_raw in ("summer", "cool") else "winter"
    eff_rule = rule if isinstance(rule, dict) and rule else default_ic_regulation_rule(dev_id, dev_name)
    min_hold_min = max(1, _safe_int(eff_rule.get("min_hold_minutes"), 15))
    temp_offset = resolve_seasonal_temp_offset(eff_rule, season_mode)
    has_raw_temp = raw_temp_c is not None and not isinstance(raw_temp_c, bool) and math.isfinite(float(raw_temp_c))
    t_eff: float | None = round(float(raw_temp_c) + temp_offset, 2) if has_raw_temp else None
    return {
        "dev": dev,
        "dev_id": dev_id,
        "dev_name": dev_name,
        "remote_entity": str(remote_entity or "").strip(),
        "assumed_is_on": bool(dev.get("assumed_is_on", False)),
        "vacation_mode": bool(dev.get("vacation_mode", False)),
        "season_mode": season_mode,
        "eff_rule": eff_rule,
        "auto_enabled": bool(eff_rule.get("auto_enabled", True)),
        "predictive_enabled": bool(eff_rule.get("predictive_enabled", True)),
        "hyst": max(0.0, _safe_float(eff_rule.get("hysteresis_c"), 1.0)),
        "margin": max(0.0, _safe_float(eff_rule.get("overshoot_margin_c"), 2.0)),
        "min_hold_min": min_hold_min,
        "startup_delay_min": max(0, _safe_int(eff_rule.get("startup_delay_minutes"), 5)),
        "max_on_min": max(0, _safe_int(eff_rule.get("max_on_minutes"), 0)),
        "max_off_min": max(0, _safe_int(eff_rule.get("max_off_minutes"), 0)),
        "plateau_check_min": max(0, _safe_int(eff_rule.get("plateau_check_minutes"), 0)),
        "plateau_slope_thr": max(0.0, _safe_float(eff_rule.get("plateau_slope_c_h"), 0.08)),
        "plateau_rest_min": max(min_hold_min, _safe_int(eff_rule.get("plateau_rest_minutes"), 35)),
        "ols_window_min": max(10, _safe_int(eff_rule.get("ols_window_minutes"), 30)),
        "look_ahead_min": max(0, _safe_int(eff_rule.get("look_ahead_minutes"), 15)),
        "min_r2": min(1.0, max(0.0, _safe_float(eff_rule.get("min_r2"), 0.55))),
        "min_slope_c_h": max(0.0, _safe_float(eff_rule.get("min_slope_c_h"), 0.15)),
        "min_points": max(3, _safe_int(eff_rule.get("min_points"), 5)),
        "smooth_points": max(1, _safe_int(eff_rule.get("smooth_points"), 3)),
        "min_delta": max(0.0, _safe_float(eff_rule.get("gradient_check_min_delta_c"), 0.1)),
        "max_retry": max(0, _safe_int(eff_rule.get("max_retry_count"), 3)),
        "target_temp": _safe_float(dev.get("target_temp_c"), DEFAULT_TARGET_TEMP_C),
        "t_eff": t_eff,
        "last_command_at": dev.get("last_command_at"),
    }


@dataclass
class _ControlRun:
    store: StateStore
    gateway: DeviceGateway
    ctx: dict[str, Any]
    before: dict[str, Any]
    after: dict[str, Any]
    had_existing_ctrl: bool
    now_utc: datetime
    in_window: bool
    now_local: datetime | None
    remote_available: bool
    states_by_id: dict[str, dict[str, Any]] | None
    low_thr: float = 0.0
    high_thr: float = 0.0
    phase_elapsed_min: float | None = None
    slope_c_h: float | None = None
    r2_val: float | None = None
    n_pts: int = 0
    t_pred: float | None = None

    def commit_if_needed(self) -> None:
        if (not self.had_existing_ctrl) or _ctrl_changed(self.before, self.after):
            self.store.upsert_control_state(self.ctx["dev_id"], self.after)


def _commit_ctrl_if_needed(
    store: StateStore,
    dev_id: str,
    before: dict[str, Any],
    after: dict[str, Any],
    had_existing_ctrl: bool,
) -> None:
    if (not had_existing_ctrl) or _ctrl_changed(before, after):
        store.upsert_control_state(dev_id, after)




def _resolve_outdoor_temp(w_cfg: dict[str, Any], states_by_id: dict[str, dict[str, Any]]) -> float | None:
    src = str(w_cfg.get("source") or "none").strip().lower()
    if src == "none":
        return None
    if src == "manual":
        try:
            v = float(w_cfg.get("manual_temp_c"))
            return v if math.isfinite(v) else None
        except (TypeError, ValueError):
            return None
    eid = str(w_cfg.get("entity_id") or "").strip()
    if not eid:
        return None
    st_obj = states_by_id.get(eid)
    if not isinstance(st_obj, dict):
        return None
    st_str = str(st_obj.get("state") or "").strip().lower()
    if st_str in ("", "unavailable", "unknown", "none", "null", "nan"):
        return None
    raw_val: Any = None
    if src == "sensor":
        raw_val = st_obj.get("state")
    elif src == "weather":
        attrs = st_obj.get("attributes") if isinstance(st_obj.get("attributes"), dict) else {}
        raw_val = attrs.get("temperature")
    try:
        v = float(raw_val)
        return v if math.isfinite(v) else None
    except (TypeError, ValueError):
        return None


def _evaluate_weather_safety_block(
    store: StateStore,
    states_by_id: dict[str, dict[str, Any]],
) -> tuple[bool, float | None]:
    w_cfg = store.get_weather_config()
    if not bool(w_cfg.get("safety_enabled", False)) or str(w_cfg.get("source") or "none") == "none":
        return False, None
    out_t = _resolve_outdoor_temp(w_cfg, states_by_id)
    if out_t is None:
        return False, None
    s_min = float(w_cfg.get("safety_min_temp_c") if w_cfg.get("safety_min_temp_c") is not None else -15.0)
    s_max = float(w_cfg.get("safety_max_temp_c") if w_cfg.get("safety_max_temp_c") is not None else 43.0)
    s_hyst = float(w_cfg.get("safety_hyst_c") if w_cfg.get("safety_hyst_c") is not None else 2.0)
    was_blocked = bool(w_cfg.get("safety_blocked", False))
    if out_t <= s_min or out_t >= s_max:
        if not was_blocked:
            store.set_weather_safety_blocked(True)
        return True, out_t
    if was_blocked:
        if (s_min + s_hyst) <= out_t <= (s_max - s_hyst):
            store.set_weather_safety_blocked(False)
            return False, out_t
        return True, out_t
    return False, out_t


def _send_ic_command_and_commit(
    run: _ControlRun,
    *,
    turn_on: bool,
    fsm_state: str,
    reason: str,
    start_hold: bool,
    hold_minutes_override: int | None = None,
    retry_count_override: int | None = None,
    preserve_mismatch: bool = False,
) -> dict[str, Any]:
    ctx = run.ctx
    after = run.after
    now_utc = run.now_utc
    dev_id = ctx["dev_id"]
    ir_dev, cmd_name, pronto, b64 = _resolve_device_ir_payload(ctx["dev"], turn_on, ctx["season_mode"])
    ir_res = run.gateway.send_ir_command(
        ctx["remote_entity"],
        ir_dev,
        cmd_name,
        pronto_hex=pronto,
        b64_code=b64,
        states_by_id=run.states_by_id,
    )
    if bool(ir_res.get("ok")):
        run.store.update_device_power(dev_id, assumed_is_on=turn_on, mark_command=True)
        after["fsm_state"] = fsm_state
        after["last_reason"] = reason
        after["pending_window_off"] = False
        after["remote_unavailable_since"] = None
        if not preserve_mismatch:
            after["command_mismatch"] = False
        after["retry_count"] = max(0, int(retry_count_override)) if retry_count_override is not None else 0
        now_iso = _to_iso_or_none(now_utc)
        if start_hold:
            if hold_minutes_override is not None:
                eff_hold_min = max(1, int(hold_minutes_override))
            elif turn_on:
                eff_hold_min = ctx["min_hold_min"] + ctx["startup_delay_min"]
            else:
                eff_hold_min = ctx["min_hold_min"]
            after["hold_until"] = _to_iso_or_none(now_utc + timedelta(minutes=eff_hold_min))
            after["hold_started_at"] = now_iso
            after["hold_start_temp_c"] = ctx["t_eff"]
            after["window_reset_at"] = now_iso
        else:
            after["hold_until"] = None
            after["hold_started_at"] = None
            after["hold_start_temp_c"] = None
            after["window_reset_at"] = None
        run.store.upsert_control_state(dev_id, after)
        return {
            "action": "on" if turn_on else "off",
            "ok": True,
            "assumed_is_on": turn_on,
            "fsm_state": fsm_state,
            "reason": reason,
            "t_eff": ctx["t_eff"],
        }

    if ir_res.get("unavailable"):
        if not after.get("remote_unavailable_since"):
            after["remote_unavailable_since"] = _to_iso_or_none(now_utc)
        after["hold_started_at"] = None
        after["hold_start_temp_c"] = None
        after["last_reason"] = "remote_unavailable_deferred"
        if fsm_state == "OUT_OF_WINDOW" and not turn_on:
            after["pending_window_off"] = True
        append_log(
            "ic_remote_unavailable_deferred",
            {
                "device_id": dev_id,
                "device_name": ctx["dev_name"],
                "turn_on": turn_on,
                "reason": reason,
                "pending_window_off": after["pending_window_off"],
            },
            level="warn",
        )
        run.commit_if_needed()
        return {
            "action": "deferred",
            "ok": False,
            "unavailable": True,
            "assumed_is_on": ctx["assumed_is_on"],
            "fsm_state": after["fsm_state"],
            "reason": "remote_unavailable_deferred",
            "t_eff": ctx["t_eff"],
        }

    cur_fail_retry = max(0, _safe_int(after.get("retry_count"), 0))
    next_fail_retry = min(max(1, ctx["max_retry"]), cur_fail_retry + 1)
    backoff_min = _compute_retry_backoff_minutes(next_fail_retry, base_minutes=min(5, ctx["min_hold_min"]), max_minutes=60)
    hold_until_iso = _to_iso_or_none(now_utc + timedelta(minutes=backoff_min))
    after["retry_count"] = next_fail_retry
    after["hold_until"] = hold_until_iso
    after["last_reason"] = "command_send_failed_backoff"
    append_log(
        "ic_control_command_failed",
        {
            "device_id": dev_id,
            "device_name": ctx["dev_name"],
            "turn_on": turn_on,
            "reason": reason,
            "error": ir_res.get("error"),
            "retry_count": next_fail_retry,
            "backoff_minutes": backoff_min,
            "hold_until": hold_until_iso,
        },
        level="warn",
    )
    run.commit_if_needed()
    return {
        "action": "error",
        "ok": False,
        "assumed_is_on": ctx["assumed_is_on"],
        "fsm_state": after["fsm_state"],
        "reason": reason,
        "t_eff": ctx["t_eff"],
    }


def _evaluate_priority_gates(run: _ControlRun) -> dict[str, Any] | None:
    ctx, before, after = run.ctx, run.before, run.after
    dev_id = ctx["dev_id"]
    assumed_is_on = ctx["assumed_is_on"]
    t_eff = ctx["t_eff"]

    if ctx["vacation_mode"]:
        if assumed_is_on or after.get("pending_window_off"):
            return _send_ic_command_and_commit(
                run, turn_on=False, fsm_state="VACATION", reason="vacation_forced_off", start_hold=False,
            )
        after.update({
            "fsm_state": "VACATION", "hold_until": None, "hold_started_at": None,
            "hold_start_temp_c": None, "window_reset_at": None, "last_reason": "vacation_active",
        })
        run.commit_if_needed()
        return {"action": "none", "ok": True, "assumed_is_on": False, "fsm_state": "VACATION", "reason": "vacation_active", "t_eff": t_eff}

    if not run.in_window:
        eff_local = run.now_local if run.now_local is not None else run.now_utc.astimezone(run.store.get_active_tz())
        in_close_grace = _in_window_close_grace(eff_local, str(ctx["eff_rule"].get("window_end") or ""), ctx["min_hold_min"])
        manual_run = bool(ctx["eff_rule"].get("manual_run", False))
        should_close_off = assumed_is_on or bool(before.get("command_mismatch")) or bool(after.get("pending_window_off"))
        need_off_now = ctx["auto_enabled"] and should_close_off and (
            ((before["fsm_state"] != "OUT_OF_WINDOW" or manual_run) and in_close_grace) or bool(after.get("pending_window_off"))
        )
        if need_off_now:
            if not run.remote_available:
                after["pending_window_off"] = True
                after["fsm_state"] = "OUT_OF_WINDOW"
                after["last_reason"] = "out_of_window_pending_off"
                if not after.get("remote_unavailable_since"):
                    after["remote_unavailable_since"] = _to_iso_or_none(run.now_utc)
                run.commit_if_needed()
                return {
                    "action": "deferred", "ok": False, "unavailable": True,
                    "assumed_is_on": assumed_is_on, "fsm_state": "OUT_OF_WINDOW",
                    "reason": "out_of_window_pending_off", "t_eff": t_eff,
                }
            res = _send_ic_command_and_commit(
                run, turn_on=False, fsm_state="OUT_OF_WINDOW", reason="out_of_window_forced_off", start_hold=False,
            )
            append_log(
                "ic_out_of_window_forced_off",
                {
                    "device_id": dev_id,
                    "device_name": ctx["dev_name"],
                    "window_start": ctx["eff_rule"].get("window_start"),
                    "window_end": ctx["eff_rule"].get("window_end"),
                    "ok": res.get("ok"),
                },
                level="info",
            )
            return res

        after.update({
            "fsm_state": "OUT_OF_WINDOW",
            "hold_until": None,
            "hold_started_at": None,
            "hold_start_temp_c": None,
            "window_reset_at": None,
            "last_reason": "out_of_window_passive" if assumed_is_on else "out_of_window",
        })
        run.commit_if_needed()
        return {"action": "none", "ok": True, "assumed_is_on": assumed_is_on, "fsm_state": "OUT_OF_WINDOW", "reason": after["last_reason"], "t_eff": t_eff}

    if not ctx["auto_enabled"]:
        after["fsm_state"] = "ACTIVE_ON" if assumed_is_on else "IDLE_OFF"
        after["last_reason"] = "auto_disabled"
        run.commit_if_needed()
        return {"action": "none", "ok": True, "assumed_is_on": assumed_is_on, "fsm_state": after["fsm_state"], "reason": "auto_disabled", "t_eff": t_eff}

    return None


def _verify_reaction(run: _ControlRun, hold_active: bool) -> dict[str, Any] | None:
    ctx, before, after = run.ctx, run.before, run.after
    dev_id, dev_name = ctx["dev_id"], ctx["dev_name"]
    assumed_is_on = ctx["assumed_is_on"]
    max_retry = ctx["max_retry"]
    t_eff = ctx["t_eff"]

    if not run.remote_available:
        if not after.get("remote_unavailable_since"):
            after["remote_unavailable_since"] = _to_iso_or_none(run.now_utc)
        after["hold_started_at"] = None
        after["hold_start_temp_c"] = None
        after["last_reason"] = "remote_unavailable"
        run.commit_if_needed()
        return {"action": "none", "ok": True, "unavailable": True, "assumed_is_on": assumed_is_on, "fsm_state": after["fsm_state"], "reason": "remote_unavailable", "t_eff": t_eff}

    if after.get("remote_unavailable_since"):
        append_log("ic_remote_recovered", {"device_id": dev_id, "device_name": dev_name, "since": after.get("remote_unavailable_since")}, level="info")
        after["remote_unavailable_since"] = None
        after["hold_started_at"] = None
        after["hold_start_temp_c"] = None
        if str(before.get("last_reason") or "") in ("remote_unavailable_deferred", "command_send_failed_backoff"):
            after["hold_until"] = None

    mismatch_detected = False
    mismatch_reason_val: str | None = None
    if (not hold_active) and (t_eff is not None) and after.get("hold_started_at") is not None:
        raw_start_t = after.get("hold_start_temp_c")
        if raw_start_t is not None and not isinstance(raw_start_t, bool):
            try:
                start_t_val = float(raw_start_t)
                if math.isfinite(start_t_val):
                    mismatch, mismatch_reason_val, _ = _check_command_reaction(
                        dev_id=dev_id, dev_name=dev_name, season_mode=ctx["season_mode"],
                        assumed_is_on=assumed_is_on, t_eff=t_eff, start_temp_c=start_t_val,
                        min_delta_c=ctx["min_delta"], hold_started_at=after.get("hold_started_at"), hold_until=after.get("hold_until"),
                    )
                    after["command_mismatch"] = mismatch
                    mismatch_detected = mismatch
                    if not mismatch:
                        after["retry_count"] = 0
            except (TypeError, ValueError) as exc:
                append_log("command_mismatch_check_error", {"device_id": dev_id, "error": str(exc)}, level="debug")
        after["hold_started_at"] = None
        after["hold_start_temp_c"] = None
        after["hold_until"] = None

    if mismatch_detected:
        cur_retry = max(0, _safe_int(after.get("retry_count"), 0))
        if cur_retry < max_retry:
            next_retry = cur_retry + 1
            target_fsm = "ACTIVE_HOLD_ON" if assumed_is_on else "HOLD_OFF"
            reason = f"retry_{mismatch_reason_val}" if mismatch_reason_val else "retry_no_reaction"
            base_hold = (ctx["min_hold_min"] + ctx["startup_delay_min"]) if assumed_is_on else ctx["min_hold_min"]
            backoff_min = _compute_retry_backoff_minutes(next_retry, base_minutes=base_hold, max_minutes=60)
            res = _send_ic_command_and_commit(
                run,
                turn_on=assumed_is_on, fsm_state=target_fsm, reason=reason,
                start_hold=True, hold_minutes_override=backoff_min, retry_count_override=next_retry,
                preserve_mismatch=True,
            )
            append_log(
                "ic_command_retry",
                {
                    "device_id": dev_id, "device_name": dev_name, "season_mode": ctx["season_mode"],
                    "assumed_is_on": assumed_is_on, "t_eff": t_eff, "retry_count": next_retry,
                    "max_retry_count": max_retry, "reason": mismatch_reason_val, "ok": res.get("ok"),
                },
                level="warn",
            )
            res["retry"] = True
            return res

    return None


def _compute_ols_metrics(run: _ControlRun) -> tuple[float | None, float | None, int, float | None]:
    ctx = run.ctx
    t_eff = ctx["t_eff"]
    season_mode = ctx["season_mode"]
    need_unconfirmed = (not ctx["assumed_is_on"]) and ((t_eff <= run.low_thr) if season_mode == "summer" else (t_eff >= run.high_thr))
    if not (ctx["predictive_enabled"] or (ctx["assumed_is_on"] and ctx["plateau_check_min"] > 0) or need_unconfirmed):
        return None, None, 0, None
    pts = run.store.load_recent_temp_points(
        ctx["dev_id"], ctx["ols_window_min"],
        min_ts=run.after.get("window_reset_at"), now_utc=run.now_utc,
    )
    if not pts or (run.now_utc - pts[-1][0]).total_seconds() >= 5.0:
        pts.append((run.now_utc, t_eff))
    smoothed_pts = _smooth_temp_points(pts, ctx["smooth_points"])
    slope_c_h, r2_val, n_pts = _compute_ols_trend(smoothed_pts, min_points=ctx["min_points"])
    t_pred: float | None = None
    if slope_c_h is not None and math.isfinite(slope_c_h):
        t_pred = round(t_eff + slope_c_h * (ctx["look_ahead_min"] / 60.0), 2)
        run.after["last_slope_c_h"] = round(slope_c_h, 4)
        run.after["last_r2"] = round(r2_val, 4) if r2_val is not None else None
        run.after["last_predicted_temp_c"] = t_pred
    return slope_c_h, r2_val, n_pts, t_pred


def _try_plateau_or_max_on_off(run: _ControlRun) -> dict[str, Any] | None:
    ctx = run.ctx
    dev_id, dev_name = ctx["dev_id"], ctx["dev_name"]
    assumed_is_on, season_mode, t_eff = ctx["assumed_is_on"], ctx["season_mode"], ctx["t_eff"]
    if not (assumed_is_on and run.phase_elapsed_min is not None):
        return None
    if (
        ctx["plateau_check_min"] > 0 and run.phase_elapsed_min >= ctx["plateau_check_min"]
        and run.slope_c_h is not None and run.n_pts >= ctx["min_points"] and abs(run.slope_c_h) < ctx["plateau_slope_thr"]
    ):
        if (t_eff > run.low_thr) if season_mode == "summer" else (t_eff < run.high_thr):
            res = _send_ic_command_and_commit(
                run,
                turn_on=False, fsm_state="HOLD_OFF", reason="thermal_plateau_off",
                start_hold=True, hold_minutes_override=ctx["plateau_rest_min"],
            )
            append_log(
                "ic_thermal_plateau_off",
                {
                    "device_id": dev_id, "device_name": dev_name, "season_mode": season_mode,
                    "t_eff": t_eff, "slope_c_h": round(run.slope_c_h, 3), "ok": res.get("ok"),
                },
                level="info",
            )
            return res

    in_corridor = (t_eff >= run.low_thr) if season_mode != "summer" else (t_eff <= run.high_thr)
    if ctx["max_on_min"] > 0 and run.phase_elapsed_min >= ctx["max_on_min"] and in_corridor:
        res = _send_ic_command_and_commit(
            run, turn_on=False, fsm_state="HOLD_OFF", reason="max_on_cycle_off", start_hold=True,
        )
        append_log(
            "ic_max_on_off",
            {
                "device_id": dev_id, "device_name": dev_name, "season_mode": season_mode,
                "t_eff": t_eff, "phase_elapsed_min": round(run.phase_elapsed_min, 1), "ok": res.get("ok"),
            },
            level="info",
        )
        return res
    return None


def _try_relay_or_predictive_decision(run: _ControlRun) -> dict[str, Any] | None:
    ctx = run.ctx
    dev_id, dev_name = ctx["dev_id"], ctx["dev_name"]
    assumed_is_on, season_mode = ctx["assumed_is_on"], ctx["season_mode"]
    t_eff, target_temp = ctx["t_eff"], ctx["target_temp"]

    turn_on_thr, turn_off_thr = (run.high_thr, run.low_thr) if season_mode == "summer" else (run.low_thr, run.high_thr)
    relay_on_hit = (not assumed_is_on) and (t_eff >= turn_on_thr if season_mode == "summer" else t_eff <= turn_on_thr)
    relay_off_hit = assumed_is_on and (t_eff <= turn_off_thr if season_mode == "summer" else t_eff >= turn_off_thr)
    if relay_on_hit or relay_off_hit:
        turn_on_req = bool(relay_on_hit)
        if turn_on_req:
            s_blk, s_out_t = _evaluate_weather_safety_block(run.store, run.states_by_id)
            if s_blk:
                prev_reason = str(run.after.get("last_reason") or "")
                run.after["fsm_state"] = "IDLE_OFF"
                run.after["last_reason"] = "compressor_blocked_weather"
                run.commit_if_needed()
                if prev_reason != "compressor_blocked_weather":
                    append_log(
                        "ic_compressor_blocked_weather",
                        {
                            "device_id": dev_id, "device_name": dev_name, "season_mode": season_mode,
                            "t_eff": t_eff, "outdoor_temp_c": s_out_t,
                        },
                        level="warn",
                    )
                return {
                    "action": "none", "ok": True, "assumed_is_on": False,
                    "fsm_state": "IDLE_OFF", "reason": "compressor_blocked_weather",
                    "t_eff": t_eff, "outdoor_temp_c": s_out_t,
                }
        reason = f"relay_{season_mode}_{'on' if turn_on_req else 'off'}"
        fsm = "ACTIVE_HOLD_ON" if turn_on_req else "HOLD_OFF"
        thr_used = turn_on_thr if turn_on_req else turn_off_thr
        res = _send_ic_command_and_commit(
            run, turn_on=turn_on_req, fsm_state=fsm, reason=reason, start_hold=True,
        )
        append_log(
            "ic_relay_decision",
            {
                "device_id": dev_id, "device_name": dev_name, "action": "on" if turn_on_req else "off",
                "season_mode": season_mode, "t_eff": t_eff, "target_temp_c": target_temp,
                "threshold_c": thr_used, "ok": res.get("ok"),
            },
            level="info",
        )
        return res

    if (
        assumed_is_on and ctx["predictive_enabled"]
        and run.slope_c_h is not None and run.r2_val is not None
        and run.n_pts >= ctx["min_points"] and run.r2_val >= ctx["min_r2"] and run.t_pred is not None
    ):
        pred_hit = (
            (run.slope_c_h <= -ctx["min_slope_c_h"] and run.t_pred <= run.low_thr)
            if season_mode == "summer"
            else (run.slope_c_h >= ctx["min_slope_c_h"] and run.t_pred >= run.high_thr)
        )
        if pred_hit:
            res = _send_ic_command_and_commit(
                run, turn_on=False, fsm_state="HOLD_OFF", reason=f"predictive_{season_mode}_off", start_hold=True,
            )
            append_log(
                "ic_predictive_decision",
                {
                    "device_id": dev_id, "device_name": dev_name, "action": "off", "season_mode": season_mode,
                    "t_eff": t_eff, "t_pred": run.t_pred, "slope_c_h": round(run.slope_c_h, 3),
                    "r2": round(run.r2_val, 3), "ok": res.get("ok"),
                },
                level="info",
            )
            return res
    return None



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


def _check_cutoff_or_hold(run: _ControlRun, hold_active: bool, prev_reason: str) -> dict[str, Any] | None:
    ctx, after = run.ctx, run.after
    dev_id, t_eff = ctx["dev_id"], ctx["t_eff"]
    if t_eff is None:
        if ctx["assumed_is_on"] and ctx["max_on_min"] > 0 and run.phase_elapsed_min is not None and run.phase_elapsed_min >= ctx["max_on_min"]:
            res = _send_ic_command_and_commit(
                run, turn_on=False, fsm_state="HOLD_OFF", reason="no_temp_max_on_off", start_hold=True,
            )
            append_log("ic_no_temp_max_on_off", {"device_id": dev_id, "device_name": ctx["dev_name"], "ok": res.get("ok")}, level="warn")
            return res
        run.commit_if_needed()
        return {"action": "none", "ok": True, "assumed_is_on": ctx["assumed_is_on"], "fsm_state": after["fsm_state"], "reason": "no_temp_reading", "t_eff": None}

    cutoff_thr = round(ctx["target_temp"] - ctx["hyst"] - ctx["margin"], 2) if ctx["season_mode"] == "summer" else round(ctx["target_temp"] + ctx["hyst"] + ctx["margin"], 2)
    cutoff_hit = (t_eff <= cutoff_thr) if ctx["season_mode"] == "summer" else (t_eff >= cutoff_thr)
    if cutoff_hit and (ctx["assumed_is_on"] or (not hold_active)):
        cutoff_reason = "emergency_cutoff" if ctx["assumed_is_on"] else "emergency_cutoff_unconfirmed"
        res = _send_ic_command_and_commit(
            run, turn_on=False, fsm_state="CUTOFF_HOLD_OFF", reason=cutoff_reason, start_hold=True,
        )
        append_log(
            "ic_emergency_cutoff",
            {
                "device_id": dev_id, "device_name": ctx["dev_name"], "season_mode": ctx["season_mode"],
                "t_eff": t_eff, "cutoff_threshold_c": cutoff_thr, "ok": res.get("ok"),
            },
            level="warn",
        )
        res["cutoff"] = True
        return res

    if hold_active:
        if ctx["assumed_is_on"]:
            after["fsm_state"] = "ACTIVE_HOLD_ON"
        elif after["fsm_state"] != "CUTOFF_HOLD_OFF":
            after["fsm_state"] = "HOLD_OFF"
        after["last_reason"] = "command_send_failed_backoff" if prev_reason == "command_send_failed_backoff" else "hold_active"
        run.commit_if_needed()
        return {"action": "none", "ok": True, "assumed_is_on": ctx["assumed_is_on"], "fsm_state": after["fsm_state"], "reason": after["last_reason"], "t_eff": t_eff}

    return None


def evaluate_and_apply_ic_control(
    store: StateStore,
    gateway: DeviceGateway,
    *,
    dev: dict[str, Any],
    rule: dict[str, Any] | None,
    ctrl: dict[str, Any] | None,
    raw_temp_c: float | None,
    now_utc: datetime,
    in_window: bool,
    now_local: datetime | None = None,
    remote_entity: str = "",
    remote_available: bool = True,
    clear_window_override: bool = False,
    states_by_id: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    ctx = _parse_ic_control_params(dev, rule, raw_temp_c, remote_entity=remote_entity)
    before = _build_ctrl_snapshot(ctrl)
    after = dict(before)
    if clear_window_override:
        after["window_override_mode"] = None
        after["window_override_until"] = None

    run = _ControlRun(
        store=store,
        gateway=gateway,
        ctx=ctx,
        before=before,
        after=after,
        had_existing_ctrl=bool(ctrl),
        now_utc=now_utc,
        in_window=in_window,
        now_local=now_local,
        remote_available=remote_available,
        states_by_id=states_by_id,
    )

    gate_res = _evaluate_priority_gates(run)
    if gate_res is not None:
        return gate_res

    hold_until_dt = _parse_utc_dt(after.get("hold_until"))
    hold_active = hold_until_dt is not None and now_utc < hold_until_dt
    prev_reason = str(before.get("last_reason") or "")

    verify_res = _verify_reaction(run, hold_active)
    if verify_res is not None:
        return verify_res

    hold_until_dt = _parse_utc_dt(after.get("hold_until"))
    hold_active = hold_until_dt is not None and now_utc < hold_until_dt
    phase_start_dt = _parse_utc_dt(after.get("window_reset_at")) or _parse_utc_dt(ctx["last_command_at"])
    if phase_start_dt is not None:
        elapsed = (now_utc - phase_start_dt).total_seconds() / 60.0
        if elapsed >= 0.0:
            run.phase_elapsed_min = elapsed

    if ctx["t_eff"] is None:
        fb_res = _evaluate_room_sensor_fallback(run, hold_active, prev_reason)
        if fb_res is not None:
            return fb_res
    else:
        guard_res = _evaluate_room_sensors_guard(run, hold_active, prev_reason)
        if guard_res is not None:
            return guard_res

    early_res = _check_cutoff_or_hold(run, hold_active, prev_reason)
    if early_res is not None:
        return early_res

    run.low_thr = round(ctx["target_temp"] - ctx["hyst"], 2)
    run.high_thr = round(ctx["target_temp"] + ctx["hyst"], 2)
    run.slope_c_h, run.r2_val, run.n_pts, run.t_pred = _compute_ols_metrics(run)

    for step_fn in (_try_plateau_or_max_on_off, _try_relay_or_predictive_decision):
        res = step_fn(run)
        if res is not None:
            return res

    t_eff = ctx["t_eff"]
    if (not ctx["assumed_is_on"]) and ctx["max_off_min"] > 0 and run.phase_elapsed_min is not None and run.phase_elapsed_min >= ctx["max_off_min"]:
        if (t_eff > ctx["target_temp"]) if ctx["season_mode"] == "summer" else (t_eff < ctx["target_temp"]):
            w_cfg = store.get_weather_config()
            out_t = _resolve_outdoor_temp(w_cfg, run.states_by_id)
            if out_t is not None:
                cal_season = resolve_calendar_season(run.now_local or now_utc, store.get_season_config())
                eff_weather_season = cal_season or ctx["season_mode"]
                blocked = (
                    (out_t <= float(w_cfg.get("summer_cool_c") or 22.0))
                    if eff_weather_season == "summer"
                    else (out_t >= float(w_cfg.get("winter_warm_c") or 15.0))
                )
                if blocked:
                    after["fsm_state"] = "IDLE_OFF"
                    after["last_reason"] = "max_off_blocked_weather"
                    run.commit_if_needed()
                    if prev_reason != "max_off_blocked_weather":
                        append_log(
                            "ic_max_off_blocked_weather",
                            {
                                "device_id": ctx["dev_id"],
                                "device_name": ctx["dev_name"],
                                "season_mode": eff_weather_season,
                                "t_eff": t_eff,
                                "outdoor_temp_c": out_t,
                                "threshold_c": w_cfg["summer_cool_c"] if eff_weather_season == "summer" else w_cfg["winter_warm_c"],
                            },
                            level="info",
                        )
                    return {
                        "action": "none",
                        "ok": True,
                        "assumed_is_on": False,
                        "fsm_state": "IDLE_OFF",
                        "reason": "max_off_blocked_weather",
                        "t_eff": t_eff,
                        "outdoor_temp_c": out_t,
                    }
            s_blk, s_out_t = _evaluate_weather_safety_block(store, run.states_by_id)
            if s_blk:
                after["fsm_state"] = "IDLE_OFF"
                after["last_reason"] = "compressor_blocked_weather"
                run.commit_if_needed()
                if prev_reason != "compressor_blocked_weather":
                    append_log(
                        "ic_compressor_blocked_weather",
                        {
                            "device_id": ctx["dev_id"], "device_name": ctx["dev_name"], "season_mode": ctx["season_mode"],
                            "t_eff": t_eff, "outdoor_temp_c": s_out_t,
                        },
                        level="warn",
                    )
                return {
                    "action": "none", "ok": True, "assumed_is_on": False,
                    "fsm_state": "IDLE_OFF", "reason": "compressor_blocked_weather",
                    "t_eff": t_eff, "outdoor_temp_c": s_out_t,
                }
            res = _send_ic_command_and_commit(
                run, turn_on=True, fsm_state="ACTIVE_HOLD_ON", reason="max_off_keepalive_on", start_hold=True,
            )
            append_log("ic_max_off_on", {"device_id": ctx["dev_id"], "device_name": ctx["dev_name"], "t_eff": t_eff, "ok": res.get("ok")}, level="info")
            return res

    if (not ctx["assumed_is_on"]) and (run.slope_c_h is not None) and (run.n_pts >= ctx["min_points"]):
        still_active = (
            (t_eff <= run.low_thr and run.slope_c_h <= -ctx["min_slope_c_h"])
            if ctx["season_mode"] == "summer"
            else (t_eff >= run.high_thr and run.slope_c_h >= ctx["min_slope_c_h"])
        )
        if still_active:
            res = _send_ic_command_and_commit(
                run, turn_on=False, fsm_state="HOLD_OFF", reason="unconfirmed_still_active_off", start_hold=True,
            )
            append_log("ic_unconfirmed_forced_off", {"device_id": ctx["dev_id"], "device_name": ctx["dev_name"], "t_eff": t_eff, "ok": res.get("ok")}, level="warn")
            return res

    after["fsm_state"] = "ACTIVE_ON" if ctx["assumed_is_on"] else "IDLE_OFF"
    after["last_reason"] = "in_deadband"
    run.commit_if_needed()
    return {"action": "none", "ok": True, "assumed_is_on": ctx["assumed_is_on"], "fsm_state": after["fsm_state"], "reason": "in_deadband", "t_eff": t_eff}


def apply_manual_command(
    store: StateStore,
    gateway: DeviceGateway,
    device_id: str,
    *,
    turn_on: bool | None = None,
    season_mode: str | None = None,
    target_temp_c: float | None = None,
    vacation_mode: bool | None = None,
) -> dict[str, Any]:
    dev = store.get_device_state(device_id)
    if not dev:
        return {"ok": False, "error": "device_not_found"}

    updates: dict[str, Any] = {"device_id": device_id}
    if season_mode is not None:
        s_raw = str(season_mode).strip().lower()
        updates["season_mode"] = "summer" if s_raw in ("summer", "cool") else "winter"
    if target_temp_c is not None:
        updates["target_temp_c"] = normalize_target_temp(target_temp_c, DEFAULT_TARGET_TEMP_C)
    if vacation_mode is not None:
        updates["vacation_mode"] = bool(vacation_mode)
    if len(updates) > 1:
        store.upsert_device(updates)
        dev = store.get_device_state(device_id) or dev

    if turn_on is None:
        return {"ok": True, "device_id": device_id, "updated": True}

    em = {}
    try:
        em = json.loads(dev.get("entity_mapping_json") or "{}")
    except Exception:
        em = {}
    rem_eid = str(em.get("remote_entity") or "").strip()
    eff_season = str(dev.get("season_mode") or "winter")
    ir_dev, cmd_name, pronto, b64 = _resolve_device_ir_payload(dev, bool(turn_on), eff_season)
    ir_res = gateway.send_ir_command(rem_eid, ir_dev, cmd_name, pronto_hex=pronto, b64_code=b64)
    if not ir_res.get("ok"):
        append_log("ic_manual_command_failed", {"device_id": device_id, "turn_on": bool(turn_on), "error": ir_res.get("error")}, level="warn")
        return {"ok": False, **ir_res}

    now_utc = datetime.now(timezone.utc)
    now_iso = _to_iso_or_none(now_utc)
    store.update_device_power(device_id, assumed_is_on=bool(turn_on), mark_command=True)
    ctrl = _build_ctrl_snapshot(store.get_control_state(device_id))
    rule = store.get_regulation_rule(device_id) or default_ic_regulation_rule(device_id, str(dev.get("device_name") or ""))
    start_t_eff = dev.get("temperature_c")
    try:
        telem_now = gateway.read_pair_telemetry(em)
        raw_now = telem_now.get("temperature_c")
        if raw_now is not None and math.isfinite(float(raw_now)):
            start_t_eff = round(float(raw_now) + resolve_seasonal_temp_offset(rule, eff_season), 2)
    except Exception as exc:
        append_log("ic_manual_telemetry_read_failed", {"device_id": device_id, "error": str(exc)}, level="warn")
    min_hold = max(1, _safe_int(rule.get("min_hold_minutes"), 15))
    startup_delay = max(0, _safe_int(rule.get("startup_delay_minutes"), 5))
    eff_hold = (min_hold + startup_delay) if turn_on else min_hold
    ctrl.update(
        {
            "fsm_state": "ACTIVE_HOLD_ON" if turn_on else "HOLD_OFF",
            "hold_until": _to_iso_or_none(now_utc + timedelta(minutes=eff_hold)),
            "hold_started_at": now_iso,
            "hold_start_temp_c": start_t_eff,
            "window_reset_at": now_iso,
            "last_reason": "manual_on" if turn_on else "manual_off",
            "command_mismatch": False,
            "retry_count": 0,
            "pending_window_off": False,
        }
    )
    store.upsert_control_state(device_id, ctrl)
    append_log("ic_manual_command", {"device_id": device_id, "turn_on": bool(turn_on), "season_mode": eff_season}, level="info")
    return {"ok": True, "device_id": device_id, "assumed_is_on": bool(turn_on)}


def run_cron_cycle(
    store: StateStore,
    gateway: DeviceGateway,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    utc_now = now_utc or datetime.now(timezone.utc)
    local_now = utc_now.astimezone(store.get_active_tz())
    devices = store.list_device_states()
    if not devices:
        return {"ok": True, "ts": _to_iso_or_none(utc_now), "processed": 0, "results": []}

    states_by_id = {str(s.get("entity_id") or ""): s for s in gateway.get_states()}
    catalog: dict[str, Any] | None = None
    results: list[dict[str, Any]] = []

    for dev in devices:
        dev_id = str(dev.get("device_id") or "").strip()
        if not dev_id:
            continue
        try:
            em = json.loads(dev.get("entity_mapping_json") or "{}")
        except Exception:
            em = {}
        if not isinstance(em, dict):
            em = {}
        if (not em.get("remote_entity") or not em.get("temperature_sensor")) and (
            dev.get("remote_ha_device_id") or dev.get("sensor_ha_device_id")
        ):
            if catalog is None:
                try:
                    catalog = gateway.list_available_devices()
                except Exception as exc:
                    append_log("ha_registry_fetch_failed", {"error": str(exc)}, level="warn")
                    catalog = {"ir_remotes": [], "climate_sensors": []}
            em = gateway.resolve_pair_entities(
                str(dev.get("remote_ha_device_id") or ""),
                str(dev.get("sensor_ha_device_id") or ""),
                catalog=catalog,
                entity_mapping=em,
            )
            if em.get("remote_entity") or em.get("temperature_sensor"):
                store.upsert_device({"device_id": dev_id, "entity_mapping": em})

        telem = gateway.read_pair_telemetry(em, states_by_id=states_by_id)
        raw_temp_c = telem.get("temperature_c")
        hum_pct = telem.get("humidity_pct")
        rem_avail = bool(telem.get("remote_available", False))

        rule = store.get_regulation_rule(dev_id) or default_ic_regulation_rule(dev_id, str(dev.get("device_name") or dev_id))
        ctrl = store.get_control_state(dev_id)
        in_win, clear_ov = compute_window_status(rule, local_now, ctrl=ctrl, now_utc=utc_now)

        season_mode = "summer" if str(dev.get("season_mode") or "winter").lower() in ("summer", "cool") else "winter"
        offset_c = resolve_seasonal_temp_offset(rule, season_mode)
        t_eff = round(float(raw_temp_c) + offset_c, 2) if raw_temp_c is not None and math.isfinite(float(raw_temp_c)) else None
        store.update_device_readings(dev_id, t_eff, hum_pct)

        res = evaluate_and_apply_ic_control(
            store,
            gateway,
            dev=dev,
            rule=rule,
            ctrl=ctrl,
            raw_temp_c=raw_temp_c,
            now_utc=utc_now,
            in_window=in_win,
            now_local=local_now,
            remote_entity=str(em.get("remote_entity") or ""),
            remote_available=rem_avail,
            clear_window_override=clear_ov,
            states_by_id=states_by_id,
        )
        ctrl_after = store.get_control_state(dev_id) or {}
        st_label = "remote_unavailable" if not rem_avail else ("ok" if raw_temp_c is not None else "no_sensor")
        store.write_telemetry_point_if_needed(
            device_id=dev_id,
            device_name=str(dev.get("device_name") or dev_id),
            raw_temp_c=raw_temp_c,
            t_eff=t_eff,
            humidity_pct=hum_pct,
            assumed_is_on=bool(res.get("assumed_is_on", dev.get("assumed_is_on", False))),
            fsm_state=str(res.get("fsm_state") or ctrl_after.get("fsm_state") or "IDLE_OFF"),
            season_mode=season_mode,
            slope_c_h=ctrl_after.get("last_slope_c_h"),
            status=st_label,
            now_utc=utc_now,
        )
        results.append({"device_id": dev_id, **res})

    return {"ok": True, "ts": _to_iso_or_none(utc_now), "processed": len(results), "results": results}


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

# BUILD_END: bld-20261231T1030Z-4d8e2b1f | smart_ic_local_bridge/src/automation.py | enforce window_end forced OFF in manual_run even from OUT_OF_WINDOW
