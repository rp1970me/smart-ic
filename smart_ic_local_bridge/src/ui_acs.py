# FILE_BUILD: bld-20261231T1210Z-7b2e4d9a | smart_ic_local_bridge/src/ui_acs.py
import html
import json
from typing import Any

from ha_client import resolve_ir_b64
from ui_common import _IR_BUTTONS, load_builtin_ir_presets_grouped


def _render_ir_config_view(
    ac_obj: dict[str, Any],
    all_acs: list[dict[str, Any]],
    ha_catalog: dict[str, Any] | None = None,
    *,
    pair_id: str = "",
    pair_remote_eid: str = "",
    prefill_remote_eid: str = "",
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
    eff_remote_eid = pair_remote_eid or prefill_remote_eid
    remote_choices: list[tuple[str, str]] = []
    if eff_remote_eid:
        remote_choices.append((eff_remote_eid, f"{eff_remote_eid} (пульт пары)"))
    for r in cat.get("ir_remotes") or []:
        r_name = str(r.get("name") or "")
        for reid in r.get("remote_entities") or []:
            if reid and reid != eff_remote_eid:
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

        rem_opts_items = "".join(
            f'<option value="{html.escape(eid, quote=True)}" {"selected" if eid == eff_remote_eid else ""}>{html.escape(lbl)}</option>'
            for eid, lbl in remote_choices
        )
        if not pair_id:
            rem_opts = '<option value="">— выберите пульт —</option>' + rem_opts_items
        else:
            rem_opts = rem_opts_items or '<option value="">— нет доступных пультов —</option>'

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
                  <button type="submit" id="btn-ir-test-{cmd_alias}" class="btn" onclick="document.getElementById('ir-act-{cmd_alias}').value='ir_button_test';">Проверить</button>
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
    top_rem_opts_items = "".join(
        f'<option value="{html.escape(eid, quote=True)}" {"selected" if eid == eff_remote_eid else ""}>{html.escape(lbl)}</option>'
        for eid, lbl in remote_choices
    )
    top_rem_opts = (
        (top_rem_opts_items or '<option value="">— пульт не задан —</option>')
        if pair_id
        else ('<option value="">— выберите пульт —</option>' + top_rem_opts_items)
    )
    top_rem_dis = " disabled" if pair_id else ""
    top_remote_html = f"""
        <div style="margin-top:10px;padding-top:10px;border-top:1px solid #d0d7de;">
          <div class="inline-row">
            <span class="inline-lbl">Пульт для проверки и обучения:</span>
            <select id="ir-top-remote-select" style="width:auto;min-width:260px;" onchange="syncIrTopRemote(this.value);"{top_rem_dis}>{top_rem_opts}</select>
          </div>
        </div>
        """
    return f"""
    <div class="card">
      <div class="card-head">
        <div>
          <h3>Настройка ИК-кодов</h3>
          <div class="muted">Кондиционер: <strong>{html.escape(ac_name)}</strong> · Алиас: <code>{ac_q}</code></div>
        </div>
      </div>
      {top_remote_html}
      {apply_all_html}
    </div>
    {"".join(blocks_html)}
    """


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


def _build_ac_ir_summary(ac_obj: dict[str, Any] | None) -> str:
    if not ac_obj:
        return "Кондиционер не выбран"
    try:
        modes = json.loads(str(ac_obj.get("ir_cmd_modes_json") or "{}"))
        if not isinstance(modes, dict):
            modes = {}
    except Exception:
        modes = {}
    parts: list[str] = []
    for cmd_k, label, pf, bf in (
        ("on_winter", "Обогрев", "ir_pronto_winter", "ir_b64_winter"),
        ("on_summer", "Охлаждение", "ir_pronto_summer", "ir_b64_summer"),
        ("off", "Выкл", "ir_pronto_off", "ir_b64_off"),
    ):
        pronto = str(ac_obj.get(pf) or "").strip()
        b64 = str(ac_obj.get(bf) or "").strip()
        m = str(modes.get(cmd_k) or "").strip().lower()
        if not m:
            m = "manual" if (pronto or b64) else "existing"
        if m == "existing":
            parts.append(f"{label}: из HA")
        elif not pronto and not b64:
            parts.append(f"{label}: не задан")
        else:
            try:
                ok_ir = bool(resolve_ir_b64(pronto_hex=pronto, b64_code=b64))
                parts.append(f"{label}: {'готов' if ok_ir else 'ошибка'}")
            except Exception:
                parts.append(f"{label}: ошибка")
    return " · ".join(parts)


def _render_acs_section(
    saved_acs: list[dict[str, Any]],
    *,
    ac_alias: str = "",
) -> tuple[str, list[tuple[str, str]]]:
    if not ac_alias:
        rows: list[str] = []
        for a in saved_acs:
            aa = str(a.get("ac_alias") or "")
            aa_q = html.escape(aa, quote=True)
            a_name = str(a.get("ac_name") or aa)
            vendor = str(a.get("ir_vendor") or "").strip()
            a_cls, a_lbl = _compute_ac_dot_status(a, is_new=False)
            sub = f"{aa} · {vendor}" if vendor else aa
            rows.append(
                f'<div class="pair-item">'
                f'<div class="inline-row" style="gap:8px;">'
                f'<span class="rem-status-dot st-{html.escape(a_cls)}" title="{html.escape(a_lbl)}"></span>'
                f'<div><div class="pair-title">{html.escape(a_name)}</div>'
                f'<div class="muted"><code>{html.escape(sub)}</code></div></div>'
                f'</div>'
                f'<div class="pair-acts">'
                f'<a class="btn sm" data-testid="ac-ir-{aa_q}" href="/settings?tab=settings&section=acs&view=ir&ac_alias={aa_q}">ИК-коды</a>'
                f'<a class="btn sm" data-testid="ac-edit-{aa_q}" href="/settings?tab=settings&section=acs&ac_alias={aa_q}">Редактировать</a>'
                f'</div>'
                f'</div>'
            )
        list_html = "".join(rows) if rows else '<p class="muted">Сохранённых кондиционеров пока нет.</p>'
        body = f"""
        <div class="card">
          <div class="card-head">
            <h3>Кондиционеры и команды управления</h3>
            <a class="btn primary" href="/settings?tab=settings&section=acs&ac_alias=__new__">+ Добавить кондиционер</a>
          </div>
          {list_html}
        </div>
        """
        return body, [("Настройки", "/settings?tab=settings"), ("Кондиционеры и команды управления", "")]

    is_new = ac_alias == "__new__"
    ac_obj = None if is_new else next((a for a in saved_acs if str(a.get("ac_alias") or "") == ac_alias), None)
    if not is_new and ac_obj is None:
        return (
            '<div class="card"><p class="muted">Кондиционер не найден.</p></div>',
            [("Настройки", "/settings?tab=settings"), ("Кондиционеры и команды управления", "/settings?tab=settings&section=acs"), ("Не найден", "")],
        )
    cur_ac_name = str(ac_obj.get("ac_name") or "") if ac_obj else ""
    cur_ac_alias_val = str(ac_obj.get("ac_alias") or "") if ac_obj else ""
    cur_ac_vendor = str(ac_obj.get("ir_vendor") or "") if ac_obj else ""
    a_cls, a_lbl = _compute_ac_dot_status(ac_obj, is_new=is_new)
    ac_q = html.escape(cur_ac_alias_val, quote=True)
    det_btn = (
        f'<a class="btn sm" id="btn-ac-detail" href="/settings?tab=settings&section=acs&view=ir&ac_alias={ac_q}">Детально (ИК-коды)</a>'
        if not is_new
        else '<a class="btn sm disabled" id="btn-ac-detail" href="#" onclick="return false;" title="Сначала сохраните кондиционер" style="pointer-events:none;opacity:.5;">Детально (ИК-коды)</a>'
    )
    del_btn = (
        '<button type="button" class="btn sm danger" id="btn-ac-del" data-confirm-msg="Удалить этот кондиционер и все его сохранённые ИК-коды?" data-confirm-form="pair-form" data-confirm-action-id="pair-action" data-confirm-action-val="delete_ac" data-confirm-label="Удалить">Удалить</button>'
        if not is_new
        else ""
    )
    title = "Новый кондиционер" if is_new else f"Кондиционер: {cur_ac_name or cur_ac_alias_val}"
    body = f"""
    <div class="card">
      <div class="card-head">
        <div class="inline-row" style="gap:8px;">
          <span id="ac-status-dot" class="rem-status-dot st-{html.escape(a_cls)}" title="{html.escape(a_lbl)}"></span>
          <h3 style="margin:0;">{html.escape(title)}</h3>
        </div>
      </div>
      <form method="post" action="/settings?tab=settings&section=acs" id="pair-form">
        <input type="hidden" name="action" id="pair-action" value="save_ac">
        <input type="hidden" name="section" value="acs">
        <input type="hidden" name="orig_ac_alias" id="inp-orig-ac-alias" value="{ac_q}">
        <div class="section-box" id="ac-obj-box" style="display:block;margin-bottom:12px;">
          <div class="section-title">Кондиционер</div>
          <div class="grid3">
            <label>Название: <input type="text" name="device_name" id="inp-ac-name" value="{html.escape(cur_ac_name)}" placeholder="Спальня"></label>
            <label>Алиас: <input type="text" name="ir_device_name" id="inp-ac-alias" value="{ac_q}" placeholder="lg_bedroom"></label>
            <label>Вендор: <input type="text" name="ir_vendor" id="inp-ac-vendor" value="{html.escape(cur_ac_vendor)}" placeholder="LG"></label>
          </div>
          <div class="obj-actions">
            <button type="submit" class="btn sm primary" onclick="document.getElementById('pair-action').value='save_ac';">Сохранить</button>
            {det_btn}
            {del_btn}
          </div>
        </div>
      </form>
    </div>
    """
    return body, [
        ("Настройки", "/settings?tab=settings"),
        ("Кондиционеры и команды управления", "/settings?tab=settings&section=acs"),
        (title, ""),
    ]

# BUILD_END: bld-20261231T1210Z-7b2e4d9a | smart_ic_local_bridge/src/ui_acs.py | extract air conditioner and IR configuration UI views
