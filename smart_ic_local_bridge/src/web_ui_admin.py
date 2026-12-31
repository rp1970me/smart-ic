# FILE_BUILD: bld-20261231T1210Z-7b2e4d9a | smart_ic_local_bridge/src/web_ui_admin.py
from typing import Any

from config import SUPPORTED_TIMEZONES
from local_storage import append_log
from utils import safe_float, safe_int
from validator import validate_room_settings
from web_ui_common import _PostCtx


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

# BUILD_END: bld-20261231T1210Z-7b2e4d9a | smart_ic_local_bridge/src/web_ui_admin.py | extract system, weather, controller and room POST handlers
