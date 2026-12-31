# FILE_BUILD: bld-20261231T1030Z-4d8e2b1f | smart_ic_local_bridge/src/validator.py
import json
import math
from typing import Any

from config import CRON_INTERVAL_SEC, HYSTERESIS_MAX_C, HYSTERESIS_MIN_C
from ha_client import DeviceGateway, pronto_to_tuya_b64
from local_storage import StateStore, default_ic_regulation_rule
from utils import parse_hhmm_tuple, safe_float, safe_int


def validate_room_settings(
    store: StateStore,
    gateway: DeviceGateway | None,
    device_id: str,
) -> dict[str, Any]:
    """Non-blocking diagnostic validator for a Smart-IC room configuration."""
    errors: list[str] = []
    warnings: list[str] = []
    info: list[str] = []

    dev = store.get_device_state(device_id)
    if not dev:
        return {"ok": False, "errors": [f"Комната '{device_id}' не найдена в базе данных."], "warnings": [], "info": []}

    rule = store.get_regulation_rule(device_id) or default_ic_regulation_rule(device_id, str(dev.get("device_name") or device_id))
    try:
        em = json.loads(dev.get("entity_mapping_json") or "{}")
    except (json.JSONDecodeError, TypeError):
        em = {}
    if not isinstance(em, dict):
        em = {}

    rem_eid = str(em.get("remote_entity") or "").strip()
    temp_eid = str(em.get("temperature_sensor") or "").strip()
    hum_eid = str(em.get("humidity_sensor") or "").strip()
    if not rem_eid:
        errors.append("Не привязана сущность ИК-пульта (remote.*).")
    elif not rem_eid.startswith("remote."):
        errors.append(f"Сущность пульта «{rem_eid}» не поддерживается: выберите remote.*.")
    elif not rem_eid.startswith("remote."):
        errors.append(f"Сущность пульта «{rem_eid}» не поддерживается: выберите remote.*.")
    if not temp_eid:
        errors.append("Не привязан датчик температуры (sensor.*_temperature).")

    if gateway is not None and (rem_eid or temp_eid or hum_eid):
        for label, eid, unit in (
            ("ИК-пульт", rem_eid, ""),
            ("Датчик температуры", temp_eid, " °C"),
            ("Датчик влажности", hum_eid, " %"),
        ):
            if not eid:
                continue
            st = gateway.get_state(eid)
            is_rem = label == "ИК-пульт"
            if not isinstance(st, dict):
                (errors if is_rem else warnings).append(f"{label} ({eid}) не найден в Home Assistant.")
            else:
                state_val = str(st.get("state") or "").strip()
                if state_val.lower() in ("", "unavailable", "unknown"):
                    (errors if is_rem else warnings).append(f"{label} ({eid}) сейчас в статусе '{state_val or 'empty'}'.")
                else:
                    info.append(f"{label} ({eid}) доступен ({state_val}{unit}).")

    try:
        cmd_modes = json.loads(dev.get("ir_cmd_modes_json") or "{}")
    except (json.JSONDecodeError, TypeError):
        cmd_modes = {}
    if not isinstance(cmd_modes, dict):
        cmd_modes = {}
    ir_dev_name = str(dev.get("ir_device_name") or "").strip()
    need_alias = False
    for cmd_key, p_field, b_field in (
        ("on_winter", "ir_pronto_winter", "ir_b64_winter"),
        ("on_summer", "ir_pronto_summer", "ir_b64_summer"),
        ("off", "ir_pronto_off", "ir_b64_off"),
    ):
        p_val = str(dev.get(p_field) or "").strip()
        b_val = str(dev.get(b_field) or "").strip()
        btn_mode = str(cmd_modes.get(cmd_key) or "").strip().lower()
        if not btn_mode:
            btn_mode = "manual" if (p_val or b_val) else "existing"
        if btn_mode in ("existing", "learn"):
            need_alias = True
        else:
            if p_val:
                try:
                    pronto_to_tuya_b64(p_val)
                except ValueError as exc:
                    errors.append(f"Некорректный Pronto Hex для '{cmd_key}': {exc}.")
            elif b_val:
                if not b_val.startswith("b64:") and len(b_val) < 8:
                    warnings.append(f"Короткий или нестандартный b64-код для '{cmd_key}'.")
            else:
                warnings.append(f"Для кнопки '{cmd_key}' выбран ручной режим, но не заданы ни Pronto, ни b64.")
    if need_alias and not ir_dev_name:
        errors.append("Не указан алиас кондиционера (ir_device_name) для обученных ИК-команд.")

    ws = parse_hhmm_tuple(rule.get("window_start"))
    we = parse_hhmm_tuple(rule.get("window_end"))
    if bool(rule.get("manual_run", False)):
        if we is None:
            errors.append("Некорректный формат времени окончания окна (ожидается HH:MM).")
        else:
            info.append(f"Режим ручного запуска цикла: автостарт отключён, выключение в {rule.get('window_end')}.")
    elif ws is None or we is None:
        errors.append("Некорректный формат окна времени (ожидается HH:MM).")
    elif ws == we:
        info.append("Окно времени задано как 24/7 (начало совпадает с концом).")

    if bool(dev.get("vacation_mode", False)):
        warnings.append("Включён режим 'Отпуск' — автоматическое включение заблокировано.")
    if not bool(rule.get("auto_enabled", True)):
        warnings.append("Авторегулирование отключено (auto_enabled=false).")

    cron_min = max(0.5, CRON_INTERVAL_SEC / 60.0)
    ols_win = safe_int(rule.get("ols_window_minutes"), 30)
    min_pts = safe_int(rule.get("min_points"), 5)
    max_possible_pts = int(ols_win / cron_min) + 1
    if min_pts > max_possible_pts:
        warnings.append(
            f"OLS-предиктор не сможет набрать min_points={min_pts} за {ols_win} мин при шаге {cron_min:.1f} мин (максимум ~{max_possible_pts} точек)."
        )

    min_r2 = safe_float(rule.get("min_r2"), 0.55)
    if min_r2 < 0.2 or min_r2 > 0.95:
        warnings.append(f"Порог достоверности R²={min_r2} выходит за типичный диапазон 0.20–0.95.")

    hyst = safe_float(rule.get("hysteresis_c"), 1.0)
    if hyst < HYSTERESIS_MIN_C or hyst > HYSTERESIS_MAX_C:
        warnings.append(f"Гистерезис {hyst} °C вне рекомендуемого диапазона {HYSTERESIS_MIN_C}–{HYSTERESIS_MAX_C} °C.")

    margin = safe_float(rule.get("overshoot_margin_c"), 2.0)
    if margin < 0.5:
        warnings.append(f"Запас аварийного отключения overshoot_margin_c={margin} °C слишком мал — возможны ложные cut-off.")

    min_hold = safe_int(rule.get("min_hold_minutes"), 15)
    startup_delay = safe_int(rule.get("startup_delay_minutes"), 5)
    plateau_check = safe_int(rule.get("plateau_check_minutes"), 45)
    plateau_rest = safe_int(rule.get("plateau_rest_minutes"), 35)
    max_on = safe_int(rule.get("max_on_minutes"), 90)
    if plateau_rest < min_hold:
        warnings.append(f"plateau_rest_minutes ({plateau_rest}) меньше min_hold_minutes ({min_hold}).")
    if max_on > 0 and max_on <= (min_hold + startup_delay):
        warnings.append(f"max_on_minutes ({max_on}) не превышает время пускового удержания ({min_hold + startup_delay} мин).")
    if max_on > 0 and plateau_check > 0 and max_on < plateau_check:
        warnings.append(f"max_on_minutes ({max_on}) меньше plateau_check_minutes ({plateau_check}) — детектор плато не успеет сработать.")

    min_delta = safe_float(rule.get("gradient_check_min_delta_c"), 0.1)
    if not math.isfinite(min_delta) or min_delta <= 0.0:
        warnings.append("gradient_check_min_delta_c <= 0: контроль реакции dT/dt фактически отключён.")

    return {
        "ok": len(errors) == 0,
        "device_id": device_id,
        "errors": errors,
        "warnings": warnings,
        "info": info,
    }


def validate_remote_object(
    gateway: DeviceGateway | None,
    remote_data: dict[str, Any],
) -> dict[str, Any]:
    """Diagnostic validator for a standalone Remote + sensors object."""
    errors: list[str] = []
    warnings: list[str] = []
    info: list[str] = []

    rem_alias = str(remote_data.get("remote_alias") or "").strip()
    rem_eid = str(remote_data.get("remote_entity") or "").strip()
    temp_eid = str(remote_data.get("temperature_sensor") or "").strip()
    hum_eid = str(remote_data.get("humidity_sensor") or "").strip()

    if not rem_alias:
        errors.append("Не указан алиас пульта.")
    if not rem_eid:
        errors.append("Не привязана сущность ИК-пульта (remote.*).")
    elif not rem_eid.startswith("remote."):
        errors.append(f"Сущность пульта «{rem_eid}» не поддерживается: выберите remote.*.")
    if not temp_eid:
        errors.append("Не привязан датчик температуры (sensor.*_temperature).")

    if gateway is not None:
        for label, eid, unit in (
            ("ИК-пульт", rem_eid, ""),
            ("Датчик температуры", temp_eid, " °C"),
            ("Датчик влажности", hum_eid, " %"),
        ):
            if not eid:
                continue
            st = gateway.get_state(eid)
            is_rem = label == "ИК-пульт"
            if not isinstance(st, dict):
                (errors if is_rem else warnings).append(f"{label} ({eid}) не найден в Home Assistant.")
            else:
                state_val = str(st.get("state") or "").strip()
                if state_val.lower() in ("", "unavailable", "unknown"):
                    (errors if is_rem else warnings).append(f"{label} ({eid}) сейчас в статусе '{state_val or 'empty'}'.")
                else:
                    info.append(f"{label} ({eid}) доступен ({state_val}{unit}).")

    return {
        "ok": len(errors) == 0,
        "remote_alias": rem_alias,
        "errors": errors,
        "warnings": warnings,
        "info": info,
    }
# BUILD_END: bld-20261231T1030Z-4d8e2b1f | smart_ic_local_bridge/src/validator.py | validate window_end for manual_run
