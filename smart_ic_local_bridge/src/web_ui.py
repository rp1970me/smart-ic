# FILE_BUILD: bld-20261221T1050Z-a2c4e8f1 | smart_ic_local_bridge/src/web_ui.py
import json
import urllib.parse
import uuid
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
from local_storage import StateStore, default_ic_regulation_rule, device_row_to_ui_dict
from settings_ui import load_builtin_ir_presets_grouped, render_settings_page
from utils import (
    extract_ingress_path,
    normalize_hhmm,
    normalize_target_temp,
    parse_temp_offset,
    safe_float,
    safe_int,
)
from validator import validate_room_settings

_CMD_FIELDS = {
    "on_winter": ("ir_pronto_winter", "ir_b64_winter"),
    "on_summer": ("ir_pronto_summer", "ir_b64_summer"),
    "off": ("ir_pronto_off", "ir_b64_off"),
}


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


def _apply_profile_to_device(store: StateStore, dev_id: str, prof: dict[str, Any]) -> None:
    dev = store.get_device_state(dev_id) or {}
    dev_upd: dict[str, Any] = {"device_id": dev_id}
    if prof.get("target_temp_c") is not None:
        dev_upd["target_temp_c"] = normalize_target_temp(prof.get("target_temp_c"), 24.0)
    p_season = str(prof.get("season_mode") or "").strip().lower()
    if p_season in ("winter", "summer"):
        dev_upd["season_mode"] = p_season
    store.upsert_device(dev_upd)

    existing_rule = store.get_regulation_rule(dev_id) or default_ic_regulation_rule(
        dev_id, str(dev.get("device_name") or dev_id)
    )
    skip_fields = {
        "profile_id",
        "profile_name",
        "description",
        "created_at",
        "updated_at",
        "params",
        "params_json",
        "target_temp_c",
        "season_mode",
    }
    rule_upd = {**existing_rule, "device_id": dev_id, "profile_id": str(prof.get("profile_id") or "custom")}
    for k, v in prof.items():
        if k not in skip_fields and v is not None:
            rule_upd[k] = v
    store.upsert_regulation_rule(rule_upd)


def _rule_updates_from_form(existing: dict[str, Any], dev_id: str, form: dict[str, str]) -> dict[str, Any]:
    return {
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
        "look_ahead_minutes": safe_int(form.get("look_ahead_minutes"), 15),
        "ols_window_minutes": safe_int(form.get("ols_window_minutes"), 30),
        "min_r2": safe_float(form.get("min_r2"), 0.55),
        "min_slope_c_h": safe_float(form.get("min_slope_c_h"), 0.15),
        "min_points": safe_int(form.get("min_points"), 5),
        "smooth_points": safe_int(form.get("smooth_points"), 3),
        "min_hold_minutes": safe_int(form.get("min_hold_minutes"), 15),
        "startup_delay_minutes": safe_int(form.get("startup_delay_minutes"), 5),
        "max_on_minutes": safe_int(form.get("max_on_minutes"), 90),
        "max_off_minutes": safe_int(form.get("max_off_minutes"), 0),
        "plateau_check_minutes": safe_int(form.get("plateau_check_minutes"), 45),
        "plateau_slope_c_h": safe_float(form.get("plateau_slope_c_h"), 0.08),
        "plateau_rest_minutes": safe_int(form.get("plateau_rest_minutes"), 35),
        "gradient_check_min_delta_c": safe_float(form.get("gradient_check_min_delta_c"), 0.1),
        "max_retry_count": safe_int(form.get("max_retry_count"), 3),
    }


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
    show_help = str(q.get("help") or "").strip() == "1"

    if not is_request_authenticated(hdrs):
        return _html_response(render_pin_login_page(next_url=f"/settings?tab={tab}", base_path=base_path))

    cat = None
    if tab == "settings":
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
    dev_id = str(form.get("device_id") or q.get("device_id") or "").strip()
    pair_id = str(q.get("pair_id") or "").strip()
    view = str(q.get("view") or "").strip()
    msg = ""
    lvl = "ok"
    val_res = None

    if action == "dismiss_onboarding":
        store.set_setting("onboarding_dismissed", "1")
        return _redirect_response(f"{base_path}/settings?tab=settings")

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
        msg = ("Команда выполнена." if turn_on is not None else "Температура сохранена.") if res.get("ok") else f"Ошибка: {res.get('error')}"
        lvl = "ok" if res.get("ok") else "err"
        tab = "control"

    elif action == "save_pair":
        ir_alias = str(form.get("ir_device_name") or "").strip()
        orig_did = str(form.get("orig_device_id") or "").strip()
        did = ir_alias or str(form.get("device_id") or "").strip()
        if not did:
            msg = "Укажите алиас кондиционера."
            lvl = "err"
            pair_id = orig_did or "__new__"
        else:
            dname = str(form.get("device_name") or did).strip()
            ir_vendor = str(form.get("ir_vendor") or "").strip()
            rem_ha = str(form.get("remote_ha_device_id") or "").strip()
            rem_name = str(form.get("remote_ha_device_name") or "").strip()
            rem_alias = str(form.get("remote_alias") or "").strip()
            sens_ha = str(form.get("sensor_ha_device_id") or "").strip()
            em_raw = {
                "remote_entity": str(form.get("remote_entity") or "").strip(),
                "temperature_sensor": str(form.get("temperature_sensor") or "").strip(),
                "humidity_sensor": str(form.get("humidity_sensor") or "").strip(),
            }
            try:
                em = gateway.resolve_pair_entities(rem_ha, sens_ha, entity_mapping=em_raw)
            except Exception:
                em = em_raw

            conflict = False
            if orig_did and orig_did != did:
                if not store.rename_device_id(orig_did, did):
                    msg = f"Алиас «{did}» уже используется другой парой."
                    lvl = "err"
                    pair_id = orig_did
                    conflict = True
            elif not orig_did and store.get_device_state(did) is not None:
                msg = f"Пара с алиасом «{did}» уже существует."
                lvl = "err"
                pair_id = "__new__"
                conflict = True

            if not conflict:
                existing_dev = store.get_device_state(did)
                store.upsert_device(
                    {
                        "device_id": did,
                        "device_name": dname,
                        "ir_device_name": did,
                        "ir_vendor": ir_vendor,
                        "remote_ha_device_id": rem_ha,
                        "remote_ha_device_name": rem_name,
                        "remote_alias": rem_alias,
                        "sensor_ha_device_id": sens_ha,
                        "entity_mapping": em,
                        "ir_cmd_modes_json": (
                            existing_dev.get("ir_cmd_modes_json")
                            if existing_dev
                            else json.dumps({"on_winter": "existing", "on_summer": "existing", "off": "existing"})
                        ),
                    }
                )
                if not store.get_regulation_rule(did):
                    store.upsert_regulation_rule(default_ic_regulation_rule(did, dname))
                dev_id = did
                msg = f"Пара «{dname}» сохранена."
                pair_id = ""
        tab = "settings"

    elif action == "delete_pair":
        if dev_id:
            store.delete_device(dev_id)
            msg = f"Пара «{dev_id}» удалена."
        tab = "settings"
        pair_id = ""

    elif action == "save_ir_button":
        cmd_name = str(form.get("cmd_name") or "").strip()
        if cmd_name not in _CMD_FIELDS:
            msg = "Неизвестная команда кнопки."
            lvl = "err"
        else:
            dev = store.get_device_state(dev_id) or {}
            ui_dev = device_row_to_ui_dict(dev)
            modes = dict(ui_dev.get("ir_cmd_modes") or {})
            btn_mode = str(form.get("btn_mode") or "existing").strip().lower()
            if btn_mode not in ("existing", "learn", "manual"):
                btn_mode = "existing"
            modes[cmd_name] = btn_mode
            pf, bf = _CMD_FIELDS[cmd_name]
            pronto = str(form.get("pronto_code") or "").strip()
            b64 = str(form.get("b64_code") or "").strip()
            if btn_mode == "manual" and pronto and not b64:
                try:
                    b64 = resolve_ir_b64(pronto_hex=pronto)
                except ValueError as exc:
                    msg = f"Ошибка Pronto Hex ({cmd_name}): {exc}"
                    lvl = "err"
            if lvl == "ok":
                store.upsert_device(
                    {
                        "device_id": dev_id,
                        pf: pronto,
                        bf: b64,
                        "ir_cmd_modes": modes,
                    }
                )
                msg = f"Настройки кнопки «{cmd_name}» сохранены."
        tab = "settings"
        view = "ir"

    elif action == "ir_button_learn":
        cmd_name = str(form.get("cmd_name") or "").strip()
        dev = store.get_device_state(dev_id) or {}
        ui_dev = device_row_to_ui_dict(dev)
        em = ui_dev.get("entity_mapping") or {}
        rem_eid = str(form.get("learn_remote_entity") or em.get("remote_entity") or "").strip()
        ir_dev = str(dev.get("ir_device_name") or "").strip()
        res = gateway.learn_ir_command(rem_eid, ir_dev, cmd_name)
        if res.get("ok"):
            modes = dict(ui_dev.get("ir_cmd_modes") or {})
            modes[cmd_name] = "learn"
            store.upsert_device({"device_id": dev_id, "ir_cmd_modes": modes})
            msg = f"Запущено обучение «{cmd_name}» на {rem_eid} (алиас: {ir_dev})."
        else:
            msg = f"Ошибка обучения «{cmd_name}»: {res.get('error')}"
            lvl = "err"
        tab = "settings"
        view = "ir"

    elif action == "ir_button_test":
        cmd_name = str(form.get("cmd_name") or "").strip()
        if cmd_name not in _CMD_FIELDS:
            msg = "Неизвестная команда кнопки."
            lvl = "err"
        else:
            dev = store.get_device_state(dev_id) or {}
            ui_dev = device_row_to_ui_dict(dev)
            em = ui_dev.get("entity_mapping") or {}
            rem_eid = str(form.get("learn_remote_entity") or em.get("remote_entity") or "").strip()
            ir_dev = str(dev.get("ir_device_name") or "").strip()
            modes = ui_dev.get("ir_cmd_modes") or {}
            btn_mode = str(form.get("btn_mode") or modes.get(cmd_name) or "existing").strip().lower()
            pf, bf = _CMD_FIELDS[cmd_name]
            pronto = "" if btn_mode in ("existing", "learn") else str(form.get("pronto_code") or dev.get(pf) or "").strip()
            b64 = "" if btn_mode in ("existing", "learn") else str(form.get("b64_code") or dev.get(bf) or "").strip()
            res = gateway.send_ir_command(rem_eid, ir_dev, cmd_name, pronto_hex=pronto, b64_code=b64)
            msg = f"Тест «{cmd_name}» отправлен." if res.get("ok") else f"Ошибка теста «{cmd_name}»: {res.get('error')}"
            lvl = "ok" if res.get("ok") else "err"
        tab = "settings"
        view = "ir"

    elif action == "apply_ir_preset_button":
        cmd_name = str(form.get("cmd_name") or "").strip()
        if cmd_name not in _CMD_FIELDS:
            msg = "Неизвестная команда кнопки."
            lvl = "err"
        else:
            try:
                pronto = ""
                b64 = ""
                builtin_sel = str(form.get("builtin_preset_select") or "").strip()
                custom_json = str(form.get("custom_preset_cmd_json") or "").strip()
                if custom_json:
                    entry = json.loads(custom_json)
                    if not isinstance(entry, dict):
                        raise ValueError("Некорректный формат команды в файле")
                    pronto = str(entry.get("pronto") or "").strip()
                    b64 = str(entry.get("b64") or "").strip()
                elif builtin_sel:
                    parts = builtin_sel.split(":", 2)
                    if len(parts) != 3:
                        raise ValueError("Выберите файл, пресет и алиас команды")
                    f_key, p_key, a_key = parts
                    grouped = load_builtin_ir_presets_grouped()
                    entry = (
                        grouped.get(f_key, {})
                        .get("profiles", {})
                        .get(p_key, {})
                        .get("commands", {})
                        .get(a_key)
                    )
                    if not isinstance(entry, dict):
                        raise ValueError("Выбранная команда не найдена во встроенном пресете")
                    pronto = str(entry.get("pronto") or "").strip()
                    b64 = str(entry.get("b64") or "").strip()
                else:
                    raise ValueError("Выберите встроенный пресет или загрузите JSON-файл")

                if pronto and not b64:
                    b64 = resolve_ir_b64(pronto_hex=pronto)
                if not pronto and not b64:
                    raise ValueError("В выбранном алиасе пресета пустой код")

                dev = store.get_device_state(dev_id) or {}
                ui_dev = device_row_to_ui_dict(dev)
                modes = dict(ui_dev.get("ir_cmd_modes") or {})
                modes[cmd_name] = "manual"
                pf, bf = _CMD_FIELDS[cmd_name]
                store.upsert_device(
                    {
                        "device_id": dev_id,
                        pf: pronto,
                        bf: b64,
                        "ir_cmd_modes": modes,
                    }
                )
                msg = f"Код для «{cmd_name}» загружен из пресета."
            except Exception as exc:
                msg = f"Ошибка загрузки пресета: {exc}"
                lvl = "err"
        tab = "settings"
        view = "ir"

    elif action == "clone_ir_button":
        cmd_name = str(form.get("cmd_name") or "").strip()
        src_pair = str(form.get("source_button") or "").strip()
        src_dev, _, src_cmd = src_pair.partition(":")
        if store.clone_ir_button(dev_id, cmd_name, src_dev, src_cmd):
            msg = f"Кнопка «{cmd_name}» клонирована из «{src_dev}:{src_cmd}»."
        else:
            msg = "Не удалось клонировать: у выбранной кнопки отсутствует Pronto-код."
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

    elif action == "profile_rename":
        pid = str(form.get("profile_id") or "").strip()
        new_name = str(form.get("new_profile_name") or "").strip()
        if not pid or not new_name:
            msg = "Выберите профиль и укажите новое название."
            lvl = "err"
        elif store.rename_room_profile(pid, new_name):
            msg = f"Профиль переименован в «{new_name}»."
        else:
            msg = "Профиль не найден."
            lvl = "err"
        tab = "profiles"

    elif action == "profile_delete":
        pid = str(form.get("profile_id") or "").strip()
        if pid:
            store.delete_room_profile(pid)
            msg = "Профиль удалён."
        tab = "profiles"

    elif action == "restore_profiles":
        raw_txt = str(form.get("profiles_backup_text") or "")
        cnt = store.restore_room_profiles(raw_txt)
        if cnt > 0:
            msg = f"Добавлено профилей: {cnt}."
        else:
            msg = "В файле не найдено валидных профилей."
            lvl = "warn"
        tab = "profiles"

    elif action == "control_params":
        dev = store.get_device_state(dev_id) or {}
        existing = store.get_regulation_rule(dev_id) or default_ic_regulation_rule(
            dev_id, str(dev.get("device_name") or dev_id)
        )
        season = "summer" if str(form.get("season_mode") or "").strip().lower() == "summer" else "winter"
        target_t = normalize_target_temp(form.get("target_temp_c"), safe_float(dev.get("target_temp_c"), 24.0))
        store.upsert_device({"device_id": dev_id, "season_mode": season, "target_temp_c": target_t})
        updated = _rule_updates_from_form(existing, dev_id, form)

        if form.get("sub_action") == "create_profile":
            pname = str(form.get("new_profile_name") or "").strip()
            pdesc = str(form.get("new_profile_description") or "").strip()
            if not pname:
                store.upsert_regulation_rule(updated)
                msg = "Укажите название для нового профиля."
                lvl = "err"
            else:
                pid = str(uuid.uuid4())
                params = {
                    **{k: v for k, v in updated.items() if k not in ("device_id", "device_name", "profile_id", "updated_at")},
                    "target_temp_c": target_t,
                    "season_mode": season,
                    "description": pdesc or f"T={target_t}°C, {season}, hyst={updated.get('hysteresis_c', 1.0)}°C",
                }
                store.upsert_room_profile(pid, pname, params)
                updated["profile_id"] = pid
                store.upsert_regulation_rule(updated)
                msg = f"Профиль «{pname}» создан и привязан к паре."
        else:
            store.upsert_regulation_rule(updated)
            msg = "Параметры регулирования сохранены."
        tab = "profiles"

    elif action == "validate_room":
        val_res = validate_room_settings(store, gateway, dev_id)
        msg = "Диагностика выполнена." if val_res.get("ok") else "Обнаружены ошибки конфигурации."
        lvl = "ok" if val_res.get("ok") else "warn"
        if form.get("from_pair") == "1" and dev_id:
            pair_id = dev_id
        tab = "settings"

    elif action == "save_tz":
        tz_cand = str(form.get("tz_name") or "").strip()
        if tz_cand in SUPPORTED_TIMEZONES:
            store.set_setting("tz_name", tz_cand)
            msg = f"Часовой пояс изменён на {tz_cand}."
        tab = "settings"

    cat = None
    if tab == "settings":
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
# BUILD_END: bld-20261221T1050Z-a2c4e8f1 | smart_ic_local_bridge/src/web_ui.py | pair, per-button IR, and cloud-aligned profiles handlers
