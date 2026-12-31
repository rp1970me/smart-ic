# FILE_BUILD: bld-20261231T1030Z-4d8e2b1f | smart_ic_local_bridge/src/storage_helpers.py
import json
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from config import DEFAULT_TARGET_TEMP_C
from utils import (
    normalize_hhmm,
    normalize_target_temp,
    parse_hhmm_tuple,
    parse_temp_offset,
    parse_utc_dt,
    safe_float,
    safe_int,
)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _utc_iso(dt: datetime | None = None) -> str:
    d = dt or _utc_now()
    return d.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def default_ic_regulation_rule(device_id: str, device_name: str = "") -> dict[str, Any]:
    return {
        "device_id": str(device_id or "").strip(),
        "device_name": str(device_name or device_id or "").strip(),
        "profile_id": "custom",
        "auto_enabled": True,
        "predictive_enabled": True,
        "hysteresis_c": 1.0,
        "overshoot_margin_c": 2.0,
        "temp_offset_c": 0.0,
        "window_start": "22:00",
        "window_end": "10:00",
        "manual_run": False,
        "min_hold_minutes": 15,
        "startup_delay_minutes": 5,
        "max_on_minutes": 90,
        "max_off_minutes": 0,
        "plateau_check_minutes": 45,
        "plateau_slope_c_h": 0.08,
        "plateau_rest_minutes": 35,
        "ols_window_minutes": 30,
        "look_ahead_minutes": 15,
        "min_r2": 0.55,
        "min_slope_c_h": 0.15,
        "min_points": 5,
        "smooth_points": 3,
        "gradient_check_min_delta_c": 0.1,
        "max_retry_count": 3,
    }


def resolve_seasonal_temp_offset(rule: dict[str, Any] | None, season_mode: str = "winter") -> float:
    r = rule if isinstance(rule, dict) else {}
    return parse_temp_offset(r.get("temp_offset_c"), 0.0)


def compute_window_status(
    rule: dict[str, Any] | None,
    now_local: datetime,
    ctrl: dict[str, Any] | None = None,
    now_utc: datetime | None = None,
) -> tuple[bool, bool]:
    """Returns (in_window, clear_override)."""
    r = rule if isinstance(rule, dict) else {}
    c = ctrl if isinstance(ctrl, dict) else {}
    utc_ref = now_utc or now_local.astimezone(timezone.utc)

    ov_mode = str(c.get("window_override_mode") or "").strip().lower()
    ov_until = parse_utc_dt(c.get("window_override_until"))
    if ov_mode in ("force_in", "force_out"):
        if ov_until is None or utc_ref < ov_until:
            return (ov_mode == "force_in"), False
        clear_ov = True
    else:
        clear_ov = False

    if bool(r.get("manual_run", False)):
        return False, clear_ov

    ws = parse_hhmm_tuple(r.get("window_start"))
    we = parse_hhmm_tuple(r.get("window_end"))
    if ws is None or we is None:
        return True, clear_ov
    start_min = ws[0] * 60 + ws[1]
    end_min = we[0] * 60 + we[1]
    if start_min == end_min:
        return True, clear_ov
    now_min = now_local.hour * 60 + now_local.minute
    if start_min < end_min:
        return (start_min <= now_min < end_min), clear_ov
    return (now_min >= start_min or now_min < end_min), clear_ov


def compute_next_window_boundary_utc(
    now_local: datetime,
    window_start: str,
    window_end: str,
    target_boundary: str,
    *,
    manual_run: bool = False,
) -> datetime | None:
    end_hm = parse_hhmm_tuple(window_end)
    if manual_run:
        if target_boundary != "end" or end_hm is None:
            return None
        hm = end_hm
    else:
        start_hm = parse_hhmm_tuple(window_start)
        if start_hm is None or end_hm is None or start_hm == end_hm:
            return None
        hm = end_hm if target_boundary == "end" else start_hm
    cand = now_local.replace(hour=hm[0], minute=hm[1], second=0, microsecond=0)
    if cand <= now_local:
        cand = cand + timedelta(days=1)
    return cand.astimezone(timezone.utc)


def resolve_effective_window(
    now_local: datetime,
    window_start: str,
    window_end: str,
    ctrl_state: dict[str, Any] | None = None,
    now_utc: datetime | None = None,
    *,
    manual_run: bool = False,
) -> dict[str, Any]:
    utc_ref = now_utc or now_local.astimezone(timezone.utc)
    start_hm = parse_hhmm_tuple(window_start)
    end_hm = parse_hhmm_tuple(window_end)
    has_window = (end_hm is not None) if manual_run else (start_hm is not None and end_hm is not None and start_hm != end_hm)
    base_in, _ = compute_window_status(
        {"window_start": window_start, "window_end": window_end, "manual_run": manual_run},
        now_local,
        ctrl=None,
        now_utc=utc_ref,
    )
    st = ctrl_state if isinstance(ctrl_state, dict) else {}
    mode = str(st.get("window_override_mode") or "").strip().lower()
    until_dt = parse_utc_dt(st.get("window_override_until"))
    override_active = False
    eff_in = base_in
    valid_modes = ("force_in",) if manual_run else ("force_in", "force_out")
    if has_window and mode in valid_modes and (until_dt is None or utc_ref < until_dt):
        override_active = True
        eff_in = mode == "force_in"
    return {
        "in_window": eff_in,
        "base_in_window": base_in,
        "has_window": has_window,
        "override_mode": mode if override_active else "",
        "override_until": _utc_iso(until_dt) if (override_active and until_dt is not None) else None,
        "override_active": override_active,
    }


def _parse_json_dict(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return dict(raw)
    if isinstance(raw, str) and raw.strip():
        try:
            obj = json.loads(raw)
            if isinstance(obj, dict):
                return obj
        except (json.JSONDecodeError, TypeError, ValueError):
            pass
    return {}


def device_row_to_ui_dict(row: dict[str, Any]) -> dict[str, Any]:
    d = dict(row or {})
    d["entity_mapping"] = _parse_json_dict(d.get("entity_mapping_json"))
    d["ir_tested"] = _parse_json_dict(d.get("ir_tested_json"))
    raw_modes = _parse_json_dict(d.get("ir_cmd_modes_json"))
    cmd_modes: dict[str, str] = {}
    for cmd_k, pf, bf in (
        ("on_winter", "ir_pronto_winter", "ir_b64_winter"),
        ("on_summer", "ir_pronto_summer", "ir_b64_summer"),
        ("off", "ir_pronto_off", "ir_b64_off"),
    ):
        m = str(raw_modes.get(cmd_k) or "").strip().lower()
        if m in ("existing", "learn", "manual"):
            cmd_modes[cmd_k] = m
        elif str(d.get(pf) or "").strip() or str(d.get(bf) or "").strip():
            cmd_modes[cmd_k] = "manual"
        else:
            cmd_modes[cmd_k] = "existing"
    d["ir_cmd_modes"] = cmd_modes
    d["assumed_is_on"] = bool(d.get("assumed_is_on", False))
    d["vacation_mode"] = bool(d.get("vacation_mode", False))
    d["target_temp_c"] = normalize_target_temp(d.get("target_temp_c"), DEFAULT_TARGET_TEMP_C)
    temp = d.get("temperature_c")
    d["temperature_c"] = round(float(temp), 2) if temp is not None and math.isfinite(float(temp)) else None
    hum = d.get("humidity_pct")
    d["humidity_pct"] = round(float(hum), 1) if hum is not None and math.isfinite(float(hum)) else None
    return d


def _parse_ndjson_or_json_rows(raw_text: str) -> list[dict[str, Any]]:
    text = str(raw_text or "").strip()
    if not text:
        return []
    if text.startswith("["):
        try:
            arr = json.loads(text)
            if isinstance(arr, list):
                return [x for x in arr if isinstance(x, dict)]
        except json.JSONDecodeError:
            pass
    rows: list[dict[str, Any]] = []
    for line in text.splitlines():
        s = line.strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
            if isinstance(obj, dict):
                if isinstance(obj.get("rows"), list):
                    rows.extend([x for x in obj["rows"] if isinstance(x, dict)])
                else:
                    rows.append(obj)
        except json.JSONDecodeError:
            continue
    return rows


def _opt_double(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        num = float(val)
        return num if math.isfinite(num) else None
    except (TypeError, ValueError):
        return None


def diff_rule_from_profile(
    dev: dict[str, Any] | None,
    rule: dict[str, Any] | None,
    prof: dict[str, Any] | None,
) -> list[dict[str, str]]:
    if not isinstance(prof, dict) or not prof:
        return []
    d = dev if isinstance(dev, dict) else {}
    r = rule if isinstance(rule, dict) else {}
    diffs: list[dict[str, str]] = []
    labels = {
        "target_temp_c": "Целевая T (°C)",
        "season_mode": "Сезонный режим",
        "auto_enabled": "Автоматика",
        "predictive_enabled": "OLS-предиктор",
        "window_start": "Начало окна",
        "window_end": "Конец окна",
        "manual_run": "Ручной запуск цикла",
        "hysteresis_c": "Гистерезис (°C)",
        "overshoot_margin_c": "Запас cut-off (°C)",
        "temp_offset_c": "Калибровка датчика (°C)",
        "plateau_slope_c_h": "Порог плато (°C/ч)",
        "min_r2": "Мин. R²",
        "min_slope_c_h": "Мин. скорость (°C/ч)",
        "gradient_check_min_delta_c": "Мин. сдвиг T (°C)",
        "min_hold_minutes": "Мин. удержание (мин)",
        "startup_delay_minutes": "Задержка старта (мин)",
        "max_on_minutes": "Макс. ON (мин)",
        "max_off_minutes": "Макс. OFF (мин)",
        "plateau_check_minutes": "Проверка плато (мин)",
        "plateau_rest_minutes": "Пауза плато (мин)",
        "ols_window_minutes": "Окно OLS (мин)",
        "look_ahead_minutes": "Горизонт (мин)",
        "min_points": "Мин. точек",
        "smooth_points": "Сглаживание",
        "max_retry_count": "Макс. повторов",
    }

    p_target = _opt_double(prof.get("target_temp_c"))
    if p_target is not None:
        d_target = _opt_double(d.get("target_temp_c"))
        if d_target is None or abs(d_target - p_target) > 1e-3:
            diffs.append({
                "field": "target_temp_c",
                "label": labels["target_temp_c"],
                "old": f"{p_target:g}",
                "new": f"{d_target:g}" if d_target is not None else "—",
            })

    p_season = str(prof.get("season_mode") or "").strip().lower()
    if p_season in ("winter", "summer"):
        d_season_raw = str(d.get("season_mode") or "winter").strip().lower()
        d_season = "summer" if d_season_raw in ("summer", "cool") else "winter"
        if d_season != p_season:
            diffs.append({"field": "season_mode", "label": labels["season_mode"], "old": p_season, "new": d_season})

    for k in ("auto_enabled", "predictive_enabled"):
        if prof.get(k) is not None and bool(r.get(k, True)) != bool(prof[k]):
            diffs.append({
                "field": k,
                "label": labels.get(k, k),
                "old": "вкл" if bool(prof[k]) else "выкл",
                "new": "вкл" if bool(r.get(k, True)) else "выкл",
            })

    if bool(r.get("manual_run", False)) != bool(prof.get("manual_run", False)):
        diffs.append({
            "field": "manual_run",
            "label": labels["manual_run"],
            "old": "вкл" if bool(prof.get("manual_run", False)) else "выкл",
            "new": "вкл" if bool(r.get("manual_run", False)) else "выкл",
        })

    for k in ("window_start", "window_end"):
        if prof.get(k) is not None:
            pv_s = normalize_hhmm(prof.get(k))
            rv_s = normalize_hhmm(r.get(k))
            if rv_s != pv_s:
                diffs.append({"field": k, "label": labels.get(k, k), "old": pv_s or "—", "new": rv_s or "—"})

    float_fields = (
        "hysteresis_c", "overshoot_margin_c", "temp_offset_c",
        "plateau_slope_c_h", "min_r2", "min_slope_c_h", "gradient_check_min_delta_c",
    )
    for k in float_fields:
        pv = _opt_double(prof.get(k))
        if pv is not None:
            rv = _opt_double(r.get(k))
            if rv is None or abs(rv - pv) > 1e-3:
                diffs.append({
                    "field": k,
                    "label": labels.get(k, k),
                    "old": f"{pv:g}",
                    "new": f"{rv:g}" if rv is not None else "—",
                })

    int_fields = (
        "min_hold_minutes", "startup_delay_minutes", "max_on_minutes", "max_off_minutes",
        "plateau_check_minutes", "plateau_rest_minutes", "ols_window_minutes",
        "look_ahead_minutes", "min_points", "smooth_points", "max_retry_count",
    )
    for k in int_fields:
        if prof.get(k) is not None:
            p_raw = prof[k]
            r_raw = r.get(k)
            try:
                p_i = int(p_raw)
                r_i = int(r_raw) if r_raw is not None else None
                if r_i != p_i:
                    diffs.append({"field": k, "label": labels.get(k, k), "old": str(p_i), "new": str(r_i) if r_i is not None else "—"})
            except (TypeError, ValueError):
                diffs.append({"field": k, "label": labels.get(k, k), "old": str(p_raw), "new": str(r_raw)})

    return diffs


def is_rule_matching_profile(
    dev: dict[str, Any] | None,
    rule: dict[str, Any] | None,
    prof: dict[str, Any] | None,
) -> bool:
    if not isinstance(prof, dict) or not prof:
        return False
    return len(diff_rule_from_profile(dev, rule, prof)) == 0


def build_ic_profile_description(params: dict[str, Any]) -> str:
    p = params if isinstance(params, dict) else {}
    target_t = safe_float(p.get("target_temp_c"), 24.0)
    ws = normalize_hhmm(p.get("window_start")) or "00:00"
    we = normalize_hhmm(p.get("window_end")) or "00:00"
    win_str = f"вручную до {we}" if bool(p.get("manual_run", False)) else f"{ws}–{we}"
    auto_s = "да" if bool(p.get("auto_enabled", True)) else "нет"
    ols_s = "да" if bool(p.get("predictive_enabled", True)) else "нет"
    hyst = safe_float(p.get("hysteresis_c"), 1.0)
    margin = safe_float(p.get("overshoot_margin_c"), 2.0)
    season_raw = str(p.get("season_mode") or "winter").strip().lower()
    season_lbl = "Лето" if season_raw in ("summer", "cool") else "Зима"
    off_b = parse_temp_offset(p.get("temp_offset_c"), 0.0)
    hold_m = safe_int(p.get("min_hold_minutes"), 15)
    start_m = safe_int(p.get("startup_delay_minutes"), 5)
    max_on = safe_int(p.get("max_on_minutes"), 90)
    max_off = safe_int(p.get("max_off_minutes"), 0)
    pl_chk = safe_int(p.get("plateau_check_minutes"), 50)
    pl_slp = safe_float(p.get("plateau_slope_c_h"), 0.08)
    pl_rst = safe_int(p.get("plateau_rest_minutes"), 35)
    ols_win = safe_int(p.get("ols_window_minutes"), 30)
    look_m = safe_int(p.get("look_ahead_minutes"), 15)
    min_r2 = safe_float(p.get("min_r2"), 0.6)
    min_slp = safe_float(p.get("min_slope_c_h"), 0.2)
    min_pts = safe_int(p.get("min_points"), 5)
    sm_pts = safe_int(p.get("smooth_points"), 3)
    grad_d = safe_float(p.get("gradient_check_min_delta_c"), 0.1)
    max_ret = safe_int(p.get("max_retry_count"), 3)
    desc = (
        f"Таргет: {target_t:.1f}°C | Окно: {win_str} | Авто: {auto_s}, OLS: {ols_s} | "
        f"Гистерезис: {hyst:.1f}°C, cut-off: +{margin:.1f}°C | "
        f"Калибровка ({season_lbl.lower()}): {off_b:+.1f}°C | "
        f"Удержание: {hold_m}м, задержка старта: {start_m}м, max ON/OFF: {max_on}/{max_off}м | "
        f"Плато: проверка {pl_chk}м, порог {pl_slp:.2f}°C/ч, отдых {pl_rst}м | "
        f"OLS: окно {ols_win}м, горизонт {look_m}м, R²>={min_r2:.2f}, slope>={min_slp:.2f}°C/ч, "
        f"min_pts={min_pts}, smooth={sm_pts} | Градиент: {grad_d:.1f}°C, retry={max_ret}"
    )
    return desc[:400]


def load_builtin_ir_presets() -> dict[str, dict[str, Any]]:
    base_dir = Path(__file__).resolve().parent.parent / "ir_presets"
    if not base_dir.is_dir():
        return {}
    out: dict[str, dict[str, Any]] = {}
    for p in sorted(base_dir.glob("*.json")):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("profiles"), dict):
                for prof_id, prof_obj in data["profiles"].items():
                    if isinstance(prof_obj, dict):
                        out[f"{p.stem}:{prof_id}"] = {
                            "file": p.name,
                            "profile_id": prof_id,
                            "label": str(prof_obj.get("label") or prof_id),
                            "commands": prof_obj.get("commands") or {},
                        }
        except (OSError, json.JSONDecodeError, TypeError, ValueError):
            continue
    return out
# BUILD_END: bld-20261231T1030Z-4d8e2b1f | smart_ic_local_bridge/src/storage_helpers.py | support manual_run in window logic, diffs, and profile descriptions
