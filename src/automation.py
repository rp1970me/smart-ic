# FILE_BUILD: bld-20261209T1606Z-a4f7c21d | src/automation.py
import math
from datetime import datetime, timedelta, timezone
from typing import Any

from storage import (
    append_log,
    default_ic_regulation_rule,
    resolve_seasonal_temp_offset,
    update_ic_device_power,
    upsert_ic_control_state,
)
from tuya_client import send_ir_ac_power


def _safe_float(val: Any, fallback: float) -> float:
    if val is None or isinstance(val, bool):
        return fallback
    try:
        num = float(val)
        return num if math.isfinite(num) else fallback
    except (TypeError, ValueError):
        return fallback


def _safe_int(val: Any, fallback: int) -> int:
    if val is None or isinstance(val, bool):
        return fallback
    try:
        return int(val)
    except (TypeError, ValueError):
        return fallback


def _parse_utc_dt(raw: Any) -> datetime | None:
    if isinstance(raw, datetime):
        return raw.astimezone(timezone.utc) if raw.tzinfo else raw.replace(tzinfo=timezone.utc)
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
        "last_slope_c_h": src.get("last_slope_c_h"),
        "last_r2": src.get("last_r2"),
        "last_predicted_temp_c": src.get("last_predicted_temp_c"),
        "last_reason": str(src.get("last_reason") or ""),
    }


def _ctrl_changed(before: dict[str, Any], after: dict[str, Any]) -> bool:
    for key in (
        "fsm_state",
        "hold_until",
        "hold_started_at",
        "retry_count",
        "command_mismatch",
        "window_reset_at",
        "last_reason",
    ):
        if before.get(key) != after.get(key):
            return True
    b_t = before.get("hold_start_temp_c")
    a_t = after.get("hold_start_temp_c")
    if b_t is None and a_t is None:
        return False
    if b_t is None or a_t is None:
        return True
    try:
        return abs(float(b_t) - float(a_t)) > 1e-4
    except (TypeError, ValueError):
        return True


def _check_command_reaction(
    *,
    uid: str,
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
            uid,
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


def evaluate_and_apply_ic_control(
    *,
    dev: dict[str, Any],
    rule: dict[str, Any] | None,
    ctrl: dict[str, Any] | None,
    raw_temp_c: float | None,
    now_utc: datetime,
    in_window: bool,
) -> dict[str, Any]:
    uid = str(dev.get("user_id") or "").strip()
    dev_id = str(dev.get("device_id") or "").strip()
    dev_name = str(dev.get("device_name") or dev_id).strip()
    hub_id = str(dev.get("ir_hub_id") or "").strip()
    assumed_is_on = bool(dev.get("assumed_is_on", False))
    vacation_mode = bool(dev.get("vacation_mode", False))
    season_raw = str(dev.get("season_mode") or "winter").strip().lower()
    season_mode = "summer" if season_raw in ("summer", "cool") else "winter"

    eff_rule = rule if isinstance(rule, dict) and rule else default_ic_regulation_rule(uid, dev_id, dev_name)
    auto_enabled = bool(eff_rule.get("auto_enabled", True))
    hyst = max(0.0, _safe_float(eff_rule.get("hysteresis_c"), 1.0))
    margin = max(0.0, _safe_float(eff_rule.get("overshoot_margin_c"), 2.0))
    temp_offset = resolve_seasonal_temp_offset(eff_rule, season_mode)
    min_hold_min = max(1, _safe_int(eff_rule.get("min_hold_minutes"), 15))
    min_delta = max(0.0, _safe_float(eff_rule.get("gradient_check_min_delta_c"), 0.1))

    target_temp = _safe_float(dev.get("target_temp_c"), 24.0)
    has_raw_temp = raw_temp_c is not None and not isinstance(raw_temp_c, bool) and math.isfinite(float(raw_temp_c))
    t_eff: float | None = round(float(raw_temp_c) + temp_offset, 2) if has_raw_temp else None

    before = _build_ctrl_snapshot(ctrl)
    after = dict(before)
    had_existing_ctrl = bool(ctrl)

    def _commit_ctrl_if_needed() -> None:
        if (not had_existing_ctrl) or _ctrl_changed(before, after):
            upsert_ic_control_state(uid, dev_id, after, wait_timeout=1.5)

    def _send_and_commit(turn_on: bool, fsm_state: str, reason: str, start_hold: bool) -> dict[str, Any]:
        ir_res = send_ir_ac_power(
            hub_id,
            dev_id,
            turn_on=turn_on,
            season_mode=season_mode,
            user_id=uid,
            timeout=2.0,
        )
        ok = bool(ir_res.get("ok"))
        if ok:
            update_ic_device_power(uid, dev_id, assumed_is_on=turn_on, mark_command=True, wait_timeout=1.5)
            after["fsm_state"] = fsm_state
            after["last_reason"] = reason
            after["command_mismatch"] = False
            after["retry_count"] = 0
            if start_hold:
                after["hold_until"] = _to_iso_or_none(now_utc + timedelta(minutes=min_hold_min))
                after["hold_started_at"] = _to_iso_or_none(now_utc)
                after["hold_start_temp_c"] = t_eff
            else:
                after["hold_until"] = None
                after["hold_started_at"] = None
                after["hold_start_temp_c"] = None
            upsert_ic_control_state(uid, dev_id, after, wait_timeout=1.5)
            return {
                "action": "on" if turn_on else "off",
                "ok": True,
                "assumed_is_on": turn_on,
                "fsm_state": fsm_state,
                "reason": reason,
                "t_eff": t_eff,
            }

        append_log(
            uid,
            "ic_control_command_failed",
            {
                "device_id": dev_id,
                "device_name": dev_name,
                "turn_on": turn_on,
                "reason": reason,
                "code": ir_res.get("code"),
                "msg": ir_res.get("msg"),
            },
            level="warn",
        )
        _commit_ctrl_if_needed()
        return {
            "action": "error",
            "ok": False,
            "assumed_is_on": assumed_is_on,
            "fsm_state": after["fsm_state"],
            "reason": reason,
            "t_eff": t_eff,
        }

    # 1. Высший приоритет: режим «Отпуск» (vacation_mode)
    if vacation_mode:
        if assumed_is_on:
            return _send_and_commit(False, "VACATION", "vacation_forced_off", start_hold=False)
        after["fsm_state"] = "VACATION"
        after["hold_until"] = None
        after["hold_started_at"] = None
        after["hold_start_temp_c"] = None
        after["last_reason"] = "vacation_active"
        _commit_ctrl_if_needed()
        return {
            "action": "none",
            "ok": True,
            "assumed_is_on": False,
            "fsm_state": "VACATION",
            "reason": "vacation_active",
            "t_eff": t_eff,
        }

    # 2. Вне окна времени — принудительный OFF независимо от hold
    if not in_window:
        if assumed_is_on:
            res = _send_and_commit(False, "OUT_OF_WINDOW", "out_of_window_forced_off", start_hold=False)
            append_log(
                uid,
                "ic_out_of_window_forced_off",
                {
                    "device_id": dev_id,
                    "device_name": dev_name,
                    "window_start": eff_rule.get("window_start"),
                    "window_end": eff_rule.get("window_end"),
                    "ok": res.get("ok"),
                },
                level="info",
            )
            return res
        after["fsm_state"] = "OUT_OF_WINDOW"
        after["hold_until"] = None
        after["hold_started_at"] = None
        after["hold_start_temp_c"] = None
        after["last_reason"] = "out_of_window"
        _commit_ctrl_if_needed()
        return {
            "action": "none",
            "ok": True,
            "assumed_is_on": False,
            "fsm_state": "OUT_OF_WINDOW",
            "reason": "out_of_window",
            "t_eff": t_eff,
        }

    # 3. Автоматика отключена на уровне правила
    if not auto_enabled:
        after["fsm_state"] = "ACTIVE_ON" if assumed_is_on else "IDLE_OFF"
        after["last_reason"] = "auto_disabled"
        _commit_ctrl_if_needed()
        return {
            "action": "none",
            "ok": True,
            "assumed_is_on": assumed_is_on,
            "fsm_state": after["fsm_state"],
            "reason": "auto_disabled",
            "t_eff": t_eff,
        }

    hold_until_dt = _parse_utc_dt(after.get("hold_until"))
    hold_active = hold_until_dt is not None and now_utc < hold_until_dt

    # 4. Проверка отсутствия реакции по завершении hold_until (один раз за цикл удержания)
    if (not hold_active) and (t_eff is not None) and after.get("hold_started_at") is not None:
        raw_start_t = after.get("hold_start_temp_c")
        if raw_start_t is not None and not isinstance(raw_start_t, bool):
            try:
                start_t_val = float(raw_start_t)
                if math.isfinite(start_t_val):
                    mismatch, _, _ = _check_command_reaction(
                        uid=uid,
                        dev_id=dev_id,
                        dev_name=dev_name,
                        season_mode=season_mode,
                        assumed_is_on=assumed_is_on,
                        t_eff=t_eff,
                        start_temp_c=start_t_val,
                        min_delta_c=min_delta,
                        hold_started_at=after.get("hold_started_at"),
                        hold_until=after.get("hold_until"),
                    )
                    after["command_mismatch"] = mismatch
            except (TypeError, ValueError):
                pass
        after["hold_started_at"] = None
        after["hold_start_temp_c"] = None
        after["hold_until"] = None

    if t_eff is None:
        _commit_ctrl_if_needed()
        return {
            "action": "none",
            "ok": True,
            "assumed_is_on": assumed_is_on,
            "fsm_state": after["fsm_state"],
            "reason": "no_temp_reading",
            "t_eff": None,
        }

    # 5. Односторонний аварийный cut-off (прерывает даже активный hold_on)
    if assumed_is_on:
        if season_mode == "summer":
            cutoff_thr = round(target_temp - hyst - margin, 2)
            cutoff_hit = t_eff <= cutoff_thr
        else:
            cutoff_thr = round(target_temp + hyst + margin, 2)
            cutoff_hit = t_eff >= cutoff_thr

        if cutoff_hit:
            res = _send_and_commit(False, "CUTOFF_HOLD_OFF", "emergency_cutoff", start_hold=True)
            append_log(
                uid,
                "ic_emergency_cutoff",
                {
                    "device_id": dev_id,
                    "device_name": dev_name,
                    "season_mode": season_mode,
                    "t_eff": t_eff,
                    "target_temp_c": target_temp,
                    "cutoff_threshold_c": cutoff_thr,
                    "ok": res.get("ok"),
                },
                level="warn",
            )
            res["cutoff"] = True
            return res

    # 6. Охранный интервал hold
    if hold_active:
        if assumed_is_on:
            after["fsm_state"] = "ACTIVE_HOLD_ON"
        elif after["fsm_state"] != "CUTOFF_HOLD_OFF":
            after["fsm_state"] = "HOLD_OFF"
        after["last_reason"] = "hold_active"
        _commit_ctrl_if_needed()
        return {
            "action": "none",
            "ok": True,
            "assumed_is_on": assumed_is_on,
            "fsm_state": after["fsm_state"],
            "reason": "hold_active",
            "t_eff": t_eff,
        }

    # 7. Штатный релейный контур (медиана ± hysteresis_c)
    low_thr = round(target_temp - hyst, 2)
    high_thr = round(target_temp + hyst, 2)

    if season_mode == "summer":
        if (not assumed_is_on) and t_eff >= high_thr:
            res = _send_and_commit(True, "ACTIVE_HOLD_ON", "relay_summer_on", start_hold=True)
            append_log(
                uid,
                "ic_relay_decision",
                {
                    "device_id": dev_id,
                    "device_name": dev_name,
                    "action": "on",
                    "season_mode": season_mode,
                    "t_eff": t_eff,
                    "target_temp_c": target_temp,
                    "threshold_c": high_thr,
                    "ok": res.get("ok"),
                },
                level="info",
            )
            return res
        if assumed_is_on and t_eff <= low_thr:
            res = _send_and_commit(False, "HOLD_OFF", "relay_summer_off", start_hold=True)
            append_log(
                uid,
                "ic_relay_decision",
                {
                    "device_id": dev_id,
                    "device_name": dev_name,
                    "action": "off",
                    "season_mode": season_mode,
                    "t_eff": t_eff,
                    "target_temp_c": target_temp,
                    "threshold_c": low_thr,
                    "ok": res.get("ok"),
                },
                level="info",
            )
            return res
    else:
        if (not assumed_is_on) and t_eff <= low_thr:
            res = _send_and_commit(True, "ACTIVE_HOLD_ON", "relay_winter_on", start_hold=True)
            append_log(
                uid,
                "ic_relay_decision",
                {
                    "device_id": dev_id,
                    "device_name": dev_name,
                    "action": "on",
                    "season_mode": season_mode,
                    "t_eff": t_eff,
                    "target_temp_c": target_temp,
                    "threshold_c": low_thr,
                    "ok": res.get("ok"),
                },
                level="info",
            )
            return res
        if assumed_is_on and t_eff >= high_thr:
            res = _send_and_commit(False, "HOLD_OFF", "relay_winter_off", start_hold=True)
            append_log(
                uid,
                "ic_relay_decision",
                {
                    "device_id": dev_id,
                    "device_name": dev_name,
                    "action": "off",
                    "season_mode": season_mode,
                    "t_eff": t_eff,
                    "target_temp_c": target_temp,
                    "threshold_c": high_thr,
                    "ok": res.get("ok"),
                },
                level="info",
            )
            return res

    # Внутри коридора или уже в нужном состоянии
    after["fsm_state"] = "ACTIVE_ON" if assumed_is_on else "IDLE_OFF"
    after["last_reason"] = "in_deadband"
    _commit_ctrl_if_needed()
    return {
        "action": "none",
        "ok": True,
        "assumed_is_on": assumed_is_on,
        "fsm_state": after["fsm_state"],
        "reason": "in_deadband",
        "t_eff": t_eff,
    }
# BUILD_END: bld-20261209T1606Z-a4f7c21d | src/automation.py | use seasonal temperature offset in relay control loop
