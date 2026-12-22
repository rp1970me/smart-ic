# FILE_BUILD: bld-20261222T0715Z-a7c4e91f | smart_ic_local_bridge/src/web_ui.py
import json
import urllib.parse
import uuid
from typing import Any

from datetime import datetime, timezone
from automation import _resolve_device_ir_payload, apply_manual_command
from config import SUPPORTED_TIMEZONES
from ha_client import DeviceGateway, resolve_ir_b64
from local_auth import (
    build_auth_cookie_header,
    create_session_token,
    is_request_authenticated,
    render_pin_login_page,
    verify_pin,
)
from local_storage import (
    StateStore,
    compute_next_window_boundary_utc,
    default_ic_regulation_rule,
    device_row_to_ui_dict,
)
from settings_ui import load_builtin_ir_presets_grouped, render_settings_page
from utils import (
    extract_ingress_path,
    normalize_hhmm,
    normalize_target_temp,
    parse_temp_offset,
    safe_float,
    safe_int,
)
from validator import validate_remote_object, validate_room_settings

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
    if tab == "params":
        tab = "profiles"
    interval = str(q.get("interval") or "").strip()
    dev_id = str(q.get("device_id") or "").strip()
    pair_id = str(q.get("pair_id") or "").strip()
    view = str(q.get("view") or "").strip()
    ac_alias = str(q.get("ac_alias") or "").strip()
    selected_remote_alias = str(q.get("selected_remote_alias") or "").strip()
    selected_ac_alias = str(q.get("selected_ac_alias") or "").strip()
    show_help = str(q.get("help") or "").strip() == "1"

    if not is_request_authenticated(hdrs):
        return _html_response(render_pin_login_page(next_url=f"/settings?tab={tab}", base_path=base_path))

    cat = None
    if tab == "settings" and (pair_id or view == "ir"):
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
        ac_alias=ac_alias,
        selected_remote_alias=selected_remote_alias,
        selected_ac_alias=selected_ac_alias,
        interval=interval,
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
        raw_next = str(form.get("next") or "/settings").strip()
        next_url = raw_next if (raw_next.startswith("/") and not raw_next.startswith("//")) else "/settings"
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
    if tab == "params":
        tab = "profiles"
    interval = str(form.get("interval") or q.get("interval") or "").strip()
    dev_id = str(form.get("device_id") or q.get("device_id") or "").strip()
    pair_id = str(form.get("pair_id") or q.get("pair_id") or "").strip()
    view = str(q.get("view") or "").strip()
    ac_alias = str(form.get("ac_alias") or q.get("ac_alias") or "").strip()
    selected_remote_alias = str(form.get("selected_remote_alias") or "").strip()
    selected_ac_alias = str(form.get("selected_ac_alias") or "").strip()
    open_remote_box = False
    open_ac_box = False
    msg = ""
    lvl = "ok"
    val_res = None

    if action == "dismiss_onboarding":
        store.set_setting("onboarding_dismissed", "1")
        return _redirect_response(f"{base_path}/settings?tab=settings")

    if action == "manual_control":
        power_cmd = str(form.get("power_cmd") or "save").strip().lower()
        turn_on = True if power_cmd == "on" else (False if power_cmd == "off" else None)
        if not dev_id:
            msg = "Выберите или создайте пару."
            lvl = "err"
            tab = "control"
        else:
            has_vac = "vacation_mode" in form
            res = apply_manual_command(
                store,
                gateway,
                dev_id,
                turn_on=turn_on,
                season_mode=form.get("season_mode"),
                target_temp_c=safe_float(form.get("target_temp_c"), 24.0) if "target_temp_c" in form else None,
                vacation_mode=(form.get("vacation_mode") == "1") if has_vac else None,
            )
            msg = ("Команда выполнена." if turn_on is not None else "Режим и температура сохранены.") if res.get("ok") else f"Ошибка: {res.get('error')}"
            lvl = "ok" if res.get("ok") else "err"
            tab = "control"

    elif action == "control_modes":
        mode_cmd = str(form.get("mode_cmd") or "").strip().lower()
        dev_row = store.get_device_state(dev_id) if dev_id else None
        if not dev_id or not dev_row:
            msg = "Выберите или создайте пару."
            lvl = "err"
        elif mode_cmd in ("vac_on", "vac_off"):
            res = apply_manual_command(store, gateway, dev_id, vacation_mode=(mode_cmd == "vac_on"))
            if res.get("ok"):
                msg = "Режим «Отпуск» включён." if mode_cmd == "vac_on" else "Режим «Отпуск» выключен."
            else:
                msg = f"Ошибка: {res.get('error')}"
                lvl = "err"
        elif mode_cmd in ("cycle_start", "cycle_stop"):
            rule = store.get_regulation_rule(dev_id) or default_ic_regulation_rule(dev_id, str(dev_row.get("device_name") or dev_id))
            now_utc = datetime.now(timezone.utc)
            tz = store.get_active_tz()
            now_local = now_utc.astimezone(tz)
            until_dt = compute_next_window_boundary_utc(
                now_local,
                normalize_hhmm(rule.get("window_start")),
                normalize_hhmm(rule.get("window_end")),
                "end" if mode_cmd == "cycle_start" else "start",
            )
            if until_dt is None:
                msg = "Для круглосуточного режима (24/7) границы окна не заданы."
                lvl = "err"
            else:
                until_iso = until_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
                now_iso = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
                until_hhmm = until_dt.astimezone(tz).strftime("%H:%M")
                cur_ctrl = store.get_control_state(dev_id) or {}
                if mode_cmd == "cycle_start":
                    new_ctrl = {
                        **cur_ctrl,
                        "fsm_state": "ACTIVE_ON" if bool(dev_row.get("assumed_is_on", False)) else "IDLE_OFF",
                        "hold_until": None,
                        "window_reset_at": now_iso,
                        "window_override_mode": "force_in",
                        "window_override_until": until_iso,
                        "last_reason": "manual_cycle_start",
                    }
                    store.upsert_control_state(dev_id, new_ctrl)
                    msg = f"Цикл запущен досрочно (до {until_hhmm})."
                else:
                    off_ok = True
                    if bool(dev_row.get("assumed_is_on", False)):
                        ui_dev = device_row_to_ui_dict(dev_row)
                        rem_eid = str((ui_dev.get("entity_mapping") or {}).get("remote_entity") or "").strip()
                        season = "summer" if str(ui_dev.get("season_mode") or "winter").lower() in ("summer", "cool") else "winter"
                        ir_dev, cmd_name, pronto, b64 = _resolve_device_ir_payload(ui_dev, False, season)
                        ir_res = gateway.send_ir_command(rem_eid, ir_dev, cmd_name, pronto_hex=pronto, b64_code=b64)
                        off_ok = bool(ir_res.get("ok"))
                        if off_ok:
                            store.update_device_power(dev_id, assumed_is_on=False, mark_command=True)
                    new_ctrl = {
                        **cur_ctrl,
                        "fsm_state": "OUT_OF_WINDOW",
                        "hold_until": None,
                        "hold_started_at": None,
                        "hold_start_temp_c": None,
                        "window_reset_at": None,
                        "window_override_mode": "force_out",
                        "window_override_until": until_iso,
                        "last_reason": "manual_cycle_stop",
                    }
                    store.upsert_control_state(dev_id, new_ctrl)
                    if off_ok:
                        msg = f"Цикл завершён досрочно (до {until_hhmm})."
                    else:
                        msg = f"Цикл завершён (до {until_hhmm}), но команда OFF не прошла."
                        lvl = "warn"
        else:
            msg = f"Неизвестная команда режима: {mode_cmd or '—'}."
            lvl = "err"
        tab = "control"

    elif action in ("save_remote", "validate_remote", "delete_remote", "save_ac", "delete_ac", "save_pair"):
        orig_did = str(form.get("orig_device_id") or "").strip()
        pair_id = orig_did or "__new__"

        def _extract_remote_payload() -> dict[str, Any]:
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
            if not rem_alias:
                reid = str(em.get("remote_entity") or "").strip()
                rem_alias = reid.split(".", 1)[-1] if reid else rem_ha
            if not rem_name:
                rem_name = rem_alias
            sens_name = ""
            if sens_ha:
                try:
                    cat_tmp = gateway.list_available_devices()
                    for cs in cat_tmp.get("climate_sensors") or []:
                        if str(cs.get("ha_device_id") or "") == sens_ha:
                            sens_name = str(cs.get("name") or "")
                            break
                except Exception:
                    sens_name = ""
            return {
                "remote_alias": rem_alias,
                "remote_name": rem_name,
                "ha_device_id": rem_ha,
                "remote_entity": str(em.get("remote_entity") or ""),
                "sensor_ha_device_id": sens_ha,
                "sensor_ha_device_name": sens_name,
                "temperature_sensor": str(em.get("temperature_sensor") or ""),
                "humidity_sensor": str(em.get("humidity_sensor") or ""),
            }

        if action == "save_remote":
            rdata = _extract_remote_payload()
            orig_ra = str(form.get("orig_remote_alias") or "").strip()
            if not rdata["remote_alias"]:
                msg = "Выберите ИК-пульт HA, чтобы определить алиас пульта."
                lvl = "err"
                open_remote_box = True
            elif not orig_ra and store.get_remote(rdata["remote_alias"]) is not None:
                msg = f"Пульт с алиасом «{rdata['remote_alias']}» уже существует. Выберите его из списка или используйте другое устройство."
                lvl = "err"
                open_remote_box = True
            else:
                try:
                    saved_ra = store.upsert_remote(rdata, old_alias=orig_ra)
                    selected_remote_alias = saved_ra
                    msg = f"Пульт «{rdata['remote_name']}» ({saved_ra}) сохранён."
                except ValueError as exc:
                    msg = str(exc)
                    lvl = "err"
                open_remote_box = True

        elif action == "validate_remote":
            rdata = _extract_remote_payload()
            val_res = validate_remote_object(gateway, rdata)
            msg = "Проверка пульта выполнена." if val_res.get("ok") else "Обнаружены ошибки в настройках пульта."
            lvl = "ok" if val_res.get("ok") else "warn"
            open_remote_box = True

        elif action == "delete_remote":
            target_ra = str(form.get("orig_remote_alias") or selected_remote_alias or "").strip()
            if target_ra == "__new__":
                target_ra = ""
            ok, dmsg = store.delete_remote(target_ra)
            msg = dmsg
            lvl = "ok" if ok else "err"
            if ok:
                selected_remote_alias = "__new__"
            open_remote_box = True

        elif action == "save_ac":
            orig_aa = str(form.get("orig_ac_alias") or "").strip()
            aa = str(form.get("ir_device_name") or "").strip()
            aname = str(form.get("device_name") or aa).strip()
            vendor = str(form.get("ir_vendor") or "").strip()
            if not aa:
                msg = "Укажите алиас кондиционера."
                lvl = "err"
                open_ac_box = True
            elif not orig_aa and store.get_air_conditioner(aa) is not None:
                msg = f"Кондиционер с алиасом «{aa}» уже существует. Выберите его из списка или укажите другой алиас."
                lvl = "err"
                open_ac_box = True
            else:
                try:
                    saved_aa = store.upsert_air_conditioner(
                        {"ac_alias": aa, "ac_name": aname, "ir_vendor": vendor},
                        old_alias=orig_aa,
                    )
                    selected_ac_alias = saved_aa
                    if orig_did and orig_did == orig_aa and saved_aa != orig_aa:
                        pair_id = saved_aa
                        dev_id = saved_aa
                    msg = f"Кондиционер «{aname}» ({saved_aa}) сохранён."
                except ValueError as exc:
                    msg = str(exc)
                    lvl = "err"
                open_ac_box = True

        elif action == "delete_ac":
            target_aa = str(form.get("orig_ac_alias") or selected_ac_alias or "").strip()
            if target_aa == "__new__":
                target_aa = ""
            ok, dmsg = store.delete_air_conditioner(target_aa)
            msg = dmsg
            lvl = "ok" if ok else "err"
            if ok:
                selected_ac_alias = "__new__"
            open_ac_box = True

        elif action == "save_pair":
            # Auto-save remote if "__new__" selected
            ra = selected_remote_alias
            if ra == "__new__" or not ra:
                rdata = _extract_remote_payload()
                if not rdata["remote_alias"]:
                    msg = "Выберите сохранённый пульт или заполните новый пульт."
                    lvl = "err"
                    open_remote_box = True
                elif ra == "__new__" and store.get_remote(rdata["remote_alias"]) is not None:
                    msg = f"Пульт с алиасом «{rdata['remote_alias']}» уже существует. Выберите его из списка «Пульт»."
                    lvl = "err"
                    open_remote_box = True
                else:
                    try:
                        ra = store.upsert_remote(rdata)
                        selected_remote_alias = ra
                    except ValueError as exc:
                        msg = str(exc)
                        lvl = "err"
                        open_remote_box = True

            # Auto-save AC if "__new__" selected
            aa = selected_ac_alias
            if lvl == "ok" and (aa == "__new__" or not aa):
                cand_aa = str(form.get("ir_device_name") or "").strip()
                cand_aname = str(form.get("device_name") or cand_aa).strip()
                cand_vendor = str(form.get("ir_vendor") or "").strip()
                if not cand_aa:
                    msg = "Выберите сохранённый кондиционер или укажите алиас нового."
                    lvl = "err"
                    open_ac_box = True
                elif aa == "__new__" and store.get_air_conditioner(cand_aa) is not None:
                    msg = f"Кондиционер с алиасом «{cand_aa}» уже существует. Выберите его из списка «Кондиционер»."
                    lvl = "err"
                    open_ac_box = True
                else:
                    try:
                        aa = store.upsert_air_conditioner(
                            {"ac_alias": cand_aa, "ac_name": cand_aname, "ir_vendor": cand_vendor}
                        )
                        selected_ac_alias = aa
                    except ValueError as exc:
                        msg = str(exc)
                        lvl = "err"
                        open_ac_box = True

            if lvl == "ok":
                rem_obj = store.get_remote(ra)
                ac_obj = store.get_air_conditioner(aa)
                if not rem_obj or not ac_obj:
                    msg = "Не найден выбранный пульт или кондиционер."
                    lvl = "err"
                else:
                    did = aa
                    conflict = False
                    if orig_did and orig_did != did:
                        if not store.rename_device_id(orig_did, did):
                            msg = f"Пара с алиасом «{did}» уже существует."
                            lvl = "err"
                            conflict = True
                    elif not orig_did and store.get_device_state(did) is not None:
                        msg = f"Пара для кондиционера «{did}» уже существует."
                        lvl = "err"
                        conflict = True

                    if not conflict:
                        store.upsert_device(
                            {
                                "device_id": did,
                                "device_name": str(ac_obj.get("ac_name") or did),
                                "ac_alias": aa,
                                "ir_device_name": aa,
                                "ir_vendor": str(ac_obj.get("ir_vendor") or ""),
                                "remote_alias": ra,
                                "remote_ha_device_id": str(rem_obj.get("ha_device_id") or ""),
                                "remote_ha_device_name": str(rem_obj.get("remote_name") or ra),
                                "sensor_ha_device_id": str(rem_obj.get("sensor_ha_device_id") or ""),
                                "entity_mapping": {
                                    "remote_entity": str(rem_obj.get("remote_entity") or ""),
                                    "temperature_sensor": str(rem_obj.get("temperature_sensor") or ""),
                                    "humidity_sensor": str(rem_obj.get("humidity_sensor") or ""),
                                },
                            }
                        )
                        if not store.get_regulation_rule(did):
                            store.upsert_regulation_rule(default_ic_regulation_rule(did, str(ac_obj.get("ac_name") or did)))
                        dev_id = did
                        msg = f"Пара «{rem_obj.get('remote_name') or ra} — {ac_obj.get('ac_name') or aa}» сохранена."
                        pair_id = ""
        tab = "settings"

    elif action == "delete_pair":
        target_did = dev_id or str(form.get("orig_device_id") or "").strip()
        if target_did:
            store.delete_device(target_did)
            msg = f"Пара «{target_did}» удалена (пульт и кондиционер с ИК-кодами сохранены)."
        tab = "settings"
        pair_id = ""

    elif action == "save_ir_button":
        cmd_name = str(form.get("cmd_name") or "").strip()
        target_ac = ac_alias or (str((store.get_device_state(dev_id) or {}).get("ac_alias") or (store.get_device_state(dev_id) or {}).get("ir_device_name") or dev_id).strip() if dev_id else "")
        ac_obj = store.get_air_conditioner(target_ac) if target_ac else None
        if cmd_name not in _CMD_FIELDS or not ac_obj:
            msg = "Неизвестная команда или кондиционер не найден."
            lvl = "err"
        else:
            try:
                modes = json.loads(ac_obj.get("ir_cmd_modes_json") or "{}")
            except (json.JSONDecodeError, TypeError):
                modes = {}
            if not isinstance(modes, dict):
                modes = {}
            btn_mode = str(form.get("btn_mode") or "existing").strip().lower()
            if btn_mode not in ("existing", "learn", "manual", "preset", "clone"):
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
                upd = {"ac_alias": target_ac, "ir_cmd_modes": modes}
                if btn_mode == "manual":
                    upd[pf] = pronto
                    upd[bf] = b64
                store.upsert_air_conditioner(upd)
                msg = f"Настройки кнопки «{cmd_name}» сохранены."
        tab = "settings"
        view = "ir"
        ac_alias = target_ac

    elif action == "ir_button_learn":
        cmd_name = str(form.get("cmd_name") or "").strip()
        target_ac = ac_alias or (str((store.get_device_state(dev_id) or {}).get("ac_alias") or (store.get_device_state(dev_id) or {}).get("ir_device_name") or dev_id).strip() if dev_id else "")
        rem_eid = str(form.get("learn_remote_entity") or "").strip()
        res = gateway.learn_ir_command(rem_eid, target_ac, cmd_name)
        if res.get("ok"):
            ac_obj = store.get_air_conditioner(target_ac) or {}
            try:
                modes = json.loads(ac_obj.get("ir_cmd_modes_json") or "{}")
            except (json.JSONDecodeError, TypeError):
                modes = {}
            if not isinstance(modes, dict):
                modes = {}
            modes[cmd_name] = "learn"
            store.upsert_air_conditioner({"ac_alias": target_ac, "ir_cmd_modes": modes})
            msg = f"Запущено обучение «{cmd_name}» на {rem_eid} (алиас: {target_ac})."
        else:
            msg = f"Ошибка обучения «{cmd_name}»: {res.get('error')}"
            lvl = "err"
        tab = "settings"
        view = "ir"
        ac_alias = target_ac

    elif action == "ir_button_test":
        cmd_name = str(form.get("cmd_name") or "").strip()
        target_ac = ac_alias or (str((store.get_device_state(dev_id) or {}).get("ac_alias") or (store.get_device_state(dev_id) or {}).get("ir_device_name") or dev_id).strip() if dev_id else "")
        ac_obj = store.get_air_conditioner(target_ac) if target_ac else None
        if cmd_name not in _CMD_FIELDS or not ac_obj:
            msg = "Неизвестная команда или кондиционер не найден."
            lvl = "err"
        else:
            rem_eid = str(form.get("learn_remote_entity") or "").strip()
            if not rem_eid and pair_id:
                pdev = store.get_device_state(pair_id) or {}
                rem_eid = str((device_row_to_ui_dict(pdev).get("entity_mapping") or {}).get("remote_entity") or "")
            try:
                modes = json.loads(ac_obj.get("ir_cmd_modes_json") or "{}")
            except (json.JSONDecodeError, TypeError):
                modes = {}
            if not isinstance(modes, dict):
                modes = {}
            btn_mode = str(form.get("btn_mode") or modes.get(cmd_name) or "existing").strip().lower()
            pf, bf = _CMD_FIELDS[cmd_name]
            pronto = "" if btn_mode in ("existing", "learn") else str(form.get("pronto_code") or ac_obj.get(pf) or "").strip()
            b64 = "" if btn_mode in ("existing", "learn") else str(form.get("b64_code") or ac_obj.get(bf) or "").strip()
            res = gateway.send_ir_command(rem_eid, target_ac, cmd_name, pronto_hex=pronto, b64_code=b64)
            try:
                tested_map = json.loads(ac_obj.get("ir_tested_json") or "{}")
            except (json.JSONDecodeError, TypeError):
                tested_map = {}
            if not isinstance(tested_map, dict):
                tested_map = {}
            tested_map[cmd_name] = {"ok": bool(res.get("ok")), "mode": str(res.get("mode") or "")}
            store.upsert_air_conditioner({"ac_alias": target_ac, "ir_tested": tested_map})
            msg = f"Тест «{cmd_name}» отправлен." if res.get("ok") else f"Ошибка теста «{cmd_name}»: {res.get('error')}"
            lvl = "ok" if res.get("ok") else "err"
        tab = "settings"
        view = "ir"
        ac_alias = target_ac

    elif action == "apply_ir_preset_button":
        cmd_name = str(form.get("cmd_name") or "").strip()
        target_ac = ac_alias or (str((store.get_device_state(dev_id) or {}).get("ac_alias") or (store.get_device_state(dev_id) or {}).get("ir_device_name") or dev_id).strip() if dev_id else "")
        if cmd_name not in _CMD_FIELDS or not target_ac:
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

                ac_obj = store.get_air_conditioner(target_ac) or {}
                try:
                    modes = json.loads(ac_obj.get("ir_cmd_modes_json") or "{}")
                except (json.JSONDecodeError, TypeError):
                    modes = {}
                if not isinstance(modes, dict):
                    modes = {}
                modes[cmd_name] = "manual"
                pf, bf = _CMD_FIELDS[cmd_name]
                store.upsert_air_conditioner(
                    {
                        "ac_alias": target_ac,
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
        ac_alias = target_ac

    elif action == "clone_ir_button":
        cmd_name = str(form.get("cmd_name") or "").strip()
        target_ac = ac_alias or (str((store.get_device_state(dev_id) or {}).get("ac_alias") or (store.get_device_state(dev_id) or {}).get("ir_device_name") or dev_id).strip() if dev_id else "")
        src_pair = str(form.get("source_button") or "").strip()
        src_ac, _, src_cmd = src_pair.partition(":")
        if store.clone_ir_button_for_ac(target_ac, cmd_name, src_ac, src_cmd):
            msg = f"Pronto-код для «{cmd_name}» клонирован из «{src_ac}:{src_cmd}»."
        else:
            msg = "Не удалось клонировать: у выбранной кнопки отсутствует Pronto-код."
            lvl = "err"
        tab = "settings"
        view = "ir"
        ac_alias = target_ac

    elif action == "control_apply_profile":
        pid = str(form.get("profile_id") or "").strip()
        prof = store.get_room_profile(pid)
        if not dev_id or not store.get_device_state(dev_id):
            msg = "Выберите или создайте пару."
            lvl = "err"
        elif not prof:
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

    elif action == "profile_update_desc":
        pid = str(form.get("profile_id") or "").strip()
        new_desc = str(form.get("new_profile_description") or "").strip()
        if not pid:
            msg = "Выберите профиль."
            lvl = "err"
        elif store.update_room_profile_description(pid, new_desc):
            msg = "Описание профиля обновлено."
        else:
            msg = "Профиль не найден."
            lvl = "err"
        tab = "profiles"

    elif action == "restore_all_settings":
        raw_txt = str(form.get("settings_backup_text") or "")
        try:
            counts = store.import_all_settings_backup(raw_txt)
            msg = (
                f"Настройки восстановлены: пар {counts['devices']}, пультов {counts['remotes']}, "
                f"кондиционеров {counts['air_conditioners']}, профилей {counts['profiles']}, правил {counts['rules']}."
            )
        except Exception as exc:
            msg = f"Ошибка загрузки настроек: {exc}"
            lvl = "err"
        tab = "settings"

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
        dev = store.get_device_state(dev_id)
        if not dev_id or not dev:
            msg = "Выберите или создайте пару."
            lvl = "err"
            tab = "profiles"
        else:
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

    is_diagnostic = action in ("validate_remote", "validate_room")
    keep_inline = is_diagnostic or (lvl == "err" and action in ("save_remote", "save_ac", "save_pair"))
    if not keep_inline:
        redir_params: dict[str, str] = {"tab": tab}
        if dev_id:
            redir_params["device_id"] = dev_id
        if pair_id:
            redir_params["pair_id"] = pair_id
        if view:
            redir_params["view"] = view
        if ac_alias:
            redir_params["ac_alias"] = ac_alias
        if selected_remote_alias:
            redir_params["selected_remote_alias"] = selected_remote_alias
        if selected_ac_alias:
            redir_params["selected_ac_alias"] = selected_ac_alias
        if interval:
            redir_params["interval"] = interval
        if msg:
            redir_params["msg"] = msg
            redir_params["lvl"] = lvl
        qs = urllib.parse.urlencode(redir_params)
        return _redirect_response(f"{base_path}/settings?{qs}")

    cat = None
    if tab == "settings" and (pair_id or view == "ir"):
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
        ac_alias=ac_alias,
        selected_remote_alias=selected_remote_alias,
        selected_ac_alias=selected_ac_alias,
        open_remote_box=open_remote_box,
        interval=interval,
        open_ac_box=open_ac_box,
        ha_catalog=cat,
        flash_msg=msg,
        flash_level=lvl,
        validation_result=val_res,
        base_path=base_path,
    )
    return _html_response(page)
# BUILD_END: bld-20261222T0715Z-a7c4e91f | smart_ic_local_bridge/src/web_ui.py | add profile_update_desc and restore_all_settings POST handlers
