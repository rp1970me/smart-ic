# FILE_BUILD: bld-20261224T1240Z-7b4e9a2f | smart_ic_local_bridge/src/ui_settings.py
import html
import json
from typing import Any

from config import SUPPORTED_TIMEZONES
from ha_client import resolve_ir_b64
from local_storage import StateStore
from ui_common import (
    _IR_BUTTONS,
    _format_pair_short,
    _month_select_opts,
    _render_validation_box,
    load_builtin_ir_presets_grouped,
)


def _render_ir_config_view(
    ac_obj: dict[str, Any],
    all_acs: list[dict[str, Any]],
    ha_catalog: dict[str, Any] | None = None,
    *,
    pair_id: str = "",
    pair_remote_eid: str = "",
) -> str:
    ac_alias = str(ac_obj.get("ac_alias") or "").strip()
    ac_name = str(ac_obj.get("ac_name") or ac_alias).strip()
    ac_q = html.escape(ac_alias, quote=True)
    pair_q = html.escape(pair_id, quote=True)
    try:
        cmd_modes = json.loads(ac_obj.get("ir_cmd_modes_json") or "{}")
    except (json.JSONDecodeError, TypeError):
        cmd_modes = {}
    if not isinstance(cmd_modes, dict):
        cmd_modes = {}

    cat = ha_catalog or {"ir_remotes": []}
    remote_choices: list[tuple[str, str]] = []
    if pair_remote_eid:
        remote_choices.append((pair_remote_eid, f"{pair_remote_eid} (пульт пары)"))
    for r in cat.get("ir_remotes") or []:
        r_name = str(r.get("name") or "")
        for reid in r.get("remote_entities") or []:
            if reid and reid != pair_remote_eid:
                remote_choices.append((reid, f"{r_name} ({reid})"))

    pronto_sources: list[tuple[str, str]] = []
    for a in all_acs:
        sa = str(a.get("ac_alias") or "").strip()
        sname = str(a.get("ac_name") or sa).strip()
        for c_alias, c_title in _IR_BUTTONS:
            pf = {"on_winter": "ir_pronto_winter", "on_summer": "ir_pronto_summer", "off": "ir_pronto_off"}[c_alias]
            if str(a.get(pf) or "").strip():
                pronto_sources.append((f"{sa}:{c_alias}", f"{sname} ({sa}) — {c_title} ({c_alias})"))

    grouped_presets = load_builtin_ir_presets_grouped()
    preset_items: list[tuple[str, str, str, str]] = []
    preset_profiles_list: list[tuple[str, str]] = []
    for f_stem, f_data in grouped_presets.items():
        for p_key, p_obj in (f_data.get("profiles") or {}).items():
            p_label = str((p_obj or {}).get("label") or p_key)
            has_any_cmd = False
            for a_key, c_obj in ((p_obj or {}).get("commands") or {}).items():
                if isinstance(c_obj, dict) and (c_obj.get("pronto") or c_obj.get("b64")):
                    has_any_cmd = True
                    preset_items.append((
                        f"{f_stem}:{p_key}:{a_key}",
                        f"{f_data['filename']} / {p_label} / {a_key}",
                        str(c_obj.get("pronto") or "").strip(),
                        str(c_obj.get("b64") or "").strip(),
                    ))
            if has_any_cmd:
                preset_profiles_list.append((f"{f_stem}:{p_key}", f"{f_data['filename']} / {p_label}"))

    back_href = f"/settings?tab=settings&pair_id={pair_q}" if pair_id else "/settings?tab=settings"
    post_url = f"/settings?tab=settings&view=ir&ac_alias={ac_q}" + (f"&pair_id={pair_q}" if pair_id else "")

    blocks_html: list[str] = []
    for cmd_alias, cmd_title in _IR_BUTTONS:
        pf = {"on_winter": "ir_pronto_winter", "on_summer": "ir_pronto_summer", "off": "ir_pronto_off"}[cmd_alias]
        bf = {"on_winter": "ir_b64_winter", "on_summer": "ir_b64_summer", "off": "ir_b64_off"}[cmd_alias]
        cur_mode = str(cmd_modes.get(cmd_alias) or "existing").strip().lower()
        if cur_mode not in ("existing", "learn", "manual", "preset", "clone"):
            cur_mode = "existing"
        cur_pronto = str(ac_obj.get(pf) or "")
        cur_b64 = str(ac_obj.get(bf) or "")

        rem_opts = "".join(
            f'<option value="{html.escape(eid, quote=True)}" {"selected" if eid == pair_remote_eid else ""}>{html.escape(lbl)}</option>'
            for eid, lbl in remote_choices
        ) or '<option value="">— нет доступных пультов —</option>'

        selected_preset_val = ""
        for val, _lbl, p_pronto, p_b64 in preset_items:
            if (cur_pronto and p_pronto and cur_pronto == p_pronto) or (cur_b64 and p_b64 and cur_b64 == p_b64):
                selected_preset_val = val
                break
        if not selected_preset_val:
            for val, _lbl, _pp, _pb in preset_items:
                if val.endswith(":" + cmd_alias):
                    selected_preset_val = val
                    break
        builtin_opts = "".join(
            f'<option value="{html.escape(val, quote=True)}" {"selected" if val == selected_preset_val else ""}>{html.escape(lbl)}</option>'
            for val, lbl, _pp, _pb in preset_items
        )

        clone_opts = "".join(
            f'<option value="{html.escape(val, quote=True)}">{html.escape(lbl)}</option>'
            for val, lbl in pronto_sources
            if val != f"{ac_alias}:{cmd_alias}"
        )

        blocks_html.append(
            f"""
            <div class="card">
              <div class="card-head">
                <h3>Команда: {html.escape(cmd_title)} ({cmd_alias})</h3>
              </div>

              <form method="post" action="{post_url}" id="ir-form-{cmd_alias}" data-default-alias="{cmd_alias}">
                <input type="hidden" name="action" id="ir-act-{cmd_alias}" value="save_ir_button">
                <input type="hidden" name="ac_alias" value="{ac_q}">
                <input type="hidden" name="pair_id" value="{pair_q}">
                <input type="hidden" name="cmd_name" value="{cmd_alias}">
                <input type="hidden" name="custom_preset_cmd_json" value="">

                <div class="row" style="margin-bottom:10px;">
                  <label class="chk"><input type="radio" name="btn_mode" value="existing" {'checked' if cur_mode == 'existing' else ''} onchange="toggleIrBtnMode('{cmd_alias}', this.value);"> Уже обучен</label>
                  <label class="chk"><input type="radio" name="btn_mode" value="learn" {'checked' if cur_mode == 'learn' else ''} onchange="toggleIrBtnMode('{cmd_alias}', this.value);"> Обучить с пульта</label>
                  <label class="chk"><input type="radio" name="btn_mode" value="manual" {'checked' if cur_mode == 'manual' else ''} onchange="toggleIrBtnMode('{cmd_alias}', this.value);"> Настроить вручную</label>
                  <label class="chk"><input type="radio" name="btn_mode" value="preset" {'checked' if cur_mode == 'preset' else ''} onchange="toggleIrBtnMode('{cmd_alias}', this.value);"> Загрузить</label>
                  <label class="chk"><input type="radio" name="btn_mode" value="clone" {'checked' if cur_mode == 'clone' else ''} onchange="toggleIrBtnMode('{cmd_alias}', this.value);"> Клонировать</label>
                </div>

                <div id="ir-learn-{cmd_alias}" style="{'display:block;' if cur_mode == 'learn' else 'display:none;'}margin-bottom:10px;padding:10px;background:#f6f8fa;border:1px solid #d0d7de;border-radius:8px;">
                  <div class="inline-row">
                    <span class="inline-lbl">Пульт для обучения:</span>
                    <select name="learn_remote_entity" style="width:auto;min-width:220px;">{rem_opts}</select>
                    <button type="submit" class="btn" onclick="document.getElementById('ir-act-{cmd_alias}').value='ir_button_learn';">Обучить</button>
                    <button type="submit" class="btn" onclick="document.getElementById('ir-act-{cmd_alias}').value='ir_button_test';">Проверить</button>
                  </div>
                </div>

                <div id="ir-existing-{cmd_alias}" style="{'display:block;' if cur_mode == 'existing' else 'display:none;'}margin-bottom:10px;">
                  <span class="muted">Команда уже обучена на пульте под алиасом кондиционера <code>{ac_q}</code>.</span>
                </div>

                <div id="ir-manual-{cmd_alias}" style="{'display:block;' if cur_mode == 'manual' else 'display:none;'}margin-bottom:10px;padding:10px;background:#f6f8fa;border:1px solid #d0d7de;border-radius:8px;">
                  <div class="grid2">
                    <label>Pronto: <textarea name="pronto_code" rows="2">{html.escape(cur_pronto)}</textarea></label>
                    <label>b64: <textarea name="b64_code" rows="2">{html.escape(cur_b64)}</textarea></label>
                  </div>
                </div>

                <div id="ir-preset-{cmd_alias}" style="{'display:block;' if cur_mode == 'preset' else 'display:none;'}margin-bottom:10px;padding:10px;background:#f6f8fa;border:1px solid #d0d7de;border-radius:8px;">
                  {f'''
                  <div class="inline-row" style="margin-bottom:8px;">
                    <span class="inline-lbl">Встроенный пресет:</span>
                    <select name="builtin_preset_select" style="width:auto;min-width:260px;">{builtin_opts}</select>
                    <button type="submit" class="btn" onclick="document.getElementById('ir-act-{cmd_alias}').value='apply_ir_preset_button';">Загрузить из пресета</button>
                  </div>
                  ''' if builtin_opts else ''}
                  <div class="inline-row">
                    <span class="inline-lbl">Файл JSON:</span>
                    <input type="file" accept=".json" style="display:none;" onchange="loadButtonPresetFile(this);"><button type="button" class="btn file-pick-btn" onclick="this.previousElementSibling.click();">Выберите</button>
                    <select class="btn-preset-sel" style="width:auto;min-width:150px;" onchange="syncButtonPresetAliases(this);"><option value="">— пресет —</option></select>
                    <select class="btn-alias-sel" style="width:auto;min-width:120px;"><option value="">— алиас —</option></select>
                    <button type="submit" class="btn" onclick="if(!prepareButtonPresetSubmit(this.form))return false;document.getElementById('ir-act-{cmd_alias}').value='apply_ir_preset_button';">Загрузить из файла</button>
                  </div>
                </div>

                <div id="ir-clone-{cmd_alias}" style="{'display:block;' if cur_mode == 'clone' else 'display:none;'}margin-bottom:10px;padding:10px;background:#f6f8fa;border:1px solid #d0d7de;border-radius:8px;">
                  {f'''
                  <div class="inline-row">
                    <span class="inline-lbl">Клонировать с кнопки:</span>
                    <select name="source_button" style="width:auto;min-width:260px;">{clone_opts}</select>
                    <button type="submit" class="btn" onclick="document.getElementById('ir-act-{cmd_alias}').value='clone_ir_button';">Клонировать</button>
                  </div>
                  ''' if clone_opts else '<span class="muted">Клонирование недоступно: пока нет кнопок с сохранённым Pronto-кодом.</span>'}
                </div>

                <div class="row" style="margin-top:8px;">
                  <button type="submit" class="btn primary" onclick="document.getElementById('ir-act-{cmd_alias}').value='save_ir_button';">Сохранить</button>
                  <button type="submit" class="btn" onclick="document.getElementById('ir-act-{cmd_alias}').value='ir_button_test';">Проверить</button>
                </div>
              </form>
            </div>
            """
        )

    prof_opts = "".join(
        f'<option value="{html.escape(val, quote=True)}">{html.escape(lbl)}</option>'
        for val, lbl in preset_profiles_list
    )
    apply_all_html = (
        f"""
        <form method="post" action="{post_url}" id="ir-form-apply-all" style="margin-top:10px;padding-top:10px;border-top:1px solid #d0d7de;">
          <input type="hidden" name="action" value="apply_ir_preset_all">
          <input type="hidden" name="ac_alias" value="{ac_q}">
          <input type="hidden" name="pair_id" value="{pair_q}">
          <div class="inline-row">
            <span class="inline-lbl">Пресет для всех 3 команд:</span>
            <select name="builtin_preset_profile" style="width:auto;min-width:260px;">{prof_opts}</select>
            <button type="submit" class="btn primary">Применить пресет ко всем 3 командам</button>
          </div>
        </form>
        """
        if prof_opts
        else ""
    )
    return f"""
    <div class="card">
      <div class="card-head">
        <div>
          <h3>Настройка ИК-кодов</h3>
          <div class="muted">Кондиционер: <strong>{html.escape(ac_name)}</strong> · Алиас: <code>{ac_q}</code></div>
        </div>
      </div>
      {apply_all_html}
    </div>
    {"".join(blocks_html)}
    """


def _compute_remote_dot_status(
    rem_eid: str,
    temp_eid: str,
    remote_states_map: dict[str, str],
    sensor_states_map: dict[str, str],
    ha_loaded: bool,
    *,
    is_new: bool = False,
) -> tuple[str, str]:
    reid = str(rem_eid or "").strip()
    teid = str(temp_eid or "").strip()
    if is_new or not reid or not teid:
        missing = []
        if not reid:
            missing.append("сущность пульта")
        if not teid:
            missing.append("датчик температуры")
        return "off", ("Пульт не выбран" if is_new else f"Не заполнено: {', '.join(missing)}")
    if not ha_loaded:
        return "warn", "HA недоступен / статус неизвестен"
    rst = remote_states_map.get(reid)
    if rst is None:
        return "warn", f"Сущность пульта {reid} не найдена в HA"
    if not reid.startswith("remote."):
        return "warn", f"Сущность {reid} не поддерживается (нужна remote.*)"
    rem_ok = rst in ("on", "off")
    if not rem_ok:
        return "warn", f"Статус пульта HA ({reid}): {rst}"
    tst = sensor_states_map.get(teid)
    if tst is None:
        return "warn", f"Датчик температуры {teid} не найден в HA"
    if tst in ("unavailable", "unknown"):
        return "warn", f"Статус датчика HA ({teid}): {tst}"
    return "on", f"Пульт ({rst}) и датчик ({tst}) доступны в HA"


def _compute_ac_dot_status(ac_obj: dict[str, Any] | None, *, is_new: bool = False) -> tuple[str, str]:
    if is_new or not ac_obj:
        return "off", "Кондиционер не выбран"
    try:
        modes = json.loads(str(ac_obj.get("ir_cmd_modes_json") or "{}"))
        if not isinstance(modes, dict):
            modes = {}
    except Exception:
        modes = {}
    missing: list[str] = []
    invalid: list[str] = []
    for cmd_k, label, pf, bf in (
        ("on_winter", "Обогрев", "ir_pronto_winter", "ir_b64_winter"),
        ("on_summer", "Охлаждение", "ir_pronto_summer", "ir_b64_summer"),
        ("off", "Выключение", "ir_pronto_off", "ir_b64_off"),
    ):
        pronto = str(ac_obj.get(pf) or "").strip()
        b64 = str(ac_obj.get(bf) or "").strip()
        m = str(modes.get(cmd_k) or "").strip().lower()
        if not m:
            m = "manual" if (pronto or b64) else "existing"
        if m in ("manual", "preset", "clone"):
            if not pronto and not b64:
                missing.append(label)
            else:
                try:
                    if not resolve_ir_b64(pronto_hex=pronto, b64_code=b64):
                        invalid.append(label)
                except Exception:
                    invalid.append(label)
    if invalid:
        return "warn", f"Ошибка ИК-кода: {', '.join(invalid)}"
    if missing:
        return "off", f"Не заданы команды: {', '.join(missing)}"
    return "on", "Все ИК-команды (обогрев, охлаждение, выкл) готовы"


def _render_pair_form(
    cat: dict[str, Any],
    editing_dev: dict[str, Any] | None,
    saved_remotes: list[dict[str, Any]],
    saved_acs: list[dict[str, Any]],
    *,
    rooms: list[dict[str, Any]] | None = None,
    is_new: bool,
    selected_remote_alias: str = "",
    selected_ac_alias: str = "",
    open_remote_box: bool = False,
    open_ac_box: bool = False,
    validation_result: dict[str, Any] | None = None,
    base_path: str = "",
) -> str:
    remotes = cat.get("ir_remotes") or []
    sensors = cat.get("climate_sensors") or []
    rooms_list = rooms or []
    cur_room_alias = str(editing_dev.get("room_alias") or "").strip() if editing_dev else ""

    cur_did = str(editing_dev.get("device_id") or "") if editing_dev else ""
    cur_rem_alias = selected_remote_alias or (str(editing_dev.get("remote_alias") or "").strip() if editing_dev else "")
    cur_ac_alias = selected_ac_alias or (str(editing_dev.get("ac_alias") or editing_dev.get("ir_device_name") or "").strip() if editing_dev else "")

    if not cur_rem_alias and is_new:
        cur_rem_alias = "__new__" if not saved_remotes else str(saved_remotes[0].get("remote_alias") or "__new__")
    if not cur_ac_alias and is_new:
        cur_ac_alias = "__new__" if not saved_acs else str(saved_acs[0].get("ac_alias") or "__new__")

    rem_obj = next((r for r in saved_remotes if str(r.get("remote_alias") or "") == cur_rem_alias), None)
    ac_obj = next((a for a in saved_acs if str(a.get("ac_alias") or "") == cur_ac_alias), None)

    is_rem_new = cur_rem_alias == "__new__" or rem_obj is None
    is_ac_new = cur_ac_alias == "__new__" or ac_obj is None

    show_rem_box = is_rem_new or open_remote_box
    show_ac_box = is_ac_new or open_ac_box

    # Remote object fields
    cur_rem_dev = str(rem_obj.get("ha_device_id") or "") if rem_obj else ""
    cur_rem_name = str(rem_obj.get("remote_name") or "") if rem_obj else ""
    cur_rem_alias_val = str(rem_obj.get("remote_alias") or "") if rem_obj else ""
    cur_rem_eid = str(rem_obj.get("remote_entity") or "") if rem_obj else ""
    cur_sens_dev = str(rem_obj.get("sensor_ha_device_id") or "") if rem_obj else ""
    cur_temp_eid = str(rem_obj.get("temperature_sensor") or "") if rem_obj else ""
    cur_hum_eid = str(rem_obj.get("humidity_sensor") or "") if rem_obj else ""

    # AC object fields
    cur_ac_name = str(ac_obj.get("ac_name") or "") if ac_obj else ""
    cur_ac_alias_val = str(ac_obj.get("ac_alias") or "") if ac_obj else ""
    cur_ac_vendor = str(ac_obj.get("ir_vendor") or "") if ac_obj else ""

    # Dropdown options for saved remotes + "Новый"
    rem_sel_opts = "".join(
        f'<option value="{html.escape(str(r["remote_alias"]), quote=True)}" {"selected" if str(r["remote_alias"]) == cur_rem_alias else ""}>'
        f'{html.escape(str(r.get("remote_name") or r["remote_alias"]))} ({html.escape(str(r["remote_alias"]))})</option>'
        for r in saved_remotes
    ) + f'<option value="__new__" {"selected" if is_rem_new else ""}>Новый</option>'

    # Dropdown options for saved ACs + "Новый"
    ac_sel_opts = "".join(
        f'<option value="{html.escape(str(a["ac_alias"]), quote=True)}" {"selected" if str(a["ac_alias"]) == cur_ac_alias else ""}>'
        f'{html.escape(str(a.get("ac_name") or a["ac_alias"]))} ({html.escape(str(a["ac_alias"]))})</option>'
        for a in saved_acs
    ) + f'<option value="__new__" {"selected" if is_ac_new else ""}>Новый</option>'

    remotes_map = {str(r["remote_alias"]): r for r in saved_remotes}
    acs_map = {str(a["ac_alias"]): a for a in saved_acs}

    room_opts_parts = ['<option value="">— не выбрана —</option>']
    seen_rooms: set[str] = set()
    for rm in rooms_list:
        r_al = str(rm.get("room_alias") or "").strip()
        if not r_al:
            continue
        seen_rooms.add(r_al)
        r_nm = str(rm.get("room_name") or r_al).strip()
        ha_aid = str(rm.get("ha_area_id") or "").strip()
        ha_anm = str(rm.get("ha_area_name") or "").strip()
        sel_rm = "selected" if r_al == cur_room_alias else ""
        room_opts_parts.append(
            f'<option value="{html.escape(r_al, quote=True)}" data-ha-area-id="{html.escape(ha_aid, quote=True)}" data-ha-area-name="{html.escape(ha_anm, quote=True)}" {sel_rm}>{html.escape(r_nm)}</option>'
        )
    if cur_room_alias and cur_room_alias not in seen_rooms:
        room_opts_parts.append(f'<option value="{html.escape(cur_room_alias, quote=True)}" selected>{html.escape(cur_room_alias)}</option>')
    room_opts = "".join(room_opts_parts)

    rem_opts_parts = ['<option value="">— не выбран —</option>']
    cur_rem_multi = False
    for r in remotes:
        r_did = str(r.get("ha_device_id") or "")
        r_area = str(r.get("area_name") or "")
        r_area_id = str(r.get("area_id") or "")
        r_label = f"{r['name']} [{r_area}]" if r_area else str(r["name"])
        sel = "selected" if r_did == cur_rem_dev else ""
        if sel and len(r.get("remote_entities") or []) > 1:
            cur_rem_multi = True
        rem_opts_parts.append(
            f'<option value="{html.escape(r_did, quote=True)}" data-area="{html.escape(r_area, quote=True)}" data-area-id="{html.escape(r_area_id, quote=True)}" {sel}>{html.escape(r_label)}</option>'
        )
    rem_opts = "".join(rem_opts_parts)

    sens_opts_parts = ['<option value="">Авто / пульт</option>']
    for s in sensors:
        s_did = str(s.get("ha_device_id") or "")
        s_area = str(s.get("area_name") or "")
        s_area_id = str(s.get("area_id") or "")
        s_label = f"{s['name']} [{s_area}]" if s_area else str(s["name"])
        sel = "selected" if (not is_rem_new and s_did == cur_sens_dev) else ""
        sens_opts_parts.append(
            f'<option value="{html.escape(s_did, quote=True)}" data-area="{html.escape(s_area, quote=True)}" data-area-id="{html.escape(s_area_id, quote=True)}" {sel}>{html.escape(s_label)}</option>'
        )
    sens_opts = "".join(sens_opts_parts)

    rem_ent_parts = ['<option value="">Авто / пульт</option>']
    seen_rem: set[str] = set()
    for r in remotes:
        r_did = str(r.get("ha_device_id") or "")
        r_area = str(r.get("area_name") or "")
        for e in r.get("remote_entities") or []:
            seen_rem.add(e)
            rem_ent_parts.append(
                f'<option value="{html.escape(e, quote=True)}" data-dev="{html.escape(r_did, quote=True)}" data-area="{html.escape(r_area, quote=True)}" {"selected" if e == cur_rem_eid else ""}>{html.escape(e)}</option>'
            )
    cur_rem_unsupported = bool(cur_rem_eid and not cur_rem_eid.startswith("remote."))
    if cur_rem_eid and cur_rem_eid not in seen_rem:
        rem_lbl = f"{cur_rem_eid} (не поддерживается — выберите remote.*)" if cur_rem_unsupported else cur_rem_eid
        rem_ent_parts.append(f'<option value="{html.escape(cur_rem_eid, quote=True)}" selected>{html.escape(rem_lbl)}</option>')

    temp_ent_parts = ['<option value="">Авто / пульт</option>']
    hum_ent_parts = ['<option value="">Авто / пульт</option>']
    seen_temp: set[str] = set()
    seen_hum: set[str] = set()
    for s in sensors:
        s_did = str(s.get("ha_device_id") or "")
        s_area = str(s.get("area_name") or "")
        s_area_id = str(s.get("area_id") or "")
        for e in s.get("temperature_entities") or []:
            seen_temp.add(e)
            temp_ent_parts.append(
                f'<option value="{html.escape(e, quote=True)}" data-dev="{html.escape(s_did, quote=True)}" data-area="{html.escape(s_area, quote=True)}" data-area-id="{html.escape(s_area_id, quote=True)}" {"selected" if (not is_rem_new and e == cur_temp_eid) else ""}>{html.escape(e)}</option>'
            )
        for e in s.get("humidity_entities") or []:
            seen_hum.add(e)
            hum_ent_parts.append(
                f'<option value="{html.escape(e, quote=True)}" data-dev="{html.escape(s_did, quote=True)}" data-area="{html.escape(s_area, quote=True)}" data-area-id="{html.escape(s_area_id, quote=True)}" {"selected" if (not is_rem_new and e == cur_hum_eid) else ""}>{html.escape(e)}</option>'
            )
    if not is_rem_new and cur_temp_eid and cur_temp_eid not in seen_temp:
        temp_ent_parts.append(f'<option value="{html.escape(cur_temp_eid, quote=True)}" selected>{html.escape(cur_temp_eid)}</option>')
    if not is_rem_new and cur_hum_eid and cur_hum_eid not in seen_hum:
        hum_ent_parts.append(f'<option value="{html.escape(cur_hum_eid, quote=True)}" selected>{html.escape(cur_hum_eid)}</option>')

    remote_states_map = cat.get("remote_states") or {}
    sensor_states_map = cat.get("sensor_states") or {}
    ha_loaded = bool(remote_states_map or sensor_states_map or remotes or sensors)
    for r_item in remotes_map.values():
        d_cls, d_lbl = _compute_remote_dot_status(
            str(r_item.get("remote_entity") or ""),
            str(r_item.get("temperature_sensor") or ""),
            remote_states_map,
            sensor_states_map,
            ha_loaded,
            is_new=False,
        )
        r_item["_dot_cls"] = d_cls
        r_item["_dot_title"] = d_lbl
    for a_item in acs_map.values():
        a_cls, a_lbl = _compute_ac_dot_status(a_item, is_new=False)
        a_item["_dot_cls"] = a_cls
        a_item["_dot_title"] = a_lbl
    cur_rem_state_cls, cur_rem_state_lbl = _compute_remote_dot_status(
        cur_rem_eid, cur_temp_eid, remote_states_map, sensor_states_map, ha_loaded, is_new=is_rem_new
    )
    cur_ac_state_cls, cur_ac_state_lbl = _compute_ac_dot_status(ac_obj, is_new=is_ac_new)
    cat_json = html.escape(json.dumps({
        "remotes": remotes,
        "sensors": sensors,
        "saved_remotes": remotes_map,
        "saved_acs": acs_map,
        "remote_states": remote_states_map,
        "sensor_states": sensor_states_map,
        "ha_loaded": ha_loaded,
    }, ensure_ascii=False))
    title = "Новая пара" if is_new else f"Пара: {_format_pair_short(editing_dev or {})}"
    val_html = _render_validation_box(validation_result) if validation_result else ""

    ac_q = html.escape(cur_ac_alias_val, quote=True)
    did_q = html.escape(cur_did, quote=True)
    det_btn = (
        f'<a class="btn sm" id="btn-ac-detail" href="/settings?tab=settings&view=ir&ac_alias={ac_q}'
        + (f'&pair_id={did_q}' if cur_did else '')
        + '">Детально</a>'
        if not is_ac_new
        else '<a class="btn sm disabled" id="btn-ac-detail" href="#" onclick="return false;" title="Сначала сохраните кондиционер" style="pointer-events:none;opacity:.5;">Детально</a>'
    )
    del_rem_btn = (
        '<button type="button" class="btn sm danger" id="btn-rem-del" onclick="openConfirmModal(\'Удалить этот пульт?\', function(){{document.getElementById(\'pair-action\').value=\'delete_remote\';document.getElementById(\'pair-form\').submit();}}, \'Удалить\');"'
        + (' style="display:none;"' if is_rem_new else '')
        + '>Удалить</button>'
    )
    del_ac_btn = (
        '<button type="button" class="btn sm danger" id="btn-ac-del" onclick="openConfirmModal(\'Удалить этот кондиционер и все его сохранённые ИК-коды?\', function(){{document.getElementById(\'pair-action\').value=\'delete_ac\';document.getElementById(\'pair-form\').submit();}}, \'Удалить\');"'
        + (' style="display:none;"' if is_ac_new else '')
        + '>Удалить</button>'
    )
    del_pair_btn = (
        '<button type="button" class="btn danger" onclick="openConfirmModal(\'Удалить эту пару? Будут удалены только связка, правила регулирования и история температуры. Пульт и кондиционер с сохранёнными ИК-кодами останутся в базе.\', function(){{document.getElementById(\'pair-action\').value=\'delete_pair\';document.getElementById(\'pair-form\').submit();}}, \'Удалить\');">Удалить</button>'
        if not is_new and cur_did
        else ""
    )

    return f"""
    <div class="card" id="pair-editor" data-ha-catalog="{cat_json}" data-base-path="{html.escape(base_path.rstrip('/'), quote=True)}">
      <div class="card-head">
        <h3>{html.escape(title)}</h3>
      </div>
      {val_html}
      <form method="post" action="/settings?tab=settings" id="pair-form">
        <input type="hidden" name="action" id="pair-action" value="save_pair">
        <input type="hidden" name="orig_device_id" value="{did_q}">
        <input type="hidden" name="device_id" value="{did_q}">
        <input type="hidden" name="orig_remote_alias" id="inp-orig-rem-alias" value="{html.escape(cur_rem_alias_val, quote=True)}">
        <input type="hidden" name="orig_ac_alias" id="inp-orig-ac-alias" value="{ac_q}">

        <div class="pair-selectors">
          <div class="pair-sel-group">
            <label>Пульт:</label>
            <div class="inline-row" style="margin-top:4px;flex-wrap:nowrap;gap:8px;">
              <select name="selected_remote_alias" id="sel-pair-remote" onchange="onPairRemoteSelectChange();" style="flex:1;">{rem_sel_opts}</select>
              <span id="rem-status-dot" class="rem-status-dot st-{html.escape(cur_rem_state_cls)}" title="{html.escape(cur_rem_state_lbl)}" aria-label="Статус пульта: {html.escape(cur_rem_state_lbl)}"></span>
            </div>
          </div>
          <div class="pair-sel-group">
            <label>Кондиционер:</label>
            <div class="inline-row" style="margin-top:4px;flex-wrap:nowrap;gap:8px;">
              <select name="selected_ac_alias" id="sel-pair-ac" onchange="onPairAcSelectChange();" style="flex:1;">{ac_sel_opts}</select>
              <span id="ac-status-dot" class="rem-status-dot st-{html.escape(cur_ac_state_cls)}" title="{html.escape(cur_ac_state_lbl)}" aria-label="Статус кондиционера: {html.escape(cur_ac_state_lbl)}"></span>
            </div>
          </div>
        </div>

        <div class="section-box" id="remote-obj-box" style="display:block;margin-bottom:12px;">
          <div class="section-title">Пульт и датчики</div>
          <div class="grid2">
            <label>Комната:
              <select name="room_alias" id="sel-pair-room" onchange="applyRoomAndDeviceFilters();">{room_opts}</select>
            </label>
            <label>ИК-пульт HA:
              <select name="remote_ha_device_id" id="sel-remote-dev" onchange="onRemoteDeviceChanged();">{rem_opts}</select>
            </label>
            <label>Название пульта:
              <input type="text" name="remote_ha_device_name" id="inp-remote-name" value="{html.escape(cur_rem_name)}" placeholder="Например: ИК-пульт Спальня" oninput="this.dataset.manual='1';">
            </label>
            <label>Алиас пульта:
              <input type="text" name="remote_alias" id="inp-remote-alias" value="{html.escape(cur_rem_alias_val)}" placeholder="smartir_bedroom" readonly style="background:#eaeef2;color:#57606a;">
            </label>
            <label id="wrap-remote-ent" style="{'display:flex;' if (cur_rem_multi or cur_rem_unsupported) else 'display:none;'}">Сущность пульта:
              <select name="remote_entity" id="sel-remote-ent" onchange="onRemoteEntityChanged();">{"".join(rem_ent_parts)}</select>
            </label>
            <label>Датчик климата:
              <select name="sensor_ha_device_id" id="sel-sensor-dev" onchange="applyRoomAndDeviceFilters();">{sens_opts}</select>
            </label>
            <label>Датчик температуры:
              <select name="temperature_sensor" id="sel-temp-ent">{"".join(temp_ent_parts)}</select>
            </label>
            <label>Датчик влажности:
              <select name="humidity_sensor" id="sel-hum-ent">{"".join(hum_ent_parts)}</select>
            </label>
          </div>
          <div class="obj-actions">
            <button type="submit" class="btn sm primary" onclick="document.getElementById('pair-action').value='save_remote';">Сохранить</button>
            <button type="submit" class="btn sm" onclick="document.getElementById('pair-action').value='validate_remote';">Проверить</button>
            {del_rem_btn}
          </div>
        </div>

        <div class="section-box" id="ac-obj-box" style="display:block;margin-bottom:12px;">
          <div class="section-title">Кондиционер</div>
          <div class="grid3">
            <label>Название: <input type="text" name="device_name" id="inp-ac-name" value="{html.escape(cur_ac_name)}" placeholder="Спальня"></label>
            <label>Алиас: <input type="text" name="ir_device_name" id="inp-ac-alias" value="{html.escape(cur_ac_alias_val)}" placeholder="lg_bedroom"></label>
            <label>Вендор: <input type="text" name="ir_vendor" id="inp-ac-vendor" value="{html.escape(cur_ac_vendor)}" placeholder="LG"></label>
          </div>
          <div class="obj-actions">
            <button type="submit" class="btn sm primary" onclick="document.getElementById('pair-action').value='save_ac';">Сохранить</button>
            {det_btn}
            {del_ac_btn}
          </div>
        </div>

        <div class="row" style="margin-top:12px;">
          <button type="submit" class="btn primary" onclick="document.getElementById('pair-action').value='save_pair';">Сохранить</button>
        </div>
      </form>
    </div>
    """


def _render_settings_tab_body(
    store: StateStore,
    devices: list[dict[str, Any]],
    sel_dev: dict[str, Any] | None,
    tz_name: str,
    *,
    pair_id: str,
    view: str,
    ac_alias: str,
    selected_remote_alias: str,
    selected_ac_alias: str,
    open_remote_box: bool,
    open_ac_box: bool,
    ha_catalog: dict[str, Any] | None,
    validation_result: dict[str, Any] | None,
    base_path: str,
) -> tuple[str, list[tuple[str, str]] | None]:
    cat = ha_catalog or {"ir_remotes": [], "climate_sensors": [], "areas": []}
    saved_remotes = store.list_remotes()
    saved_acs = store.list_air_conditioners()
    saved_rooms = store.list_rooms()
    if view == "ir":
        target_ac_alias = ac_alias or (str(sel_dev.get("ac_alias") or sel_dev.get("ir_device_name") or "") if sel_dev else "")
        ac_obj = store.get_air_conditioner(target_ac_alias)
        if not ac_obj:
            return '<div class="card"><p class="muted">Кондиционер для настройки ИК-кодов не найден.</p></div>', None
        pair_rem_eid = ""
        bc_items: list[tuple[str, str]] = [("Настройки", "/settings?tab=settings")]
        if pair_id:
            pdev = next((d for d in devices if d.get("device_id") == pair_id), None)
            if pdev:
                pair_rem_eid = str((pdev.get("entity_mapping") or {}).get("remote_entity") or "")
            p_lbl = f"Пара: {_format_pair_short(pdev)}" if pdev else f"Пара: {pair_id}"
            bc_items.append((p_lbl, f"/settings?tab=settings&pair_id={pair_id}"))
        ac_title = str(ac_obj.get("ac_name") or target_ac_alias or "Кондиционер").strip()
        bc_items.append((f"ИК-коды: {ac_title}", ""))
        return _render_ir_config_view(ac_obj, saved_acs, cat, pair_id=pair_id, pair_remote_eid=pair_rem_eid), bc_items

    if pair_id == "__new__":
        return _render_pair_form(
            cat, None, saved_remotes, saved_acs, rooms=saved_rooms, is_new=True,
            selected_remote_alias=selected_remote_alias, selected_ac_alias=selected_ac_alias,
            open_remote_box=open_remote_box, open_ac_box=open_ac_box,
            validation_result=validation_result, base_path=base_path,
        ), [("Настройки", "/settings?tab=settings"), ("Новая пара", "")]

    if pair_id:
        target = next((d for d in devices if d.get("device_id") == pair_id), None)
        if not target:
            return '<div class="card"><p class="muted">Пара не найдена.</p></div>', None
        return _render_pair_form(
            cat, target, saved_remotes, saved_acs, rooms=saved_rooms, is_new=False,
            selected_remote_alias=selected_remote_alias, selected_ac_alias=selected_ac_alias,
            open_remote_box=open_remote_box, open_ac_box=open_ac_box,
            validation_result=validation_result, base_path=base_path,
        ), [("Настройки", "/settings?tab=settings"), (f"Пара: {_format_pair_short(target)}", "")]

    pair_rows: list[str] = []
    for d in devices:
        did_val = str(d.get("device_id") or "")
        did_q = html.escape(did_val, quote=True)
        did_js = html.escape(json.dumps(did_val, ensure_ascii=False), quote=True)
        pair_title = html.escape(_format_pair_short(d))
        pair_rows.append(
            f'<div class="pair-item">'
            f'<div class="pair-title">{pair_title}</div>'
            f'<div class="pair-acts">'
            f'<a class="btn sm pair-row-link" href="/settings?tab=settings&pair_id={did_q}">Редактировать</a>'
            f'<button type="button" class="btn sm danger" onclick="confirmDeletePair({did_js});">Удалить</button>'
            f'</div>'
            f'</div>'
        )
    pairs_list_html = (
        "".join(pair_rows)
        + '<form id="pair-list-delete-form" method="post" action="/settings?tab=settings" style="display:none;">'
        + '<input type="hidden" name="action" value="delete_pair">'
        + '<input type="hidden" name="device_id" id="pair-list-delete-id" value="">'
        + '</form>'
    ) if pair_rows else '<p class="muted">Настроенных пар пока нет.</p>'
    s_cfg = store.get_season_config()
    tz_opts = "".join(
        f'<option value="{html.escape(t, quote=True)}" {"selected" if t == tz_name else ""}>{html.escape(t)}</option>'
        for t in SUPPORTED_TIMEZONES
    )
    body = f"""
            <div class="card">
              <div class="card-head">
                <h3>Пары (Пульт / Кондиционер)</h3>
                <a class="btn primary" href="/settings?tab=settings&pair_id=__new__">+ Добавить пару</a>
              </div>
              {pairs_list_html}
            </div>

            <div class="card">
              <h3>Общие настройки</h3>
              <form method="post" action="/settings?tab=settings" class="inline-row">
                <input type="hidden" name="action" value="save_tz">
                <span class="inline-lbl">Часовой пояс:</span>
                <select name="tz_name" aria-label="Часовой пояс" style="width:auto;min-width:200px;">{tz_opts}</select>
                <button type="submit" class="btn primary">Сохранить</button>
              </form>
            </div>

            <div class="card">
              <h3>Сезон</h3>
              <form method="post" action="/settings?tab=settings">
                <input type="hidden" name="action" value="save_season_dates">
                <div class="season-rows">
                  <div class="season-row">
                    <span class="season-lbl">Зима</span>
                    <select name="winter_start" aria-label="Зима с">{_month_select_opts(s_cfg.get('winter_start'))}</select>
                    <select name="winter_end" aria-label="Зима по">{_month_select_opts(s_cfg.get('winter_end'))}</select>
                  </div>
                  <div class="season-row">
                    <span class="season-lbl">Лето</span>
                    <select name="summer_start" aria-label="Лето с">{_month_select_opts(s_cfg.get('summer_start'))}</select>
                    <select name="summer_end" aria-label="Лето по">{_month_select_opts(s_cfg.get('summer_end'))}</select>
                  </div>
                </div>
                <div style="margin-top:10px;">
                  <button type="submit" class="btn primary">Сохранить</button>
                </div>
              </form>
            </div>

            <div class="card">
              <h3>Резервное копирование</h3>
              <div class="inline-row" style="justify-content:space-between;gap:12px;">
                <a class="btn muted-btn" href="/api/v1/settings/backup?download=1">Выгрузить все настройки</a>
                <a class="btn muted-btn" href="/api/v1/report?download=1&hours=24">Скачать отчёт телеметрии (24 ч, .md)</a>
                <button type="button" class="btn muted-btn" onclick="var b=document.getElementById('restore-settings-box');b.style.display=(b.style.display==='none'?'block':'none');">Загрузить все настройки</button>
              </div>
              <div id="restore-settings-box" style="display:none;margin-top:12px;padding:12px;background:#fff8c5;border:1px solid #d4a72c;border-radius:8px;">
                <form method="post" action="/settings?tab=settings" class="inline-row" onsubmit="return submitAllSettingsRestore(this);">
                  <input type="hidden" name="action" value="restore_all_settings">
                  <input type="hidden" name="settings_backup_text" value="">
                  <input type="file" accept=".json" id="settings-restore-input" style="width:auto;max-width:280px;">
                  <button type="submit" class="btn danger">Загрузить с перезаписью</button>
                </form>
                <p class="muted" style="margin-top:8px;color:#6f4f00;">Внимание: загрузка полностью перезапишет все текущие пары, пульты, кондиционеры, ИК-коды, профили и правила, а также удалит телеметрию отсутствующих в файле пар.</p>
              </div>
            </div>
            """
    return body, None
# BUILD_END: bld-20261224T1240Z-7b4e9a2f | smart_ic_local_bridge/src/ui_settings.py | settings tab, pair editor, and IR preset configurator
