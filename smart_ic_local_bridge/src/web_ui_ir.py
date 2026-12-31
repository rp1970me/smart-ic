# FILE_BUILD: bld-20261231T1210Z-7b2e4d9a | smart_ic_local_bridge/src/web_ui_ir.py
import json
from typing import Any

from ha_client import resolve_ir_b64
from local_storage import append_log, device_row_to_ui_dict
from settings_ui import load_builtin_ir_presets_grouped
from web_ui_common import (
    _CMD_FIELDS,
    _PostCtx,
    _parse_json_dict_safe,
    _resolve_target_ac,
)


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

# BUILD_END: bld-20261231T1210Z-7b2e4d9a | smart_ic_local_bridge/src/web_ui_ir.py | extract IR button, learn, test and preset POST handlers
