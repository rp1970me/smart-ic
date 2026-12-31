# FILE_BUILD: bld-20261231T1105Z-3f9b2e1c | smart_ic_local_bridge/src/ui_profiles.py
import html
import json
from typing import Any

from local_storage import (
    StateStore,
    default_ic_regulation_rule,
    diff_rule_from_profile,
    is_rule_matching_profile,
)
from ui_common import _fmt_local_ts, _render_device_selector
from utils import normalize_hhmm, safe_float, safe_int


def _render_profiles_tab(
    store: StateStore,
    devices: list[dict[str, Any]],
    profiles: list[dict[str, Any]],
    sel_dev: dict[str, Any] | None,
    tz: Any,
) -> str:
    backup_restore_footer = """
    <div class="card">
      <div class="inline-row" style="justify-content:space-between;gap:12px;">
        <a class="btn muted-btn" href="/api/v1/profiles/backup?download=1">Сохранить все профили в файл</a>
        <button type="button" class="btn muted-btn" onclick="var b=document.getElementById('restore-prof-box');b.style.display=(b.style.display==='none'?'block':'none');">Восстановить все профили из файла</button>
      </div>
      <div id="restore-prof-box" style="display:none;margin-top:12px;padding:12px;background:#f6f8fa;border:1px solid #d0d7de;border-radius:8px;">
        <form method="post" action="/settings?tab=settings&section=profiles" class="inline-row" onsubmit="return submitProfileRestore(this);">
          <input type="hidden" name="action" value="restore_profiles">
          <input type="hidden" name="profiles_backup_text" value="">
          <input type="file" accept=".json,.txt" id="profile-restore-input" style="width:auto;max-width:280px;">
          <button type="submit" class="btn primary">Загрузить</button>
        </form>
        <p class="muted" style="margin-top:8px;">Восстановление добавляет профили к существующим (append). При совпадении названия к нему добавляется GUID профиля.</p>
      </div>
    </div>
    """

    if not sel_dev:
        return (
            '<div class="card"><p class="muted">Добавьте хотя бы одну пару на вкладке «Настройки», чтобы настраивать параметры и профили.</p></div>'
            + backup_restore_footer
        )

    dev_id = str(sel_dev.get("device_id") or "")
    dev_q = html.escape(dev_id, quote=True)
    rule = store.get_regulation_rule(dev_id) or default_ic_regulation_rule(dev_id, str(sel_dev.get("device_name") or dev_id))

    cur_profile_id = str(rule.get("profile_id") or "").strip()
    matched_prof = next((p for p in profiles if str(p.get("profile_id") or "") == cur_profile_id), None)
    is_modified = bool(matched_prof and not is_rule_matching_profile(sel_dev, rule, matched_prof))

    diff_badge = ""
    if is_modified:
        diffs = diff_rule_from_profile(sel_dev, rule, matched_prof)
        diff_items = "".join(
            f'<li><code>{html.escape(d["field"])}</code> ({html.escape(d["label"])}): '
            f'<b>{html.escape(d["old"])}</b> &rarr; <b>{html.escape(d["new"])}</b></li>'
            for d in diffs
        )
        diff_body = f"<ul>{diff_items}</ul>" if diff_items else "<div>Параметры отличаются от сохранённого профиля.</div>"
        cnt_lbl = f" ({len(diffs)})" if diffs else ""
        diff_badge = (
            '<div style="margin-top:8px">'
            f'<button type="button" class="badge warn badge-btn" aria-expanded="false" '
            "onclick=\"var p=document.getElementById('profDiffPop');if(!p)return;var o=p.classList.toggle('open');this.setAttribute('aria-expanded',o?'true':'false');\">"
            f'Настройки изменены вручную{cnt_lbl} &#9662;</button>'
            f'<div id="profDiffPop" class="diff-pop"><div>Отличия от профиля (<b>было</b> &rarr; <b>стало</b>):</div>{diff_body}</div>'
            "</div>"
        )

    selector_html = _render_device_selector("settings", devices, dev_id, extra_html=diff_badge, section="profiles")

    season = str(sel_dev.get("season_mode") or "winter").strip().lower()
    target_t = safe_float(sel_dev.get("target_temp_c"), 24.0)
    win_start = normalize_hhmm(rule.get("window_start")) or "22:00"
    win_end = normalize_hhmm(rule.get("window_end")) or "10:00"
    temp_off = safe_float(rule.get("temp_offset_c"), 0.0)
    hyst = max(0.1, safe_float(rule.get("hysteresis_c"), 1.0))
    overshoot_m = max(0.2, safe_float(rule.get("overshoot_margin_c"), 2.0))
    pred_on = bool(rule.get("predictive_enabled", True))
    auto_on = bool(rule.get("auto_enabled", True))
    manual_run = bool(rule.get("manual_run", False))
    look_ahead_m = safe_int(rule.get("look_ahead_minutes"), 15)
    ols_win_m = safe_int(rule.get("ols_window_minutes"), 30)
    min_r2_v = round(safe_float(rule.get("min_r2"), 0.55), 2)
    min_slope_v = round(safe_float(rule.get("min_slope_c_h"), 0.15), 2)
    min_pts_v = safe_int(rule.get("min_points"), 5)
    smooth_pts_v = safe_int(rule.get("smooth_points"), 3)
    min_hold_m = safe_int(rule.get("min_hold_minutes"), 15)
    startup_delay_m = safe_int(rule.get("startup_delay_minutes"), 5)
    max_on_m = safe_int(rule.get("max_on_minutes"), 90)
    max_off_m = safe_int(rule.get("max_off_minutes"), 0)
    plateau_chk_m = safe_int(rule.get("plateau_check_minutes"), 45)
    plateau_slope_v = round(safe_float(rule.get("plateau_slope_c_h"), 0.08), 2)
    plateau_rest_m = safe_int(rule.get("plateau_rest_minutes"), 35)
    grad_delta_v = round(safe_float(rule.get("gradient_check_min_delta_c"), 0.1), 2)
    max_retry_v = safe_int(rule.get("max_retry_count"), 3)

    params_card = f"""
    <div class="card">
      <h3>Параметры регулирования</h3>
      <form method="post" action="/settings?tab=settings&section=profiles&device_id={dev_q}" id="params-form">
        <input type="hidden" name="action" value="control_params">
        <input type="hidden" name="device_id" value="{dev_q}">
        <input type="hidden" name="sub_action" id="params-sub-action" value="save">
        <div class="grid2">
          <label>Начало окна регулирования: <input type="time" id="inp-win-start" name="win_start" value="{html.escape(win_start)}" {'disabled' if manual_run else ''}></label>
          <label>Конец окна регулирования: <input type="time" name="win_end" value="{html.escape(win_end)}"></label>
          <label class="chk" style="grid-column:1 / -1;"><input type="checkbox" id="chk-manual-run" name="manual_run" value="1" {'checked' if manual_run else ''} onchange="var ws=document.getElementById('inp-win-start');if(ws)ws.disabled=this.checked;"> Ручной запуск цикла (игнорировать начало окна)</label>
          <label>Сезонный режим:
            <select name="season_mode">
              <option value="winter" {'selected' if season != 'summer' else ''}>Зима (обогрев)</option>
              <option value="summer" {'selected' if season == 'summer' else ''}>Лето (охлаждение)</option>
            </select>
          </label>
          <label>Целевая температура (°C): <input type="number" name="target_temp_c" min="16" max="30" step="0.5" value="{target_t}"></label>
          <label>Калибровка датчика (°C): <input type="number" name="temp_offset_c" min="-10" max="10" step="0.1" value="{temp_off}"></label>
          <label>Гистерезис (°C): <input type="number" name="hysteresis_c" min="0.1" max="5" step="0.1" value="{hyst}"></label>
          <label class="chk"><input type="checkbox" name="auto_enabled" value="1" {'checked' if auto_on else ''}> Авторегулирование</label>
        </div>
        <details class="adv">
          <summary>Расширенные параметры: предиктор, циклы и плато</summary>
          <div style="margin-top:10px;">
            <label class="chk" style="margin-bottom:8px;">
              <input type="checkbox" name="predictive_enabled" value="1" {'checked' if pred_on else ''}> Упреждающее выключение по тренду температуры
            </label>
            <div class="grid2">
              <label>Горизонт прогноза (мин): <input type="number" name="look_ahead_minutes" min="0" max="60" value="{look_ahead_m}"></label>
              <label>Окно анализа тренда (мин): <input type="number" name="ols_window_minutes" min="10" max="180" step="5" value="{ols_win_m}"></label>
              <label>Мин. достоверность R²: <input type="number" name="min_r2" min="0.1" max="0.99" step="0.05" value="{min_r2_v}"></label>
              <label>Мин. скорость (°C/ч): <input type="number" name="min_slope_c_h" min="0.05" max="5" step="0.05" value="{min_slope_v}"></label>
              <label>Мин. точек замера: <input type="number" name="min_points" min="3" max="30" value="{min_pts_v}"></label>
              <label>Точек сглаживания: <input type="number" name="smooth_points" min="1" max="10" value="{smooth_pts_v}"></label>
              <label>Мин. удержание (мин): <input type="number" name="min_hold_minutes" min="5" max="120" value="{min_hold_m}"></label>
              <label>Задержка старта (мин): <input type="number" name="startup_delay_minutes" min="0" max="60" value="{startup_delay_m}"></label>
              <label>Макс. время работы (мин): <input type="number" name="max_on_minutes" min="0" max="360" value="{max_on_m}"></label>
              <label>Макс. пауза (мин): <input type="number" name="max_off_minutes" min="0" max="360" value="{max_off_m}"></label>
              <label>Проверка плато (мин): <input type="number" name="plateau_check_minutes" min="0" max="240" value="{plateau_chk_m}"></label>
              <label>Порог плато (°C/ч): <input type="number" name="plateau_slope_c_h" min="0.01" max="1" step="0.01" value="{plateau_slope_v}"></label>
              <label>Пауза после плато (мин): <input type="number" name="plateau_rest_minutes" min="5" max="180" value="{plateau_rest_m}"></label>
              <label>Запас отсечки (°C): <input type="number" name="overshoot_margin_c" min="0.2" max="10" step="0.1" value="{overshoot_m}"></label>
              <label>Мин. сдвиг градиента (°C): <input type="number" name="gradient_check_min_delta_c" min="0.0" max="2" step="0.05" value="{grad_delta_v}"></label>
              <label>Макс. повторов команды: <input type="number" name="max_retry_count" min="0" max="10" value="{max_retry_v}"></label>
            </div>
          </div>
        </details>
        <input type="hidden" name="target_profile_id" value="{html.escape(cur_profile_id if matched_prof else '', quote=True)}">
        <div class="row" style="margin-top:12px;">
          <button type="submit" class="btn primary" onclick="document.getElementById('params-sub-action').value='save';">Сохранить</button>
          <button id="btn-prof-update" type="submit" class="btn" {'' if matched_prof else 'disabled title="Сначала примените профиль ниже"'} onclick="document.getElementById('params-sub-action').value='update_profile';">Обновить профиль</button>
          <button type="button" id="btn-prof-create-toggle" class="btn" onclick="var b=document.getElementById('create-prof-box');b.style.display=(b.style.display==='none'?'block':'none');">Создать профиль</button>
        </div>
        <div id="create-prof-box" style="display:none;margin-top:12px;padding:12px;background:#f6f8fa;border:1px solid #d0d7de;border-radius:8px;">
          <div class="grid2">
            <label>Название профиля: <input type="text" name="new_profile_name" maxlength="80" placeholder="Например: Гостиная (зима)"></label>
            <label>Описание: <input type="text" name="new_profile_description" maxlength="400" placeholder="Необязательно"></label>
          </div>
          <div class="row" style="margin-top:10px;">
            <button type="submit" id="btn-prof-create-submit" class="btn primary" onclick="document.getElementById('params-sub-action').value='create_profile';">Сохранить как новый профиль</button>
          </div>
        </div>
      </form>
    </div>
    """

    usages_map = store.get_all_room_profile_usages()
    opts_list = [f'<option value="" {"selected" if not matched_prof else ""}>— Не выбран —</option>']
    prof_meta: dict[str, dict[str, Any]] = {"": {"desc": "", "season": "—", "created": "—", "name": "", "used_by": []}}
    for p in profiles:
        pid = str(p.get("profile_id") or "")
        pname = str(p.get("profile_name") or pid)
        sel_attr = "selected" if matched_prof and pid == cur_profile_id else ""
        opts_list.append(f'<option value="{html.escape(pid, quote=True)}" {sel_attr}>{html.escape(pname)}</option>')
        p_season = str(p.get("season_mode") or "winter").strip().lower()
        prof_meta[pid] = {
            "name": pname,
            "desc": str(p.get("description") or ""),
            "season": "Лето (охлаждение)" if p_season == "summer" else "Зима (обогрев)",
            "created": _fmt_local_ts(p.get("created_at") or p.get("updated_at"), tz),
            "used_by": usages_map.get(pid) or [],
        }
    active_pid = cur_profile_id if matched_prof else ""
    first_info = prof_meta.get(active_pid, {"desc": "", "season": "—", "created": "—", "name": ""})
    meta_json = html.escape(json.dumps(prof_meta, ensure_ascii=False))

    has_sel = bool(matched_prof)
    dis_attr = "" if has_sel else "disabled"
    desc_text = str(first_info.get("desc") or "").strip()
    desc_span_html = (
        f'<span id="ctrl_profile_desc">{html.escape(desc_text)}</span>'
        if desc_text
        else '<span id="ctrl_profile_desc" class="muted">Описание не задано</span>'
    )
    profiles_card = (
        '<div class="card"><h3>Профили</h3><p class="muted">Сохранённых профилей пока нет.</p></div>'
        if not profiles
        else f"""
        <div class="card">
          <h3>Профили</h3>
          <form method="post" action="/settings?tab=settings&section=profiles&device_id={dev_q}" id="prof-manage-form">
            <input type="hidden" name="device_id" value="{dev_q}">
            <input type="hidden" name="action" id="prof-manage-action" value="control_apply_profile">
            <label>Профиль:
              <select id="ctrl_room_profile" name="profile_id" data-profiles="{meta_json}" onchange="onProfileSelectChange(this);">
                {"".join(opts_list)}
              </select>
            </label>
            <div class="muted" style="margin-top:8px;">Сезон: <strong id="ctrl_profile_season">{html.escape(first_info['season'])}</strong> · Обновлён: <strong id="ctrl_profile_created">{html.escape(first_info['created'])}</strong></div>
            <div id="prof-desc-wrap" style="margin-top:8px;">
              <div id="prof-desc-view" style="display:flex;align-items:flex-start;gap:8px;">
                <div class="prof-desc-plate" style="flex:1 1 auto;min-width:0;background:#f6f8fa;border:1px solid #d0d7de;border-radius:8px;padding:7px 10px;min-height:34px;box-sizing:border-box;display:flex;align-items:center;font-size:13px;line-height:1.4;color:#24292f;word-break:break-word;">
                  {desc_span_html}
                </div>
                <button id="btn-prof-edit-desc" type="button" class="btn sm" {dis_attr} title="Редактировать описание профиля" aria-label="Редактировать описание профиля" style="flex:0 0 auto;width:34px;height:34px;min-width:34px;padding:0;line-height:1;" onclick="toggleProfileDescEdit(true);">&#9998;</button>
              </div>
              <div id="prof-desc-edit-box" style="display:none;flex-direction:column;padding:6px 8px;background:#f6f8fa;border:1px solid #d0d7de;border-radius:8px;box-sizing:border-box;width:100%;">
                <textarea id="inp-prof-desc" name="new_profile_description" maxlength="400" rows="2" placeholder="Описание профиля" onkeydown="if(event.key==='Escape'){{event.preventDefault();toggleProfileDescEdit(false,true);}}" style="width:100%;flex:1 1 auto;min-height:36px;resize:vertical;margin:0;box-sizing:border-box;font-family:inherit;font-size:13px;line-height:1.4;padding:6px 8px;">{html.escape(first_info['desc'])}</textarea>
                <div style="display:flex;justify-content:flex-end;gap:6px;margin-top:6px;flex:0 0 auto;">
                  <button type="submit" class="btn sm primary" onclick="document.getElementById('prof-manage-action').value='profile_update_desc';">Сохранить</button>
                  <button type="button" class="btn sm" onclick="toggleProfileDescEdit(false, true);">Отмена</button>
                </div>
              </div>
            </div>

            <div class="inline-row" style="margin-top:12px;">
              <button id="btn-prof-apply" type="submit" class="btn primary" {dis_attr} onclick="document.getElementById('prof-manage-action').value='control_apply_profile';">Применить</button>
              <input id="inp-prof-rename" type="text" name="new_profile_name" maxlength="80" placeholder="Новое название" style="width:200px;">
              <button id="btn-prof-rename" type="submit" class="btn" {dis_attr} onclick="document.getElementById('prof-manage-action').value='profile_rename';">Переименовать</button>
              <button id="btn-prof-delete" type="button" class="btn danger" {dis_attr} onclick="confirmDeleteProfile();">Удалить</button>
            </div>
          </form>
        </div>
        """
    )

    return selector_html + params_card + profiles_card + backup_restore_footer
# BUILD_END: bld-20261231T1105Z-3f9b2e1c | smart_ic_local_bridge/src/ui_profiles.py | add id attributes to profile creation buttons
