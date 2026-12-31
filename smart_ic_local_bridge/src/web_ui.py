# FILE_BUILD: bld-20261231T1030Z-4d8e2b1f | smart_ic_local_bridge/src/web_ui.py
import json
import urllib.parse
import uuid
from dataclasses import dataclass
from typing import Any, Callable

from datetime import datetime, timezone
from automation import _resolve_device_ir_payload, apply_manual_command
from config import SUPPORTED_TIMEZONES
from ha_client import DeviceGateway, resolve_ir_b64
from local_auth import (
    build_ha_authorize_url,
    is_request_authenticated,
    render_auth_error_page,
)
from local_storage import (
    append_log,
    resolve_instance_info,
    StateStore,
    compute_next_window_boundary_utc,
    default_ic_regulation_rule,
    device_row_to_ui_dict,
)
from settings_ui import load_builtin_ir_presets_grouped, render_settings_page
from storage_helpers import build_ic_profile_description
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
        instance_info=resolve_instance_info(store, gateway),
    )
    return _html_response(page)


@dataclass
class _PostCtx:
    store: StateStore
    gateway: DeviceGateway
    form: dict[str, str]
    action: str
    base_path: str
    tab: str
    interval: str
    dev_id: str
    pair_id: str
    view: str
    ac_alias: str
    selected_remote_alias: str
    selected_ac_alias: str
    open_remote_box: bool = False
    open_ac_box: bool = False
    room_alias: str = ""
    section: str = ""
    remote_alias: str = ""
    msg: str = ""
    lvl: str = "ok"
    pair_code: str = ""
    val_res: dict[str, Any] | None = None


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


def _resolve_target_ac(ctx: _PostCtx) -> str:
    if ctx.ac_alias:
        return ctx.ac_alias
    if not ctx.dev_id:
        return ""
    dev = ctx.store.get_device_state(ctx.dev_id) or {}
    return str(dev.get("ac_alias") or dev.get("ir_device_name") or ctx.dev_id).strip()


def _parse_json_dict_safe(raw: Any) -> dict[str, Any]:
    try:
        obj = json.loads(raw or "{}")
        return obj if isinstance(obj, dict) else {}
    except (json.JSONDecodeError, TypeError):
        return {}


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


def _set_ir_view(ctx: _PostCtx, target_ac: str) -> None:
    ctx.tab = "settings"
    ctx.view = "ir"
    ctx.ac_alias = target_ac


def _post_save_ir_button(ctx: _PostCtx) -> None:
    cmd_name = str(ctx.form.get("cmd_name") or "").strip()
    target_ac = _resolve_target_ac(ctx)
    ac_obj = ctx.store.get_air_conditioner(target_ac) if target_ac else None
    _set_ir_view(ctx, target_ac)
    if cmd_name not in _CMD_FIELDS or not ac_obj:
        ctx.msg = "Неизвестная команда или кондиционер не найден."
        ctx.lvl = "err"
        return
    modes = _parse_json_dict_safe(ac_obj.get("ir_cmd_modes_json"))
    btn_mode = str(ctx.form.get("btn_mode") or "existing").strip().lower()
    if btn_mode not in ("existing", "learn", "manual", "preset", "clone"):
        btn_mode = "existing"
    if btn_mode == "preset" and (
        str(ctx.form.get("custom_preset_cmd_json") or "").strip()
        or str(ctx.form.get("builtin_preset_select") or "").strip()
    ):
        _post_apply_ir_preset_button(ctx)
        return
    modes[cmd_name] = btn_mode
    pf, bf = _CMD_FIELDS[cmd_name]
    pronto = str(ctx.form.get("pronto_code") or "").strip()
    b64 = str(ctx.form.get("b64_code") or "").strip()
    if btn_mode == "manual" and pronto and not b64:
        try:
            b64 = resolve_ir_b64(pronto_hex=pronto)
        except ValueError as exc:
            ctx.msg = f"Ошибка Pronto Hex ({cmd_name}): {exc}"
            ctx.lvl = "err"
            return
    upd: dict[str, Any] = {"ac_alias": target_ac, "ir_cmd_modes": modes}
    if btn_mode == "manual":
        upd[pf] = pronto
        upd[bf] = b64
    ctx.store.upsert_air_conditioner(upd)
    ctx.msg = f"Настройки кнопки «{cmd_name}» сохранены."


def _post_ir_button_learn(ctx: _PostCtx) -> None:
    cmd_name = str(ctx.form.get("cmd_name") or "").strip()
    target_ac = _resolve_target_ac(ctx)
    _set_ir_view(ctx, target_ac)
    rem_eid = ""
    if ctx.pair_id:
        pdev = ctx.store.get_device_state(ctx.pair_id) or {}
        rem_eid = str((device_row_to_ui_dict(pdev).get("entity_mapping") or {}).get("remote_entity") or "").strip()
    if not rem_eid:
        rem_eid = str(ctx.form.get("learn_remote_entity") or "").strip()
    if not rem_eid:
        ctx.msg = "Выберите пульт для обучения команды."
        ctx.lvl = "err"
        return
    res = ctx.gateway.learn_ir_command(rem_eid, target_ac, cmd_name)
    if res.get("ok"):
        ac_obj = ctx.store.get_air_conditioner(target_ac) or {}
        modes = _parse_json_dict_safe(ac_obj.get("ir_cmd_modes_json"))
        modes[cmd_name] = "learn"
        ctx.store.upsert_air_conditioner({"ac_alias": target_ac, "ir_cmd_modes": modes})
        ctx.msg = f"Запущено обучение «{cmd_name}» на {rem_eid} (алиас: {target_ac})."
    else:
        ctx.msg = f"Ошибка обучения «{cmd_name}»: {res.get('error')}"
        ctx.lvl = "err"


def _post_ir_button_test(ctx: _PostCtx) -> None:
    cmd_name = str(ctx.form.get("cmd_name") or "").strip()
    target_ac = _resolve_target_ac(ctx)
    ac_obj = ctx.store.get_air_conditioner(target_ac) if target_ac else None
    _set_ir_view(ctx, target_ac)
    if cmd_name not in _CMD_FIELDS or not ac_obj:
        ctx.msg = "Неизвестная команда или кондиционер не найден."
        ctx.lvl = "err"
        return
    rem_eid = ""
    if ctx.pair_id:
        pdev = ctx.store.get_device_state(ctx.pair_id) or {}
        rem_eid = str((device_row_to_ui_dict(pdev).get("entity_mapping") or {}).get("remote_entity") or "").strip()
    if not rem_eid:
        rem_eid = str(ctx.form.get("learn_remote_entity") or "").strip()
    if not rem_eid:
        ctx.msg = "Выберите пульт для проверки команды."
        ctx.lvl = "err"
        return
    modes = _parse_json_dict_safe(ac_obj.get("ir_cmd_modes_json"))
    btn_mode = str(ctx.form.get("btn_mode") or modes.get(cmd_name) or "existing").strip().lower()
    pf, bf = _CMD_FIELDS[cmd_name]
    pronto = "" if btn_mode in ("existing", "learn") else str(ctx.form.get("pronto_code") or ac_obj.get(pf) or "").strip()
    b64 = "" if btn_mode in ("existing", "learn") else str(ctx.form.get("b64_code") or ac_obj.get(bf) or "").strip()
    res = ctx.gateway.send_ir_command(rem_eid, target_ac, cmd_name, pronto_hex=pronto, b64_code=b64)
    tested_map = _parse_json_dict_safe(ac_obj.get("ir_tested_json"))
    tested_map[cmd_name] = {"ok": bool(res.get("ok")), "mode": str(res.get("mode") or "")}
    ctx.store.upsert_air_conditioner({"ac_alias": target_ac, "ir_tested": tested_map})
    ctx.msg = f"Тест «{cmd_name}» отправлен." if res.get("ok") else f"Ошибка теста «{cmd_name}»: {res.get('error')}"
    ctx.lvl = "ok" if res.get("ok") else "err"


def _post_apply_ir_preset_button(ctx: _PostCtx) -> None:
    cmd_name = str(ctx.form.get("cmd_name") or "").strip()
    target_ac = _resolve_target_ac(ctx)
    _set_ir_view(ctx, target_ac)
    if cmd_name not in _CMD_FIELDS or not target_ac:
        ctx.msg = "Неизвестная команда кнопки."
        ctx.lvl = "err"
        return
    try:
        pronto = ""
        b64 = ""
        builtin_sel = str(ctx.form.get("builtin_preset_select") or "").strip()
        custom_json = str(ctx.form.get("custom_preset_cmd_json") or "").strip()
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
            entry = grouped.get(f_key, {}).get("profiles", {}).get(p_key, {}).get("commands", {}).get(a_key)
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
        ac_obj = ctx.store.get_air_conditioner(target_ac) or {}
        modes = _parse_json_dict_safe(ac_obj.get("ir_cmd_modes_json"))
        modes[cmd_name] = "preset"
        pf, bf = _CMD_FIELDS[cmd_name]
        ctx.store.upsert_air_conditioner({"ac_alias": target_ac, pf: pronto, bf: b64, "ir_cmd_modes": modes})
        ctx.msg = f"Код для «{cmd_name}» загружен из пресета."
    except Exception as exc:
        ctx.msg = f"Ошибка загрузки пресета: {exc}"
        ctx.lvl = "err"


def _post_apply_ir_preset_all(ctx: _PostCtx) -> None:
    target_ac = _resolve_target_ac(ctx)
    _set_ir_view(ctx, target_ac)
    if not target_ac:
        ctx.msg = "Не указан кондиционер."
        ctx.lvl = "err"
        return
    prof_sel = str(ctx.form.get("builtin_preset_profile") or "").strip()
    parts = prof_sel.split(":", 1)
    if len(parts) != 2:
        ctx.msg = "Выберите профиль встроенного пресета."
        ctx.lvl = "err"
        return
    f_key, p_key = parts
    grouped = load_builtin_ir_presets_grouped()
    prof_obj = grouped.get(f_key, {}).get("profiles", {}).get(p_key)
    if not isinstance(prof_obj, dict):
        ctx.msg = "Выбранный профиль пресета не найден."
        ctx.lvl = "err"
        return
    cmds = prof_obj.get("commands") or {}
    ac_obj = ctx.store.get_air_conditioner(target_ac) or {}
    modes = _parse_json_dict_safe(ac_obj.get("ir_cmd_modes_json"))
    upd: dict[str, Any] = {"ac_alias": target_ac, "ir_cmd_modes": modes}
    applied: list[str] = []
    skipped: list[str] = []
    for cmd_name, (pf, bf) in _CMD_FIELDS.items():
        entry = cmds.get(cmd_name) if isinstance(cmds, dict) else None
        pronto = str(entry.get("pronto") or "").strip() if isinstance(entry, dict) else ""
        b64 = str(entry.get("b64") or "").strip() if isinstance(entry, dict) else ""
        if not pronto and not b64:
            skipped.append(cmd_name)
            continue
        if pronto and not b64:
            try:
                b64 = resolve_ir_b64(pronto_hex=pronto)
            except ValueError as exc:
                ctx.msg = f"Ошибка Pronto Hex ({cmd_name}): {exc}"
                ctx.lvl = "err"
                return
        modes[cmd_name] = "preset"
        upd[pf] = pronto
        upd[bf] = b64
        applied.append(cmd_name)
    if not applied:
        ctx.msg = "В выбранном пресете нет команд с ИК-кодами."
        ctx.lvl = "err"
        return
    ctx.store.upsert_air_conditioner(upd)
    skip_note = f" Пропущены (пустые): {', '.join(skipped)}." if skipped else ""
    ctx.msg = f"Пресет применён к командам: {', '.join(applied)}.{skip_note}"


def _post_clone_ir_button(ctx: _PostCtx) -> None:
    cmd_name = str(ctx.form.get("cmd_name") or "").strip()
    target_ac = _resolve_target_ac(ctx)
    src_pair = str(ctx.form.get("source_button") or "").strip()
    src_ac, _, src_cmd = src_pair.partition(":")
    if ctx.store.clone_ir_button_for_ac(target_ac, cmd_name, src_ac, src_cmd):
        ctx.msg = f"Pronto-код для «{cmd_name}» клонирован из «{src_ac}:{src_cmd}»."
    else:
        ctx.msg = "Не удалось клонировать: у выбранной кнопки отсутствует Pronto-код."
        ctx.lvl = "err"
    _set_ir_view(ctx, target_ac)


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


def _post_restore_all_settings(ctx: _PostCtx) -> None:
    raw_txt = str(ctx.form.get("settings_backup_text") or "")
    try:
        counts = ctx.store.import_all_settings_backup(raw_txt)
        ctx.msg = (
            f"Настройки восстановлены: пар {counts['devices']}, пультов {counts['remotes']}, "
            f"кондиционеров {counts['air_conditioners']}, профилей {counts['profiles']}, правил {counts['rules']}."
        )
    except Exception as exc:
        ctx.msg = f"Ошибка загрузки настроек: {exc}"
        ctx.lvl = "err"
    ctx.tab = "settings"


def _post_validate_room(ctx: _PostCtx) -> None:
    ctx.val_res = validate_room_settings(ctx.store, ctx.gateway, ctx.dev_id)
    ctx.msg = "Диагностика выполнена." if ctx.val_res.get("ok") else "Обнаружены ошибки конфигурации."
    ctx.lvl = "ok" if ctx.val_res.get("ok") else "warn"
    if ctx.form.get("from_pair") == "1" and ctx.dev_id:
        ctx.pair_id = ctx.dev_id
    ctx.tab = "settings"


def _post_save_tz(ctx: _PostCtx) -> None:
    tz_cand = str(ctx.form.get("tz_name") or "").strip()
    if tz_cand in SUPPORTED_TIMEZONES:
        ctx.store.set_setting("tz_name", tz_cand)
        ctx.msg = f"Часовой пояс изменён на {tz_cand}."
    ctx.tab = "settings"
    ctx.section = "system"


def _post_save_instance_name(ctx: _PostCtx) -> None:
    cand = str(ctx.form.get("instance_name") or "").strip()[:64]
    ctx.store.set_setting("instance_name", cand)
    if cand:
        ctx.msg = f"Имя инстанса сохранено: {cand}."
    else:
        ctx.msg = "Имя инстанса сброшено на значение по умолчанию."
    ctx.tab = "settings"
    ctx.section = "system"


def _post_save_weather(ctx: _PostCtx) -> None:
    cur = ctx.store.get_weather_config()
    ignore = str(ctx.form.get("weather_ignore") or "").strip() in ("1", "true", "on")
    if ignore:
        ctx.store.set_weather_config(
            {
                "source": "none",
                "entity_id": cur["entity_id"],
                "manual_temp_c": cur["manual_temp_c"],
                "winter_warm_c": cur["winter_warm_c"],
                "summer_cool_c": cur["summer_cool_c"],
                "safety_enabled": cur["safety_enabled"],
                "safety_min_temp_c": cur["safety_min_temp_c"],
                "safety_max_temp_c": cur["safety_max_temp_c"],
                "safety_hyst_c": cur["safety_hyst_c"],
            }
        )
        ctx.tab = "settings"
        ctx.section = "weather"
        ctx.msg = "Настройки погоды сохранены (учёт погоды отключён)."
        return

    src = str(ctx.form.get("weather_source") or "none").strip().lower()
    if src not in ("none", "sensor", "weather", "manual"):
        src = "none"
    if src == "sensor":
        eid = str(ctx.form.get("weather_sensor_entity") or "").strip()
    elif src == "weather":
        eid = str(ctx.form.get("weather_forecast_entity") or "").strip()
    else:
        eid = cur["entity_id"] if src == "manual" else ""
    s_en = str(ctx.form.get("weather_safety_enabled") or "").strip() in ("1", "true", "on")
    saved = ctx.store.set_weather_config(
        {
            "source": src,
            "entity_id": eid,
            "manual_temp_c": safe_float(ctx.form.get("weather_manual_temp_c"), cur["manual_temp_c"]),
            "winter_warm_c": safe_float(ctx.form.get("weather_winter_warm_c"), cur["winter_warm_c"]),
            "summer_cool_c": safe_float(ctx.form.get("weather_summer_cool_c"), cur["summer_cool_c"]),
            "safety_enabled": s_en,
            "safety_min_temp_c": safe_float(ctx.form.get("weather_safety_min_temp_c"), cur["safety_min_temp_c"]),
            "safety_max_temp_c": safe_float(ctx.form.get("weather_safety_max_temp_c"), cur["safety_max_temp_c"]),
            "safety_hyst_c": safe_float(ctx.form.get("weather_safety_hyst_c"), cur["safety_hyst_c"]),
        }
    )
    ctx.tab = "settings"
    ctx.section = "weather"
    if saved["source"] in ("sensor", "weather") and not saved["entity_id"]:
        ctx.msg = "Настройки сохранены, но сущность HA не выбрана — блокировка max_off неактивна."
        ctx.lvl = "warn"
    else:
        ctx.msg = "Настройки погоды сохранены."

def _post_gen_pair_code(ctx: _PostCtx) -> None:
    code, _exp = ctx.store.create_pair_code(ttl_sec=120)
    ctx.pair_code = code


def _post_revoke_controller(ctx: _PostCtx) -> None:
    kid = str(ctx.form.get("kid") or "").strip()
    if ctx.store.delete_trusted_controller(kid):
        ctx.msg = f"Контроллер {kid} отозван."
    else:
        ctx.msg, ctx.lvl = f"Контроллер {kid} не найден.", "err"


def _post_save_controller_cidrs(ctx: _PostCtx) -> None:
    kid = str(ctx.form.get("kid") or "").strip()
    ctrl = ctx.store.get_trusted_controller(kid)
    if not ctrl:
        ctx.msg, ctx.lvl = f"Контроллер {kid} не найден.", "err"
        return
    del_cidr = str(ctx.form.get("del_cidr") or "").strip()
    enabled_vals = set(ctx.form.get_list("cidr_enabled") if hasattr(ctx.form, "get_list") else [])
    if not enabled_vals:
        raw_en = ctx.form.get("cidr_enabled")
        if isinstance(raw_en, list):
            enabled_vals = {str(x).strip() for x in raw_en}
        elif raw_en:
            enabled_vals = {str(raw_en).strip()}
    updated: list[dict] = []
    for item in ctrl.get("allowed_cidrs") or []:
        c_str = str(item.get("cidr") or "").strip()
        if not c_str or (del_cidr and c_str == del_cidr):
            continue
        entry_u: dict[str, Any] = {"cidr": c_str, "enabled": c_str in enabled_vals}
        if item.get("auto_kid"):
            entry_u["auto_kid"] = str(item["auto_kid"]).strip()
        updated.append(entry_u)
    new_cidr = str(ctx.form.get("new_cidr") or "").strip()
    if new_cidr:
        import ipaddress
        try:
            norm = str(ipaddress.ip_network(new_cidr, strict=False))
            if not any(x["cidr"] == norm for x in updated):
                updated.append({"cidr": norm, "enabled": True})
        except ValueError:
            ctx.msg, ctx.lvl = f"Некорректный CIDR: {new_cidr}", "err"
            return
    ctx.store.update_controller_cidrs(kid, updated)
    ctx.msg = "Доверенные сети контроллера обновлены."


def _post_save_season_dates(ctx: _PostCtx) -> None:
    ctx.store.set_season_config(
        {
            "winter_start": ctx.form.get("winter_start"),
            "winter_end": ctx.form.get("winter_end"),
            "summer_start": ctx.form.get("summer_start"),
            "summer_end": ctx.form.get("summer_end"),
        }
    )
    ctx.tab = "settings"
    ctx.section = "system"
    ctx.msg = "Сезонные диапазоны месяцев сохранены."




def _post_save_room(ctx: _PostCtx) -> None:
    ctx.tab = "settings"
    ctx.section = "rooms"
    old_a = str(ctx.form.get("orig_room_alias") or "").strip()
    ha_aid = str(ctx.form.get("ha_area_id") or "").strip()
    ha_aname = str(ctx.form.get("ha_area_name") or "").strip()
    if ha_aid:
        try:
            cat = ctx.gateway.list_available_devices()
        except Exception as exc:
            append_log("room_ha_area_verify_failed", {"ha_area_id": ha_aid, "error": str(exc)}, level="warn")
            ctx.room_alias = old_a or "__new__"
            ctx.msg = f"Не удалось проверить область HA «{ha_aid}»: Home Assistant недоступен ({exc})."
            ctx.lvl = "err"
            return
        areas = cat.get("areas") or []
        area_map = {str(a.get("area_id") or "").strip(): str(a.get("name") or "").strip() for a in areas if a.get("area_id")}
        if ha_aid not in area_map:
            ctx.room_alias = old_a or "__new__"
            ctx.msg = f"Область HA «{ha_aid}» не найдена в Home Assistant."
            ctx.lvl = "err"
            return
        if not ha_aname:
            ha_aname = area_map[ha_aid]
    try:
        saved = ctx.store.upsert_room(
            {
                "room_name": ctx.form.get("room_name"),
                "room_alias": ctx.form.get("room_alias"),
                "ha_area_id": ha_aid,
                "ha_area_name": ha_aname,
                "area_m2": ctx.form.get("area_m2"),
                "height_m": ctx.form.get("height_m"),
            },
            old_alias=old_a,
        )
        ctx.room_alias = str(saved.get("room_alias") or "")
        ctx.msg = f"Комната «{saved.get('room_name') or ctx.room_alias}» сохранена."
    except ValueError as exc:
        ctx.room_alias = old_a or "__new__"
        ctx.msg = str(exc)
        ctx.lvl = "err"


def _post_delete_room(ctx: _PostCtx) -> None:
    ctx.tab = "settings"
    ctx.section = "rooms"
    r_al = str(ctx.form.get("room_alias") or "").strip()
    if r_al and ctx.store.delete_room(r_al):
        ctx.msg = f"Комната «{r_al}» и её датчики удалены."
    else:
        ctx.msg = "Комната не найдена."
        ctx.lvl = "warn"
    ctx.room_alias = ""


def _post_add_room_sensor(ctx: _PostCtx) -> None:
    ctx.tab = "settings"
    ctx.section = "rooms"
    r_al = str(ctx.form.get("room_alias") or "").strip()
    ctx.room_alias = r_al
    try:
        ctx.store.upsert_room_sensor(
            {
                "room_alias": r_al,
                "sensor_type": ctx.form.get("sensor_type"),
                "entity_id": ctx.form.get("entity_id"),
                "ha_name": ctx.form.get("ha_name"),
                "ha_device_id": ctx.form.get("ha_device_id"),
                "enabled": True,
            }
        )
        ctx.msg = "Датчик добавлен к комнате."
    except ValueError as exc:
        ctx.msg = str(exc)
        ctx.lvl = "err"


def _post_toggle_room_sensor(ctx: _PostCtx) -> None:
    ctx.tab = "settings"
    ctx.section = "rooms"
    ctx.room_alias = str(ctx.form.get("room_alias") or "").strip()
    sid = str(ctx.form.get("sensor_id") or "").strip()
    en = str(ctx.form.get("enabled") or "") == "1"
    if ctx.store.set_room_sensor_enabled(sid, en):
        ctx.msg = "Датчик включён." if en else "Датчик выключен."
    else:
        ctx.msg = "Датчик не найден."
        ctx.lvl = "err"


def _post_delete_room_sensor(ctx: _PostCtx) -> None:
    ctx.tab = "settings"
    ctx.section = "rooms"
    ctx.room_alias = str(ctx.form.get("room_alias") or "").strip()
    sid = str(ctx.form.get("sensor_id") or "").strip()
    if ctx.store.delete_room_sensor(sid):
        ctx.msg = "Датчик удалён."
    else:
        ctx.msg = "Датчик не найден."
        ctx.lvl = "err"



def _post_save_room_sensor_rules(ctx: _PostCtx) -> None:
    ctx.tab = "settings"
    ctx.section = "rooms"
    ctx.room_alias = str(ctx.form.get("room_alias") or "").strip()
    sid = str(ctx.form.get("sensor_id") or "").strip()
    existing = ctx.store.get_room_sensor(sid) if sid else None
    stype = str((existing or {}).get("sensor_type") or "").strip().lower()
    if stype in ("co2", "humidity"):
        payload: dict[str, Any] = {
            "record_telemetry": ctx.form.get("record_telemetry") == "1",
            "log_unsafe": ctx.form.get("log_unsafe") == "1",
            "safe_min": ctx.form.get("safe_min"),
            "safe_max": ctx.form.get("safe_max"),
        }
    else:
        fs_mode = str(ctx.form.get("failsafe_mode") or "").strip().lower()
        if fs_mode in ("monitor", "failsafe"):
            if fs_mode == "monitor":
                eff_mode = "monitor"
            else:
                eff_mode = "fallback" if ctx.form.get("fallback_enabled") == "1" else "guard"
        else:
            eff_mode = str(ctx.form.get("mode") or "monitor").strip().lower()
        payload = {
            "mode": eff_mode,
            "diff_threshold_c": ctx.form.get("diff_threshold_c"),
            "confirm_minutes": ctx.form.get("confirm_minutes"),
            "confirm_samples": ctx.form.get("confirm_samples"),
            "smooth_samples": ctx.form.get("smooth_samples"),
            "emergency_cutoff": ctx.form.get("emergency_cutoff") == "1",
        }
    try:
        updated = ctx.store.update_room_sensor_rules(sid, payload)
        append_log(
            "room_sensor_rules_updated",
            {
                "room_alias": ctx.room_alias,
                "sensor_id": sid,
                "rules": updated.get("rules") or {},
            },
        )
        ctx.msg = "Правила датчика сохранены."
    except ValueError as exc:
        ctx.msg = str(exc)
        ctx.lvl = "err"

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
# BUILD_END: bld-20261231T1030Z-4d8e2b1f | smart_ic_local_bridge/src/web_ui.py | handle manual_run in params form and manual cycle_start/cycle_stop
