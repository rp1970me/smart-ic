# FILE_BUILD: bld-20261214T0735Z-cef1c97a | src/automation.py
import math
from datetime import datetime, timedelta, timezone
from typing import Any

from storage import (
    append_log,
    default_ic_regulation_rule,
    get_active_tz,
    load_recent_ic_temp_points,
    normalize_hhmm,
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
    except Exception:
        return False
    now_min = now_local.hour * 60 + now_local.minute
    elapsed = (now_min - end_min) % 1440
    return 0 <= elapsed < int(grace_minutes)


def evaluate_and_apply_ic_control(
    *,
    dev: dict[str, Any],
    rule: dict[str, Any] | None,
    ctrl: dict[str, Any] | None,
    raw_temp_c: float | None,
    now_utc: datetime,
    in_window: bool,
    now_local: datetime | None = None,
    remote_is_on: bool | None = None,
    clear_window_override: bool = False,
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
    predictive_enabled = bool(eff_rule.get("predictive_enabled", True))
    hyst = max(0.0, _safe_float(eff_rule.get("hysteresis_c"), 1.0))
    margin = max(0.0, _safe_float(eff_rule.get("overshoot_margin_c"), 2.0))
    temp_offset = resolve_seasonal_temp_offset(eff_rule, season_mode)
    min_hold_min = max(1, _safe_int(eff_rule.get("min_hold_minutes"), 15))
    startup_delay_min = max(0, _safe_int(eff_rule.get("startup_delay_minutes"), 5))
    max_on_min = max(0, _safe_int(eff_rule.get("max_on_minutes"), 0))
    max_off_min = max(0, _safe_int(eff_rule.get("max_off_minutes"), 0))
    plateau_check_min = max(0, _safe_int(eff_rule.get("plateau_check_minutes"), 0))
    plateau_slope_thr = max(0.0, _safe_float(eff_rule.get("plateau_slope_c_h"), 0.08))
    plateau_rest_min = max(min_hold_min, _safe_int(eff_rule.get("plateau_rest_minutes"), 35))
    ols_window_min = max(10, _safe_int(eff_rule.get("ols_window_minutes"), 30))
    look_ahead_min = max(0, _safe_int(eff_rule.get("look_ahead_minutes"), 15))
    min_r2 = min(1.0, max(0.0, _safe_float(eff_rule.get("min_r2"), 0.55)))
    min_slope_c_h = max(0.0, _safe_float(eff_rule.get("min_slope_c_h"), 0.15))
    min_points = max(3, _safe_int(eff_rule.get("min_points"), 5))
    smooth_points = max(1, _safe_int(eff_rule.get("smooth_points"), 3))
    min_delta = max(0.0, _safe_float(eff_rule.get("gradient_check_min_delta_c"), 0.1))
    max_retry = max(0, _safe_int(eff_rule.get("max_retry_count"), 3))

    target_temp = _safe_float(dev.get("target_temp_c"), 24.0)
    has_raw_temp = raw_temp_c is not None and not isinstance(raw_temp_c, bool) and math.isfinite(float(raw_temp_c))
    t_eff: float | None = round(float(raw_temp_c) + temp_offset, 2) if has_raw_temp else None

    before = _build_ctrl_snapshot(ctrl)
    after = dict(before)
    if clear_window_override:
        after["window_override_mode"] = None
        after["window_override_until"] = None
    had_existing_ctrl = bool(ctrl)

    def _commit_ctrl_if_needed() -> None:
        if (not had_existing_ctrl) or _ctrl_changed(before, after):
            upsert_ic_control_state(uid, dev_id, after, wait_timeout=1.5)

    def _send_and_commit(
        turn_on: bool,
        fsm_state: str,
        reason: str,
        start_hold: bool,
        hold_minutes_override: int | None = None,
        retry_count_override: int | None = None,
        preserve_mismatch: bool = False,
    ) -> dict[str, Any]:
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
            if not preserve_mismatch:
                after["command_mismatch"] = False
            after["retry_count"] = max(0, int(retry_count_override)) if retry_count_override is not None else 0
            now_iso = _to_iso_or_none(now_utc)
            if start_hold:
                if hold_minutes_override is not None:
                    eff_hold_min = max(1, int(hold_minutes_override))
                elif turn_on:
                    eff_hold_min = min_hold_min + startup_delay_min
                else:
                    eff_hold_min = min_hold_min
                after["hold_until"] = _to_iso_or_none(now_utc + timedelta(minutes=eff_hold_min))
                after["hold_started_at"] = now_iso
                after["hold_start_temp_c"] = t_eff
                after["window_reset_at"] = now_iso
            else:
                after["hold_until"] = None
                after["hold_started_at"] = None
                after["hold_start_temp_c"] = None
                after["window_reset_at"] = None
            upsert_ic_control_state(uid, dev_id, after, wait_timeout=1.5)
            return {
                "action": "on" if turn_on else "off",
                "ok": True,
                "assumed_is_on": turn_on,
                "fsm_state": fsm_state,
                "reason": reason,
                "t_eff": t_eff,
            }

        cur_fail_retry = max(0, _safe_int(after.get("retry_count"), 0))
        next_fail_retry = min(max(1, max_retry), cur_fail_retry + 1)
        backoff_min = _compute_retry_backoff_minutes(next_fail_retry, base_minutes=min(5, min_hold_min), max_minutes=60)
        hold_until_iso = _to_iso_or_none(now_utc + timedelta(minutes=backoff_min))
        after["retry_count"] = next_fail_retry
        after["hold_until"] = hold_until_iso
        after["last_reason"] = "command_send_failed_backoff"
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
                "retry_count": next_fail_retry,
                "backoff_minutes": backoff_min,
                "hold_until": hold_until_iso,
            },
            level="warn",
        )
        append_log(
            uid,
            "ic_retry_backoff_applied",
            {
                "device_id": dev_id,
                "device_name": dev_name,
                "source": "command_failed",
                "retry_count": next_fail_retry,
                "backoff_minutes": backoff_min,
                "hold_until": hold_until_iso,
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
        if assumed_is_on or (remote_is_on is True):
            return _send_and_commit(False, "VACATION", "vacation_forced_off", start_hold=False)
        after["fsm_state"] = "VACATION"
        after["hold_until"] = None
        after["hold_started_at"] = None
        after["hold_start_temp_c"] = None
        after["window_reset_at"] = None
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

    # 2. Вне окна времени — однократный OFF на границе [window_end ; window_end + min_hold_minutes), далее полный пассив
    if not in_window:
        eff_local = now_local if now_local is not None else now_utc.astimezone(get_active_tz())
        in_close_grace = _in_window_close_grace(
            eff_local,
            str(eff_rule.get("window_end") or ""),
            min_hold_min,
        )
        should_close_off = assumed_is_on or (remote_is_on is True) or bool(before.get("command_mismatch"))
        if auto_enabled and should_close_off and before["fsm_state"] != "OUT_OF_WINDOW" and in_close_grace:
            res = _send_and_commit(False, "OUT_OF_WINDOW", "out_of_window_forced_off", start_hold=False)
            append_log(
                uid,
                "ic_out_of_window_forced_off",
                {
                    "device_id": dev_id,
                    "device_name": dev_name,
                    "window_start": eff_rule.get("window_start"),
                    "window_end": eff_rule.get("window_end"),
                    "min_hold_minutes": min_hold_min,
                    "ok": res.get("ok"),
                },
                level="info",
            )
            return res
        after["fsm_state"] = "OUT_OF_WINDOW"
        after["hold_until"] = None
        after["hold_started_at"] = None
        after["hold_start_temp_c"] = None
        after["window_reset_at"] = None
        after["last_reason"] = "out_of_window_passive" if assumed_is_on else "out_of_window"
        _commit_ctrl_if_needed()
        return {
            "action": "none",
            "ok": True,
            "assumed_is_on": assumed_is_on,
            "fsm_state": "OUT_OF_WINDOW",
            "reason": after["last_reason"],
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
    prev_reason = str(before.get("last_reason") or "")
    backoff_waiting = hold_active and (
        prev_reason == "command_send_failed_backoff" or prev_reason.startswith("remote_status_mismatch_")
    )

    # 3a. Сверка с фактическим состоянием виртуального пульта в Tuya (защита от потери команды облаком/хабом)
    if (not backoff_waiting) and (remote_is_on is not None) and (remote_is_on != assumed_is_on):
        cur_retry = max(0, _safe_int(after.get("retry_count"), 0))
        if cur_retry < max_retry:
            next_retry = cur_retry + 1
            target_turn_on = assumed_is_on
            target_fsm = "ACTIVE_HOLD_ON" if target_turn_on else "HOLD_OFF"
            reason = "remote_status_mismatch_on" if target_turn_on else "remote_status_mismatch_off"
            backoff_min = _compute_retry_backoff_minutes(next_retry, base_minutes=5, max_minutes=60)
            after["command_mismatch"] = True
            res = _send_and_commit(
                target_turn_on,
                target_fsm,
                reason,
                start_hold=True,
                hold_minutes_override=backoff_min,
                retry_count_override=next_retry,
                preserve_mismatch=True,
            )
            if res.get("ok") and next_retry >= 2:
                append_log(
                    uid,
                    "ic_retry_backoff_applied",
                    {
                        "device_id": dev_id,
                        "device_name": dev_name,
                        "source": "remote_status_mismatch",
                        "retry_count": next_retry,
                        "backoff_minutes": backoff_min,
                        "hold_until": after.get("hold_until"),
                    },
                    level="warn",
                )
            append_log(
                uid,
                "ic_remote_status_mismatch",
                {
                    "device_id": dev_id,
                    "device_name": dev_name,
                    "assumed_is_on": assumed_is_on,
                    "remote_is_on": remote_is_on,
                    "retry_count": next_retry,
                    "max_retry_count": max_retry,
                    "t_eff": t_eff,
                    "ok": res.get("ok"),
                },
                level="warn",
            )
            res["remote_mismatch"] = True
            return res
        after["command_mismatch"] = True

    # 4. Проверка отсутствия реакции по завершении hold_until (один раз за цикл удержания) + активный retry
    mismatch_detected = False
    mismatch_reason_val: str | None = None
    if (not hold_active) and (t_eff is not None) and after.get("hold_started_at") is not None:
        raw_start_t = after.get("hold_start_temp_c")
        if raw_start_t is not None and not isinstance(raw_start_t, bool):
            try:
                start_t_val = float(raw_start_t)
                if math.isfinite(start_t_val):
                    mismatch, mismatch_reason_val, _ = _check_command_reaction(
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
                    if mismatch:
                        mismatch_detected = True
                    else:
                        after["retry_count"] = 0
            except (TypeError, ValueError) as exc:
                append_log(
                    uid,
                    "ic_hold_start_temp_parse_error",
                    {"device_id": dev_id, "raw": after.get("hold_start_temp_c"), "error": str(exc)},
                    level="warn",
                )
        after["hold_started_at"] = None
        after["hold_start_temp_c"] = None
        after["hold_until"] = None

    if mismatch_detected:
        cur_retry = max(0, _safe_int(after.get("retry_count"), 0))
        if cur_retry < max_retry:
            next_retry = cur_retry + 1
            target_turn_on = assumed_is_on
            target_fsm = "ACTIVE_HOLD_ON" if target_turn_on else "HOLD_OFF"
            reason = f"retry_{mismatch_reason_val}" if mismatch_reason_val else "retry_no_reaction"
            base_hold = (min_hold_min + startup_delay_min) if target_turn_on else min_hold_min
            backoff_min = _compute_retry_backoff_minutes(next_retry, base_minutes=base_hold, max_minutes=60)
            res = _send_and_commit(
                target_turn_on,
                target_fsm,
                reason,
                start_hold=True,
                hold_minutes_override=backoff_min,
                retry_count_override=next_retry,
                preserve_mismatch=True,
            )
            if res.get("ok") and next_retry >= 2:
                append_log(
                    uid,
                    "ic_retry_backoff_applied",
                    {
                        "device_id": dev_id,
                        "device_name": dev_name,
                        "source": "command_no_reaction",
                        "retry_count": next_retry,
                        "backoff_minutes": backoff_min,
                        "hold_until": after.get("hold_until"),
                    },
                    level="warn",
                )
            append_log(
                uid,
                "ic_command_retry",
                {
                    "device_id": dev_id,
                    "device_name": dev_name,
                    "season_mode": season_mode,
                    "assumed_is_on": assumed_is_on,
                    "t_eff": t_eff,
                    "retry_count": next_retry,
                    "max_retry_count": max_retry,
                    "reason": mismatch_reason_val,
                    "ok": res.get("ok"),
                },
                level="warn",
            )
            res["retry"] = True
            return res

    phase_start_dt = _parse_utc_dt(after.get("window_reset_at")) or _parse_utc_dt(dev.get("last_command_at"))
    phase_elapsed_min: float | None = None
    if phase_start_dt is not None:
        elapsed = (now_utc - phase_start_dt).total_seconds() / 60.0
        if elapsed >= 0.0:
            phase_elapsed_min = elapsed

    if t_eff is None:
        if assumed_is_on and max_on_min > 0 and phase_elapsed_min is not None and phase_elapsed_min >= max_on_min:
            res = _send_and_commit(False, "HOLD_OFF", "no_temp_max_on_off", start_hold=True)
            append_log(
                uid,
                "ic_no_temp_max_on_off",
                {
                    "device_id": dev_id,
                    "device_name": dev_name,
                    "season_mode": season_mode,
                    "phase_elapsed_min": round(phase_elapsed_min, 1),
                    "max_on_minutes": max_on_min,
                    "ok": res.get("ok"),
                },
                level="warn",
            )
            return res
        _commit_ctrl_if_needed()
        return {
            "action": "none",
            "ok": True,
            "assumed_is_on": assumed_is_on,
            "fsm_state": after["fsm_state"],
            "reason": "no_temp_reading",
            "t_eff": None,
        }

    # 5. Односторонний аварийный cut-off (прерывает даже активный hold_on; при assumed_is_on=False страхует после hold)
    if season_mode == "summer":
        cutoff_thr = round(target_temp - hyst - margin, 2)
        cutoff_hit = t_eff <= cutoff_thr
    else:
        cutoff_thr = round(target_temp + hyst + margin, 2)
        cutoff_hit = t_eff >= cutoff_thr

    if cutoff_hit and (assumed_is_on or (not hold_active)):
        cutoff_reason = "emergency_cutoff" if assumed_is_on else "emergency_cutoff_unconfirmed"
        res = _send_and_commit(False, "CUTOFF_HOLD_OFF", cutoff_reason, start_hold=True)
        append_log(
            uid,
            "ic_emergency_cutoff",
            {
                "device_id": dev_id,
                "device_name": dev_name,
                "season_mode": season_mode,
                "assumed_is_on": assumed_is_on,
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
        after["last_reason"] = "command_send_failed_backoff" if prev_reason == "command_send_failed_backoff" else "hold_active"
        _commit_ctrl_if_needed()
        return {
            "action": "none",
            "ok": True,
            "assumed_is_on": assumed_is_on,
            "fsm_state": after["fsm_state"],
            "reason": after["last_reason"],
            "t_eff": t_eff,
        }

    # 7. Сглаженный OLS-тренд (длительность фазы вычислена выше)

    low_thr = round(target_temp - hyst, 2)
    high_thr = round(target_temp + hyst, 2)

    slope_c_h: float | None = None
    r2_val: float | None = None
    n_pts = 0
    t_pred: float | None = None

    need_unconfirmed_check = (not assumed_is_on) and (
        (t_eff <= low_thr) if season_mode == "summer" else (t_eff >= high_thr)
    )
    if predictive_enabled or (assumed_is_on and plateau_check_min > 0) or need_unconfirmed_check:
        pts = load_recent_ic_temp_points(
            uid,
            dev_id,
            ols_window_min,
            min_ts=after.get("window_reset_at"),
            now_utc=now_utc,
            wait_timeout=1.5,
        )
        if not pts or (now_utc - pts[-1][0]).total_seconds() >= 5.0:
            pts.append((now_utc, t_eff))
        smoothed_pts = _smooth_temp_points(pts, smooth_points)
        slope_c_h, r2_val, n_pts = _compute_ols_trend(smoothed_pts, min_points=min_points)
        if slope_c_h is not None and math.isfinite(slope_c_h):
            t_pred = round(t_eff + slope_c_h * (look_ahead_min / 60.0), 2)
            after["last_slope_c_h"] = round(slope_c_h, 4)
            after["last_r2"] = round(r2_val, 4) if r2_val is not None else None
            after["last_predicted_temp_c"] = t_pred

    # 7a. Детектор теплового плато (защита от 100% ON при недостижимом пороге)
    if (
        assumed_is_on
        and plateau_check_min > 0
        and phase_elapsed_min is not None
        and phase_elapsed_min >= plateau_check_min
        and slope_c_h is not None
        and n_pts >= min_points
        and abs(slope_c_h) < plateau_slope_thr
    ):
        not_at_target = (t_eff > low_thr) if season_mode == "summer" else (t_eff < high_thr)
        if not_at_target:
            res = _send_and_commit(
                False,
                "HOLD_OFF",
                "thermal_plateau_off",
                start_hold=True,
                hold_minutes_override=plateau_rest_min,
            )
            append_log(
                uid,
                "ic_thermal_plateau_off",
                {
                    "device_id": dev_id,
                    "device_name": dev_name,
                    "season_mode": season_mode,
                    "t_eff": t_eff,
                    "slope_c_h": round(slope_c_h, 3),
                    "plateau_slope_c_h": plateau_slope_thr,
                    "phase_elapsed_min": round(phase_elapsed_min, 1),
                    "plateau_rest_minutes": plateau_rest_min,
                    "ok": res.get("ok"),
                },
                level="info",
            )
            return res

    # 7b. Ограничение максимальной длительности непрерывного цикла ON (только после входа в рабочий коридор)
    in_corridor = (t_eff >= low_thr) if season_mode != "summer" else (t_eff <= high_thr)
    if assumed_is_on and max_on_min > 0 and phase_elapsed_min is not None and phase_elapsed_min >= max_on_min and in_corridor:
        res = _send_and_commit(False, "HOLD_OFF", "max_on_cycle_off", start_hold=True)
        append_log(
            uid,
            "ic_max_on_off",
            {
                "device_id": dev_id,
                "device_name": dev_name,
                "season_mode": season_mode,
                "t_eff": t_eff,
                "phase_elapsed_min": round(phase_elapsed_min, 1),
                "max_on_minutes": max_on_min,
                "ok": res.get("ok"),
            },
            level="info",
        )
        return res

    # 7c. Штатный релейный контур (медиана ± hysteresis_c)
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

    # 7d. Упреждающее отключение по OLS-предиктору
    if (
        assumed_is_on
        and predictive_enabled
        and slope_c_h is not None
        and r2_val is not None
        and n_pts >= min_points
        and r2_val >= min_r2
        and t_pred is not None
    ):
        pred_hit = False
        pred_reason = ""
        if season_mode == "summer":
            if slope_c_h <= -min_slope_c_h and t_pred <= low_thr:
                pred_hit = True
                pred_reason = "predictive_summer_off"
        else:
            if slope_c_h >= min_slope_c_h and t_pred >= high_thr:
                pred_hit = True
                pred_reason = "predictive_winter_off"

        if pred_hit:
            res = _send_and_commit(False, "HOLD_OFF", pred_reason, start_hold=True)
            append_log(
                uid,
                "ic_predictive_decision",
                {
                    "device_id": dev_id,
                    "device_name": dev_name,
                    "action": "off",
                    "season_mode": season_mode,
                    "t_eff": t_eff,
                    "t_pred": t_pred,
                    "slope_c_h": round(slope_c_h, 3),
                    "r2": round(r2_val, 3),
                    "n_points": n_pts,
                    "look_ahead_minutes": look_ahead_min,
                    "ok": res.get("ok"),
                },
                level="info",
            )
            return res

    # 7e. Ограничение максимальной длительности простоя OFF (поддерживающий импульс)
    if (
        (not assumed_is_on)
        and max_off_min > 0
        and phase_elapsed_min is not None
        and phase_elapsed_min >= max_off_min
    ):
        need_keepalive = (t_eff > target_temp) if season_mode == "summer" else (t_eff < target_temp)
        if need_keepalive:
            res = _send_and_commit(True, "ACTIVE_HOLD_ON", "max_off_keepalive_on", start_hold=True)
            append_log(
                uid,
                "ic_max_off_on",
                {
                    "device_id": dev_id,
                    "device_name": dev_name,
                    "season_mode": season_mode,
                    "t_eff": t_eff,
                    "target_temp_c": target_temp,
                    "phase_elapsed_min": round(phase_elapsed_min, 1),
                    "max_off_minutes": max_off_min,
                    "ok": res.get("ok"),
                },
                level="info",
            )
            return res

    # 7f. Страховка при assumed_is_on == False: если температура за порогом и тренд подтверждает работу блока
    if (
        (not assumed_is_on)
        and (slope_c_h is not None)
        and (n_pts >= min_points)
    ):
        still_active_hit = False
        if season_mode == "summer":
            still_active_hit = t_eff <= low_thr and slope_c_h <= -min_slope_c_h
        else:
            still_active_hit = t_eff >= high_thr and slope_c_h >= min_slope_c_h

        if still_active_hit:
            res = _send_and_commit(False, "HOLD_OFF", "unconfirmed_still_active_off", start_hold=True)
            append_log(
                uid,
                "ic_unconfirmed_forced_off",
                {
                    "device_id": dev_id,
                    "device_name": dev_name,
                    "season_mode": season_mode,
                    "t_eff": t_eff,
                    "slope_c_h": round(slope_c_h, 3),
                    "n_points": n_pts,
                    "ok": res.get("ok"),
                },
                level="warn",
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
# BUILD_END: bld-20261214T0735Z-cef1c97a | src/automation.py | log warn on hold_start_temp_c parse failure instead of silent pass
