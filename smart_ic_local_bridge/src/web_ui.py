# FILE_BUILD: bld-20261221T0900Z-e4a7b2c1 | smart_ic_local_bridge/src/web_ui.py
import json
import re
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
from local_storage import StateStore, default_ic_regulation_rule, load_builtin_ir_presets
from settings_ui import render_settings_page
from utils import extract_ingress_path, normalize_hhmm, normalize_target_temp, parse_temp_offset, safe_float, safe_int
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


def _slugify_profile_id(name: str) -> str:
    s = re.sub(r"[^a-zA-Z0-9а-яА-ЯёЁ_-]+", "_", str(name or "").strip()).strip("_").lower()
    return (s[:48] or "profile")


def _apply_profile_to_device(store: StateStore, dev_id: str, prof: dict[str, Any]) -> None:
    params = dict(prof.get("params") or prof)
    dev = store.get_device_state(dev_id) or {}
    dev_upd: dict[str, Any] = {"device_id": dev_id}
    if params.get("target_temp_c") is not None:
        dev_upd["target_temp_c"] = normalize_target_temp(params.get("target_temp_c"), safe_float(dev.get("target_temp_c"), 24.0))
    if str(params.get("season_mode") or "").strip().lower() in ("winter", "summer", "cool"):
        dev_upd["season_mode"] = str(params.get("season_mode")).strip().lower()
    if len(dev_upd) > 1:
        store.upsert_device(dev_upd)

    existing_rule = store.get_regulation_rule(dev_id) or default_ic_regulation_rule(dev_id, str(dev.get("device_name") or dev_id))
    skip_fields = {"profile_id", "profile_name", "description", "created_at", "updated_at", "params", "params_json", "target_temp_c", "season_mode"}
    rule_upd = {**existing_rule, "device_id": dev_id, "profile_id": str(prof.get("profile_id") or "custom")}
    for k, v in params.items():
        if k not in skip_fields and k in rule_upd and v is not None:
            rule_upd[k] = v
    store.upsert_regulation_rule(rule_upd)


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
    pair_id = str(q.get("pair_id") or "").strip()
    view = str(q.get("view") or "").strip()
    show_help = str(q.get("help") or "").strip() in ("1", "true")

    if not is_request_authenticated(hdrs):
        return _html_response(render_pin_login_page(next_url=f"/settings?tab={tab}", base_path=base_path))

    cat = None
    if tab == "settings" and view != "ir" and pair_id:
        try:
            cat = gateway.list_available_devices()
        except Exception:
            cat = {"ir_remotes": [], "climate_sensors": [], "areas": []}

    page = render_settings_page(
        store,
        tab=tab,
        selected_device_id=dev_id,
        pair_id=pair_id,
        view=view,
        show_help=show_help,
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
    view = str(q.get("view") or "").strip()
    pair_id = str(q.get("pair_id") or "").strip()
    dev_id = str(form.get("device_id") or q.get("device_id") or "").strip()
    msg = ""
    lvl = "ok"
    val_res = None

    if action == "dismiss_onboarding":
        store.set_onboarding_dismissed(True)
        return _redirect_response(f"{base_path}/settings?tab={urllib.parse.quote(tab)}")

    elif action == "manual_control":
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
        msg = ("Команда выполнена." if turn_on is not None else "Уставка сохранена.") if res.get("ok") else f"Ошибка: {res.get('error')}"
        lvl = "ok" if res.get("ok") else "err"
        tab = "control"

    elif action == "save_pair":
        rem_ha = str(form.get("remote_ha_device_id") or "").strip()
        sens_ha = str(form.get("sensor_ha_device_id") or "").strip()
        em: dict[str, str] = {
            "remote_entity": str(form.get("remote_entity") or "").strip(),
            "temperature_sensor": str(form.get("temperature_sensor") or "").strip(),
            "humidity_sensor": str(form.get("humidity_sensor") or "").strip(),
        }
        if (rem_ha or sens_ha) and (not em["remote_entity"] or not em["temperature_sensor"]):
            try:
                resolved = gateway.resolve_pair_entities(rem_ha, sens_ha, entity_mapping=em)
                for k in ("remote_entity", "temperature_sensor", "humidity_sensor"):
                    if not em[k] and resolved.get(k):
                        em[k] = resolved[k]
            except Exception:
                pass
        is_new_pair = store.get_device_state(dev_id) is None
        dname = str(form.get("device_name") or dev_id).strip()
        store.upsert_device(
            {
                "device_id": dev_id,
                "device_name": dname,
                "remote_ha_device_id": rem_ha,
                "sensor_ha_device_id": sens_ha,
                "entity_mapping": em,
            }
        )
        prof_id = str(form.get("profile_id") or "custom").strip() or "custom"
        rule = store.get_regulation_rule(dev_id) or default_ic_regulation_rule(dev_id, dname)
        rule["profile_id"] = prof_id
        rule["device_name"] = dname
        store.upsert_regulation_rule(rule)
        if is_new_pair and prof_id != "custom":
            prof = store.get_room_profile(prof_id)
            if prof:
                _apply_profile_to_device(store, dev_id, prof)
        pair_id = ""
        tab = "settings"
        msg = f"Пара «{dname}» сохранена."

    elif action == "delete_pair":
        store.delete_device(dev_id)
        pair_id = ""
        tab = "settings"
        msg = f"Пара «{dev_id}» удалена."

    elif action == "clone_ir":
        src_id = str(form.get("source_device_id") or "").strip()
        ok = store.clone_ir_settings(dev_id, src_id)
        msg = f"ИК-настройки скопированы из «{src_id}»." if ok else "Не удалось скопировать ИК-настройки."
        lvl = "ok" if ok else "err"
        tab = "settings"
        view = "ir"

    elif action == "save_ir_settings":
        store.upsert_device(
            {
                "device_id": dev_id,
                "ir_mode": str(form.get("ir_mode") or "learn").strip(),
                "ir_device_name": str(form.get("ir_device_name") or "").strip(),
                "ir_pronto_winter": str(form.get("ir_pronto_winter") or "").strip(),
                "ir_pronto_summer": str(form.get("ir_pronto_summer") or "").strip(),
                "ir_pronto_off": str(form.get("ir_pronto_off") or "").strip(),
                "ir_b64_winter": str(form.get("ir_b64_winter") or "").strip(),
                "ir_b64_summer": str(form.get("ir_b64_summer") or "").strip(),
                "ir_b64_off": str(form.get("ir_b64_off") or "").strip(),
            }
        )
        msg = "ИК-настройки сохранены."
        tab = "settings"
        view = "ir"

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
            field_map = {
                "on_winter": ("ir_pronto_winter", "ir_b64_winter"),
                "on_summer": ("ir_pronto_summer", "ir_b64_summer"),
                "off": ("ir_pronto_off", "ir_b64_off"),
            }
            pf, bf = field_map.get(cmd_name, ("", ""))
            pronto = "" if dev.get("ir_mode") == "existing" else str(dev.get(pf) or "")
            b64 = "" if dev.get("ir_mode") == "existing" else str(dev.get(bf) or "")
            res = gateway.send_ir_command(rem_eid, ir_dev, cmd_name, pronto_hex=pronto, b64_code=b64)
            msg = f"Тест '{cmd_name}' отправлен ({res.get('mode')})." if res.get("ok") else f"Ошибка теста: {res.get('error')}"
            lvl = "ok" if res.get("ok") else "err"
        tab = "settings"
        view = "ir"

    elif action in ("apply_builtin_ir_preset", "apply_ir_preset"):
        try:
            if action == "apply_builtin_ir_preset":
                bkey = str(form.get("builtin_preset_key") or "").strip()
                prof = load_builtin_ir_presets().get(bkey)
                if not prof:
                    raise ValueError("Встроенный пресет не найден")
            else:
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
        tab = "settings"
        view = "ir"

    elif action == "control_apply_profile":
        pid = str(form.get("profile_id") or "").strip()
        prof = store.get_room_profile(pid)
        if not prof:
            msg = "Профиль не найден."
            lvl = "err"
        else:
            _apply_profile_to_device(store, dev_id, prof)
            msg = f"Профиль «{prof.get('profile_name') or pid}» применён."
        tab = "profiles"

    elif action == "profile_save":
        pname = str(form.get("profile_name") or "").strip()
        desc = str(form.get("description") or "").strip()
        if not pname:
            msg = "Укажите название профиля."
            lvl = "err"
        else:
            dev = store.get_device_state(dev_id) or {}
            rule = store.get_regulation_rule(dev_id) or default_ic_regulation_rule(dev_id)
            pid = _slugify_profile_id(pname)
            params = {
                **{k: v for k, v in rule.items() if k not in ("device_id", "device_name", "profile_id", "updated_at")},
                "target_temp_c": safe_float(dev.get("target_temp_c"), 24.0),
                "season_mode": str(dev.get("season_mode") or "winter"),
                "description": desc or f"T={dev.get('target_temp_c', 24.0)}°C, {dev.get('season_mode', 'winter')}, hyst={rule.get('hysteresis_c', 1.0)}°C",
            }
            store.upsert_room_profile(pid, pname, params)
            rule["profile_id"] = pid
            store.upsert_regulation_rule(rule)
            msg = f"Профиль «{pname}» сохранён."
        tab = "profiles"

    elif action == "profile_rename":
        pid = str(form.get("profile_id") or "").strip()
        new_name = str(form.get("new_profile_name") or "").strip()
        if not pid or not new_name:
            msg = "Укажите профиль и новое название."
            lvl = "err"
        elif store.rename_room_profile(pid, new_name):
            msg = f"Профиль «{pid}» переименован в «{new_name}»."
        else:
            msg = "Профиль не найден."
            lvl = "err"
        tab = "profiles"

    elif action == "profile_delete":
        pid = str(form.get("profile_id") or "").strip()
        if pid:
            store.delete_room_profile(pid)
            msg = f"Профиль «{pid}» удалён."
        tab = "profiles"

    elif action == "restore_profiles":
        raw_txt = str(form.get("profiles_backup_text") or "")
        cnt = store.restore_room_profiles(raw_txt)
        if cnt > 0:
            msg = f"Восстановлено профилей: {cnt}."
        else:
            msg = "В файле не найдено валидных профилей."
            lvl = "warn"
        tab = "profiles"

    elif action == "control_params":
        dev = store.get_device_state(dev_id) or {}
        existing = store.get_regulation_rule(dev_id) or default_ic_regulation_rule(dev_id, str(dev.get("device_name") or dev_id))
        season = "summer" if str(form.get("season_mode") or "").strip().lower() == "summer" else "winter"
        target_t = normalize_target_temp(form.get("target_temp_c"), safe_float(dev.get("target_temp_c"), 24.0))
        store.upsert_device({"device_id": dev_id, "season_mode": season, "target_temp_c": target_t})
        updated = {
            **existing,
            "device_id": dev_id,
            "auto_enabled": (form.get("auto_enabled") == "1"),
            "predictive_enabled": (form.get("predictive_enabled") == "1"),
            "window_start": normalize_hhmm(form.get("win_start")) or "00:00",
            "window_end": normalize_hhmm(form.get("win_end")) or "00:00",
            "temp_offset_winter_c": parse_temp_offset(form.get("offset_winter"), 0.0),
            "temp_offset_summer_c": parse_temp_offset(form.get("offset_summer"), 0.0),
            "hysteresis_c": max(0.1, safe_float(form.get("hysteresis_c"), 1.0)),
            "overshoot_margin_c": max(0.2, safe_float(form.get("overshoot_margin_c"), 2.0)),
            "min_hold_minutes": max(5, safe_int(form.get("min_hold_minutes"), 15)),
            "startup_delay_minutes": max(0, safe_int(form.get("startup_delay_minutes"), 5)),
            "max_on_minutes": max(0, safe_int(form.get("max_on_minutes"), 90)),
            "max_off_minutes": max(0, safe_int(form.get("max_off_minutes"), 0)),
            "plateau_check_minutes": max(0, safe_int(form.get("plateau_check_minutes"), 45)),
            "plateau_slope_c_h": max(0.01, safe_float(form.get("plateau_slope_c_h"), 0.08)),
            "plateau_rest_minutes": max(5, safe_int(form.get("plateau_rest_minutes"), 35)),
            "ols_window_minutes": max(10, safe_int(form.get("ols_window_minutes"), 30)),
            "look_ahead_minutes": max(0, safe_int(form.get("look_ahead_minutes"), 15)),
            "min_r2": min(0.99, max(0.1, safe_float(form.get("min_r2"), 0.55))),
            "min_slope_c_h": max(0.05, safe_float(form.get("min_slope_c_h"), 0.15)),
            "min_points": max(3, safe_int(form.get("min_points"), 5)),
            "smooth_points": max(1, safe_int(form.get("smooth_points"), 3)),
            "gradient_check_min_delta_c": max(0.0, safe_float(form.get("gradient_check_min_delta_c"), 0.1)),
            "max_retry_count": max(0, safe_int(form.get("max_retry_count"), 3)),
        }
        store.upsert_regulation_rule(updated)
        msg = "Параметры регулирования сохранены."
        tab = "profiles"

    elif action == "validate_room":
        val_res = validate_room_settings(store, gateway, dev_id)
        msg = "Диагностика выполнена." if val_res.get("ok") else "Обнаружены ошибки конфигурации."
        lvl = "ok" if val_res.get("ok") else "warn"
        tab = "settings"

    elif action == "save_tz":
        tz_cand = str(form.get("tz_name") or "").strip()
        if tz_cand in SUPPORTED_TIMEZONES:
            store.set_setting("tz_name", tz_cand)
            msg = f"Часовой пояс изменён на {tz_cand}."
        tab = "settings"

    cat = None
    if tab == "settings" and view != "ir" and pair_id:
        try:
            cat = gateway.list_available_devices()
        except Exception:
            cat = {"ir_remotes": [], "climate_sensors": [], "areas": []}

    page = render_settings_page(
        store,
        tab=tab,
        selected_device_id=dev_id,
        pair_id=pair_id,
        view=view,
        ha_catalog=cat,
        flash_msg=msg,
        flash_level=lvl,
        validation_result=val_res,
        base_path=base_path,
    )
    return _html_response(page)
# BUILD_END: bld-20261221T0900Z-e4a7b2c1 | smart_ic_local_bridge/src/web_ui.py | handle profile_rename action on profiles tab
