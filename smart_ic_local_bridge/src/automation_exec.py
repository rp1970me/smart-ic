# FILE_BUILD: bld-20270102T0655Z-4f8b2c9a | smart_ic_local_bridge/src/automation_exec.py
import json
import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from ha_client import DeviceGateway
from local_storage import StateStore, append_log
from utils import safe_int as _safe_int


def _to_iso_or_none(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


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
        "window_end_reached_at": src.get("window_end_reached_at"),
        "window_exit_handled_at": src.get("window_exit_handled_at"),
        "window_exit_status": str(src.get("window_exit_status") or ""),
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
        "window_end_reached_at",
        "window_exit_handled_at",
        "window_exit_status",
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



# BUILD_END: bld-20270102T0655Z-4f8b2c9a | smart_ic_local_bridge/src/automation_exec.py | track window_end_reached_at, window_exit_handled_at, window_exit_status in control state snapshot
