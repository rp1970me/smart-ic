# FILE_BUILD: bld-20261221T1050Z-a2c4e8f1 | smart_ic_local_bridge/src/settings_ui.py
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
)
from utils import apply_ingress_prefix, normalize_hhmm, parse_utc_dt, safe_float, safe_int

_VALID_TABS = ("control", "params", "profiles", "history", "settings")
_IR_PRESETS_DIR = Path(__file__).resolve().parent.parent / "ir_presets"
_ONBOARDING_HTML_PATH = Path(__file__).resolve().parent / "assets" / "onboarding.html"

_IR_BUTTONS = (
    ("on_winter", "Обогрев (зима)"),
    ("on_summer", "Охлаждение (лето)"),
    ("off", "Выключение"),
)


def _load_onboarding_html() -> str:
    if _ONBOARDING_HTML_PATH.exists():
        try:
            return _ONBOARDING_HTML_PATH.read_text(encoding="utf-8")
        except OSError:
            pass
    return "<p>Добавьте первую пару «пульт + кондиционер» на вкладке «Настройки».</p>"


def load_builtin_ir_presets_grouped() -> dict[str, dict[str, Any]]:
    grouped: dict[str, dict[str, Any]] = {}
    if not _IR_PRESETS_DIR.exists():
        return grouped
    for fp in sorted(_IR_PRESETS_DIR.glob("*.json")):
        try:
            data = json.loads(fp.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, ValueError):
            continue
        profs = data.get("profiles") if isinstance(data, dict) else None
        if isinstance(profs, dict) and profs:
            grouped[fp.stem] = {
                "filename": fp.name,
                "profiles": profs,
            }
    return grouped


def load_builtin_ir_presets() -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for stem, item in load_builtin_ir_presets_grouped().items():
        for k, v in (item.get("profiles") or {}).items():
            if isinstance(v, dict):
                out[f"{stem}:{k}"] = {"file": item["filename"], "key": k, **v}
    return out


def _fmt_local_ts(iso_str: Any, tz: Any) -> str:
    dt = parse_utc_dt(iso_str)
    if not dt:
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


def _format_pair_label(d: dict[str, Any]) -> str:
    em = d.get("entity_mapping") or {}
    rem_name = str(d.get("remote_ha_device_name") or em.get("remote_entity") or "—").strip()
    rem_alias = str(d.get("remote_alias") or em.get("remote_entity") or "").strip()
    ac_name = str(d.get("device_name") or d.get("device_id") or "—").strip()
    ac_alias = str(d.get("ir_device_name") or d.get("device_id") or "").strip()
    rem_part = f"{rem_name} ({rem_alias})" if rem_alias else rem_name
    ac_part = f"{ac_name} ({ac_alias})" if ac_alias else ac_name
    return f"{rem_part} — {ac_part}"


def _render_device_selector(
    tab: str,
    devices: list[dict[str, Any]],
    sel_id: str,
    extra_html: str = "",
) -> str:
    opts = "".join(
        f'<option value="{html.escape(str(d["device_id"]), quote=True)}" {"selected" if d["device_id"] == sel_id else ""}>{html.escape(_format_pair_label(d))}</option>'
        for d in devices
    )
    return (
        f'<div class="card">'
        f'<form method="get" action="/settings" class="inline-row">'
        f'<input type="hidden" name="tab" value="{html.escape(tab, quote=True)}">'
        f'<span class="inline-lbl">Пара:</span>'
        f'<select name="device_id" onchange="this.form.submit()" style="width:auto;min-width:280px;max-width:100%;">{opts}</select>'
        f"</form>"
        f"{extra_html}"
        f"</div>"
    )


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
        <form method="post" action="/settings?tab=profiles" class="inline-row" onsubmit="return submitProfileRestore(this);">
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

    selector_html = _render_device_selector("profiles", devices, dev_id, extra_html=diff_badge)

    season = str(sel_dev.get("season_mode") or "winter").strip().lower()
    target_t = safe_float(sel_dev.get("target_temp_c"), 24.0)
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
      <h3>Параметры регулирования</h3>
      <form method="post" action="/settings?tab=profiles&device_id={dev_q}" id="params-form">
        <input type="hidden" name="action" value="control_params">
        <input type="hidden" name="device_id" value="{dev_q}">
        <input type="hidden" name="sub_action" id="params-sub-action" value="save">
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
        <div class="row" style="margin-top:12px;">
          <button type="submit" class="btn primary" onclick="document.getElementById('params-sub-action').value='save';">Сохранить</button>
          <button type="button" class="btn" onclick="var b=document.getElementById('create-prof-box');b.style.display=(b.style.display==='none'?'block':'none');">Создать профиль</button>
        </div>
        <div id="create-prof-box" style="display:none;margin-top:12px;padding:12px;background:#f6f8fa;border:1px solid #d0d7de;border-radius:8px;">
          <div class="grid2">
            <label>Название профиля: <input type="text" name="new_profile_name" maxlength="80" placeholder="Например: Гостиная (зима)"></label>
            <label>Описание: <input type="text" name="new_profile_description" maxlength="400" placeholder="Необязательно"></label>
          </div>
          <div class="row" style="margin-top:10px;">
            <button type="submit" class="btn primary" onclick="document.getElementById('params-sub-action').value='create_profile';">Сохранить как новый профиль</button>
          </div>
        </div>
      </form>
    </div>
    """

    opts_list = [f'<option value="" {"selected" if not matched_prof else ""}>— Не выбран —</option>']
    prof_meta: dict[str, dict[str, str]] = {"": {"desc": "", "season": "—", "created": "—", "name": ""}}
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
        }
    active_pid = cur_profile_id if matched_prof else ""
    first_info = prof_meta.get(active_pid, {"desc": "", "season": "—", "created": "—", "name": ""})
    meta_json = html.escape(json.dumps(prof_meta, ensure_ascii=False))

    has_sel = bool(matched_prof)
    dis_attr = "" if has_sel else "disabled"
    profiles_card = (
        '<div class="card"><h3>Профили</h3><p class="muted">Сохранённых профилей пока нет.</p></div>'
        if not profiles
        else f"""
        <div class="card">
          <h3>Профили</h3>
          <form method="post" action="/settings?tab=profiles&device_id={dev_q}" id="prof-manage-form">
            <input type="hidden" name="device_id" value="{dev_q}">
            <input type="hidden" name="action" id="prof-manage-action" value="control_apply_profile">
            <label>Профиль:
              <select id="ctrl_room_profile" name="profile_id" data-profiles="{meta_json}" onchange="onProfileSelectChange(this);">
                {"".join(opts_list)}
              </select>
            </label>
            <div class="muted" style="margin-top:8px;">Сезон: <strong id="ctrl_profile_season">{html.escape(first_info['season'])}</strong> · Обновлён: <strong id="ctrl_profile_created">{html.escape(first_info['created'])}</strong></div>
            <div id="ctrl_profile_desc" class="muted" style="margin-top:4px;">{html.escape(first_info['desc'])}</div>

            <div class="inline-row" style="margin-top:12px;">
              <button id="btn-prof-apply" type="submit" class="btn primary" {dis_attr} onclick="document.getElementById('prof-manage-action').value='control_apply_profile';">Применить</button>
              <input id="inp-prof-rename" type="text" name="new_profile_name" maxlength="80" placeholder="Новое название" style="width:200px;">
              <button id="btn-prof-rename" type="submit" class="btn" {dis_attr} onclick="document.getElementById('prof-manage-action').value='profile_rename';">Переименовать</button>
              <button id="btn-prof-delete" type="submit" class="btn danger" {dis_attr} onclick="if(!confirm('Удалить выбранный профиль?'))return false;document.getElementById('prof-manage-action').value='profile_delete';">Удалить</button>
            </div>
          </form>
        </div>
        """
    )

    return selector_html + params_card + profiles_card + backup_restore_footer


def _render_ir_config_view(
    dev: dict[str, Any],
    all_devices: list[dict[str, Any]],
    ha_catalog: dict[str, Any] | None = None,
) -> str:
    did = str(dev.get("device_id") or "")
    did_q = html.escape(did, quote=True)
    ir_alias = str(dev.get("ir_device_name") or did).strip()
    em = dev.get("entity_mapping") or {}
    pair_remote = str(em.get("remote_entity") or "").strip()
    cmd_modes = dev.get("ir_cmd_modes") or {}

    cat = ha_catalog or {"ir_remotes": []}
    remote_choices: list[tuple[str, str]] = []
    if pair_remote:
        remote_choices.append((pair_remote, f"{pair_remote} (пульт пары)"))
    for r in cat.get("ir_remotes") or []:
        r_name = str(r.get("name") or "")
        for reid in r.get("remote_entities") or []:
            if reid and reid != pair_remote:
                remote_choices.append((reid, f"{r_name} ({reid})"))

    pronto_sources: list[tuple[str, str]] = []
    for d in all_devices:
        sdid = str(d.get("device_id") or "")
        sname = str(d.get("device_name") or sdid)
        for c_alias, c_title in _IR_BUTTONS:
            pf = {"on_winter": "ir_pronto_winter", "on_summer": "ir_pronto_summer", "off": "ir_pronto_off"}[c_alias]
            if str(d.get(pf) or "").strip():
                pronto_sources.append((f"{sdid}:{c_alias}", f"{sname} — {c_title} ({c_alias})"))

    grouped_presets = load_builtin_ir_presets_grouped()
    preset_items: list[tuple[str, str]] = []
    for f_stem, f_data in grouped_presets.items():
        for p_key, p_obj in (f_data.get("profiles") or {}).items():
            p_label = str((p_obj or {}).get("label") or p_key)
            for a_key, c_obj in ((p_obj or {}).get("commands") or {}).items():
                if isinstance(c_obj, dict) and (c_obj.get("pronto") or c_obj.get("b64")):
                    preset_items.append((f"{f_stem}:{p_key}:{a_key}", f"{f_data['filename']} / {p_label} / {a_key}"))

    blocks_html: list[str] = []
    for cmd_alias, cmd_title in _IR_BUTTONS:
        pf = {"on_winter": "ir_pronto_winter", "on_summer": "ir_pronto_summer", "off": "ir_pronto_off"}[cmd_alias]
        bf = {"on_winter": "ir_b64_winter", "on_summer": "ir_b64_summer", "off": "ir_b64_off"}[cmd_alias]
        cur_mode = str(cmd_modes.get(cmd_alias) or "existing").strip().lower()
        if cur_mode not in ("existing", "learn", "manual"):
            cur_mode = "existing"
        cur_pronto = str(dev.get(pf) or "")
        cur_b64 = str(dev.get(bf) or "")

        rem_opts = "".join(
            f'<option value="{html.escape(eid, quote=True)}" {"selected" if eid == pair_remote else ""}>{html.escape(lbl)}</option>'
            for eid, lbl in remote_choices
        ) or '<option value="">— нет доступных пультов —</option>'

        builtin_opts = '<option value="">— не выбран —</option>' + "".join(
            f'<option value="{html.escape(val, quote=True)}" {"selected" if val.endswith(":" + cmd_alias) else ""}>{html.escape(lbl)}</option>'
            for val, lbl in preset_items
        )

        clone_opts = "".join(
            f'<option value="{html.escape(val, quote=True)}">{html.escape(lbl)}</option>'
            for val, lbl in pronto_sources
            if val != f"{did}:{cmd_alias}"
        )
        clone_body = (
            f'<div class="inline-row"><span class="inline-lbl">Донор с Pronto:</span>'
            f'<select name="source_button" style="width:auto;min-width:240px;">{clone_opts}</select></div>'
            if clone_opts
            else '<p class="muted" style="margin:0;">Пока нет кнопок с сохранённым Pronto-кодом.</p>'
        )

        blocks_html.append(
            f"""
            <div class="card">
              <h3 style="font-size:17px;margin-bottom:10px;">Команда: {html.escape(cmd_title)} ({cmd_alias})</h3>

              <form method="post" action="/settings?tab=settings&view=ir&device_id={did_q}" id="ir-form-{cmd_alias}" data-default-alias="{cmd_alias}" onsubmit="return prepareIrCommandSubmit(this, '{cmd_alias}');">
                <input type="hidden" name="action" id="ir-act-{cmd_alias}" value="save_ir_button">
                <input type="hidden" name="device_id" value="{did_q}">
                <input type="hidden" name="cmd_name" value="{cmd_alias}">
                <input type="hidden" name="custom_preset_cmd_json" value="">

                <div class="row" style="margin-bottom:10px;">
                  <label class="chk"><input type="radio" name="btn_mode" value="existing" {'checked' if cur_mode == 'existing' else ''} onchange="toggleIrBtnMode('{cmd_alias}', this.value);"> Уже обучен</label>
                  <label class="chk"><input type="radio" name="btn_mode" value="learn" {'checked' if cur_mode == 'learn' else ''} onchange="toggleIrBtnMode('{cmd_alias}', this.value);"> Обучить с пульта</label>
                  <label class="chk"><input type="radio" name="btn_mode" value="manual" {'checked' if cur_mode == 'manual' else ''} onchange="toggleIrBtnMode('{cmd_alias}', this.value);"> Настроить вручную</label>
                  <label class="chk"><input type="radio" name="btn_mode" value="load" onchange="toggleIrBtnMode('{cmd_alias}', this.value);"> Загрузить</label>
                  <label class="chk"><input type="radio" name="btn_mode" value="clone" onchange="toggleIrBtnMode('{cmd_alias}', this.value);"> Клонировать</label>
                </div>

                <div id="ir-learn-{cmd_alias}" style="{'display:block;' if cur_mode == 'learn' else 'display:none;'}margin-bottom:10px;padding:10px;background:#f6f8fa;border:1px solid #d0d7de;border-radius:8px;">
                  <div class="inline-row">
                    <span class="inline-lbl">Пульт для обучения:</span>
                    <select name="learn_remote_entity" style="width:auto;min-width:220px;">{rem_opts}</select>
                    <button type="submit" class="btn" onclick="document.getElementById('ir-act-{cmd_alias}').value='ir_button_learn';">Обучить</button>
                  </div>
                </div>

                <div id="ir-manual-{cmd_alias}" style="{'display:block;' if cur_mode == 'manual' else 'display:none;'}margin-bottom:10px;padding:10px;background:#f6f8fa;border:1px solid #d0d7de;border-radius:8px;">
                  <div class="grid2">
                    <label>Pronto: <textarea name="pronto_code" rows="2">{html.escape(cur_pronto)}</textarea></label>
                    <label>b64: <textarea name="b64_code" rows="2">{html.escape(cur_b64)}</textarea></label>
                  </div>
                </div>

                <div id="ir-load-{cmd_alias}" style="display:none;margin-bottom:10px;padding:10px;background:#f6f8fa;border:1px solid #d0d7de;border-radius:8px;">
                  <div class="inline-row" style="margin-bottom:8px;">
                    <span class="inline-lbl">Встроенный пресет:</span>
                    <select name="builtin_preset_select" style="width:auto;min-width:260px;">{builtin_opts}</select>
                  </div>
                  <div class="inline-row">
                    <span class="inline-lbl">Или файл:</span>
                    <input type="file" accept=".json" style="width:auto;max-width:210px;" onchange="loadButtonPresetFile(this);">
                    <select class="btn-preset-sel" style="width:auto;min-width:150px;" onchange="syncButtonPresetAliases(this);"><option value="">— пресет —</option></select>
                    <select class="btn-alias-sel" style="width:auto;min-width:120px;"><option value="">— алиас —</option></select>
                  </div>
                </div>

                <div id="ir-clone-{cmd_alias}" style="display:none;margin-bottom:10px;padding:10px;background:#f6f8fa;border:1px solid #d0d7de;border-radius:8px;">
                  {clone_body}
                </div>

                <div class="row">
                  <button type="submit" class="btn primary" onclick="setIrSaveAction('{cmd_alias}');">Сохранить</button>
                  <button type="submit" class="btn" onclick="document.getElementById('ir-act-{cmd_alias}').value='ir_button_test';">Проверить</button>
                </div>
              </form>
            </div>
            """
        )

    return f"""
    <div class="card">
      <div class="card-head">
        <div>
          <h3>Настройка ИК-кодов</h3>
          <div class="muted">Кондиционер: <strong>{html.escape(str(dev.get("device_name") or did))}</strong> · Алиас: <code>{html.escape(ir_alias)}</code></div>
        </div>
        <a class="btn" href="/settings?tab=settings&pair_id={did_q}">&larr; Назад к паре</a>
      </div>
    </div>
    {"".join(blocks_html)}
    """


def _render_pair_form(
    cat: dict[str, Any],
    editing_dev: dict[str, Any] | None,
    *,
    is_new: bool,
    validation_result: dict[str, Any] | None = None,
) -> str:
    remotes = cat.get("ir_remotes") or []
    sensors = cat.get("climate_sensors") or []
    areas = cat.get("areas") or []

    cur_did = str(editing_dev.get("device_id") or "") if editing_dev else ""
    cur_name = str(editing_dev.get("device_name") or "") if editing_dev else ""
    cur_alias = str(editing_dev.get("ir_device_name") or cur_did) if editing_dev else ""
    cur_vendor = str(editing_dev.get("ir_vendor") or "") if editing_dev else ""
    cur_rem_dev = str(editing_dev.get("remote_ha_device_id") or "") if editing_dev else ""
    cur_rem_name = str(editing_dev.get("remote_ha_device_name") or "") if editing_dev else ""
    cur_rem_alias = str(editing_dev.get("remote_alias") or "") if editing_dev else ""
    cur_sens_dev = str(editing_dev.get("sensor_ha_device_id") or "") if editing_dev else ""
    em = (editing_dev.get("entity_mapping") or {}) if editing_dev else {}
    cur_rem_eid = str(em.get("remote_entity") or "")
    cur_temp_eid = str(em.get("temperature_sensor") or "")
    cur_hum_eid = str(em.get("humidity_sensor") or "")

    area_opts = '<option value="">Все комнаты</option>' + "".join(
        f'<option value="{html.escape(str(a.get("name") or ""), quote=True)}">{html.escape(str(a.get("name") or ""))}</option>'
        for a in areas
        if a.get("name")
    )

    rem_opts_parts = ['<option value="">— не выбран —</option>']
    cur_rem_multi = False
    for r in remotes:
        r_did = str(r.get("ha_device_id") or "")
        r_area = str(r.get("area_name") or "")
        r_label = f"{r['name']} [{r_area}]" if r_area else str(r["name"])
        sel = "selected" if r_did == cur_rem_dev else ""
        if sel and len(r.get("remote_entities") or []) > 1:
            cur_rem_multi = True
        rem_opts_parts.append(
            f'<option value="{html.escape(r_did, quote=True)}" data-area="{html.escape(r_area, quote=True)}" {sel}>{html.escape(r_label)}</option>'
        )
    rem_opts = "".join(rem_opts_parts)

    sens_opts_parts = ['<option value="">— Авто / с пульта —</option>']
    for s in sensors:
        s_did = str(s.get("ha_device_id") or "")
        s_area = str(s.get("area_name") or "")
        s_label = f"{s['name']} [{s_area}]" if s_area else str(s["name"])
        sel = "selected" if s_did == cur_sens_dev else ""
        sens_opts_parts.append(
            f'<option value="{html.escape(s_did, quote=True)}" data-area="{html.escape(s_area, quote=True)}" {sel}>{html.escape(s_label)}</option>'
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
    if cur_rem_eid and cur_rem_eid not in seen_rem:
        rem_ent_parts.append(f'<option value="{html.escape(cur_rem_eid, quote=True)}" selected>{html.escape(cur_rem_eid)}</option>')

    temp_ent_parts = ['<option value="">Авто / пульт</option>']
    hum_ent_parts = ['<option value="">Авто / пульт</option>']
    seen_temp: set[str] = set()
    seen_hum: set[str] = set()
    for s in sensors:
        s_did = str(s.get("ha_device_id") or "")
        s_area = str(s.get("area_name") or "")
        for e in s.get("temperature_entities") or []:
            seen_temp.add(e)
            temp_ent_parts.append(
                f'<option value="{html.escape(e, quote=True)}" data-dev="{html.escape(s_did, quote=True)}" data-area="{html.escape(s_area, quote=True)}" {"selected" if e == cur_temp_eid else ""}>{html.escape(e)}</option>'
            )
        for e in s.get("humidity_entities") or []:
            seen_hum.add(e)
            hum_ent_parts.append(
                f'<option value="{html.escape(e, quote=True)}" data-dev="{html.escape(s_did, quote=True)}" data-area="{html.escape(s_area, quote=True)}" {"selected" if e == cur_hum_eid else ""}>{html.escape(e)}</option>'
            )
    if cur_temp_eid and cur_temp_eid not in seen_temp:
        temp_ent_parts.append(f'<option value="{html.escape(cur_temp_eid, quote=True)}" selected>{html.escape(cur_temp_eid)}</option>')
    if cur_hum_eid and cur_hum_eid not in seen_hum:
        hum_ent_parts.append(f'<option value="{html.escape(cur_hum_eid, quote=True)}" selected>{html.escape(cur_hum_eid)}</option>')

    cat_json = html.escape(json.dumps({"remotes": remotes, "sensors": sensors}, ensure_ascii=False))
    title = "Новая пара" if is_new else f"Пара: {cur_name or cur_did}"
    val_html = _render_validation_box(validation_result) if (validation_result and not is_new) else ""
    det_btn = (
        f'<a class="btn" href="/settings?tab=settings&view=ir&device_id={html.escape(cur_did, quote=True)}">Детально</a>'
        if not is_new
        else '<button type="button" class="btn" disabled title="Сначала сохраните пару">Детально</button>'
    )
    chk_btn = (
        "<button type=\"submit\" class=\"btn\" onclick=\"document.getElementById('pair-action').value='validate_room';\">Проверить</button>"
        if not is_new
        else '<button type="button" class="btn" disabled title="Сначала сохраните пару">Проверить</button>'
    )

    return f"""
    <div class="card" id="pair-editor" data-ha-catalog="{cat_json}">
      <div class="card-head">
        <h3>{html.escape(title)}</h3>
        <a class="btn" href="/settings?tab=settings">&larr; К списку пар</a>
      </div>
      {val_html}
      <form method="post" action="/settings?tab=settings" id="pair-form">
        <input type="hidden" name="action" id="pair-action" value="save_pair">
        <input type="hidden" name="orig_device_id" value="{html.escape(cur_did, quote=True)}">
        <input type="hidden" name="device_id" value="{html.escape(cur_did, quote=True)}">
        <input type="hidden" name="from_pair" value="1">

        <div class="section-box">
          <div class="section-title">Пульт и датчики</div>
          <div class="grid2">
            <label>Комната:
              <select id="sel-room-area" onchange="applyRoomAndDeviceFilters();">{area_opts}</select>
            </label>
            <label>ИК-пульт:
              <select name="remote_ha_device_id" id="sel-remote-dev" onchange="onRemoteDeviceChanged();">{rem_opts}</select>
            </label>
            <label>Название пульта:
              <input type="text" name="remote_ha_device_name" id="inp-remote-name" value="{html.escape(cur_rem_name)}" placeholder="SmartIR Living">
            </label>
            <label>Алиас пульта:
              <input type="text" name="remote_alias" id="inp-remote-alias" value="{html.escape(cur_rem_alias)}" placeholder="living_ir">
            </label>
            <label id="wrap-remote-ent" style="{'display:flex;' if cur_rem_multi else 'display:none;'}">Сущность пульта:
              <select name="remote_entity" id="sel-remote-ent">{"".join(rem_ent_parts)}</select>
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
        </div>

        <div class="section-box" style="margin-top:12px;">
          <div class="section-title">Кондиционер</div>
          <div class="grid3">
            <label>Название: <input type="text" name="device_name" value="{html.escape(cur_name)}" placeholder="Спальня" required></label>
            <label>Алиас: <input type="text" name="ir_device_name" value="{html.escape(cur_alias)}" placeholder="lg_bedroom" required></label>
            <label>Вендор: <input type="text" name="ir_vendor" value="{html.escape(cur_vendor)}" placeholder="LG"></label>
          </div>
        </div>

        <div class="row" style="margin-top:12px;">
          <button type="submit" class="btn primary" onclick="document.getElementById('pair-action').value='save_pair';">Сохранить</button>
          {chk_btn}
          {det_btn}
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
    is_empty = store.is_empty_setup()
    onboarding_dismissed = store.get_setting("onboarding_dismissed", "0") == "1"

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
    ) + '<a class="tab" title="Справка" href="/settings?tab=settings&help=1">?</a>'

    flash_html = (
        f'<div class="alert {html.escape(flash_level)}">{html.escape(flash_msg)}</div>'
        if flash_msg
        else ""
    )

    onboarding_modal_html = ""
    if (is_empty and not onboarding_dismissed) or show_help:
        onboarding_modal_html = f"""
        <div class="modal-backdrop">
          <div class="modal-box">
            <h3 style="margin-top:0;">Памятка Smart-IC Local Bridge</h3>
            <div class="modal-scroll">{_load_onboarding_html()}</div>
            <form method="post" action="/settings?tab=settings" style="margin-top:12px;text-align:right;">
              <input type="hidden" name="action" value="dismiss_onboarding">
              <button type="submit" class="btn primary">ОК</button>
            </form>
          </div>
        </div>
        """

    body_html = ""
    if active_tab == "control":
        if not devices:
            body_html = '<div class="card"><p class="muted">Нет настроенных пар. Перейдите во вкладку «Настройки».</p></div>'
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
                      <form method="post" action="/settings?tab=control" class="inline-row">
                        <input type="hidden" name="action" value="manual_control">
                        <input type="hidden" name="device_id" value="{html.escape(did, quote=True)}">
                        <label>Температура (°C):
                          <input type="number" name="target_temp_c" step="0.5" min="16" max="30" value="{d.get('target_temp_c', 24.0)}" style="width:90px;">
                        </label>
                        <label>Сезон:
                          <select name="season_mode" style="width:auto;">
                            <option value="winter" {'selected' if season == 'winter' else ''}>Зима (обогрев)</option>
                            <option value="summer" {'selected' if season == 'summer' else ''}>Лето (охлаждение)</option>
                          </select>
                        </label>
                        <label class="chk">
                          <input type="checkbox" name="vacation_mode" value="1" {'checked' if vac else ''}> Отпуск
                        </label>
                        <div class="row">
                          <button type="submit" name="power_cmd" value="save" class="btn">Сохранить</button>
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
            prof_name = "custom"
            for p in profiles:
                if p.get("profile_id") == rule.get("profile_id"):
                    prof_name = str(p.get("profile_name") or "custom")
                    break
            body_html = _render_device_selector("params", devices, did) + f"""
            <div class="card">
              <div class="card-head">
                <h3>Текущие параметры регулирования</h3>
                <a class="btn primary" href="/settings?tab=profiles&device_id={html.escape(did, quote=True)}">Редактировать во вкладке «Профили»</a>
              </div>
              <table>
                <tbody>
                  <tr><th>Профиль</th><td>{html.escape(prof_name)}</td></tr>
                  <tr><th>Авторегулирование</th><td>{'Вкл' if rule.get('auto_enabled') else 'Выкл'}</td></tr>
                  <tr><th>Окно работы</th><td>{html.escape(str(rule.get('window_start')))} — {html.escape(str(rule.get('window_end')))}</td></tr>
                  <tr><th>Гистерезис / Запас отсечки</th><td>{rule.get('hysteresis_c')} °C / {rule.get('overshoot_margin_c')} °C</td></tr>
                  <tr><th>Калибровка Зима / Лето</th><td>{rule.get('temp_offset_winter_c')} °C / {rule.get('temp_offset_summer_c')} °C</td></tr>
                  <tr><th>Упреждающее выключение</th><td>{'Вкл' if rule.get('predictive_enabled') else 'Выкл'} (горизонт {rule.get('look_ahead_minutes')} мин)</td></tr>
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
                <a class="btn" href="/api/v1/report?download=1&hours=24">Скачать отчёт</a>
              </div>
              {svg_html}
            </div>
            """

    elif active_tab == "settings":
        cat = ha_catalog or {"ir_remotes": [], "climate_sensors": [], "areas": []}
        if view == "ir" and sel_dev:
            body_html = _render_ir_config_view(sel_dev, devices, cat)
        elif pair_id == "__new__":
            body_html = _render_pair_form(cat, None, is_new=True)
        elif pair_id:
            target = next((d for d in devices if d.get("device_id") == pair_id), None)
            if target:
                v_res = validation_result if (validation_result and validation_result.get("device_id") == pair_id) else None
                body_html = _render_pair_form(cat, target, is_new=False, validation_result=v_res)
            else:
                body_html = '<div class="card"><p class="muted">Пара не найдена.</p></div>'
        else:
            pair_rows: list[str] = []
            for d in devices:
                did = str(d.get("device_id") or "")
                did_q = html.escape(did, quote=True)
                pair_lbl = _format_pair_label(d)
                pair_rows.append(
                    f"""
                    <div class="pair-item">
                      <div class="card-head" style="margin-bottom:0;">
                        <div class="pair-summary">{html.escape(pair_lbl)}</div>
                        <div class="row">
                          <a class="btn" href="/settings?tab=settings&pair_id={did_q}">Изменить</a>
                          <form method="post" action="/settings?tab=settings" style="margin:0;" onsubmit="return confirm('Удалить пару?');">
                            <input type="hidden" name="action" value="delete_pair">
                            <input type="hidden" name="device_id" value="{did_q}">
                            <button type="submit" class="btn danger">Удалить</button>
                          </form>
                        </div>
                      </div>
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
  .section-box{{padding:12px;background:#f6f8fa;border:1px solid #d0d7de;border-radius:8px;}}
  .section-title{{font-size:13px;font-weight:700;color:#24292f;margin-bottom:10px;}}
  .pair-item{{border-top:1px solid #eaeef2;padding:12px 0;}}
  .pair-item:first-of-type{{border-top:none;padding-top:4px;}}
  .pair-summary{{display:flex;flex-wrap:wrap;gap:16px;font-size:14px;}}
  h2,h3{{margin:0 0 8px 0;}}
  .grid2{{display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:12px;align-items:end;}}
  .grid3{{display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:12px;align-items:end;}}
  label{{font-size:12px;font-weight:600;color:#24292f;display:flex;flex-direction:column;gap:4px;min-width:0;}}
  label.chk{{flex-direction:row;align-items:center;gap:6px;}}
  .inline-row{{display:flex;flex-wrap:wrap;gap:8px;align-items:center;}}
  .inline-lbl{{font-size:13px;font-weight:600;color:#24292f;}}
  input[type=text],input[type=number],input[type=time],select,textarea{{width:100%;max-width:100%;min-width:0;box-sizing:border-box;padding:7px 9px;border:1px solid #d0d7de;border-radius:6px;font-size:13px;background:#fff;}}
  .row{{display:flex;flex-wrap:wrap;gap:8px;align-items:center;}}
  .btn{{padding:7px 12px;border-radius:6px;border:1px solid #d0d7de;background:#fff;color:#24292f;font-size:13px;font-weight:600;cursor:pointer;text-decoration:none;display:inline-block;}}
  .btn.primary{{background:#1f6feb;border-color:#1f6feb;color:#fff;}}
  .btn.danger{{background:#cf222e;border-color:#cf222e;color:#fff;}}
  .btn.muted-btn{{background:#eaeef2;border-color:#d0d7de;color:#24292f;}}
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
function toggleIrBtnMode(cmd, mode) {{
  const map = {{ learn: 'ir-learn-' + cmd, manual: 'ir-manual-' + cmd, load: 'ir-load-' + cmd, clone: 'ir-clone-' + cmd }};
  for (const [k, id] of Object.entries(map)) {{
    const el = document.getElementById(id);
    if (el) el.style.display = (k === mode) ? 'block' : 'none';
  }}
}}
function setIrSaveAction(cmd) {{
  const form = document.getElementById('ir-form-' + cmd);
  const act = document.getElementById('ir-act-' + cmd);
  if (!form || !act) return;
  const checked = form.querySelector('input[name="btn_mode"]:checked');
  const m = checked ? checked.value : 'existing';
  if (m === 'load') act.value = 'apply_ir_preset_button';
  else if (m === 'clone') act.value = 'clone_ir_button';
  else act.value = 'save_ir_button';
}}
function prepareIrCommandSubmit(form, cmd) {{
  const act = document.getElementById('ir-act-' + cmd);
  if (!act || act.value !== 'apply_ir_preset_button') return true;
  const bSel = form.querySelector('select[name="builtin_preset_select"]');
  if (bSel && bSel.value) return true;
  return prepareButtonPresetSubmit(form);
}}
function onProfileSelectChange(sel) {{
  const m = JSON.parse(sel.getAttribute('data-profiles') || '{{}}');
  const x = m[sel.value] || {{}};
  document.getElementById('ctrl_profile_desc').textContent = x.desc || '';
  document.getElementById('ctrl_profile_season').textContent = x.season || '—';
  document.getElementById('ctrl_profile_created').textContent = x.created || '—';
  const hasVal = Boolean(sel.value);
  ['btn-prof-apply', 'btn-prof-rename', 'btn-prof-delete'].forEach(id => {{
    const b = document.getElementById(id);
    if (b) b.disabled = !hasVal;
  }});
  const ren = document.getElementById('inp-prof-rename');
  if (ren && hasVal) ren.placeholder = x.name || 'Новое название';
}}
function onRemoteDeviceChanged() {{
  const box = document.getElementById('pair-editor');
  const remDevSel = document.getElementById('sel-remote-dev');
  const remEntWrap = document.getElementById('wrap-remote-ent');
  const remEntSel = document.getElementById('sel-remote-ent');
  const remNameInp = document.getElementById('inp-remote-name');
  const remAliasInp = document.getElementById('inp-remote-alias');
  if (box && remDevSel && remEntWrap && remEntSel) {{
    const cat = JSON.parse(box.getAttribute('data-ha-catalog') || '{{}}');
    const rem = (cat.remotes || []).find(r => r.ha_device_id === remDevSel.value);
    const ents = (rem && rem.remote_entities) ? rem.remote_entities : [];
    remEntWrap.style.display = (ents.length > 1) ? 'flex' : 'none';
    if (rem && rem.default_remote_entity) remEntSel.value = rem.default_remote_entity;
    if (rem && remNameInp && !remNameInp.value) remNameInp.value = rem.name || '';
    if (rem && remAliasInp && !remAliasInp.value) remAliasInp.value = rem.default_remote_entity || '';
  }}
  applyRoomAndDeviceFilters();
}}
function applyRoomAndDeviceFilters() {{
  const areaSel = document.getElementById('sel-room-area');
  const areaName = areaSel ? areaSel.value : '';
  const remDev = (document.getElementById('sel-remote-dev') || {{}}).value || '';
  const sensDev = (document.getElementById('sel-sensor-dev') || {{}}).value || '';

  for (const id of ['sel-remote-dev', 'sel-sensor-dev']) {{
    const sel = document.getElementById(id);
    if (!sel) continue;
    for (const opt of sel.options) {{
      if (!opt.value) {{ opt.hidden = false; continue; }}
      const a = opt.getAttribute('data-area') || '';
      opt.hidden = Boolean(areaName && a !== areaName);
    }}
  }}

  const activeDev = sensDev || remDev;
  for (const id of ['sel-temp-ent', 'sel-hum-ent']) {{
    const sel = document.getElementById(id);
    if (!sel) continue;
    for (const opt of sel.options) {{
      if (!opt.value) {{ opt.hidden = false; continue; }}
      const oArea = opt.getAttribute('data-area') || '';
      const oDev = opt.getAttribute('data-dev') || '';
      const areaOk = !areaName || oArea === areaName;
      const devOk = !activeDev || oDev === activeDev;
      opt.hidden = !(areaOk && devOk);
      if (opt.hidden && opt.selected) sel.value = '';
    }}
  }}
}}
async function submitProfileRestore(form) {{
  const inp = document.getElementById('profile-restore-input');
  if (!inp || !inp.files || inp.files.length === 0) {{ alert('Выберите файл бэкапа или ydb_ic_room_profiles_*.txt'); return false; }}
  form.querySelector('input[name="profiles_backup_text"]').value = await inp.files[0].text();
  form.submit();
  return false;
}}
async function loadButtonPresetFile(inp) {{
  const form = inp.closest('form');
  const pSel = form.querySelector('.btn-preset-sel');
  const aSel = form.querySelector('.btn-alias-sel');
  pSel.innerHTML = '';
  aSel.innerHTML = '';
  if (!inp.files || inp.files.length === 0) return;
  try {{
    const data = JSON.parse(await inp.files[0].text());
    const profs = data.profiles || {{}};
    form._irProfiles = profs;
    for (const [k, v] of Object.entries(profs)) {{
      const opt = document.createElement('option');
      opt.value = k;
      opt.textContent = (v && v.label) ? `${{v.label}} (${{k}})` : k;
      pSel.appendChild(opt);
    }}
    syncButtonPresetAliases(pSel);
  }} catch (e) {{ alert('Ошибка чтения JSON пресетов: ' + e); }}
}}
function syncButtonPresetAliases(pSel) {{
  const form = pSel.closest('form');
  const aSel = form.querySelector('.btn-alias-sel');
  aSel.innerHTML = '';
  const profs = form._irProfiles || {{}};
  const prof = profs[pSel.value] || {{}};
  const cmds = prof.commands || {{}};
  const defAlias = form.getAttribute('data-default-alias') || '';
  for (const k of Object.keys(cmds)) {{
    const opt = document.createElement('option');
    opt.value = k;
    opt.textContent = k;
    if (k === defAlias) opt.selected = true;
    aSel.appendChild(opt);
  }}
}}
function prepareButtonPresetSubmit(form) {{
  const pSel = form.querySelector('.btn-preset-sel');
  const aSel = form.querySelector('.btn-alias-sel');
  const profs = form._irProfiles || {{}};
  const prof = profs[pSel.value];
  const entry = prof && prof.commands ? prof.commands[aSel.value] : null;
  if (!entry) {{ alert('Выберите файл, пресет и алиас команды.'); return false; }}
  form.querySelector('input[name="custom_preset_cmd_json"]').value = JSON.stringify(entry);
  return true;
}}
document.addEventListener('DOMContentLoaded', () => {{
  if (document.getElementById('pair-editor')) applyRoomAndDeviceFilters();
}});
</script>
</head>
<body>
  <div class="wrap">
    <header>
      <div class="brand"><img src="/smart-ic-192.png" alt="">Smart-IC Local Bridge</div>
      <nav>{nav_html}</nav>
    </header>
    {flash_html}
    {onboarding_modal_html}
    {body_html}
  </div>
</body>
</html>"""
    return apply_ingress_prefix(page_html, base_path)
# BUILD_END: bld-20261221T1050Z-a2c4e8f1 | smart_ic_local_bridge/src/settings_ui.py | pair editor, 3-block IR detail view, and cloud-aligned profiles UI
