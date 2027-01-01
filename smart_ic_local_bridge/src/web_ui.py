# FILE_BUILD: bld-20270101T1025Z-7a4e2c1b | smart_ic_local_bridge/src/web_ui.py
import urllib.parse
import uuid
from datetime import datetime, timezone
from typing import Any, Callable

from automation import _resolve_device_ir_payload, apply_manual_command
from ha_client import DeviceGateway
from local_auth import (
    build_ha_authorize_url,
    is_request_authenticated,
    render_auth_error_page,
)
from local_storage import (
    StateStore,
    append_log,
    compute_next_window_boundary_utc,
    default_ic_regulation_rule,
    device_row_to_ui_dict,
    resolve_instance_info,
)
from settings_ui import render_settings_page
from storage_helpers import build_ic_profile_description
from utils import (
    extract_ingress_path,
    normalize_hhmm,
    normalize_target_temp,
    parse_temp_offset,
    safe_float,
    safe_int,
)
from validator import validate_remote_object
from web_ui_admin import (
    _post_add_room_sensor,
    _post_delete_room,
    _post_delete_room_sensor,
    _post_gen_pair_code,
    _post_restore_all_settings,
    _post_revoke_controller,
    _post_save_controller_cidrs,
    _post_save_instance_name,
    _post_save_room,
    _post_save_room_sensor_rules,
    _post_save_season_dates,
    _post_save_tz,
    _post_save_weather,
    _post_toggle_room_sensor,
    _post_validate_room,
)
from web_ui_common import (
    _PostCtx,
    _html_response,
    _parse_form,
    _redirect_response,
)
from web_ui_ir import (
    _post_apply_ir_preset_all,
    _post_apply_ir_preset_button,
    _post_clone_ir_button,
    _post_ir_button_learn,
    _post_ir_button_test,
    _post_save_ir_button,
)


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
        "manual_run": (form.get("manual_run") == "1"),
        "window_start": normalize_hhmm(form.get("win_start")) or normalize_hhmm(existing.get("window_start")) or "00:00",
        "window_end": normalize_hhmm(form.get("win_end")) or "00:00",
        "temp_offset_c": parse_temp_offset(form.get("temp_offset_c"), 0.0),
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


def _build_ui_instance_info(store: StateStore, gateway: DeviceGateway, *, tab: str, section: str) -> dict[str, str]:
    info = resolve_instance_info(store, gateway)
    if tab == "settings" and section == "system":
        try:
            if hasattr(gateway, "ping_status") and "ping" not in getattr(gateway, "__dict__", {}):
                ping_res = gateway.ping_status(timeout=2.5)
                ha_ok = ping_res.get("ha_ok")
                info["ha_diag_status"] = "ok" if ha_ok is True else ("none" if ha_ok is None else "err")
                info["ha_target"] = str(ping_res.get("ha_target") or "")
                info["ha_error"] = str(ping_res.get("ha_error") or "")
            else:
                ok = bool(gateway.ping())
                info["ha_diag_status"] = "ok" if ok else "err"
        except Exception as exc:
            info["ha_diag_status"] = "err"
            info["ha_error"] = str(exc)[:140]
    return info


def handle_settings_get(
    store: StateStore,
    gateway: DeviceGateway,
    query_params: dict[str, str] | None = None,
    headers: dict[str, str] | None = None,
    cron_status: dict[str, Any] | None = None,
    client_ip: str = "",
) -> dict[str, Any]:
    q = query_params or {}
    hdrs = headers or {}
    base_path = extract_ingress_path(hdrs)
    tab = str(q.get("tab") or "control").strip()
    if tab == "params":
        tab = "profiles"
    section = str(q.get("section") or "").strip()
    interval = str(q.get("interval") or "").strip()
    dev_id = str(q.get("device_id") or "").strip()
    room_alias = str(q.get("room_alias") or "").strip()
    sensor_id = str(q.get("sensor_id") or "").strip()
    remote_alias = str(q.get("remote_alias") or "").strip()
    pair_id = str(q.get("pair_id") or "").strip()
    view = str(q.get("view") or "").strip()
    ac_alias = str(q.get("ac_alias") or "").strip()
    selected_remote_alias = str(q.get("selected_remote_alias") or "").strip()
    selected_ac_alias = str(q.get("selected_ac_alias") or "").strip()
    show_help = str(q.get("help") or "").strip() == "1"
    extra_sensors = str(q.get("extra_sensors") or "").strip() == "1"

    if not is_request_authenticated(hdrs, client_ip=client_ip):
        qs_pairs = [(k, v) for k, v in q.items() if k]
        next_url = "/settings" + (("?" + urllib.parse.urlencode(qs_pairs)) if qs_pairs else f"?tab={tab}")
        return _redirect_response(build_ha_authorize_url(hdrs, next_url=next_url))

    cat = None
    if (tab == "settings" and (section in ("rooms", "remotes", "weather") or pair_id or view == "ir")) or tab in ("weather", "rooms"):
        try:
            cat = gateway.list_available_devices()
        except Exception:
            cat = {"ir_remotes": [], "climate_sensors": [], "areas": []}

    page = render_settings_page(
        store,
        tab=tab,
        section=section,
        selected_device_id=dev_id,
        room_alias=room_alias,
        sensor_id=sensor_id,
        remote_alias=remote_alias,
        pair_id=pair_id,
        view=view,
        ac_alias=ac_alias,
        selected_remote_alias=selected_remote_alias,
        selected_ac_alias=selected_ac_alias,
        interval=interval,
        extra_sensors=extra_sensors,
        show_help=show_help,
        pair_code=str(q.get("pair_code") or "").strip(),
        ha_catalog=cat,
        flash_msg=str(q.get("msg") or ""),
        flash_level=str(q.get("lvl") or "ok"),
        base_path=base_path,
        last_cron_at=str((cron_status or {}).get("last_cron_at") or ""),
        instance_info=_build_ui_instance_info(store, gateway, tab=tab, section=section),
    )
    return _html_response(page)


def _extract_remote_payload(form: dict[str, str], gateway: DeviceGateway) -> dict[str, Any]:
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


def _post_manual_control(ctx: _PostCtx) -> None:
    power_cmd = str(ctx.form.get("power_cmd") or "save").strip().lower()
    turn_on = True if power_cmd == "on" else (False if power_cmd == "off" else None)
    ctx.tab = "control"
    if not ctx.dev_id:
        ctx.msg = "Выберите или создайте пару."
        ctx.lvl = "err"
        return
    has_vac = "vacation_mode" in ctx.form
    res = apply_manual_command(
        ctx.store,
        ctx.gateway,
        ctx.dev_id,
        turn_on=turn_on,
        season_mode=ctx.form.get("season_mode"),
        target_temp_c=safe_float(ctx.form.get("target_temp_c"), 24.0) if "target_temp_c" in ctx.form else None,
        vacation_mode=(ctx.form.get("vacation_mode") == "1") if has_vac else None,
    )
    if res.get("ok"):
        ctx.msg = "Команда выполнена." if turn_on is not None else "Режим и температура сохранены."
        ctx.lvl = "ok"
    else:
        ctx.msg = f"Ошибка: {res.get('error')}"
        ctx.lvl = "err"


def _post_control_modes(ctx: _PostCtx) -> None:
    ctx.tab = "control"
    mode_cmd = str(ctx.form.get("mode_cmd") or "").strip().lower()
    dev_row = ctx.store.get_device_state(ctx.dev_id) if ctx.dev_id else None
    if not ctx.dev_id or not dev_row:
        ctx.msg = "Выберите или создайте пару."
        ctx.lvl = "err"
        return
    if mode_cmd in ("vac_on", "vac_off"):
        res = apply_manual_command(ctx.store, ctx.gateway, ctx.dev_id, vacation_mode=(mode_cmd == "vac_on"))
        if res.get("ok"):
            ctx.msg = "Режим «Отпуск» включён." if mode_cmd == "vac_on" else "Режим «Отпуск» выключен."
        else:
            ctx.msg = f"Ошибка: {res.get('error')}"
            ctx.lvl = "err"
        return
    if mode_cmd not in ("cycle_start", "cycle_stop"):
        ctx.msg = f"Неизвестная команда режима: {mode_cmd or '—'}."
        ctx.lvl = "err"
        return
    rule = ctx.store.get_regulation_rule(ctx.dev_id) or default_ic_regulation_rule(
        ctx.dev_id, str(dev_row.get("device_name") or ctx.dev_id)
    )
    manual_run = bool(rule.get("manual_run", False))
    now_utc = datetime.now(timezone.utc)
    tz = ctx.store.get_active_tz()
    now_iso = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
    cur_ctrl = ctx.store.get_control_state(ctx.dev_id) or {}
    if mode_cmd == "cycle_start":
        until_dt = compute_next_window_boundary_utc(
            now_utc.astimezone(tz),
            normalize_hhmm(rule.get("window_start")),
            normalize_hhmm(rule.get("window_end")),
            "end",
            manual_run=manual_run,
        )
        if until_dt is None:
            ctx.msg = "Укажите время окончания окна." if manual_run else "Для круглосуточного режима (24/7) границы окна не заданы."
            ctx.lvl = "err"
            return
        until_iso = until_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        until_hhmm = until_dt.astimezone(tz).strftime("%H:%M")
        ctx.store.upsert_control_state(
            ctx.dev_id,
            {
                **cur_ctrl,
                "fsm_state": "ACTIVE_ON" if bool(dev_row.get("assumed_is_on", False)) else "IDLE_OFF",
                "hold_until": None,
                "window_reset_at": now_iso,
                "window_override_mode": "force_in",
                "window_override_until": until_iso,
                "last_reason": "manual_cycle_start",
            },
        )
        append_log("ic_window_override", {"device_id": ctx.dev_id, "action": "cycle_start", "mode": "force_in", "until": until_iso})
        ctx.msg = f"Цикл запущен (до {until_hhmm})." if manual_run else f"Цикл запущен досрочно (до {until_hhmm})."
        return

    until_dt = None
    if not manual_run:
        until_dt = compute_next_window_boundary_utc(
            now_utc.astimezone(tz),
            normalize_hhmm(rule.get("window_start")),
            normalize_hhmm(rule.get("window_end")),
            "start",
            manual_run=False,
        )
        if until_dt is None:
            ctx.msg = "Для круглосуточного режима (24/7) границы окна не заданы."
            ctx.lvl = "err"
            return
    until_iso = until_dt.strftime("%Y-%m-%dT%H:%M:%SZ") if until_dt else None
    until_hhmm = until_dt.astimezone(tz).strftime("%H:%M") if until_dt else ""
    off_ok = True
    if bool(dev_row.get("assumed_is_on", False)):
        ui_dev = device_row_to_ui_dict(dev_row)
        rem_eid = str((ui_dev.get("entity_mapping") or {}).get("remote_entity") or "").strip()
        season = "summer" if str(ui_dev.get("season_mode") or "winter").lower() in ("summer", "cool") else "winter"
        ir_dev, cmd_name, pronto, b64 = _resolve_device_ir_payload(ui_dev, False, season)
        ir_res = ctx.gateway.send_ir_command(rem_eid, ir_dev, cmd_name, pronto_hex=pronto, b64_code=b64)
        off_ok = bool(ir_res.get("ok"))
        if off_ok:
            ctx.store.update_device_power(ctx.dev_id, assumed_is_on=False, mark_command=True)
    ov_mode = None if manual_run else "force_out"
    ctx.store.upsert_control_state(
        ctx.dev_id,
        {
            **cur_ctrl,
            "fsm_state": "OUT_OF_WINDOW",
            "hold_until": None,
            "hold_started_at": None,
            "hold_start_temp_c": None,
            "window_reset_at": None,
            "window_override_mode": ov_mode,
            "window_override_until": until_iso,
            "last_reason": "manual_cycle_stop",
        },
    )
    append_log("ic_window_override", {"device_id": ctx.dev_id, "action": "cycle_stop", "mode": ov_mode or "clear", "until": until_iso, "off_ok": off_ok}, level="info" if off_ok else "warn")
    if manual_run:
        ctx.msg = "Цикл завершён." if off_ok else "Цикл завершён, но команда OFF не прошла."
    elif off_ok:
        ctx.msg = f"Цикл завершён досрочно (до {until_hhmm})."
    else:
        ctx.msg = f"Цикл завершён (до {until_hhmm}), но команда OFF не прошла."
    if not off_ok:
        ctx.lvl = "warn"


def _init_pair_edit_ctx(ctx: _PostCtx) -> str:
    orig_did = str(ctx.form.get("orig_device_id") or "").strip()
    if orig_did or ctx.section not in ("remotes", "acs"):
        ctx.pair_id = orig_did or "__new__"
        ctx.section = "smart_acs"
    ctx.tab = "settings"
    return orig_did



def _resolve_auto_remote_alias(
    store: StateStore,
    orig_ra: str,
    candidate_ra: str,
    new_rem_eid: str,
    existing: dict[str, Any] | None,
) -> str:
    reid = str(new_rem_eid or "").strip()
    auto_from_ent = reid.split(".", 1)[-1] if reid else ""
    if not existing:
        return candidate_ra or auto_from_ent
    old_reid = str(existing.get("remote_entity") or "").strip()
    old_auto = old_reid.split(".", 1)[-1] if old_reid else ""
    if auto_from_ent and (
        not candidate_ra
        or orig_ra.startswith("infrared.")
        or (candidate_ra == orig_ra and orig_ra == old_auto and reid != old_reid)
    ):
        if auto_from_ent == orig_ra or store.get_remote(auto_from_ent) is None:
            return auto_from_ent
    return candidate_ra or orig_ra


def _post_save_remote(ctx: _PostCtx) -> None:
    _init_pair_edit_ctx(ctx)
    rdata = _extract_remote_payload(ctx.form, ctx.gateway)
    orig_ra = str(ctx.form.get("orig_remote_alias") or "").strip()
    existing_rem = ctx.store.get_remote(orig_ra) if orig_ra else None
    if existing_rem:
        rdata["remote_alias"] = _resolve_auto_remote_alias(
            ctx.store, orig_ra, rdata["remote_alias"], rdata["remote_entity"], existing_rem
        )
    ctx.open_remote_box = True
    if not rdata["remote_alias"]:
        ctx.msg = "Выберите ИК-пульт HA, чтобы определить алиас пульта."
        ctx.lvl = "err"
    elif not orig_ra and ctx.store.get_remote(rdata["remote_alias"]) is not None:
        ctx.msg = f"Пульт с алиасом «{rdata['remote_alias']}» уже существует. Выберите его из списка или используйте другое устройство."
        ctx.lvl = "err"
    else:
        try:
            saved_ra = ctx.store.upsert_remote(rdata, old_alias=orig_ra)
            ctx.selected_remote_alias = saved_ra
            if ctx.section == "remotes" and not ctx.pair_id:
                ctx.remote_alias = saved_ra
            ctx.msg = f"Пульт «{rdata['remote_name']}» ({saved_ra}) сохранён."
        except ValueError as exc:
            ctx.msg = str(exc)
            ctx.lvl = "err"


def _post_validate_remote(ctx: _PostCtx) -> None:
    _init_pair_edit_ctx(ctx)
    rdata = _extract_remote_payload(ctx.form, ctx.gateway)
    ctx.val_res = validate_remote_object(ctx.gateway, rdata)
    ctx.msg = "Проверка пульта выполнена." if ctx.val_res.get("ok") else "Обнаружены ошибки в настройках пульта."
    ctx.lvl = "ok" if ctx.val_res.get("ok") else "warn"
    ctx.open_remote_box = True


def _post_delete_remote(ctx: _PostCtx) -> None:
    _init_pair_edit_ctx(ctx)
    target_ra = str(ctx.form.get("orig_remote_alias") or ctx.selected_remote_alias or "").strip()
    if target_ra == "__new__":
        target_ra = ""
    ok, dmsg = ctx.store.delete_remote(target_ra)
    ctx.msg = dmsg
    ctx.lvl = "ok" if ok else "err"
    if ok:
        ctx.selected_remote_alias = "__new__"
        if ctx.section == "remotes" and not ctx.pair_id:
            ctx.remote_alias = ""
    ctx.open_remote_box = True


def _post_save_ac(ctx: _PostCtx) -> None:
    orig_did = _init_pair_edit_ctx(ctx)
    orig_aa = str(ctx.form.get("orig_ac_alias") or "").strip()
    aa = str(ctx.form.get("ir_device_name") or "").strip()
    aname = str(ctx.form.get("device_name") or aa).strip()
    vendor = str(ctx.form.get("ir_vendor") or "").strip()
    ctx.open_ac_box = True
    if not aa:
        ctx.msg = "Укажите алиас кондиционера."
        ctx.lvl = "err"
    elif not orig_aa and ctx.store.get_air_conditioner(aa) is not None:
        ctx.msg = f"Кондиционер с алиасом «{aa}» уже существует. Выберите его из списка или укажите другой алиас."
        ctx.lvl = "err"
    else:
        try:
            saved_aa = ctx.store.upsert_air_conditioner(
                {"ac_alias": aa, "ac_name": aname, "ir_vendor": vendor},
                old_alias=orig_aa,
            )
            ctx.selected_ac_alias = saved_aa
            if ctx.section == "acs" and not ctx.pair_id:
                ctx.ac_alias = saved_aa
            if orig_did and orig_did == orig_aa and saved_aa != orig_aa:
                ctx.pair_id = saved_aa
                ctx.dev_id = saved_aa
            ctx.msg = f"Кондиционер «{aname}» ({saved_aa}) сохранён."
        except ValueError as exc:
            ctx.msg = str(exc)
            ctx.lvl = "err"


def _post_delete_ac(ctx: _PostCtx) -> None:
    _init_pair_edit_ctx(ctx)
    target_aa = str(ctx.form.get("orig_ac_alias") or ctx.selected_ac_alias or "").strip()
    if target_aa == "__new__":
        target_aa = ""
    ok, dmsg = ctx.store.delete_air_conditioner(target_aa)
    ctx.msg = dmsg
    ctx.lvl = "ok" if ok else "err"
    if ok:
        ctx.selected_ac_alias = "__new__"
        if ctx.section == "acs" and not ctx.pair_id:
            ctx.ac_alias = ""
    ctx.open_ac_box = True


def _post_save_pair(ctx: _PostCtx) -> None:
    orig_did = _init_pair_edit_ctx(ctx)
    ra = ctx.selected_remote_alias or str(ctx.form.get("remote_alias") or "").strip()
    aa = ctx.selected_ac_alias or str(ctx.form.get("ac_alias") or ctx.form.get("ir_device_name") or "").strip()
    rem_obj = ctx.store.get_remote(ra) if ra and ra != "__new__" else None
    ac_obj = ctx.store.get_air_conditioner(aa) if aa and aa != "__new__" else None
    if not rem_obj or not ac_obj:
        ctx.msg = "Выберите существующий пульт и кондиционер (создать их можно в соответствующих разделах настроек)."
        ctx.lvl = "err"
        return
    did = aa
    if orig_did and orig_did != did:
        if not ctx.store.rename_device_id(orig_did, did):
            ctx.msg = f"Умный кондиционер с алиасом «{did}» уже существует."
            ctx.lvl = "err"
            return
    elif not orig_did and ctx.store.get_device_state(did) is not None:
        ctx.msg = f"Умный кондиционер для «{did}» уже существует."
        ctx.lvl = "err"
        return
    ctx.store.upsert_device(
        {
            "device_id": did,
            "device_name": str(ac_obj.get("ac_name") or did),
            "ac_alias": aa,
            "remote_alias": ra,
            "room_alias": str(ctx.form.get("room_alias") or "").strip(),
        }
    )
    if not ctx.store.get_regulation_rule(did):
        ctx.store.upsert_regulation_rule(default_ic_regulation_rule(did, str(ac_obj.get("ac_name") or did)))
    ctx.dev_id = did
    ctx.msg = f"Умный кондиционер «{rem_obj.get('remote_name') or ra} — {ac_obj.get('ac_name') or aa}» сохранён."
    ctx.pair_id = ""
    ctx.section = "smart_acs"

def _post_delete_pair(ctx: _PostCtx) -> None:
    target_did = ctx.dev_id or str(ctx.form.get("orig_device_id") or "").strip()
    if target_did:
        ctx.store.delete_device(target_did)
        ctx.msg = f"Пара «{target_did}» удалена (пульт и кондиционер с ИК-кодами сохранены)."
    ctx.tab = "settings"
    ctx.pair_id = ""


def _post_control_apply_profile(ctx: _PostCtx) -> None:
    pid = str(ctx.form.get("profile_id") or "").strip()
    prof = ctx.store.get_room_profile(pid)
    ctx.tab = "settings"
    ctx.section = "profiles"
    if not ctx.dev_id or not ctx.store.get_device_state(ctx.dev_id):
        ctx.msg = "Выберите или создайте пару."
        ctx.lvl = "err"
    elif not prof:
        ctx.msg = "Профиль не найден."
        ctx.lvl = "err"
    else:
        _apply_profile_to_device(ctx.store, ctx.dev_id, prof)
        ctx.msg = f"Профиль «{prof.get('profile_name') or pid}» применён."


def _post_profile_rename(ctx: _PostCtx) -> None:
    pid = str(ctx.form.get("profile_id") or "").strip()
    new_name = str(ctx.form.get("new_profile_name") or "").strip()
    ctx.tab = "settings"
    ctx.section = "profiles"
    if not pid or not new_name:
        ctx.msg = "Выберите профиль и укажите новое название."
        ctx.lvl = "err"
    elif ctx.store.find_room_profile_by_name(new_name, exclude_id=pid) is not None:
        ctx.msg = f"Профиль с названием «{new_name}» уже существует."
        ctx.lvl = "err"
    elif ctx.store.rename_room_profile(pid, new_name):
        ctx.msg = f"Профиль переименован в «{new_name}»."
    else:
        ctx.msg = "Профиль не найден."
        ctx.lvl = "err"


def _post_profile_update_desc(ctx: _PostCtx) -> None:
    pid = str(ctx.form.get("profile_id") or "").strip()
    new_desc = str(ctx.form.get("new_profile_description") or "").strip()
    ctx.tab = "settings"
    ctx.section = "profiles"
    if not pid:
        ctx.msg = "Выберите профиль."
        ctx.lvl = "err"
    elif ctx.store.update_room_profile_description(pid, new_desc):
        ctx.msg = "Описание профиля обновлено."
    else:
        ctx.msg = "Профиль не найден."
        ctx.lvl = "err"


def _post_profile_delete(ctx: _PostCtx) -> None:
    pid = str(ctx.form.get("profile_id") or "").strip()
    if pid:
        deleted, detached = ctx.store.delete_room_profile_with_report(pid)
        if deleted and detached:
            ctx.msg = f"Профиль удалён (переведены в custom: {', '.join(detached)})."
        elif deleted:
            ctx.msg = "Профиль удалён."
        else:
            ctx.msg = "Профиль не найден."
            ctx.lvl = "err"
    ctx.tab = "settings"
    ctx.section = "profiles"


def _post_restore_profiles(ctx: _PostCtx) -> None:
    raw_txt = str(ctx.form.get("profiles_backup_text") or "")
    cnt = ctx.store.restore_room_profiles(raw_txt)
    if cnt > 0:
        ctx.msg = f"Добавлено профилей: {cnt}."
    else:
        ctx.msg = "В файле не найдено валидных профилей."
        ctx.lvl = "warn"
    ctx.tab = "settings"
    ctx.section = "profiles"


def _post_control_params(ctx: _PostCtx) -> None:
    ctx.tab = "settings"
    ctx.section = "profiles"
    dev = ctx.store.get_device_state(ctx.dev_id)
    if not ctx.dev_id or not dev:
        ctx.msg = "Выберите или создайте пару."
        ctx.lvl = "err"
        return
    existing = ctx.store.get_regulation_rule(ctx.dev_id) or default_ic_regulation_rule(
        ctx.dev_id, str(dev.get("device_name") or ctx.dev_id)
    )
    season = "summer" if str(ctx.form.get("season_mode") or "").strip().lower() == "summer" else "winter"
    target_t = normalize_target_temp(ctx.form.get("target_temp_c"), safe_float(dev.get("target_temp_c"), 24.0))
    ctx.store.upsert_device({"device_id": ctx.dev_id, "season_mode": season, "target_temp_c": target_t})
    updated = _rule_updates_from_form(existing, ctx.dev_id, ctx.form)
    if ctx.form.get("sub_action") == "create_profile":
        pname = str(ctx.form.get("new_profile_name") or "").strip()
        pdesc = str(ctx.form.get("new_profile_description") or "").strip()
        if not pname:
            ctx.store.upsert_regulation_rule(updated)
            ctx.msg = "Укажите название для нового профиля."
            ctx.lvl = "err"
            return
        pid = str(uuid.uuid4())
        params = {
            **{k: v for k, v in updated.items() if k not in ("device_id", "device_name", "profile_id", "updated_at")},
            "target_temp_c": target_t,
            "season_mode": season,
        }
        params["description"] = pdesc or build_ic_profile_description(params)
        ctx.store.upsert_room_profile(pid, pname, params)
        updated["profile_id"] = pid
        ctx.store.upsert_regulation_rule(updated)
        ctx.msg = f"Профиль «{pname}» создан и привязан к паре."
    elif ctx.form.get("sub_action") == "update_profile":
        pid = str(ctx.form.get("target_profile_id") or existing.get("profile_id") or "").strip()
        prof = ctx.store.get_room_profile(pid) if pid and pid != "custom" else None
        if not prof:
            ctx.store.upsert_regulation_rule(updated)
            ctx.msg = "Нет привязанного профиля для обновления. Выберите и примените профиль или создайте новый."
            ctx.lvl = "err"
            return
        old_desc = str(prof.get("description") or "").strip()
        params = {
            **{k: v for k, v in updated.items() if k not in ("device_id", "device_name", "profile_id", "updated_at")},
            "target_temp_c": target_t,
            "season_mode": season,
        }
        if prof.get("created_at"):
            params["created_at"] = prof["created_at"]
        is_auto_desc = not old_desc or (old_desc.startswith("Таргет:") and "| Окно:" in old_desc)
        params["description"] = build_ic_profile_description(params) if is_auto_desc else old_desc
        pname = str(prof.get("profile_name") or pid)
        ctx.store.upsert_room_profile(pid, pname, params)
        updated["profile_id"] = pid
        ctx.store.upsert_regulation_rule(updated)
        ctx.msg = f"Профиль «{pname}» обновлён."
    else:
        ctx.store.upsert_regulation_rule(updated)
        ctx.msg = "Параметры регулирования сохранены."


_POST_HANDLERS: dict[str, Callable[[_PostCtx], None]] = {
    "manual_control": _post_manual_control,
    "control_modes": _post_control_modes,
    "save_remote": _post_save_remote,
    "validate_remote": _post_validate_remote,
    "delete_remote": _post_delete_remote,
    "save_ac": _post_save_ac,
    "delete_ac": _post_delete_ac,
    "save_pair": _post_save_pair,
    "delete_pair": _post_delete_pair,
    "save_ir_button": _post_save_ir_button,
    "ir_button_learn": _post_ir_button_learn,
    "ir_button_test": _post_ir_button_test,
    "apply_ir_preset_button": _post_apply_ir_preset_button,
    "apply_ir_preset_all": _post_apply_ir_preset_all,
    "clone_ir_button": _post_clone_ir_button,
    "control_apply_profile": _post_control_apply_profile,
    "profile_rename": _post_profile_rename,
    "profile_update_desc": _post_profile_update_desc,
    "profile_delete": _post_profile_delete,
    "restore_profiles": _post_restore_profiles,
    "control_params": _post_control_params,
    "restore_all_settings": _post_restore_all_settings,
    "validate_room": _post_validate_room,
    "save_tz": _post_save_tz,
    "save_instance_name": _post_save_instance_name,
    "save_season_dates": _post_save_season_dates,
    "gen_pair_code": _post_gen_pair_code,
    "revoke_controller": _post_revoke_controller,
    "save_controller_cidrs": _post_save_controller_cidrs,
    "save_weather": _post_save_weather,
    "save_room": _post_save_room,
    "delete_room": _post_delete_room,
    "add_room_sensor": _post_add_room_sensor,
    "toggle_room_sensor": _post_toggle_room_sensor,
    "delete_room_sensor": _post_delete_room_sensor,
    "save_room_sensor_rules": _post_save_room_sensor_rules,
}


def _build_post_redirect(ctx: _PostCtx) -> dict[str, Any]:
    redir_params: dict[str, str] = {"tab": ctx.tab}
    for key, val in (
        ("section", ctx.section),
        ("device_id", ctx.dev_id),
        ("room_alias", ctx.room_alias),
        ("remote_alias", ctx.remote_alias),
        ("pair_id", ctx.pair_id),
        ("view", ctx.view),
        ("ac_alias", ctx.ac_alias),
        ("selected_remote_alias", ctx.selected_remote_alias),
        ("selected_ac_alias", ctx.selected_ac_alias),
        ("interval", ctx.interval),
    ):
        if val:
            redir_params[key] = val
    if ctx.msg:
        redir_params["msg"] = ctx.msg
        redir_params["lvl"] = ctx.lvl
    if ctx.pair_code:
        redir_params["pair_code"] = ctx.pair_code
    return _redirect_response(f"{ctx.base_path}/settings?{urllib.parse.urlencode(redir_params)}")


def handle_settings_post(
    store: StateStore,
    gateway: DeviceGateway,
    body_text: str,
    query_params: dict[str, str] | None = None,
    headers: dict[str, str] | None = None,
    client_ip: str = "",
) -> dict[str, Any]:
    q = query_params or {}
    hdrs = headers or {}
    base_path = extract_ingress_path(hdrs)
    form = _parse_form(body_text)
    action = str(form.get("action") or "").strip()

    if not is_request_authenticated(hdrs, client_ip=client_ip):
        login_url = build_ha_authorize_url(hdrs, next_url="/settings")
        return _html_response(
            render_auth_error_page("Требуется авторизация через Home Assistant.", login_url=login_url, base_path=base_path),
            status_code=401,
        )

    if action == "dismiss_onboarding":
        store.set_setting("onboarding_dismissed", "1")
        return _redirect_response(f"{base_path}/settings?tab=settings")

    tab = str(q.get("tab") or "settings").strip()
    ctx = _PostCtx(
        store=store,
        gateway=gateway,
        form=form,
        action=action,
        base_path=base_path,
        tab="profiles" if tab == "params" else tab,
        section=str(form.get("section") or q.get("section") or "").strip(),
        interval=str(form.get("interval") or q.get("interval") or "").strip(),
        dev_id=str(form.get("device_id") or q.get("device_id") or "").strip(),
        room_alias=str(form.get("room_alias") or q.get("room_alias") or "").strip(),
        remote_alias=str(form.get("remote_alias") or q.get("remote_alias") or "").strip(),
        pair_id=str(form.get("pair_id") or q.get("pair_id") or "").strip(),
        view=str(q.get("view") or "").strip(),
        ac_alias=str(form.get("ac_alias") or q.get("ac_alias") or "").strip(),
        selected_remote_alias=str(form.get("selected_remote_alias") or "").strip(),
        selected_ac_alias=str(form.get("selected_ac_alias") or "").strip(),
    )

    handler = _POST_HANDLERS.get(action)
    if handler is not None:
        handler(ctx)
        if ctx.lvl == "ok" and action in (
            "save_room", "delete_room", "add_room_sensor", "toggle_room_sensor", "delete_room_sensor",
            "save_remote", "delete_remote", "save_ac", "delete_ac", "save_pair", "delete_pair",
            "restore_all_settings",
        ):
            inv_fn = getattr(gateway, "invalidate_catalog_cache", None)
            if callable(inv_fn):
                inv_fn()

    keep_inline = action in ("validate_remote", "validate_room") or (
        ctx.lvl == "err" and action in ("save_remote", "save_ac", "save_pair")
    )
    if not keep_inline:
        return _build_post_redirect(ctx)

    cat = None
    if ctx.tab == "settings" and (ctx.section in ("rooms", "remotes", "weather") or ctx.pair_id or ctx.view == "ir"):
        try:
            cat = gateway.list_available_devices()
        except Exception:
            cat = {"ir_remotes": [], "climate_sensors": [], "areas": []}

    page = render_settings_page(
        store,
        tab=ctx.tab,
        section=ctx.section,
        selected_device_id=ctx.dev_id,
        room_alias=ctx.room_alias,
        remote_alias=ctx.remote_alias,
        pair_id=ctx.pair_id,
        view=ctx.view,
        ac_alias=ctx.ac_alias,
        selected_remote_alias=ctx.selected_remote_alias,
        selected_ac_alias=ctx.selected_ac_alias,
        open_remote_box=ctx.open_remote_box,
        interval=ctx.interval,
        open_ac_box=ctx.open_ac_box,
        ha_catalog=cat,
        flash_msg=ctx.msg,
        flash_level=ctx.lvl,
        validation_result=ctx.val_res,
        base_path=base_path,
        instance_info=resolve_instance_info(store, gateway),
    )
    return _html_response(page)

# BUILD_END: bld-20270101T1025Z-7a4e2c1b | smart_ic_local_bridge/src/web_ui.py | pass HA connection diagnostics to system settings view
