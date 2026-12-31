# FILE_BUILD: bld-20261231T1105Z-3f9b2e1c | smart_ic_local_bridge/src/ui_rooms.py
import html
import math
import urllib.parse
from datetime import datetime, timedelta, timezone, tzinfo
from typing import Any

from local_storage import StateStore
from utils import parse_utc_dt


def render_room_sensor_day_svg(
    points: list[dict[str, Any]],
    start_local: datetime,
    end_local: datetime,
    active_tz: tzinfo,
    *,
    unit: str = "",
) -> tuple[str, dict[str, str]]:
    w, h, ml, mr, mt, mb = 560.0, 210.0, 48.0, 14.0, 14.0, 26.0
    pw, ph = w - ml - mr, h - mt - mb

    local_pts: list[tuple[datetime, float]] = []
    for pt in points:
        raw_v = pt.get("value_num")
        if raw_v is None or isinstance(raw_v, bool):
            continue
        try:
            vf = float(raw_v)
        except (TypeError, ValueError):
            continue
        ts_val = parse_utc_dt(pt.get("ts"))
        if ts_val is not None and math.isfinite(vf):
            local_pts.append((ts_val.astimezone(active_tz), vf))

    if not local_pts:
        empty_svg = (
            f'<svg viewBox="0 0 {int(w)} {int(h)}" width="100%" style="display:block;max-height:240px">'
            f'<rect x="0" y="0" width="{int(w)}" height="{int(h)}" fill="#fff"/>'
            f'<text x="{w / 2:.1f}" y="{h / 2:.1f}" text-anchor="middle" font-size="13" fill="#57606a">'
            'Нет точек телеметрии за текущие сутки</text></svg>'
        )
        return empty_svg, {"min": "—", "avg": "—", "max": "—", "count": "0"}

    vals = [p[1] for p in local_pts]
    v_min_raw, v_max_raw = min(vals), max(vals)
    pad = max(0.5, (v_max_raw - v_min_raw) * 0.12)
    y_min = v_min_raw - pad
    y_max = v_max_raw + pad
    if y_max - y_min < 1e-6:
        y_max = y_min + 1.0
    t0 = start_local.timestamp()
    span_s = max(60.0, end_local.timestamp() - t0)

    def _x(dt_val: datetime) -> float:
        return ml + max(0.0, min(1.0, (dt_val.timestamp() - t0) / span_s)) * pw

    def _y(v_val: float) -> float:
        return mt + (1.0 - max(0.0, min(1.0, (v_val - y_min) / (y_max - y_min)))) * ph

    parts: list[str] = [f'<rect x="0" y="0" width="{int(w)}" height="{int(h)}" fill="#fff"/>']
    digits = 0 if unit == "ppm" else 1
    for i in range(5):
        yv = y_min + (y_max - y_min) * (i / 4.0)
        yy = _y(yv)
        parts.append(f'<line x1="{ml:.1f}" y1="{yy:.1f}" x2="{w - mr:.1f}" y2="{yy:.1f}" stroke="#e5e8ec" stroke-width="1"/>')
        lbl_y = f"{yv:.0f}" if digits == 0 else f"{yv:.1f}"
        parts.append(f'<text x="{ml - 5:.1f}" y="{yy + 3:.1f}" text-anchor="end" font-size="9.5" fill="#57606a">{lbl_y}</text>')

    for frac in (0.0, 0.25, 0.5, 0.75, 1.0):
        tick_dt = start_local + timedelta(seconds=span_s * frac)
        xx = ml + pw * frac
        parts.append(f'<line x1="{xx:.1f}" y1="{mt + ph:.1f}" x2="{xx:.1f}" y2="{mt + ph + 4:.1f}" stroke="#8c959f" stroke-width="1"/>')
        t_lbl = "24:00" if frac == 1.0 else tick_dt.strftime("%H:%M")
        parts.append(f'<text x="{xx:.1f}" y="{h - 6:.1f}" text-anchor="middle" font-size="9.5" fill="#57606a">{t_lbl}</text>')

    poly_pts = " ".join(f"{_x(dt_v):.1f},{_y(vf):.1f}" for dt_v, vf in local_pts)
    dots = "".join(
        f'<circle cx="{_x(dt_v):.1f}" cy="{_y(vf):.1f}" r="2.2" fill="#8250df"/>'
        for dt_v, vf in local_pts
    )
    svg = (
        f'<svg viewBox="0 0 {int(w)} {int(h)}" width="100%" style="display:block;height:auto">'
        + "".join(parts)
        + f'<polyline fill="none" stroke="#8250df" stroke-width="2" points="{poly_pts}"/>'
        + dots
        + "</svg>"
    )
    u_sfx = f" {unit}" if unit else ""
    avg_v = sum(vals) / len(vals)
    stats = {
        "min": (f"{v_min_raw:.0f}{u_sfx}" if digits == 0 else f"{v_min_raw:.1f}{u_sfx}"),
        "avg": (f"{avg_v:.0f}{u_sfx}" if digits == 0 else f"{avg_v:.1f}{u_sfx}"),
        "max": (f"{v_max_raw:.0f}{u_sfx}" if digits == 0 else f"{v_max_raw:.1f}{u_sfx}"),
        "count": str(len(local_pts)),
    }
    return svg, stats




def _render_room_sensor_rules_view(
    store: StateStore,
    room: dict[str, Any],
    sensor: dict[str, Any],
    linked_pairs: list[dict[str, Any]],
) -> str:
    r_alias = str(room.get("room_alias") or "")
    r_name = str(room.get("room_name") or r_alias)
    r_alias_q = html.escape(r_alias, quote=True)
    sid = str(sensor.get("sensor_id") or "")
    sid_q = html.escape(sid, quote=True)
    eid = str(sensor.get("entity_id") or "")
    ha_nm = str(sensor.get("ha_name") or eid)
    en = bool(sensor.get("enabled", True))
    rules = sensor.get("rules") if isinstance(sensor.get("rules"), dict) else {}
    mode = str(rules.get("mode") or "monitor").strip().lower()
    if mode not in ("monitor", "guard", "fallback"):
        mode = "monitor"
    diff_thr = rules.get("diff_threshold_c", 2.5)
    conf_min = rules.get("confirm_minutes", 30)
    em_cut = bool(rules.get("emergency_cutoff", False))
    conf_samples = rules.get("confirm_samples", 3)
    smooth_samples = rules.get("smooth_samples", 3)
    is_failsafe = mode in ("guard", "fallback")
    is_fallback = mode == "fallback"

    pause_warn = (
        '<div class="alert warn">Датчик сейчас выключен в таблице комнаты — защитные правила (Failsafe) находятся на паузе до его включения.</div>'
        if not en
        else ""
    )
    if linked_pairs:
        p_labels = ", ".join(html.escape(str(d.get("device_name") or d.get("device_id") or "")) for d in linked_pairs)
        pairs_info = f'<p class="muted" style="margin:6px 0 12px;">Привязанные к комнате пары: <strong>{p_labels}</strong></p>'
    else:
        pairs_info = '<p class="muted" style="margin:6px 0 12px;">К этой комнате пока не привязана ни одна пара «пульт + кондиционер».</p>'

    return f"""
    <div class="card">
      <div class="card-head" style="gap:10px;flex-wrap:wrap;">
        <div>
          <h3 style="margin:0;">Правила датчика температуры: {html.escape(ha_nm)}</h3>
          <div class="muted">Комната: <strong>{html.escape(r_name)}</strong> (<code>{r_alias_q}</code>) · Сущность: <code>{html.escape(eid)}</code></div>
        </div>
      </div>
      {pairs_info}
      {pause_warn}
      <form method="post" action="/settings?tab=settings&section=rooms&room_alias={r_alias_q}">
        <input type="hidden" name="action" value="save_room_sensor_rules">
        <input type="hidden" name="room_alias" value="{r_alias_q}">
        <input type="hidden" name="sensor_id" value="{sid_q}">
        <div class="section-box" style="margin-bottom:12px;">
          <div class="section-title">Режим участия в контуре</div>
          <div style="display:flex;flex-direction:column;gap:8px;">
            <label class="radio-row">
              <input type="radio" name="failsafe_mode" value="monitor" {"checked" if not is_failsafe else ""} onchange="toggleSensorFailsafeBox();" style="width:auto;margin-top:3px;">
              <span><strong>Мониторинг (по умолчанию)</strong> — сбор телеметрии, график и отчёт без влияния на автоматику.</span>
            </label>
            <label class="radio-row">
              <input type="radio" name="failsafe_mode" value="failsafe" {"checked" if is_failsafe else ""} onchange="toggleSensorFailsafeBox();" style="width:auto;margin-top:3px;">
              <span><strong>Failsafe (защита контура)</strong> — контроль расхождений с основным датчиком, аварийная отсечка и/или резервный термостат.</span>
            </label>
          </div>
        </div>

        <div class="section-box" data-role="sensor-failsafe-box" style="display:{"block" if is_failsafe else "none"};margin-bottom:12px;">
          <div class="section-title">Параметры Failsafe и критерии невалидности основного датчика</div>
          <div style="margin-bottom:12px;">
            <label class="chk" style="margin-bottom:8px;">
              <input type="checkbox" checked disabled style="width:auto;">
              <span><strong>Контроль расхождений и логирование</strong> — всегда включён в режиме Failsafe.</span>
            </label>
            <div class="grid2" style="gap:12px;padding-left:22px;">
              <label>Порог расхождения с основным датчиком (°C):
                <input type="number" name="diff_threshold_c" step="0.1" min="0.5" max="10.0" value="{html.escape(str(diff_thr), quote=True)}">
              </label>
              <label>Время подтверждения расхождения (мин):
                <input type="number" name="confirm_minutes" step="1" min="5" max="180" value="{html.escape(str(conf_min), quote=True)}">
              </label>
            </div>
          </div>

          <div style="margin-bottom:12px;padding-top:10px;border-top:1px solid #d0d7de;">
            <label class="chk" style="font-weight:400;cursor:pointer;margin-bottom:8px;">
              <input type="checkbox" name="emergency_cutoff" value="1" {"checked" if em_cut else ""} style="width:auto;">
              <span><strong>Аварийная отсечка OFF</strong> — принудительное выключение при уходе за потолок перелёта.</span>
            </label>
            <div style="padding-left:22px;max-width:260px;">
              <label>Подтверждение отсечки (замеров подряд):
                <input type="number" name="confirm_samples" step="1" min="1" max="12" value="{html.escape(str(conf_samples), quote=True)}">
              </label>
            </div>
          </div>

          <div style="padding-top:10px;border-top:1px solid #d0d7de;">
            <label class="chk" style="font-weight:400;cursor:pointer;">
              <input type="checkbox" name="fallback_enabled" value="1" {"checked" if is_fallback else ""} style="width:auto;">
              <span><strong>Резервный термостат</strong> — простой термостат без предиктора при потере основного датчика или подтверждённом устойчивом расхождении. В комнате активен только один резервный датчик (прежний переключится в контроль).</span>
            </label>
          </div>
        </div>

        <div class="section-box" style="margin-bottom:14px;">
          <div class="section-title">Свойства датчика (сглаживание показаний)</div>
          <div style="max-width:300px;">
            <label>Медиана по N последним замерам (1–5):
              <input type="number" name="smooth_samples" step="1" min="1" max="5" value="{html.escape(str(smooth_samples), quote=True)}">
            </label>
          </div>
          <div class="muted" style="margin-top:6px;">Убирает одиночные выбросы перед проверками отсечки и резервного термостата (1 — без сглаживания).</div>
        </div>

        <div class="inline-row" style="gap:10px;">
          <button type="submit" class="btn primary">Сохранить правила</button>
          <a class="btn" href="/settings?tab=settings&section=rooms&room_alias={r_alias_q}">Отмена</a>
        </div>
      </form>
    </div>
    """


def _render_env_sensor_rules_view(
    store: StateStore,
    room: dict[str, Any],
    sensor: dict[str, Any],
    t_meta: dict[str, Any],
) -> str:
    r_alias = str(room.get("room_alias") or "")
    r_name = str(room.get("room_name") or r_alias)
    r_alias_q = html.escape(r_alias, quote=True)
    sid = str(sensor.get("sensor_id") or "")
    sid_q = html.escape(sid, quote=True)
    eid = str(sensor.get("entity_id") or "")
    ha_nm = str(sensor.get("ha_name") or eid)
    stype = str(sensor.get("sensor_type") or "")
    t_lbl = str(t_meta.get("label") or stype)
    t_unit = str(t_meta.get("unit") or "")
    en = bool(sensor.get("enabled", True))
    rules = sensor.get("rules") if isinstance(sensor.get("rules"), dict) else {}
    rec_tel = bool(rules.get("record_telemetry", True))
    log_unsafe = bool(rules.get("log_unsafe", False))
    s_min = rules.get("safe_min")
    s_max = rules.get("safe_max")

    def _fmt_bound(v: Any) -> str:
        if v is None or isinstance(v, bool):
            return ""
        try:
            fv = float(v)
            if not math.isfinite(fv):
                return ""
            return str(int(fv)) if fv == int(fv) else str(fv)
        except (TypeError, ValueError):
            return ""

    min_val_q = html.escape(_fmt_bound(s_min), quote=True)
    max_val_q = html.escape(_fmt_bound(s_max), quote=True)
    max_lim = "10000" if stype == "co2" else "100"
    u_sfx = f" ({html.escape(t_unit)})" if t_unit else ""

    pause_warn = (
        '<div class="alert warn">Датчик сейчас выключен в таблице комнаты — опрос и логирование находятся на паузе до его включения.</div>'
        if not en
        else ""
    )

    return f"""
    <div class="card">
      <div class="card-head" style="gap:10px;flex-wrap:wrap;">
        <div>
          <h3 style="margin:0;">Правила датчика ({html.escape(t_lbl)}): {html.escape(ha_nm)}</h3>
          <div class="muted">Комната: <strong>{html.escape(r_name)}</strong> (<code>{r_alias_q}</code>) · Сущность: <code>{html.escape(eid)}</code></div>
        </div>
      </div>
      {pause_warn}
      <form method="post" action="/settings?tab=settings&section=rooms&room_alias={r_alias_q}">
        <input type="hidden" name="action" value="save_room_sensor_rules">
        <input type="hidden" name="room_alias" value="{r_alias_q}">
        <input type="hidden" name="sensor_id" value="{sid_q}">

        <div class="section-box" style="margin-bottom:12px;">
          <div class="section-title">Параметры обработки</div>
          <div style="display:flex;flex-direction:column;gap:8px;margin-bottom:12px;">
            <label class="chk" style="font-weight:400;cursor:pointer;">
              <input type="checkbox" name="record_telemetry" value="1" {"checked" if rec_tel else ""} style="width:auto;">
              <span><strong>Запись телеметрии</strong> — сохранять показания датчика в историю и на график</span>
            </label>
            <label class="chk" style="font-weight:400;cursor:pointer;">
              <input type="checkbox" name="log_unsafe" value="1" {"checked" if log_unsafe else ""} style="width:auto;">
              <span><strong>Логировать опасные значения</strong> — фиксировать в журнале выход за безопасный интервал</span>
            </label>
          </div>
          <div class="grid2" style="gap:12px;">
            <label>Нижняя граница safe{u_sfx}:
              <input type="number" name="safe_min" step="any" min="0" max="{max_lim}" value="{min_val_q}" placeholder="Без нижней границы">
            </label>
            <label>Верхняя граница safe{u_sfx}:
              <input type="number" name="safe_max" step="any" min="0" max="{max_lim}" value="{max_val_q}" placeholder="Без верхней границы">
            </label>
          </div>
        </div>

        <div class="inline-row" style="gap:10px;">
          <button type="submit" class="btn primary">Сохранить правила</button>
          <a class="btn" href="/settings?tab=settings&section=rooms&room_alias={r_alias_q}">Отмена</a>
        </div>
      </form>
    </div>
    """


def _render_rooms_tab(
    store: StateStore,
    ha_catalog: dict[str, Any] | None,
    *,
    selected_room_alias: str = "",
    selected_sensor_id: str = "",
    tz: tzinfo = timezone.utc,
    base_path: str = "",
) -> tuple[str, list[tuple[str, str]] | None]:
    rooms = store.list_rooms()
    sensor_types = store.list_sensor_types()
    types_by_key = {str(st.get("type_key") or ""): st for st in sensor_types}
    cat = ha_catalog if isinstance(ha_catalog, dict) else {}
    areas = cat.get("areas") or []
    candidates = cat.get("room_sensor_candidates") or []
    sensor_states_map = cat.get("sensor_states") or {}

    is_new = selected_room_alias == "__new__" or (not selected_room_alias and not rooms)
    sel_room: dict[str, Any] | None = None
    if not is_new:
        sel_room = next((r for r in rooms if str(r.get("room_alias") or "") == selected_room_alias), None)
        if sel_room is None and rooms:
            sel_room = rooms[0]
        if sel_room is None:
            is_new = True

    cur_alias = str(sel_room.get("room_alias") or "") if sel_room else ""
    cur_name = str(sel_room.get("room_name") or "") if sel_room else ""
    cur_ha_aid = str(sel_room.get("ha_area_id") or "") if sel_room else ""
    cur_ha_aname = str(sel_room.get("ha_area_name") or "") if sel_room else ""
    cur_area_m2 = "" if (not sel_room or sel_room.get("area_m2") is None) else str(sel_room.get("area_m2"))
    cur_height_m = "" if (not sel_room or sel_room.get("height_m") is None) else str(sel_room.get("height_m"))

    room_sel_opts = "".join(
        f'<option value="{html.escape(str(r["room_alias"]), quote=True)}" {"selected" if str(r["room_alias"]) == cur_alias else ""}>'
        f'{html.escape(str(r.get("room_name") or r["room_alias"]))} ({html.escape(str(r["room_alias"]))})</option>'
        for r in rooms
    )
    if not room_sel_opts:
        room_sel_opts = '<option value="__new__">Новая комната</option>'

    today_str = datetime.now(timezone.utc).astimezone(tz).strftime("%Y-%m-%d")
    bp = html.escape(base_path.rstrip("/"), quote=True)

    area_opts_parts = ['<option value="">— не привязана —</option>']
    seen_area_ids: set[str] = set()
    for a in areas:
        aid = str(a.get("area_id") or "").strip()
        anm = str(a.get("name") or aid).strip()
        if not aid:
            continue
        seen_area_ids.add(aid)
        area_opts_parts.append(
            f'<option value="{html.escape(aid, quote=True)}" data-name="{html.escape(anm, quote=True)}" {"selected" if aid == cur_ha_aid else ""}>{html.escape(anm)}</option>'
        )
    if cur_ha_aid and cur_ha_aid not in seen_area_ids:
        area_opts_parts.append(
            f'<option value="{html.escape(cur_ha_aid, quote=True)}" data-name="{html.escape(cur_ha_aname, quote=True)}" selected>{html.escape(cur_ha_aname or cur_ha_aid)}</option>'
        )

    linked_pairs = (
        [d for d in store.list_device_states() if str(d.get("room_alias") or "").strip() == cur_alias]
        if (not is_new and cur_alias)
        else []
    )
    if (not is_new and cur_alias) and selected_sensor_id:
        sel_s_obj = next(
            (s for s in store.list_room_sensors(cur_alias) if str(s.get("sensor_id") or "") == selected_sensor_id),
            None,
        )
        sel_stype = str(sel_s_obj.get("sensor_type") or "") if sel_s_obj else ""
        if sel_s_obj and sel_stype in ("temperature", "co2", "humidity"):
            r_label = str((sel_room or {}).get("room_name") or cur_alias)
            s_label = str(sel_s_obj.get("ha_name") or sel_s_obj.get("entity_id") or "")
            bc = [
                ("Настройки", "/settings?tab=settings"),
                ("Комнаты", "/settings?tab=settings&section=rooms"),
                (r_label, f"/settings?tab=settings&section=rooms&room_alias={urllib.parse.quote(cur_alias, safe='')}"),
                (f"Правила датчика: {s_label}", ""),
            ]
            if sel_stype == "temperature":
                return _render_room_sensor_rules_view(store, sel_room or {"room_alias": cur_alias}, sel_s_obj, linked_pairs), bc
            return _render_env_sensor_rules_view(store, sel_room or {"room_alias": cur_alias}, sel_s_obj, types_by_key.get(sel_stype) or {}), bc

    if linked_pairs:
        pair_names = ", ".join(str(d.get("device_name") or d.get("device_id") or "") for d in linked_pairs)
        del_room_msg = (
            f"Удалить комнату и все её независимые датчики? "
            f"К комнате привязаны пары: {pair_names}. "
            f"Привязка пар к комнате будет сброшена, сами пары останутся в системе."
        )
    else:
        del_room_msg = "Удалить комнату и все её независимые датчики? Привязанные пары останутся в системе."

    del_room_btn = (
        f'<button type="button" class="btn danger" data-confirm-msg="{html.escape(del_room_msg, quote=True)}" data-confirm-form="room-delete-form" data-confirm-label="Удалить">Удалить комнату</button>'
        if (not is_new and cur_alias)
        else ""
    )

    sensors_card_html = ""
    if not is_new and cur_alias:
        cur_alias_q = html.escape(cur_alias, quote=True)
        r_sensors = store.list_room_sensors(cur_alias)
        rows_html = []
        for s in r_sensors:
            sid = str(s.get("sensor_id") or "")
            sid_q = html.escape(sid, quote=True)
            stype = str(s.get("sensor_type") or "")
            t_obj = types_by_key.get(stype) or {}
            t_lbl = str(t_obj.get("label") or stype)
            t_unit = str(t_obj.get("unit") or "")
            type_disp = f"{t_lbl} ({t_unit})" if t_unit else t_lbl
            eid = str(s.get("entity_id") or "")
            ha_nm = str(s.get("ha_name") or eid)
            en = bool(s.get("enabled", True))
            tog_val = "0" if en else "1"

            raw_st = sensor_states_map.get(eid)
            low_st = str(raw_st or "").strip().lower()
            if raw_st is None or low_st in ("", "unavailable", "unknown", "none", "null", "nan"):
                cur_data_html = '<span class="na-val">N/A</span>'
            else:
                val_disp = f"{raw_st} {t_unit}".strip()
                cur_data_html = f'<span class="sensor-live-val">{html.escape(val_disp)}</span>'

            s_rules = s.get("rules") if isinstance(s.get("rules"), dict) else {}
            s_mode = str(s_rules.get("mode") or "monitor").strip().lower()
            mode_badge = ""
            if stype == "temperature":
                if s_mode == "guard":
                    mode_badge = f'<div class="muted" style="font-size:11px;">Режим: контроль (guard){" — на паузе" if not en else ""}</div>'
                elif s_mode == "fallback":
                    mode_badge = f'<div class="muted" style="font-size:11px;">Режим: резерв (fallback){" — на паузе" if not en else ""}</div>'
            rules_btn_html = (
                f'<a class="btn-icon" title="Правила датчика" aria-label="Правила датчика" href="/settings?tab=settings&section=rooms&room_alias={cur_alias_q}&sensor_id={sid_q}">&#9881;</a>'
                if stype in ("temperature", "co2", "humidity")
                else ""
            )
            rows_html.append(
                f'<tr>'
                f'<td>{html.escape(type_disp)}{mode_badge}</td>'
                f'<td><div>{html.escape(ha_nm)}</div><div class="muted"><code>{html.escape(eid)}</code></div></td>'
                f'<td>{cur_data_html}</td>'
                f'<td>'
                f'<form method="post" action="/settings?tab=settings&section=rooms&room_alias={cur_alias_q}" style="margin:0;">'
                f'<input type="hidden" name="action" value="toggle_room_sensor">'
                f'<input type="hidden" name="room_alias" value="{cur_alias_q}">'
                f'<input type="hidden" name="sensor_id" value="{sid_q}">'
                f'<input type="hidden" name="enabled" value="{tog_val}">'
                f'<label class="toggle-switch" title="{"Выключить датчик" if en else "Включить датчик"}">'
                f'<input type="checkbox" {"checked" if en else ""} onchange="this.form.submit();" aria-label="Статус датчика">'
                f'<span class="toggle-slider"></span>'
                f'</label>'
                f'</form>'
                f'</td>'
                f'<td class="inline-row" style="gap:6px;flex-wrap:nowrap;">'
                f'{rules_btn_html}'
                f'<button type="button" class="btn-icon" data-testid="room-sensor-chart-{sid_q}" title="График за текущие сутки" aria-label="График за текущие сутки" onclick="openRoomSensorChart(&#39;{sid_q}&#39;);">&#128200;</button>'
                f'<form method="post" action="/settings?tab=settings&section=rooms&room_alias={cur_alias_q}" style="margin:0;" id="del-rs-{sid_q}">'
                f'<input type="hidden" name="action" value="delete_room_sensor">'
                f'<input type="hidden" name="room_alias" value="{cur_alias_q}">'
                f'<input type="hidden" name="sensor_id" value="{sid_q}">'
                f'<button type="button" class="btn-icon danger" title="Удалить датчик" aria-label="Удалить датчик" data-confirm-msg="Удалить датчик из комнаты?" data-confirm-form="del-rs-{sid_q}" data-confirm-label="Удалить">&#128465;</button>'
                f'</form>'
                f'</td>'
                f'</tr>'
            )

        table_html = (
            '<div style="overflow-x:auto;"><table style="width:100%;border-collapse:collapse;">'
            '<thead><tr><th style="text-align:left;padding:6px 8px;">Тип</th>'
            '<th style="text-align:left;padding:6px 8px;">Сущность HA и описание</th>'
            '<th style="text-align:left;padding:6px 8px;">Текущие данные</th>'
            '<th style="text-align:left;padding:6px 8px;">Статус</th>'
            '<th style="text-align:left;padding:6px 8px;">Действия</th></tr></thead>'
            f'<tbody>{"".join(rows_html)}</tbody></table></div>'
            if rows_html
            else '<p class="muted">Независимые датчики для этой комнаты ещё не добавлены.</p>'
        )

        type_opts = "".join(
            f'<option value="{html.escape(str(st["type_key"]), quote=True)}" data-dclasses="{html.escape(",".join(st.get("ha_device_classes") or []), quote=True)}">'
            f'{html.escape(str(st.get("label") or st["type_key"]))} ({html.escape(str(st.get("unit") or ""))})</option>'
            for st in sensor_types
        )
        used_entities: set[str] = {str(s.get("entity_id") or "").strip() for s in r_sensors if s.get("entity_id")}
        for lp in linked_pairs:
            em = lp.get("entity_mapping") if isinstance(lp.get("entity_mapping"), dict) else {}
            for k_ent in ("temperature_sensor", "humidity_sensor"):
                e_val = str(em.get(k_ent) or "").strip()
                if e_val:
                    used_entities.add(e_val)
            rem_alias = str(lp.get("remote_alias") or "").strip()
            if rem_alias:
                rem_obj = store.get_remote(rem_alias) or {}
                for k_ent in ("temperature_sensor", "humidity_sensor"):
                    e_val = str(rem_obj.get(k_ent) or "").strip()
                    if e_val:
                        used_entities.add(e_val)

        cand_opts_parts = ['<option value="">— выберите сущность HA —</option>']
        for c in candidates:
            c_eid = str(c.get("entity_id") or "")
            if c_eid in used_entities:
                continue
            c_nm = str(c.get("name") or c_eid)
            c_dc = str(c.get("device_class") or "")
            c_unit = str(c.get("unit") or "")
            c_dev = str(c.get("ha_device_id") or "")
            c_aid = str(c.get("area_id") or "")
            c_area = str(c.get("area_name") or "")
            lbl = f"{c_nm} [{c_area}] ({c_eid})" if c_area else f"{c_nm} ({c_eid})"
            cand_opts_parts.append(
                f'<option value="{html.escape(c_eid, quote=True)}" data-dclass="{html.escape(c_dc, quote=True)}" '
                f'data-unit="{html.escape(c_unit, quote=True)}" data-name="{html.escape(c_nm, quote=True)}" '
                f'data-dev="{html.escape(c_dev, quote=True)}" data-area-id="{html.escape(c_aid, quote=True)}">{html.escape(lbl)}</option>'
            )

        sensors_card_html = f"""
        <div class="card">
          <h3>Датчики комнаты</h3>
          {table_html}
          <div class="section-box" style="margin-top:12px;">
            <div class="section-title">Добавить независимый датчик</div>
            <form method="post" action="/settings?tab=settings&section=rooms&room_alias={cur_alias_q}" class="inline-row" style="gap:8px;flex-wrap:wrap;" onsubmit="return onAddRoomSensorSubmit(this);">
              <input type="hidden" name="action" value="add_room_sensor">
              <input type="hidden" name="room_alias" value="{cur_alias_q}">
              <input type="hidden" name="ha_name" id="inp-rs-ha-name" value="">
              <input type="hidden" name="ha_device_id" id="inp-rs-ha-dev" value="">
              <select name="sensor_type" id="sel-room-sensor-type" onchange="filterRoomSensorEntities();" style="width:auto;min-width:170px;">{type_opts}</select>
              <select name="entity_id" id="sel-room-sensor-entity" style="flex:1;min-width:240px;">{"".join(cand_opts_parts)}</select>
              <button type="submit" class="btn primary">+ Добавить датчик</button>
            </form>
          </div>
        </div>
        """

    return f"""
    <div class="card">
      <div class="card-head" style="gap:10px;flex-wrap:wrap;">
        <div class="inline-row" style="gap:8px;">
          <span class="inline-lbl">Комната:</span>
          <select id="sel-room-view" onchange="onRoomViewChange(this, '{bp}');" style="width:auto;min-width:200px;">{room_sel_opts}</select>
          <a class="btn primary" href="/settings?tab=settings&section=rooms&room_alias=__new__">+ Добавить комнату</a>
        </div>
        <div class="inline-row" style="gap:8px;">
          <input type="date" id="rooms-report-date" value="{html.escape(today_str, quote=True)}" aria-label="Дата выгрузки" style="width:auto;">
          <a class="btn muted-btn" id="btn-rooms-report" href="/api/v1/rooms/report?download=1&date={html.escape(today_str, quote=True)}" onclick="onRoomsReportClick(this, '{bp}');">Скачать отчёт по комнатам (.md)</a>
        </div>
      </div>
    </div>

    <div class="card">
      <h3>{"Новая комната" if is_new else f"Описание комнаты: {html.escape(cur_name or cur_alias)}"}</h3>
      <form method="post" action="/settings?tab=settings&section=rooms" id="room-form" onsubmit="return onRoomFormSubmit();">
        <input type="hidden" name="action" value="save_room">
        <input type="hidden" name="orig_room_alias" value="{html.escape(cur_alias, quote=True)}">
        <input type="hidden" name="ha_area_name" id="inp-room-ha-area-name" value="{html.escape(cur_ha_aname, quote=True)}">
        <div class="room-desc-row">
          <label>Название:
            <input type="text" name="room_name" id="inp-room-name" value="{html.escape(cur_name, quote=True)}" data-manual="{"1" if cur_name else "0"}" oninput="this.dataset.manual='1';" placeholder="Спальня" required>
          </label>
          <label>Алиас:
            <input type="text" name="room_alias" id="inp-room-alias" value="{html.escape(cur_alias, quote=True)}" data-manual="{"1" if cur_alias else "0"}" oninput="this.dataset.manual='1';" placeholder="bedroom">
          </label>
          <label>Область HA:
            <select name="ha_area_id" id="sel-room-ha-area" onchange="onRoomHaAreaChange();">{"".join(area_opts_parts)}</select>
          </label>
          <label>Площадь (м²):
            <input type="number" name="area_m2" step="0.1" min="0" value="{html.escape(cur_area_m2, quote=True)}" placeholder="—">
          </label>
          <label>Высота (м):
            <input type="number" name="height_m" step="0.05" min="0" value="{html.escape(cur_height_m, quote=True)}" placeholder="—">
          </label>
        </div>
        <div class="inline-row" style="margin-top:12px;gap:10px;">
          <button type="submit" class="btn primary">Сохранить комнату</button>
          {del_room_btn}
        </div>
      </form>
      <form method="post" action="/settings?tab=settings&section=rooms" id="room-delete-form" style="display:none;">
        <input type="hidden" name="action" value="delete_room">
        <input type="hidden" name="room_alias" value="{html.escape(cur_alias, quote=True)}">
      </form>
    </div>
    {sensors_card_html}
    """, [("Настройки", "/settings?tab=settings"), ("Комнаты", "")]
# BUILD_END: bld-20261231T1105Z-3f9b2e1c | smart_ic_local_bridge/src/ui_rooms.py | add data-testid to room sensor chart button
