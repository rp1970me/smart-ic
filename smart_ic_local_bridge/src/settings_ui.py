# FILE_BUILD: bld-20261221T0900Z-e4a7b2c1 | smart_ic_local_bridge/src/settings_ui.py
import html
import json
import math
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from config import SUPPORTED_TIMEZONES
from local_storage import (
    StateStore,
    default_ic_regulation_rule,
    device_row_to_ui_dict,
    diff_rule_from_profile,
    is_rule_matching_profile,
    load_builtin_ir_presets,
)
from utils import apply_ingress_prefix, normalize_hhmm, parse_utc_dt, safe_float, safe_int

_VALID_TABS = ("control", "params", "profiles", "history", "settings")

_ONBOARDING_HTML_PATH = Path(__file__).resolve().parent / "assets" / "onboarding.html"


def _load_onboarding_html() -> str:
    try:
        if _ONBOARDING_HTML_PATH.exists():
            return _ONBOARDING_HTML_PATH.read_text(encoding="utf-8")
    except OSError:
        pass
    return "<p>Добавьте пару «пульт + датчик» на вкладке «Настройки».</p>"


def _fmt_local_ts(raw_ts: Any, tz: Any) -> str:
    dt = parse_utc_dt(raw_ts)
    if dt is None:
        return "—"
    return dt.astimezone(tz).strftime("%Y-%m-%d %H:%M")


def _build_temp_svg(points: list[dict[str, Any]], tz: Any) -> str:
    valid = [p for p in points if p.get("temperature_c") is not None and math.isfinite(float(p["temperature_c"]))]
    if len(valid) < 2:
        return '<div style="padding:18px;text-align:center;color:#57606a;font-size:13px;">Недостаточно точек температуры для графика.</div>'
    vals = [float(p["temperature_c"]) for p in valid]
    ymin = min(vals) - 0.5
    ymax = max(vals) + 0.5
    if ymax - ymin < 1.0:
        ymax = ymin + 1.0
    w, h, pad = 680, 180, 28
    coords: list[str] = []
    n = len(valid)
    for i, p in enumerate(valid):
        x = pad + (w - 2 * pad) * (i / max(1, n - 1))
        y = h - pad - (h - 2 * pad) * ((float(p["temperature_c"]) - ymin) / (ymax - ymin))
        coords.append(f"{x:.1f},{y:.1f}")
    first_dt = parse_utc_dt(valid[0].get("ts"))
    last_dt = parse_utc_dt(valid[-1].get("ts"))
    t0_s = first_dt.astimezone(tz).strftime("%H:%M") if first_dt else ""
    t1_s = last_dt.astimezone(tz).strftime("%H:%M") if last_dt else ""
    return (
        f'<svg viewBox="0 0 {w} {h}" style="width:100%;height:auto;background:#fbfcfd;border:1px solid #d0d7de;border-radius:8px;">'
        f'<polyline fill="none" stroke="#1f6feb" stroke-width="2.2" points="{" ".join(coords)}" />'
        f'<text x="{pad}" y="16" font-size="11" fill="#57606a">max {max(vals):.1f} °C</text>'
        f'<text x="{pad}" y="{h - 6}" font-size="11" fill="#57606a">min {min(vals):.1f} °C ({t0_s} — {t1_s})</text>'
        f"</svg>"
    )


def _render_validation_box(val_res: dict[str, Any] | None) -> str:
    if not isinstance(val_res, dict):
        return ""
    errs = val_res.get("errors") or []
    warns = val_res.get("warnings") or []
    infos = val_res.get("info") or []
    parts: list[str] = []
    if errs:
        items = "".join(f"<li>{html.escape(str(e))}</li>" for e in errs)
        parts.append(f'<div class="alert err"><strong>Ошибки:</strong><ul>{items}</ul></div>')
    if warns:
        items = "".join(f"<li>{html.escape(str(w))}</li>" for w in warns)
        parts.append(f'<div class="alert warn"><strong>Предупреждения:</strong><ul>{items}</ul></div>')
    if infos:
        items = "".join(f"<li>{html.escape(str(i))}</li>" for i in infos)
        parts.append(f'<div class="alert ok"><strong>Проверка пройдена:</strong><ul>{items}</ul></div>')
    if not parts:
        parts.append('<div class="alert ok">Настройки корректны, замечаний не найдено.</div>')
    return "".join(parts)


def _render_device_selector(tab: str, devices: list[dict[str, Any]], sel_id: str) -> str:
    opts = "".join(
        f'<option value="{html.escape(str(d["device_id"]), quote=True)}" {"selected" if d["device_id"] == sel_id else ""}>{html.escape(str(d["device_name"]))}</option>'
        for d in devices
    )
    return (
        f'<div class="card">'
        f'<form method="get" action="/settings" class="inline-row">'
        f'<input type="hidden" name="tab" value="{html.escape(tab, quote=True)}">'
        f'<span class="inline-lbl">Устройство:</span>'
        f'<select name="device_id" onchange="this.form.submit()">{opts}</select>'
        f"</form></div>"
    )


def _render_profiles_tab(
    store: StateStore,
    devices: list[dict[str, Any]],
    profiles: list[dict[str, Any]],
    sel_dev: dict[str, Any] | None,
    tz: Any,
) -> str:
    cur_rule_pid = ""
    if sel_dev:
        _cur_rule = store.get_regulation_rule(str(sel_dev.get("device_id") or "")) or {}
        cur_rule_pid = str(_cur_rule.get("profile_id") or "").strip()
    cur_matched = next((p for p in profiles if str(p.get("profile_id") or "") == cur_rule_pid), profiles[0] if profiles else None)
    sel_dev_q = html.escape(str(sel_dev.get("device_id") or ""), quote=True) if sel_dev else ""
    manage_prof_html = ""
    if profiles and cur_matched:
        cur_mpid = str(cur_matched.get("profile_id") or "")
        cur_mpname = str(cur_matched.get("profile_name") or cur_mpid)
        manage_opts = "".join(
            f'<option value="{html.escape(str(p["profile_id"]), quote=True)}" data-name="{html.escape(str(p["profile_name"]), quote=True)}" {"selected" if str(p["profile_id"]) == cur_mpid else ""}>{html.escape(str(p["profile_name"]))}</option>'
            for p in profiles
        )
        manage_prof_html = f"""
        <hr style="border:none;border-top:1px solid #eaeef2;margin:12px 0;">
        <div class="inline-row" style="justify-content:space-between;">
          <form method="post" action="/settings?tab=profiles&device_id={sel_dev_q}" class="inline-row">
            <input type="hidden" name="action" value="profile_rename">
            <input type="hidden" name="device_id" value="{sel_dev_q}">
            <span class="inline-lbl">Профиль:</span>
            <select id="prof_manage_select" name="profile_id" onchange="var o=this.options[this.selectedIndex];var r=document.getElementById('prof_rename_input');var d=document.getElementById('prof_delete_id');if(r&&o)r.value=o.getAttribute('data-name')||'';if(d)d.value=this.value;">{manage_opts}</select>
            <input id="prof_rename_input" type="text" name="new_profile_name" value="{html.escape(cur_mpname, quote=True)}" required maxlength="80" placeholder="Новое название">
            <button type="submit" class="btn">Rename</button>
          </form>
          <form method="post" action="/settings?tab=profiles&device_id={sel_dev_q}" class="inline-row" onsubmit="return confirm('Удалить выбранный профиль?');">
            <input type="hidden" name="action" value="profile_delete">
            <input type="hidden" name="device_id" value="{sel_dev_q}">
            <input id="prof_delete_id" type="hidden" name="profile_id" value="{html.escape(cur_mpid, quote=True)}">
            <button type="submit" class="btn danger">Delete</button>
          </form>
        </div>
        """

    backup_restore_card = f"""
    <div class="card">
      <div class="card-head">
        <h3>Управление профилями (Backup / Restore / Rename / Delete)</h3>
        <a class="btn" href="/api/v1/profiles/backup?download=1">Backup профилей (.json)</a>
      </div>
      <p class="muted">Восстановление загружает только параметры профилей из JSON-бэкапа или облачной выгрузки <code>ydb_ic_room_profiles_*.txt</code> (привязки устройств игнорируются).</p>
      <form method="post" action="/settings?tab=profiles&device_id={sel_dev_q}" class="inline-row" onsubmit="return submitProfileRestore(this);">
        <input type="hidden" name="action" value="restore_profiles">
        <input type="hidden" name="profiles_backup_text" value="">
        <input type="file" accept=".json,.txt" id="profile-restore-input">
        <button type="submit" class="btn primary">Restore профилей</button>
      </form>
      {manage_prof_html}
    </div>
    """

    if not sel_dev:
        prof_rows = "".join(
            f"<tr><td><code>{html.escape(str(p['profile_id']))}</code></td><td>{html.escape(str(p['profile_name']))}</td>"
            f"<td>{html.escape(_fmt_local_ts(p.get('updated_at'), tz))}</td></tr>"
            for p in profiles
        ) or '<tr><td colspan="3" class="muted">Профилей пока нет.</td></tr>'
        return (
            backup_restore_card
            + f'<div class="card"><h3>Сохранённые профили</h3><table><thead><tr><th>ID</th><th>Название</th><th>Обновлён</th></tr></thead><tbody>{prof_rows}</tbody></table>'
            '<p class="muted" style="margin-top:10px;">Добавьте хотя бы одну пару на вкладке «Настройки», чтобы применять и сохранять профили для устройства.</p></div>'
        )

    dev_id = str(sel_dev.get("device_id") or "")
    dev_q = html.escape(dev_id, quote=True)
    rule = store.get_regulation_rule(dev_id) or default_ic_regulation_rule(dev_id, str(sel_dev.get("device_name") or dev_id))
    selector_html = _render_device_selector("profiles", devices, dev_id)

    cur_profile_id = str(rule.get("profile_id") or "").strip()
    matched_prof = next((p for p in profiles if str(p.get("profile_id") or "") == cur_profile_id), None)
    is_modified = bool(matched_prof and not is_rule_matching_profile(sel_dev, rule, matched_prof))

    opts_list = [f'<option value="" {"selected" if not matched_prof else ""}>— Не выбран —</option>']
    prof_meta: dict[str, dict[str, str]] = {"": {"desc": "", "season": "—", "created": "—"}}
    for p in profiles:
        pid = str(p.get("profile_id") or "")
        pname = str(p.get("profile_name") or pid)
        sel_attr = "selected" if matched_prof and pid == cur_profile_id else ""
        opts_list.append(f'<option value="{html.escape(pid, quote=True)}" {sel_attr}>{html.escape(pname)}</option>')
        p_season = str(p.get("season_mode") or "winter").strip().lower()
        prof_meta[pid] = {
            "desc": str(p.get("description") or ""),
            "season": "Лето (охлаждение)" if p_season == "summer" else "Зима (обогрев)",
            "created": _fmt_local_ts(p.get("created_at") or p.get("updated_at"), tz),
        }
    active_pid = cur_profile_id if matched_prof else ""
    first_info = prof_meta.get(active_pid, {"desc": "", "season": "—", "created": "—"})
    meta_json = html.escape(json.dumps(prof_meta, ensure_ascii=False))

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
            '<div style="margin-top:6px">'
            f'<button type="button" class="badge warn badge-btn" aria-expanded="false" '
            f'onclick="var p=document.getElementById(\'profDiffPop\');if(!p)return;var o=p.classList.toggle(\'open\');this.setAttribute(\'aria-expanded\',o?\'true\':\'false\');">'
            f'Настройки изменены вручную{cnt_lbl} &#9662;</button>'
            f'<div id="profDiffPop" class="diff-pop"><div>Отличия от профиля (<b>было</b> &rarr; <b>стало</b>):</div>{diff_body}</div>'
            "</div>"
        )

    apply_disabled = "disabled" if not matched_prof else ""
    apply_card = (
        '<div class="card"><h3>Применить профиль комнаты</h3>'
        '<p class="muted">Сохранённых профилей в БД пока нет.</p></div>'
        if not profiles
        else f"""
        <div class="card">
          <h3>Применить профиль комнаты</h3>
          <form method="post" action="/settings?tab=profiles&device_id={dev_q}">
            <input type="hidden" name="action" value="control_apply_profile">
            <input type="hidden" name="device_id" value="{dev_q}">
            <label>Выберите профиль из БД:
              <select id="ctrl_room_profile" name="profile_id" data-profiles="{meta_json}"
                onchange="var m=JSON.parse(this.getAttribute('data-profiles')||'{{}}');var x=m[this.value]||{{}};document.getElementById('ctrl_profile_desc').textContent=x.desc||'';document.getElementById('ctrl_profile_season').textContent=x.season||'—';document.getElementById('ctrl_profile_created').textContent=x.created||'—';document.getElementById('ctrl_profile_apply_btn').disabled=!this.value;">
                {"".join(opts_list)}
              </select>
            </label>
            {diff_badge}
            <div class="muted" style="margin-top:8px;">Сезонный режим: <strong id="ctrl_profile_season">{html.escape(first_info['season'])}</strong> | Обновлён: <strong id="ctrl_profile_created">{html.escape(first_info['created'])}</strong></div>
            <div id="ctrl_profile_desc" class="muted" style="margin-top:4px;">{html.escape(first_info['desc'])}</div>
            <div class="row" style="margin-top:10px;">
              <button id="ctrl_profile_apply_btn" type="submit" class="btn primary" {apply_disabled}>Применить профиль</button>
            </div>
          </form>
        </div>
        """
    )

    season = str(sel_dev.get("season_mode") or "winter").strip().lower()
    cur_season = "Лето (охлаждение)" if season == "summer" else "Зима (обогрев)"
    target_t = safe_float(sel_dev.get("target_temp_c"), 24.0)
    save_card = f"""
    <div class="card">
      <h3>Сохранить текущие настройки как профиль</h3>
      <p class="muted">Будут сохранены все текущие правила контура выбранной пары, целевая температура (<code>{target_t} °C</code>) и сезонный режим (<code>{html.escape(cur_season)}</code>).</p>
      <form method="post" action="/settings?tab=profiles&device_id={dev_q}">
        <input type="hidden" name="action" value="profile_save">
        <input type="hidden" name="device_id" value="{dev_q}">
        <div class="grid2">
          <label>Название профиля: <input type="text" name="profile_name" required maxlength="80" placeholder="Например: Гостиная (зима)"></label>
          <label>Описание: <input type="text" name="description" maxlength="400" placeholder="Необязательно — заполнится сводкой параметров"></label>
        </div>
        <button type="submit" class="btn primary" style="margin-top:10px;">Сохранить профиль</button>
      </form>
    </div>
    """



    win_start = normalize_hhmm(rule.get("window_start")) or "22:00"
    win_end = normalize_hhmm(rule.get("window_end")) or "10:00"
    off_w = safe_float(rule.get("temp_offset_winter_c"), 0.0)
    off_s = safe_float(rule.get("temp_offset_summer_c"), 0.0)
    hyst = max(0.1, safe_float(rule.get("hysteresis_c"), 1.0))
    overshoot_m = max(0.2, safe_float(rule.get("overshoot_margin_c"), 2.0))
    pred_on = bool(rule.get("predictive_enabled", True))
    auto_on = bool(rule.get("auto_enabled", True))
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
      <h3>Параметры контура регулирования</h3>
      <form method="post" action="/settings?tab=profiles&device_id={dev_q}">
        <input type="hidden" name="action" value="control_params">
        <input type="hidden" name="device_id" value="{dev_q}">
        <div class="grid2">
          <label>Начало окна регулирования: <input type="time" name="win_start" value="{html.escape(win_start)}"></label>
          <label>Конец окна регулирования: <input type="time" name="win_end" value="{html.escape(win_end)}"></label>
          <label>Сезонный режим:
            <select name="season_mode">
              <option value="winter" {'selected' if season != 'summer' else ''}>Зима (обогрев)</option>
              <option value="summer" {'selected' if season == 'summer' else ''}>Лето (охлаждение)</option>
            </select>
          </label>
          <label>Целевая температура (°C): <input type="number" name="target_temp_c" min="16" max="30" step="0.5" value="{target_t}"></label>
          <label>Калибровка Зима (°C): <input type="number" name="offset_winter" min="-10" max="10" step="0.1" value="{off_w}"></label>
          <label>Калибровка Лето (°C): <input type="number" name="offset_summer" min="-10" max="10" step="0.1" value="{off_s}"></label>
          <label>Гистерезис (°C): <input type="number" name="hysteresis_c" min="0.1" max="5" step="0.1" value="{hyst}"></label>
          <label class="chk"><input type="checkbox" name="auto_enabled" value="1" {'checked' if auto_on else ''}> Авторегулирование (auto_enabled)</label>
        </div>
        <details class="adv">
          <summary>Advanced: предиктор, циклы и плато</summary>
          <div style="margin-top:10px;">
            <label class="chk" style="margin-bottom:8px;">
              <input type="checkbox" name="predictive_enabled" value="1" {'checked' if pred_on else ''}> predictive_enabled — упреждающее выключение по тренду dT/dt
            </label>
            <div class="grid2">
              <label>look_ahead_minutes (мин): <input type="number" name="look_ahead_minutes" min="0" max="60" value="{look_ahead_m}"></label>
              <label>ols_window_minutes (мин): <input type="number" name="ols_window_minutes" min="10" max="180" step="5" value="{ols_win_m}"></label>
              <label>min_r2: <input type="number" name="min_r2" min="0.1" max="0.99" step="0.05" value="{min_r2_v}"></label>
              <label>min_slope_c_h (°C/ч): <input type="number" name="min_slope_c_h" min="0.05" max="5" step="0.05" value="{min_slope_v}"></label>
              <label>min_points: <input type="number" name="min_points" min="3" max="30" value="{min_pts_v}"></label>
              <label>smooth_points: <input type="number" name="smooth_points" min="1" max="10" value="{smooth_pts_v}"></label>
              <label>min_hold_minutes (мин): <input type="number" name="min_hold_minutes" min="5" max="120" value="{min_hold_m}"></label>
              <label>startup_delay_minutes (мин): <input type="number" name="startup_delay_minutes" min="0" max="60" value="{startup_delay_m}"></label>
              <label>max_on_minutes (мин): <input type="number" name="max_on_minutes" min="0" max="360" value="{max_on_m}"></label>
              <label>max_off_minutes (мин): <input type="number" name="max_off_minutes" min="0" max="360" value="{max_off_m}"></label>
              <label>plateau_check_minutes (мин): <input type="number" name="plateau_check_minutes" min="0" max="240" value="{plateau_chk_m}"></label>
              <label>plateau_slope_c_h (°C/ч): <input type="number" name="plateau_slope_c_h" min="0.01" max="1" step="0.01" value="{plateau_slope_v}"></label>
              <label>plateau_rest_minutes (мин): <input type="number" name="plateau_rest_minutes" min="5" max="180" value="{plateau_rest_m}"></label>
              <label>overshoot_margin_c (°C): <input type="number" name="overshoot_margin_c" min="0.2" max="10" step="0.1" value="{overshoot_m}"></label>
              <label>gradient_check_min_delta_c (°C): <input type="number" name="gradient_check_min_delta_c" min="0.0" max="2" step="0.05" value="{grad_delta_v}"></label>
              <label>max_retry_count: <input type="number" name="max_retry_count" min="0" max="10" value="{max_retry_v}"></label>
            </div>
          </div>
        </details>
        <div class="row" style="margin-top:12px;">
          <button type="submit" class="btn primary">Сохранить параметры</button>
        </div>
      </form>
    </div>
    """

    return selector_html + apply_card + save_card + backup_restore_card + params_card


def _render_ir_config_view(
    dev: dict[str, Any],
    all_devices: list[dict[str, Any]],
) -> str:
    did = str(dev.get("device_id") or "")
    did_q = html.escape(did, quote=True)
    ir_mode = str(dev.get("ir_mode") or "learn")
    other_devs = [d for d in all_devices if str(d.get("device_id") or "") != did]

    clone_block = ""
    if other_devs:
        clone_opts = "".join(
            f'<option value="{html.escape(str(d["device_id"]), quote=True)}">{html.escape(str(d["device_name"]))} ({html.escape(str(d.get("ir_mode") or "learn"))})</option>'
            for d in other_devs
        )
        clone_block = f"""
        <div class="card">
          <h3>1. Клонировать настройки с другой пары</h3>
          <form method="post" action="/settings?tab=settings&view=ir&device_id={did_q}" class="inline-row">
            <input type="hidden" name="action" value="clone_ir">
            <input type="hidden" name="device_id" value="{did_q}">
            <span class="inline-lbl">Донор:</span>
            <select name="source_device_id">{clone_opts}</select>
            <button type="submit" class="btn primary">Клонировать</button>
          </form>
        </div>
        """

    builtin_presets = load_builtin_ir_presets()
    builtin_opts = "".join(
        f'<option value="{html.escape(k, quote=True)}">{html.escape(str(v.get("label") or k))} ({html.escape(str(v.get("file") or ""))})</option>'
        for k, v in builtin_presets.items()
    )
    builtin_block = ""
    if builtin_opts:
        builtin_block = f"""
        <form method="post" action="/settings?tab=settings&view=ir&device_id={did_q}" class="inline-row" style="margin-bottom:10px;">
          <input type="hidden" name="action" value="apply_builtin_ir_preset">
          <input type="hidden" name="device_id" value="{did_q}">
          <span class="inline-lbl">Встроенный пресет:</span>
          <select name="builtin_preset_key">{builtin_opts}</select>
          <button type="submit" class="btn primary">Применить пресет</button>
        </form>
        """

    return f"""
    <div class="card">
      <div class="card-head">
        <h3>Настройка ИК-кодов — {html.escape(str(dev.get("device_name") or did))}</h3>
        <a class="btn" href="/settings?tab=settings&pair_id={did_q}">&larr; Назад к настройкам пары</a>
      </div>
      <p class="muted">Сущность пульта: <code>{html.escape(str((dev.get("entity_mapping") or {}).get("remote_entity") or "не задана"))}</code></p>
    </div>

    {clone_block}

    <div class="card">
      <h3>2. Настроить вручную (обучение / тест / Pronto &amp; b64)</h3>
      <form method="post" action="/settings?tab=settings&view=ir&device_id={did_q}">
        <input type="hidden" name="action" value="save_ir_settings">
        <input type="hidden" name="device_id" value="{did_q}">
        <div class="row" style="margin-bottom:10px;">
          <label class="chk"><input type="radio" name="ir_mode" value="learn" {'checked' if ir_mode == 'learn' else ''} onchange="toggleIrDevField(this.value);"> Обучить с пульта</label>
          <label class="chk"><input type="radio" name="ir_mode" value="existing" {'checked' if ir_mode == 'existing' else ''} onchange="toggleIrDevField(this.value);"> Использовать ранее прошедшее обучение</label>
          <label class="chk"><input type="radio" name="ir_mode" value="file" {'checked' if ir_mode == 'file' else ''} onchange="toggleIrDevField(this.value);"> Коды из файла / Pronto (без tuya-local)</label>
        </div>
        <div id="ir-dev-name-wrap" style="margin-bottom:10px;{'display:none;' if ir_mode == 'file' else ''}">
          <label>Имя ИК-устройства в tuya-local (<code>ir_device_name</code>):
            <input type="text" name="ir_device_name" value="{html.escape(str(dev.get('ir_device_name') or ''))}" placeholder="lg_bedroom">
          </label>
        </div>
        <details class="adv">
          <summary>Расширенно: коды Pronto Hex (HAIR) и b64</summary>
          <div class="grid2" style="margin-top:8px;">
            <label>Pronto on_winter: <textarea name="ir_pronto_winter" rows="2">{html.escape(str(dev.get('ir_pronto_winter') or ''))}</textarea></label>
            <label>b64 on_winter (опц.): <input type="text" name="ir_b64_winter" value="{html.escape(str(dev.get('ir_b64_winter') or ''))}"></label>
            <label>Pronto on_summer: <textarea name="ir_pronto_summer" rows="2">{html.escape(str(dev.get('ir_pronto_summer') or ''))}</textarea></label>
            <label>b64 on_summer (опц.): <input type="text" name="ir_b64_summer" value="{html.escape(str(dev.get('ir_b64_summer') or ''))}"></label>
            <label>Pronto off: <textarea name="ir_pronto_off" rows="2">{html.escape(str(dev.get('ir_pronto_off') or ''))}</textarea></label>
            <label>b64 off (опц.): <input type="text" name="ir_b64_off" value="{html.escape(str(dev.get('ir_b64_off') or ''))}"></label>
          </div>
        </details>
        <div class="row" style="margin-top:10px;">
          <button type="submit" class="btn primary">Сохранить ИК-настройки</button>
        </div>
      </form>
      <div class="row" style="margin-top:12px;">
        <form method="post" action="/settings?tab=settings&view=ir&device_id={did_q}" class="row">
          <input type="hidden" name="action" value="ir_action">
          <input type="hidden" name="device_id" value="{did_q}">
          <button type="submit" name="ir_op" value="learn:on_winter" class="btn">Обучить ЗИМА</button>
          <button type="submit" name="ir_op" value="learn:on_summer" class="btn">Обучить ЛЕТО</button>
          <button type="submit" name="ir_op" value="learn:off" class="btn">Обучить ВЫКЛ</button>
          <button type="submit" name="ir_op" value="test:on_winter" class="btn">Тест ЗИМА</button>
          <button type="submit" name="ir_op" value="test:on_summer" class="btn">Тест ЛЕТО</button>
          <button type="submit" name="ir_op" value="test:off" class="btn">Тест ВЫКЛ</button>
        </form>
      </div>
    </div>

    <div class="card">
      <h3>3. Загрузить из пресетов или файла (<code>smart-ic-ir-v1</code>)</h3>
      {builtin_block}
      <form method="post" action="/settings?tab=settings&view=ir&device_id={did_q}" class="inline-row" onsubmit="return preparePresetSubmit(this);">
        <input type="hidden" name="action" value="apply_ir_preset">
        <input type="hidden" name="device_id" value="{did_q}">
        <input type="hidden" name="preset_profile_json" value="">
        <input type="file" accept=".json" onchange="loadIrPresetFile(this);">
        <select class="preset-select"><option value="">— выберите файл —</option></select>
        <button type="submit" class="btn primary">Загрузить из файла</button>
      </form>
    </div>
    """


def _render_pair_form(
    cat: dict[str, Any],
    profiles: list[dict[str, Any]],
    editing_dev: dict[str, Any] | None,
    rule: dict[str, Any] | None,
    is_new: bool,
) -> str:
    remotes = cat.get("ir_remotes") or []
    sensors = cat.get("climate_sensors") or []
    areas = cat.get("areas") or []

    cur_did = str(editing_dev.get("device_id") or "") if editing_dev else ""
    cur_name = str(editing_dev.get("device_name") or "") if editing_dev else ""
    cur_rem_dev = str(editing_dev.get("remote_ha_device_id") or "") if editing_dev else ""
    cur_sens_dev = str(editing_dev.get("sensor_ha_device_id") or "") if editing_dev else ""
    em = (editing_dev.get("entity_mapping") or {}) if editing_dev else {}
    cur_rem_eid = str(em.get("remote_entity") or "")
    cur_temp_eid = str(em.get("temperature_sensor") or "")
    cur_hum_eid = str(em.get("humidity_sensor") or "")
    cur_prof_id = str((rule or {}).get("profile_id") or "custom")

    area_opts = '<option value="">Все зоны HA</option>' + "".join(
        f'<option value="{html.escape(str(a.get("name") or ""), quote=True)}">{html.escape(str(a.get("name") or ""))}</option>'
        for a in areas
        if a.get("name")
    )

    rem_opts = '<option value="">— не выбран —</option>' + "".join(
        f'<option value="{html.escape(str(r["ha_device_id"]), quote=True)}" data-area="{html.escape(str(r.get("area_name") or ""), quote=True)}" '
        f'{"selected" if r["ha_device_id"] == cur_rem_dev else ""}>{html.escape(str(r["name"]))}'
        f" [{html.escape(str(r.get('area_name')))}]</option>" if r.get("area_name") else "</option>"
        for r in remotes
    )
    sens_opts = '<option value="">— не выбран —</option>' + "".join(
        f'<option value="{html.escape(str(s["ha_device_id"]), quote=True)}" data-area="{html.escape(str(s.get("area_name") or ""), quote=True)}" '
        f'{"selected" if s["ha_device_id"] == cur_sens_dev else ""}>{html.escape(str(s["name"]))}'
        f" [{html.escape(str(s.get('area_name')))}]</option>" if s.get("area_name") else "</option>"
        for s in sensors
    )

    all_rem_eids: list[str] = []
    for r in remotes:
        for e in r.get("remote_entities") or []:
            if e not in all_rem_eids:
                all_rem_eids.append(e)
    if cur_rem_eid and cur_rem_eid not in all_rem_eids:
        all_rem_eids.insert(0, cur_rem_eid)

    all_temp_eids: list[str] = []
    all_hum_eids: list[str] = []
    for s in sensors:
        for e in s.get("temperature_entities") or []:
            if e not in all_temp_eids:
                all_temp_eids.append(e)
        for e in s.get("humidity_entities") or []:
            if e not in all_hum_eids:
                all_hum_eids.append(e)
    if cur_temp_eid and cur_temp_eid not in all_temp_eids:
        all_temp_eids.insert(0, cur_temp_eid)
    if cur_hum_eid and cur_hum_eid not in all_hum_eids:
        all_hum_eids.insert(0, cur_hum_eid)

    rem_ent_opts = '<option value="">— авто (по устройству) —</option>' + "".join(
        f'<option value="{html.escape(e, quote=True)}" {"selected" if e == cur_rem_eid else ""}>{html.escape(e)}</option>'
        for e in all_rem_eids
    )
    temp_ent_opts = '<option value="">— авто (по устройству) —</option>' + "".join(
        f'<option value="{html.escape(e, quote=True)}" {"selected" if e == cur_temp_eid else ""}>{html.escape(e)}</option>'
        for e in all_temp_eids
    )
    hum_ent_opts = '<option value="">— нет / авто —</option>' + "".join(
        f'<option value="{html.escape(e, quote=True)}" {"selected" if e == cur_hum_eid else ""}>{html.escape(e)}</option>'
        for e in all_hum_eids
    )
    prof_opts = '<option value="custom">custom (без привязки к профилю)</option>' + "".join(
        f'<option value="{html.escape(str(p["profile_id"]), quote=True)}" {"selected" if str(p["profile_id"]) == cur_prof_id else ""}>{html.escape(str(p["profile_name"]))}</option>'
        for p in profiles
    )

    cat_json = html.escape(json.dumps({"remotes": remotes, "sensors": sensors}, ensure_ascii=False))
    title = "Новая пара (пульт + датчик)" if is_new else f"Редактирование пары: {cur_name or cur_did}"
    id_field = (
        '<label>ID пары (slug): <input type="text" name="device_id" placeholder="bedroom" required></label>'
        if is_new
        else f'<input type="hidden" name="device_id" value="{html.escape(cur_did, quote=True)}">'
    )
    ir_btn = (
        f'<a class="btn" href="/settings?tab=settings&view=ir&device_id={html.escape(cur_did, quote=True)}">Настройка ИК-кодов</a>'
        if not is_new
        else ""
    )

    return f"""
    <div class="card" id="pair-editor" data-ha-catalog="{cat_json}">
      <div class="card-head">
        <h3>{html.escape(title)}</h3>
        <a class="btn" href="/settings?tab=settings">&larr; К списку пар</a>
      </div>
      <form method="post" action="/settings?tab=settings">
        <input type="hidden" name="action" value="save_pair">
        <div class="grid2">
          {id_field}
          <label>Название пары: <input type="text" name="device_name" value="{html.escape(cur_name)}" placeholder="Спальня" required></label>
          <label>Фильтр по зоне HA: <select onchange="filterHaByArea(this.value);">{area_opts}</select></label>
          <label>Профиль (комната): <select name="profile_id">{prof_opts}</select></label>
          <label>ИК-пульт HA:
            <select name="remote_ha_device_id" id="sel-remote-dev" onchange="syncRemoteEntities(this.value);">{rem_opts}</select>
          </label>
          <label>Сущность пульта (<code>remote.*</code>):
            <select name="remote_entity" id="sel-remote-ent">{rem_ent_opts}</select>
          </label>
          <label>Датчик климата HA:
            <select name="sensor_ha_device_id" id="sel-sensor-dev" onchange="syncSensorEntities(this.value);">{sens_opts}</select>
          </label>
          <label>Датчик температуры (<code>sensor.*</code>):
            <select name="temperature_sensor" id="sel-temp-ent">{temp_ent_opts}</select>
          </label>
          <label>Датчик влажности (опц.):
            <select name="humidity_sensor" id="sel-hum-ent">{hum_ent_opts}</select>
          </label>
        </div>
        <div class="row" style="margin-top:12px;">
          <button type="submit" class="btn primary">Сохранить пару</button>
          {ir_btn}
        </div>
      </form>
    </div>
    """


def render_settings_page(
    store: StateStore,
    *,
    tab: str = "control",
    selected_device_id: str = "",
    pair_id: str = "",
    view: str = "",
    show_help: bool = False,
    ha_catalog: dict[str, Any] | None = None,
    flash_msg: str = "",
    flash_level: str = "ok",
    validation_result: dict[str, Any] | None = None,
    base_path: str = "",
) -> str:
    active_tab = tab if tab in _VALID_TABS else "control"
    devices = [device_row_to_ui_dict(d) for d in store.list_device_states()]
    profiles = store.list_room_profiles()
    tz_name = store.get_active_tz_name()
    tz = store.get_active_tz()

    if not selected_device_id and devices:
        selected_device_id = str(devices[0].get("device_id") or "")
    sel_dev = next((d for d in devices if d.get("device_id") == selected_device_id), devices[0] if devices else None)

    nav_items = [
        ("control", "Управление"),
        ("params", "Параметры"),
        ("profiles", "Профили"),
        ("history", "История"),
        ("settings", "Настройки"),
    ]
    nav_html = "".join(
        f'<a class="tab {"active" if k == active_tab else ""}" href="/settings?tab={k}&device_id={html.escape(selected_device_id, quote=True)}">{label}</a>'
        for k, label in nav_items
    ) + f'<a class="tab" title="Справка" href="/settings?tab={active_tab}&help=1">?</a>'

    flash_html = (
        f'<div class="alert {html.escape(flash_level)}">{html.escape(flash_msg)}</div>'
        if flash_msg
        else ""
    )

    onboarding_modal = ""
    if show_help or (not devices and not store.is_onboarding_dismissed()):
        onboarding_modal = f"""
        <div class="modal-backdrop">
          <div class="modal-box">
            <h3>Добро пожаловать в Smart-IC Local Bridge</h3>
            <div class="modal-scroll">{_load_onboarding_html()}</div>
            <form method="post" action="/settings?tab={html.escape(active_tab, quote=True)}" style="margin-top:12px;text-align:right;">
              <input type="hidden" name="action" value="dismiss_onboarding">
              <button type="submit" class="btn primary">ОК</button>
            </form>
          </div>
        </div>
        """

    body_html = ""
    if active_tab == "control":
        if not devices:
            body_html = '<div class="card"><p class="muted">Нет настроенных пар. Перейдите во вкладку «Настройки» и нажмите «+ Добавить пару».</p></div>'
        else:
            cards: list[str] = []
            for d in devices:
                did = str(d.get("device_id") or "")
                ctrl = store.get_control_state(did) or {}
                t_str = f"{d['temperature_c']:.1f} °C" if d.get("temperature_c") is not None else "—"
                h_str = f"{d['humidity_pct']:.0f} %" if d.get("humidity_pct") is not None else "—"
                is_on = bool(d.get("assumed_is_on"))
                season = str(d.get("season_mode") or "winter")
                vac = bool(d.get("vacation_mode"))
                fsm = str(ctrl.get("fsm_state") or "IDLE_OFF")
                reason = str(ctrl.get("last_reason") or "—")
                cards.append(
                    f"""
                    <div class="card">
                      <div class="card-head">
                        <div>
                          <h3>{html.escape(str(d.get("device_name") or did))}</h3>
                          <span class="badge {'on' if is_on else 'off'}">{'ВКЛ' if is_on else 'ВЫКЛ'}</span>
                          <span class="badge">{html.escape(fsm)}</span>
                          <span class="muted">({html.escape(reason)})</span>
                        </div>
                        <div class="metrics"><strong>{t_str}</strong> · {h_str}</div>
                      </div>
                      <form method="post" action="/settings?tab=control" class="ctrl-form">
                        <input type="hidden" name="action" value="manual_control">
                        <input type="hidden" name="device_id" value="{html.escape(did, quote=True)}">
                        <label>Уставка (°C):
                          <input type="number" name="target_temp_c" step="0.5" min="16" max="30" value="{d.get('target_temp_c', 24.0)}">
                        </label>
                        <label>Сезон:
                          <select name="season_mode">
                            <option value="winter" {'selected' if season == 'winter' else ''}>Зима (обогрев)</option>
                            <option value="summer" {'selected' if season == 'summer' else ''}>Лето (охлаждение)</option>
                          </select>
                        </label>
                        <label class="chk">
                          <input type="checkbox" name="vacation_mode" value="1" {'checked' if vac else ''}> Отпуск
                        </label>
                        <div class="row">
                          <button type="submit" name="power_cmd" value="save" class="btn">Сохранить уставку</button>
                          <button type="submit" name="power_cmd" value="on" class="btn primary">Включить</button>
                          <button type="submit" name="power_cmd" value="off" class="btn danger">Выключить</button>
                        </div>
                      </form>
                    </div>
                    """
                )
            body_html = "".join(cards)

    elif active_tab == "params":
        if not sel_dev:
            body_html = '<div class="card"><p class="muted">Сначала добавьте пару на вкладке «Настройки».</p></div>'
        else:
            did = str(sel_dev.get("device_id") or "")
            rule = store.get_regulation_rule(did) or default_ic_regulation_rule(did, str(sel_dev.get("device_name") or did))
            body_html = _render_device_selector("params", devices, did) + f"""
            <div class="card">
              <h3>Сводка текущих параметров контура</h3>
              <p class="muted">Полное редактирование, профили и Advanced-параметры доступны на вкладке <a href="/settings?tab=profiles&device_id={html.escape(did, quote=True)}">Профили</a>.</p>
              <table>
                <tbody>
                  <tr><th>Профиль</th><td><code>{html.escape(str(rule.get('profile_id') or 'custom'))}</code></td></tr>
                  <tr><th>Автоматика</th><td>{'Включена' if rule.get('auto_enabled') else 'Выключена'}</td></tr>
                  <tr><th>Окно регулирования</th><td>{html.escape(str(rule.get('window_start')))} — {html.escape(str(rule.get('window_end')))}</td></tr>
                  <tr><th>Гистерезис / Запас cut-off</th><td>{rule.get('hysteresis_c')} °C / {rule.get('overshoot_margin_c')} °C</td></tr>
                  <tr><th>OLS-предиктор</th><td>{'Включён' if rule.get('predictive_enabled') else 'Выключен'} (окно {rule.get('ols_window_minutes')} мин, горизонт {rule.get('look_ahead_minutes')} мин)</td></tr>
                </tbody>
              </table>
            </div>
            """

    elif active_tab == "profiles":
        body_html = _render_profiles_tab(store, devices, profiles, sel_dev, tz)

    elif active_tab == "history":
        if not sel_dev:
            body_html = '<div class="card"><p class="muted">Нет пар для отображения истории.</p></div>'
        else:
            did = str(sel_dev.get("device_id") or "")
            pts = store.query_telemetry_history(did, hours=24, now_utc=datetime.now(timezone.utc))
            svg_html = _build_temp_svg(pts, tz)
            body_html = _render_device_selector("history", devices, did) + f"""
            <div class="card">
              <div class="card-head">
                <h3>История за 24 ч — {html.escape(str(sel_dev.get('device_name') or did))}</h3>
                <a class="btn" href="/api/v1/report?download=1&hours=24">Скачать отчёт (.md)</a>
              </div>
              {svg_html}
            </div>
            """

    elif active_tab == "settings":
        cat = ha_catalog or {"ir_remotes": [], "climate_sensors": [], "areas": []}
        if view == "ir" and sel_dev:
            body_html = _render_ir_config_view(sel_dev, devices)
        elif pair_id == "__new__":
            body_html = _render_pair_form(cat, profiles, None, None, is_new=True)
        elif pair_id:
            target = next((d for d in devices if d.get("device_id") == pair_id), None)
            if target:
                t_rule = store.get_regulation_rule(pair_id)
                body_html = _render_pair_form(cat, profiles, target, t_rule, is_new=False)
            else:
                body_html = '<div class="card"><p class="muted">Пара не найдена.</p></div>'
        else:
            pair_rows: list[str] = []
            for d in devices:
                did = str(d.get("device_id") or "")
                did_q = html.escape(did, quote=True)
                em = d.get("entity_mapping") or {}
                rule = store.get_regulation_rule(did) or {}
                prof_id = str(rule.get("profile_id") or "custom")
                val_html = _render_validation_box(validation_result) if (validation_result and validation_result.get("device_id") == did) else ""
                pair_rows.append(
                    f"""
                    <div class="pair-item">
                      <div class="card-head">
                        <div>
                          <strong>{html.escape(str(d.get("device_name") or did))}</strong> (<code>{html.escape(did)}</code>)
                          <div class="muted">
                            Пульт: <code>{html.escape(str(em.get("remote_entity") or "—"))}</code> ·
                            Датчик: <code>{html.escape(str(em.get("temperature_sensor") or "—"))}</code> ·
                            ИК-режим: <code>{html.escape(str(d.get("ir_mode") or "learn"))}</code> ·
                            Профиль: <code>{html.escape(prof_id)}</code>
                          </div>
                        </div>
                        <div class="row">
                          <a class="btn" href="/settings?tab=settings&pair_id={did_q}">Изменить</a>
                          <a class="btn" href="/settings?tab=settings&view=ir&device_id={did_q}">Настройка ИК-кодов</a>
                          <form method="post" action="/settings?tab=settings" style="margin:0;">
                            <input type="hidden" name="action" value="validate_room">
                            <input type="hidden" name="device_id" value="{did_q}">
                            <button type="submit" class="btn">Проверить</button>
                          </form>
                          <form method="post" action="/settings?tab=settings" style="margin:0;" onsubmit="return confirm('Удалить пару?');">
                            <input type="hidden" name="action" value="delete_pair">
                            <input type="hidden" name="device_id" value="{did_q}">
                            <button type="submit" class="btn danger">Удалить</button>
                          </form>
                        </div>
                      </div>
                      {val_html}
                    </div>
                    """
                )
            pairs_list_html = "".join(pair_rows) if pair_rows else '<p class="muted">Настроенных пар пока нет.</p>'

            tz_opts = "".join(
                f'<option value="{html.escape(t, quote=True)}" {"selected" if t == tz_name else ""}>{html.escape(t)}</option>'
                for t in SUPPORTED_TIMEZONES
            )
            body_html = f"""
            <div class="card">
              <div class="card-head">
                <h3>Пары (пульт + датчик)</h3>
                <a class="btn primary" href="/settings?tab=settings&pair_id=__new__">+ Добавить пару</a>
              </div>
              {pairs_list_html}
            </div>

            <div class="card">
              <h3>Общие настройки</h3>
              <form method="post" action="/settings?tab=settings" class="inline-row">
                <input type="hidden" name="action" value="save_tz">
                <span class="inline-lbl">Часовой пояс:</span>
                <select name="tz_name" aria-label="Часовой пояс">{tz_opts}</select>
                <button type="submit" class="btn primary">Сохранить часовой пояс</button>
              </form>
            </div>
            """

    page_html = f"""<!DOCTYPE html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>Smart-IC Local Bridge</title>
<link rel="manifest" href="/manifest.json">
<link rel="icon" type="image/x-icon" href="/favicon.ico">
<style>
  body{{margin:0;background:#f7f8fa;color:#1f2328;font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;}}
  .wrap{{max-width:980px;margin:0 auto;padding:16px;}}
  header{{display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:12px;margin-bottom:16px;}}
  .brand{{display:flex;align-items:center;gap:10px;font-weight:700;font-size:18px;}}
  .brand img{{width:28px;height:28px;border-radius:6px;}}
  nav{{display:flex;gap:6px;flex-wrap:wrap;}}
  .tab{{padding:8px 12px;border-radius:8px;text-decoration:none;color:#24292f;background:#ffffff;border:1px solid #d0d7de;font-size:13px;font-weight:600;}}
  .tab.active{{background:#1f6feb;color:#fff;border-color:#1f6feb;}}
  .card{{background:#fff;border:1px solid #d0d7de;border-radius:10px;padding:16px;margin-bottom:14px;}}
  .card-head{{display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:10px;margin-bottom:10px;}}
  .pair-item{{border-top:1px solid #eaeef2;padding:12px 0;}}
  .pair-item:first-of-type{{border-top:none;padding-top:4px;}}
  h2,h3{{margin:0 0 8px 0;}}
  .grid2{{display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:10px;}}
  label{{font-size:12px;font-weight:600;color:#24292f;display:flex;flex-direction:column;gap:4px;}}
  label.chk{{flex-direction:row;align-items:center;gap:6px;}}
  .inline-row{{display:flex;flex-wrap:wrap;gap:8px;align-items:center;}}
  .inline-lbl{{font-size:13px;font-weight:600;color:#24292f;}}
  input[type=text],input[type=number],input[type=time],select,textarea{{padding:7px 9px;border:1px solid #d0d7de;border-radius:6px;font-size:13px;background:#fff;}}
  .row{{display:flex;flex-wrap:wrap;gap:8px;align-items:center;}}
  .btn{{padding:7px 12px;border-radius:6px;border:1px solid #d0d7de;background:#fff;color:#24292f;font-size:13px;font-weight:600;cursor:pointer;text-decoration:none;display:inline-block;}}
  .btn.primary{{background:#1f6feb;border-color:#1f6feb;color:#fff;}}
  .btn.danger{{background:#cf222e;border-color:#cf222e;color:#fff;}}
  .btn:disabled{{opacity:.5;cursor:not-allowed;}}
  .badge{{display:inline-block;padding:2px 8px;border-radius:12px;font-size:11px;font-weight:600;background:#eaeef2;}}
  .badge.on{{background:#dafbe1;color:#116329;}}
  .badge.off{{background:#eaeef2;color:#57606a;}}
  .badge.warn{{background:#fff8c5;color:#6f4f00;border:1px solid #d4a72c;cursor:pointer;}}
  .diff-pop{{display:none;margin-top:6px;padding:8px 10px;border:1px solid #d4a72c;border-radius:8px;background:#fffdf2;font-size:12px;}}
  .diff-pop.open{{display:block;}}
  .alert{{padding:10px 12px;border-radius:8px;margin-bottom:12px;font-size:13px;}}
  .alert.ok{{background:#dafbe1;border:1px solid #4ac26b;color:#116329;}}
  .alert.warn{{background:#fff8c5;border:1px solid #d4a72c;color:#6f4f00;}}
  .alert.err{{background:#ffebe9;border:1px solid #ff8182;color:#a40e26;}}
  .adv{{margin-top:10px;padding:8px 10px;background:#f6f8fa;border:1px solid #d0d7de;border-radius:8px;}}
  .muted{{color:#57606a;font-size:12px;}}
  table{{width:100%;border-collapse:collapse;font-size:13px;}}
  th,td{{padding:7px;border-bottom:1px solid #d0d7de;text-align:left;}}
  .modal-backdrop{{position:fixed;inset:0;background:rgba(27,31,36,.45);display:flex;align-items:center;justify-content:center;padding:16px;z-index:100;}}
  .modal-box{{background:#fff;border-radius:12px;border:1px solid #d0d7de;max-width:520px;width:100%;padding:18px;box-shadow:0 8px 28px rgba(0,0,0,.18);}}
  .modal-scroll{{max-height:280px;overflow-y:auto;border:1px solid #eaeef2;border-radius:8px;padding:10px 12px;font-size:13px;line-height:1.45;background:#fbfcfd;}}
</style>
<script>
function toggleIrDevField(mode) {{
  const el = document.getElementById('ir-dev-name-wrap');
  if (el) el.style.display = (mode === 'file') ? 'none' : 'block';
}}
function filterHaByArea(areaName) {{
  for (const id of ['sel-remote-dev', 'sel-sensor-dev']) {{
    const sel = document.getElementById(id);
    if (!sel) continue;
    for (const opt of sel.options) {{
      if (!opt.value) {{ opt.hidden = false; continue; }}
      const a = opt.getAttribute('data-area') || '';
      opt.hidden = Boolean(areaName && a !== areaName);
    }}
  }}
}}
function syncRemoteEntities(devId) {{
  const box = document.getElementById('pair-editor');
  if (!box) return;
  const cat = JSON.parse(box.getAttribute('data-ha-catalog') || '{{}}');
  const rem = (cat.remotes || []).find(r => r.ha_device_id === devId);
  const entSel = document.getElementById('sel-remote-ent');
  if (rem && entSel && rem.default_remote_entity) entSel.value = rem.default_remote_entity;
}}
function syncSensorEntities(devId) {{
  const box = document.getElementById('pair-editor');
  if (!box) return;
  const cat = JSON.parse(box.getAttribute('data-ha-catalog') || '{{}}');
  const sens = (cat.sensors || []).find(s => s.ha_device_id === devId);
  const tSel = document.getElementById('sel-temp-ent');
  const hSel = document.getElementById('sel-hum-ent');
  if (sens && tSel && sens.default_temperature_sensor) tSel.value = sens.default_temperature_sensor;
  if (sens && hSel) hSel.value = sens.default_humidity_sensor || '';
}}
async function submitProfileRestore(form) {{
  const inp = document.getElementById('profile-restore-input');
  if (!inp || !inp.files || inp.files.length === 0) {{ alert('Выберите файл бэкапа или ydb_ic_room_profiles_*.txt'); return false; }}
  form.querySelector('input[name="profiles_backup_text"]').value = await inp.files[0].text();
  form.submit();
  return false;
}}
async function loadIrPresetFile(inp) {{
  const form = inp.closest('form');
  const sel = form.querySelector('.preset-select');
  sel.innerHTML = '';
  if (!inp.files || inp.files.length === 0) return;
  try {{
    const data = JSON.parse(await inp.files[0].text());
    const profs = data.profiles || {{}};
    form._irProfiles = profs;
    for (const [k, v] of Object.entries(profs)) {{
      const opt = document.createElement('option');
      opt.value = k;
      opt.textContent = (v && v.label) ? `${{v.label}} (${{k}})` : k;
      sel.appendChild(opt);
    }}
  }} catch (e) {{ alert('Ошибка чтения JSON пресетов: ' + e); }}
}}
function preparePresetSubmit(form) {{
  const sel = form.querySelector('.preset-select');
  const profs = form._irProfiles || {{}};
  const picked = profs[sel.value];
  if (!picked) {{ alert('Выберите профиль из загруженного файла.'); return false; }}
  form.querySelector('input[name="preset_profile_json"]').value = JSON.stringify(picked);
  return true;
}}
</script>
</head>
<body>
  <div class="wrap">
    <header>
      <div class="brand"><img src="/smart-ic-192.png" alt="">Smart-IC Local Bridge</div>
      <nav>{nav_html}</nav>
    </header>
    {flash_html}
    {onboarding_modal}
    {body_html}
  </div>
</body>
</html>"""
    return apply_ingress_prefix(page_html, base_path)
# BUILD_END: bld-20261221T0900Z-e4a7b2c1 | smart_ic_local_bridge/src/settings_ui.py | add rename and delete controls for current profile next to backup/restore
