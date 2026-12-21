# FILE_BUILD: bld-20261221T0800Z-7a4e9c12 | smart_ic_local_bridge/src/web_ui.py
import json
import urllib.parse
from typing import Any

from automation import apply_manual_command
from config import SUPPORTED_TIMEZONES
from ha_client import DeviceGateway, resolve_ir_b64
from local_auth import (
    build_auth_cookie_header,
    create_session_token,
    is_request_authenticated,
    render_pin_login_page,
    verify_pin,
)
from local_storage import StateStore, default_ic_regulation_rule
from settings_ui import render_settings_page
from utils import extract_ingress_path, normalize_hhmm, safe_float, safe_int
from validator import validate_room_settings


def _html_response(body: str, status_code: int = 200, headers: dict[str, str] | None = None) -> dict[str, Any]:
    hdrs = {"Content-Type": "text/html; charset=utf-8"}
    if headers:
        hdrs.update(headers)
    return {"statusCode": status_code, "headers": hdrs, "body": body}


def _redirect_response(location: str, extra_headers: dict[str, str] | None = None) -> dict[str, Any]:
    hdrs = {"Location": location, "Content-Type": "text/plain; charset=utf-8"}
    if extra_headers:
        hdrs.update(extra_headers)
    return {"statusCode": 302, "headers": hdrs, "body": ""}


def _parse_form(body_text: str) -> dict[str, str]:
    raw = urllib.parse.parse_qs(str(body_text or ""), keep_blank_values=True)
    return {k: v[0] if v else "" for k, v in raw.items()}


def handle_settings_get(
    store: StateStore,
    gateway: DeviceGateway,
    query_params: dict[str, str] | None = None,
    headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    q = query_params or {}
    hdrs = headers or {}
    base_path = extract_ingress_path(hdrs)
    tab = str(q.get("tab") or "control").strip()
    dev_id = str(q.get("device_id") or "").strip()

    if not is_request_authenticated(hdrs):
        return _html_response(render_pin_login_page(next_url=f"/settings?tab={tab}", base_path=base_path))

    cat = None
    if tab == "settings":
        try:
            cat = gateway.list_available_devices()
        except Exception:
            cat = {"ir_remotes": [], "climate_sensors": []}

    page = render_settings_page(
        store,
        tab=tab,
        selected_device_id=dev_id,
        ha_catalog=cat,
        flash_msg=str(q.get("msg") or ""),
        flash_level=str(q.get("lvl") or "ok"),
        base_path=base_path,
    )
    return _html_response(page)


def handle_settings_post(
    store: StateStore,
    gateway: DeviceGateway,
    body_text: str,
    query_params: dict[str, str] | None = None,
    headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    q = query_params or {}
    hdrs = headers or {}
    base_path = extract_ingress_path(hdrs)
    form = _parse_form(body_text)
    action = str(form.get("action") or "").strip()

    if action == "pin_login":
        pin = form.get("pin", "")
        next_url = form.get("next") or "/settings"
        if not verify_pin(pin):
            return _html_response(
                render_pin_login_page(error_msg="Неверный PIN-код", next_url=next_url, base_path=base_path),
                status_code=401,
            )
        token = create_session_token()
        return _redirect_response(f"{base_path}{next_url}", {"Set-Cookie": build_auth_cookie_header(token)})

    if not is_request_authenticated(hdrs):
        return _html_response(render_pin_login_page(base_path=base_path), status_code=401)

    tab = str(q.get("tab") or "settings").strip()
    dev_id = str(form.get("device_id") or q.get("device_id") or "").strip()
    msg = ""
    lvl = "ok"
    val_res = None

    if action == "manual_control":
        power_cmd = str(form.get("power_cmd") or "save")
        turn_on = True if power_cmd == "on" else (False if power_cmd == "off" else None)
        res = apply_manual_command(
            store,
            gateway,
            dev_id,
            turn_on=turn_on,
            season_mode=form.get("season_mode"),
            target_temp_c=safe_float(form.get("target_temp_c"), 24.0),
            vacation_mode=(form.get("vacation_mode") == "1"),
        )
        if res.get("ok"):
            msg = "Команда выполнена." if turn_on is not None else "Уставка сохранена."
        else:
            msg = f"Ошибка: {res.get('error') or 'не удалось выполнить команду'}"
            lvl = "err"
        tab = "control"

    elif action == "save_rule":
        existing = store.get_regulation_rule(dev_id) or default_ic_regulation_rule(dev_id)
        updated = {
            **existing,
            "device_id": dev_id,
            "profile_id": form.get("profile_id") or "custom",
            "auto_enabled": (form.get("auto_enabled") == "1"),
            "predictive_enabled": (form.get("predictive_enabled") == "1"),
            "hysteresis_c": safe_float(form.get("hysteresis_c"), 1.0),
            "overshoot_margin_c": safe_float(form.get("overshoot_margin_c"), 2.0),
            "temp_offset_winter_c": safe_float(form.get("temp_offset_winter_c"), 0.0),
            "temp_offset_summer_c": safe_float(form.get("temp_offset_summer_c"), 0.0),
            "window_start": normalize_hhmm(form.get("window_start")) or "22:00",
            "window_end": normalize_hhmm(form.get("window_end")) or "10:00",
            "min_hold_minutes": safe_int(form.get("min_hold_minutes"), 15),
            "startup_delay_minutes": safe_int(form.get("startup_delay_minutes"), 5),
            "max_on_minutes": safe_int(form.get("max_on_minutes"), 90),
            "max_off_minutes": safe_int(form.get("max_off_minutes"), 0),
            "plateau_check_minutes": safe_int(form.get("plateau_check_minutes"), 45),
            "plateau_slope_c_h": safe_float(form.get("plateau_slope_c_h"), 0.08),
            "plateau_rest_minutes": safe_int(form.get("plateau_rest_minutes"), 35),
            "ols_window_minutes": safe_int(form.get("ols_window_minutes"), 30),
            "look_ahead_minutes": safe_int(form.get("look_ahead_minutes"), 15),
            "min_r2": safe_float(form.get("min_r2"), 0.55),
            "min_slope_c_h": safe_float(form.get("min_slope_c_h"), 0.15),
            "min_points": safe_int(form.get("min_points"), 5),
            "smooth_points": safe_int(form.get("smooth_points"), 3),
            "gradient_check_min_delta_c": safe_float(form.get("gradient_check_min_delta_c"), 0.1),
            "max_retry_count": safe_int(form.get("max_retry_count"), 3),
        }
        store.upsert_regulation_rule(updated)
        msg = "Параметры регулирования сохранены."
        tab = "params"

    elif action == "save_profile":
        pid = str(form.get("profile_id") or "").strip()
        pname = str(form.get("profile_name") or pid).strip()
        try:
            params = json.loads(form.get("params_json") or "{}")
            if not isinstance(params, dict):
                raise ValueError("JSON должен быть объектом")
            store.upsert_room_profile(pid, pname, params)
            msg = f"Профиль '{pname}' сохранён."
        except (json.JSONDecodeError, ValueError) as exc:
            msg = f"Ошибка JSON профиля: {exc}"
            lvl = "err"
        tab = "profiles"

    elif action == "add_room":
        rem_ha = str(form.get("remote_ha_device_id") or "").strip()
        sens_ha = str(form.get("sensor_ha_device_id") or "").strip()
        em = {}
        if rem_ha or sens_ha:
            try:
                em = gateway.resolve_pair_entities(rem_ha, sens_ha)
            except Exception:
                em = {}
        store.upsert_device(
            {
                "device_id": dev_id,
                "device_name": str(form.get("device_name") or dev_id).strip(),
                "remote_ha_device_id": rem_ha,
                "sensor_ha_device_id": sens_ha,
                "entity_mapping": em,
            }
        )
        if not store.get_regulation_rule(dev_id):
            store.upsert_regulation_rule(default_ic_regulation_rule(dev_id, str(form.get("device_name") or dev_id)))
        msg = f"Комната '{dev_id}' добавлена."

    elif action == "save_room":
        store.upsert_device(
            {
                "device_id": dev_id,
                "device_name": str(form.get("device_name") or dev_id).strip(),
                "ir_device_name": str(form.get("ir_device_name") or "").strip(),
                "ir_mode": str(form.get("ir_mode") or "learn").strip(),
                "entity_mapping": {
                    "remote_entity": str(form.get("remote_entity") or "").strip(),
                    "temperature_sensor": str(form.get("temperature_sensor") or "").strip(),
                    "humidity_sensor": str(form.get("humidity_sensor") or "").strip(),
                },
                "ir_pronto_winter": str(form.get("ir_pronto_winter") or "").strip(),
                "ir_pronto_summer": str(form.get("ir_pronto_summer") or "").strip(),
                "ir_pronto_off": str(form.get("ir_pronto_off") or "").strip(),
                "ir_b64_winter": str(form.get("ir_b64_winter") or "").strip(),
                "ir_b64_summer": str(form.get("ir_b64_summer") or "").strip(),
                "ir_b64_off": str(form.get("ir_b64_off") or "").strip(),
            }
        )
        msg = "Настройки комнаты сохранены."

    elif action == "ir_action":
        dev = store.get_device_state(dev_id) or {}
        try:
            em = json.loads(dev.get("entity_mapping_json") or "{}")
        except Exception:
            em = {}
        rem_eid = str(em.get("remote_entity") or "").strip()
        ir_dev = str(dev.get("ir_device_name") or "").strip()
        op = str(form.get("ir_op") or "")
        op_type, _, cmd_name = op.partition(":")
        if op_type == "learn":
            res = gateway.learn_ir_command(rem_eid, ir_dev, cmd_name)
            msg = f"Запущено обучение '{cmd_name}' на {rem_eid}." if res.get("ok") else f"Ошибка обучения: {res.get('error')}"
            lvl = "ok" if res.get("ok") else "err"
        elif op_type == "test":
            field_map = {"on_winter": ("ir_pronto_winter", "ir_b64_winter"), "on_summer": ("ir_pronto_summer", "ir_b64_summer"), "off": ("ir_pronto_off", "ir_b64_off")}
            pf, bf = field_map.get(cmd_name, ("", ""))
            pronto = "" if dev.get("ir_mode") == "existing" else str(dev.get(pf) or "")
            b64 = "" if dev.get("ir_mode") == "existing" else str(dev.get(bf) or "")
            res = gateway.send_ir_command(rem_eid, ir_dev, cmd_name, pronto_hex=pronto, b64_code=b64)
            msg = f"Тест '{cmd_name}' отправлен ({res.get('mode')})." if res.get("ok") else f"Ошибка теста: {res.get('error')}"
            lvl = "ok" if res.get("ok") else "err"

    elif action == "apply_ir_preset":
        try:
            prof = json.loads(form.get("preset_profile_json") or "{}")
            cmds = prof.get("commands") if isinstance(prof, dict) else {}
            if not isinstance(cmds, dict):
                raise ValueError("В профиле отсутствует блок commands")
            updates: dict[str, Any] = {"device_id": dev_id, "ir_mode": "file"}
            for cmd_key, pf, bf in (
                ("on_winter", "ir_pronto_winter", "ir_b64_winter"),
                ("on_summer", "ir_pronto_summer", "ir_b64_summer"),
                ("off", "ir_pronto_off", "ir_b64_off"),
            ):
                entry = cmds.get(cmd_key)
                if isinstance(entry, dict):
                    pronto = str(entry.get("pronto") or "").strip()
                    b64 = str(entry.get("b64") or "").strip()
                    if pronto and not b64:
                        b64 = resolve_ir_b64(pronto_hex=pronto)
                    updates[pf] = pronto
                    updates[bf] = b64
            store.upsert_device(updates)
            msg = "Пресет ИК-команд применён (b64 сгенерирован из Pronto Hex)."
        except Exception as exc:
            msg = f"Ошибка применения пресета: {exc}"
            lvl = "err"

    elif action == "import_cloud_dump":
        try:
            files_map = json.loads(form.get("cloud_files_json") or "{}")
            if not isinstance(files_map, dict) or not files_map:
                raise ValueError("Файлы не выбраны")
            counts = store.import_cloud_dump(files_map)
            msg = (
                f"Импорт завершён: профилей {counts['profiles']}, комнат {counts['devices']}, "
                f"правил {counts['rules']}, состояний {counts['control_states']}, точек {counts['telemetry_points']}."
            )
        except Exception as exc:
            msg = f"Ошибка импорта: {exc}"
            lvl = "err"

    elif action == "validate_room":
        val_res = validate_room_settings(store, gateway, dev_id)
        msg = "Диагностика выполнена." if val_res.get("ok") else "Обнаружены ошибки конфигурации."
        lvl = "ok" if val_res.get("ok") else "warn"

    elif action == "save_tz":
        tz_cand = str(form.get("tz_name") or "").strip()
        if tz_cand in SUPPORTED_TIMEZONES:
            store.set_setting("tz_name", tz_cand)
            msg = f"Часовой пояс изменён на {tz_cand}."

    cat = None
    if tab == "settings":
        try:
            cat = gateway.list_available_devices()
        except Exception:
            cat = {"ir_remotes": [], "climate_sensors": []}

    page = render_settings_page(
        store,
        tab=tab,
        selected_device_id=dev_id,
        ha_catalog=cat,
        flash_msg=msg,
        flash_level=lvl,
        validation_result=val_res,
        base_path=base_path,
    )
    return _html_response(page)
# BUILD_END: bld-20261221T0800Z-7a4e9c12 | smart_ic_local_bridge/src/web_ui.py | HTTP GET/POST handlers for Smart-IC Local Bridge UI
