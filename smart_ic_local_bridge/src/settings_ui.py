# FILE_BUILD: bld-20261224T1220Z-5d8f2a1c | smart_ic_local_bridge/src/settings_ui.py
import html
import json
import math
from datetime import date, datetime, time as dt_time, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Any

from config import ADDON_VERSION, CRON_INTERVAL_SEC, SUPPORTED_TIMEZONES
from ha_client import resolve_ir_b64
from local_storage import (
    StateStore,
    default_ic_regulation_rule,
    device_row_to_ui_dict,
    diff_rule_from_profile,
    is_rule_matching_profile,
    resolve_calendar_season,
    resolve_effective_window,
)
from utils import apply_ingress_prefix, normalize_hhmm, parse_hhmm_tuple, parse_utc_dt, safe_float, safe_int

_VALID_TABS = ("control", "profiles", "history", "rooms", "weather", "settings")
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


def _telemetry_dt_to_interval_date(local_dt: datetime, win_start: str, win_end: str) -> date:
    st = parse_hhmm_tuple(normalize_hhmm(win_start))
    en = parse_hhmm_tuple(normalize_hhmm(win_end))
    if st and en and st > en and local_dt.time() >= dt_time(st[0], st[1]):
        return local_dt.date() + timedelta(days=1)
    return local_dt.date()


def _interval_bounds_for_date(
    target_date: date,
    win_start: str,
    win_end: str,
    active_tz: tzinfo,
) -> tuple[datetime, datetime, str]:
    st = parse_hhmm_tuple(normalize_hhmm(win_start))
    en = parse_hhmm_tuple(normalize_hhmm(win_end))
    if st and en and st > en:
        start_local = datetime.combine(target_date - timedelta(days=1), dt_time(st[0], st[1]), tzinfo=active_tz)
        end_local = datetime.combine(target_date, dt_time(en[0], en[1]), tzinfo=active_tz)
    elif st and en and st < en:
        start_local = datetime.combine(target_date, dt_time(st[0], st[1]), tzinfo=active_tz)
        end_local = datetime.combine(target_date, dt_time(en[0], en[1]), tzinfo=active_tz)
    else:
        start_local = datetime.combine(target_date, dt_time(0, 0), tzinfo=active_tz)
        end_local = start_local + timedelta(days=1)
    label = f"{start_local.strftime('%d.%m %H:%M')} - {end_local.strftime('%d.%m %H:%M')}"
    return start_local, end_local, label


def _build_available_intervals(
    min_ts: datetime | None,
    max_ts: datetime | None,
    win_start: str,
    win_end: str,
    active_tz: tzinfo,
    max_items: int = 8,
) -> list[dict[str, Any]]:
    if min_ts is not None and max_ts is not None:
        min_d = _telemetry_dt_to_interval_date(min_ts.astimezone(active_tz), win_start, win_end)
        max_d = _telemetry_dt_to_interval_date(max_ts.astimezone(active_tz), win_start, win_end)
        if max_d < min_d:
            max_d = min_d
    else:
        max_d = datetime.now(active_tz).date()
        min_d = max_d

    now_local = datetime.now(active_tz)
    items: list[dict[str, Any]] = [
        {
            "key": "last24h",
            "label": "Последние 24 часа",
            "win_start": now_local - timedelta(hours=24),
            "win_end": now_local,
            "plot_start": now_local - timedelta(hours=24),
            "plot_end": now_local,
            "is_rolling": True,
        }
    ]
    cur_d = max_d
    win_items = 0
    while cur_d >= min_d and win_items < max(1, int(max_items)):
        win_s, win_e, label = _interval_bounds_for_date(cur_d, win_start, win_end, active_tz)
        items.append({
            "key": cur_d.isoformat(),
            "label": label,
            "win_start": win_s,
            "win_end": win_e,
            "plot_start": win_s - timedelta(hours=1),
            "plot_end": win_e + timedelta(hours=1),
            "is_rolling": False,
        })
        cur_d -= timedelta(days=1)
        win_items += 1
    return items


def _build_history_svg_axes(
    local_pts: list[tuple[datetime, float, bool]],
    low_thr: float,
    high_thr: float,
    start_local: datetime,
    end_local: datetime,
    win_start_local: datetime | None,
    win_end_local: datetime | None,
    w: float,
    h: float,
    ml: float,
    mr: float,
    mt: float,
    mb: float,
    extra_vals: list[float] | None = None,
) -> tuple[str, float, float, float, float]:
    pw, ph = w - ml - mr, h - mt - mb
    temps = [p[1] for p in local_pts] + [low_thr, high_thr] + (extra_vals or [])
    y_min, y_max = math.floor((min(temps) - 0.5) * 2.0) / 2.0, math.ceil((max(temps) + 0.5) * 2.0) / 2.0
    if y_max - y_min < 1.5:
        y_max = y_min + 1.5
    t0, span_s = start_local.timestamp(), max(60.0, end_local.timestamp() - start_local.timestamp())

    def _x(dt_val: datetime) -> float:
        return ml + max(0.0, min(1.0, (dt_val.timestamp() - t0) / span_s)) * pw

    def _y(t_val: float) -> float:
        return mt + (1.0 - max(0.0, min(1.0, (t_val - y_min) / (y_max - y_min)))) * ph

    y_low, y_high = _y(low_thr), _y(high_thr)
    parts: list[str] = [
        f'<rect x="{ml:.1f}" y="{min(y_low, y_high):.1f}" width="{pw:.1f}" height="{abs(y_low - y_high):.1f}" fill="#dafbe1" opacity="0.65"/>'
    ]
    if win_start_local is not None and win_end_local is not None:
        for b_dt in (win_start_local, win_end_local):
            if start_local <= b_dt <= end_local:
                bx = _x(b_dt)
                parts.append(f'<line x1="{bx:.1f}" y1="{mt:.1f}" x2="{bx:.1f}" y2="{mt + ph:.1f}" stroke="#0969da" stroke-width="1" stroke-dasharray="3,3" opacity="0.6"/>')

    for i in range(5):
        yv = y_min + (y_max - y_min) * (i / 4.0)
        yy = _y(yv)
        parts.append(f'<line x1="{ml:.1f}" y1="{yy:.1f}" x2="{w - mr:.1f}" y2="{yy:.1f}" stroke="#e5e8ec" stroke-width="1"/>')
        parts.append(f'<text x="{ml - 5:.1f}" y="{yy + 3:.1f}" text-anchor="end" font-size="9.5" fill="#57606a">{yv:.1f}</text>')

    parts.append(f'<line x1="{ml:.1f}" y1="{y_high:.1f}" x2="{w - mr:.1f}" y2="{y_high:.1f}" stroke="#1a7f37" stroke-width="1" stroke-dasharray="4,3"/>')
    parts.append(f'<line x1="{ml:.1f}" y1="{y_low:.1f}" x2="{w - mr:.1f}" y2="{y_low:.1f}" stroke="#1a7f37" stroke-width="1" stroke-dasharray="4,3"/>')

    for frac in (0.0, 0.25, 0.5, 0.75, 1.0):
        tick_dt = start_local + timedelta(seconds=span_s * frac)
        xx = ml + pw * frac
        parts.append(f'<line x1="{xx:.1f}" y1="{mt + ph:.1f}" x2="{xx:.1f}" y2="{mt + ph + 4:.1f}" stroke="#8c959f" stroke-width="1"/>')
        parts.append(f'<text x="{xx:.1f}" y="{h - 6:.1f}" text-anchor="middle" font-size="9.5" fill="#57606a">{tick_dt.strftime("%H:%M")}</text>')

    return "".join(parts), y_min, y_max, t0, span_s


def _render_history_svg(
    points: list[dict[str, Any]],
    start_local: datetime,
    end_local: datetime,
    active_tz: tzinfo,
    low_thr: float,
    high_thr: float,
    win_start_local: datetime | None = None,
    win_end_local: datetime | None = None,
    extra_series: list[dict[str, Any]] | None = None,
) -> tuple[str, dict[str, str]]:
    w, h, ml, mr, mt, mb = 560.0, 210.0, 40.0, 12.0, 14.0, 26.0
    pw, ph = w - ml - mr, h - mt - mb

    local_pts: list[tuple[datetime, float, bool]] = []
    for pt in points:
        raw_t = pt.get("temperature_c")
        if raw_t is None or isinstance(raw_t, bool):
            continue
        try:
            tf = float(raw_t)
        except (TypeError, ValueError):
            continue
        ts_val = pt.get("ts")
        if isinstance(ts_val, datetime) and math.isfinite(tf):
            local_pts.append((ts_val.astimezone(active_tz), tf, bool(pt.get("assumed_is_on", False))))

    norm_extras: list[dict[str, Any]] = []
    extra_vals: list[float] = []
    for ser in (extra_series or []):
        s_pts: list[tuple[datetime, float]] = []
        for dt_v, v_f in (ser.get("points") or []):
            if isinstance(dt_v, datetime) and math.isfinite(v_f):
                s_pts.append((dt_v.astimezone(active_tz), float(v_f)))
                extra_vals.append(float(v_f))
        if s_pts:
            norm_extras.append({"color": str(ser.get("color") or "#8250df"), "points": s_pts})

    if not local_pts and not norm_extras:
        empty_svg = (
            f'<svg viewBox="0 0 {int(w)} {int(h)}" width="100%" style="display:block;max-height:220px">'
            f'<rect x="0" y="0" width="{int(w)}" height="{int(h)}" fill="#fff"/>'
            f'<text x="{w / 2:.1f}" y="{h / 2:.1f}" text-anchor="middle" font-size="13" fill="#57606a">'
            'Нет точек телеметрии за выбранный интервал</text></svg>'
        )
        return empty_svg, {"min_max": "—", "in_corridor": "—", "on_pct": "—", "count": "0"}

    axes_svg, y_min, y_max, t0, span_s = _build_history_svg_axes(
        local_pts, low_thr, high_thr, start_local, end_local, win_start_local, win_end_local, w, h, ml, mr, mt, mb,
        extra_vals=extra_vals,
    )

    def _x(dt_val: datetime) -> float:
        return ml + max(0.0, min(1.0, (dt_val.timestamp() - t0) / span_s)) * pw

    def _y(t_val: float) -> float:
        return mt + (1.0 - max(0.0, min(1.0, (t_val - y_min) / (y_max - y_min)))) * ph

    on_bands: list[str] = []
    band_start: float | None = None
    for dt_v, _, is_on in local_pts:
        xx = _x(dt_v)
        if is_on and band_start is None:
            band_start = xx
        elif (not is_on) and band_start is not None:
            on_bands.append(f'<rect x="{band_start:.1f}" y="{mt:.1f}" width="{max(2.0, xx - band_start):.1f}" height="{ph:.1f}" fill="#ff8182" opacity="0.24"/>')
            band_start = None
    if band_start is not None:
        on_bands.append(f'<rect x="{band_start:.1f}" y="{mt:.1f}" width="{max(2.0, _x(local_pts[-1][0]) - band_start):.1f}" height="{ph:.1f}" fill="#ff8182" opacity="0.24"/>')

    extra_layers: list[str] = []
    for ser in norm_extras:
        col = html.escape(ser["color"], quote=True)
        e_poly = " ".join(f"{_x(dt_v):.1f},{_y(tv):.1f}" for dt_v, tv in ser["points"])
        extra_layers.append(f'<polyline fill="none" stroke="{col}" stroke-width="1.3" opacity="0.85" points="{e_poly}"/>')

    poly_pts = " ".join(f"{_x(dt_v):.1f},{_y(tv):.1f}" for dt_v, tv, _ in local_pts)
    dots = "".join(
        f'<circle cx="{_x(dt_v):.1f}" cy="{_y(tv):.1f}" r="2.1" fill="{"#cf222e" if is_on else "#0969da"}"/>'
        for dt_v, tv, is_on in local_pts
    )
    main_layer = (
        (f'<polyline fill="none" stroke="#1f6feb" stroke-width="2" points="{poly_pts}"/>' + dots)
        if local_pts
        else ""
    )
    svg = (
        f'<svg viewBox="0 0 {int(w)} {int(h)}" width="100%" style="display:block;height:auto">'
        + "".join(on_bands)
        + axes_svg
        + "".join(extra_layers)
        + main_layer
        + "</svg>"
    )

    if local_pts:
        t_vals = [p[1] for p in local_pts]
        in_corr = sum(1 for v in t_vals if low_thr <= v <= high_thr)
        on_cnt = sum(1 for _, _, on_f in local_pts if on_f)
        stats = {
            "min_max": f"{min(t_vals):.1f} / {max(t_vals):.1f} °C",
            "in_corridor": f"{round(100.0 * in_corr / len(local_pts))}%",
            "on_pct": f"{round(100.0 * on_cnt / len(local_pts))}%",
            "count": str(len(local_pts)),
        }
    else:
        stats = {"min_max": "—", "in_corridor": "—", "on_pct": "—", "count": "0"}
    return svg, stats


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
    ac_alias = str(d.get("ac_alias") or d.get("ir_device_name") or d.get("device_id") or "").strip()
    rem_part = f"{rem_name} ({rem_alias})" if rem_alias else rem_name
    ac_part = f"{ac_name} ({ac_alias})" if ac_alias else ac_name
    return f"{rem_part} — {ac_part}"


def _format_pair_short(d: dict[str, Any]) -> str:
    em = d.get("entity_mapping") or {}
    rem_name = str(d.get("remote_ha_device_name") or em.get("remote_entity") or "—").strip()
    ac_name = str(d.get("device_name") or d.get("device_id") or "—").strip()
    return f"{rem_name} — {ac_name}"


def _render_breadcrumbs(items: list[tuple[str, str]]) -> str:
    if not items:
        return ""
    parts: list[str] = []
    last_idx = len(items) - 1
    for idx, (label, href) in enumerate(items):
        if idx > 0:
            parts.append('<span class="bc-sep">/</span>')
        lbl_esc = html.escape(label)
        if href and idx < last_idx:
            parts.append(f'<a href="{html.escape(href, quote=True)}">{lbl_esc}</a>')
        else:
            parts.append(f'<span class="bc-cur">{lbl_esc}</span>')
    return f'<nav class="breadcrumbs" data-pwa-hide="1" aria-label="Навигация">{"".join(parts)}</nav>'


def _render_device_selector(
    tab: str,
    devices: list[dict[str, Any]],
    sel_id: str,
    extra_html: str = "",
) -> str:
    opts = "".join(
        f'<option value="{html.escape(str(d["device_id"]), quote=True)}" {"selected" if d["device_id"] == sel_id else ""}>{html.escape(_format_pair_short(d))}</option>'
        for d in devices
    )
    return (
        f'<div class="card">'
        f'<form method="get" action="/settings" class="inline-row">'
        f'<input type="hidden" name="tab" value="{html.escape(tab, quote=True)}">'
        f'<span class="inline-lbl">Пара:</span>'
        f'<select name="device_id" onchange="this.form.submit()" style="width:auto;min-width:min(280px,100%);max-width:100%;">{opts}</select>'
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
    temp_off = safe_float(rule.get("temp_offset_c"), 0.0)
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
          <form method="post" action="/settings?tab=profiles&device_id={dev_q}" id="prof-manage-form">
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


def _render_onboarding_modal_if_needed(is_empty: bool, onboarding_dismissed: bool, show_help: bool) -> str:
    if not ((is_empty and not onboarding_dismissed) or show_help):
        return ""
    return f"""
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


def _render_control_tab(store: StateStore, devices: list[dict[str, Any]], sel_dev: dict[str, Any] | None, tz: tzinfo) -> str:
    if not sel_dev:
        return '<div class="card"><p class="muted">Нет настроенных пар. Перейдите во вкладку «Настройки».</p></div>'
    did = str(sel_dev.get("device_id") or "")
    did_q = html.escape(did, quote=True)
    rule = store.get_regulation_rule(did) or default_ic_regulation_rule(did, str(sel_dev.get("device_name") or did))
    ctrl = store.get_control_state(did) or {}
    is_on = bool(sel_dev.get("assumed_is_on", False))
    season = str(sel_dev.get("season_mode") or "winter").strip().lower()
    target_t = sel_dev.get("target_temp_c", 24.0)
    auto_enabled = bool(rule.get("auto_enabled", True))
    vac = bool(sel_dev.get("vacation_mode", False))
    fsm = str(ctrl.get("fsm_state") or "IDLE_OFF")
    now_utc = datetime.now(timezone.utc)
    win_info = resolve_effective_window(
        now_utc.astimezone(tz), normalize_hhmm(rule.get("window_start")), normalize_hhmm(rule.get("window_end")), ctrl, now_utc=now_utc
    )
    ov_badge = ""
    if win_info.get("override_active") and win_info.get("override_until"):
        ov_dt = parse_utc_dt(win_info["override_until"])
        ov_hhmm = ov_dt.astimezone(tz).strftime("%H:%M") if ov_dt else ""
        if ov_hhmm:
            ov_lbl = "Досрочный старт до" if win_info.get("override_mode") == "force_in" else "Досрочный стоп до"
            ov_badge = f' <span class="badge warn">{ov_lbl} {html.escape(ov_hhmm)}</span>'
    cal_season = resolve_calendar_season(now_utc.astimezone(tz), store.get_season_config())
    if cal_season == "winter":
        season_badge = '<span class="badge on">Сезон: Зима</span>'
    elif cal_season == "summer":
        season_badge = '<span class="badge on">Сезон: Лето</span>'
    else:
        season_badge = '<span class="badge off">Сезон: не задан</span>'
    on_badge = '<span class="badge on">ВКЛ</span>' if is_on else '<span class="badge off">ВЫКЛ</span>'
    auto_badge = '<span class="badge on">Авто: ВКЛ</span>' if auto_enabled else '<span class="badge warn">Авто: ВЫКЛ</span>'
    vac_badge = '<span class="badge warn">Отпуск: ВКЛ</span>' if vac else '<span class="badge off">Отпуск: ВЫКЛ</span>'
    t_str = f"{sel_dev['temperature_c']:.1f} °C" if sel_dev.get("temperature_c") is not None else "—"
    h_str = f"{sel_dev['humidity_pct']:.0f} %" if sel_dev.get("humidity_pct") is not None else "—"
    upd_str = _fmt_local_ts(sel_dev.get("updated_at"), tz)

    cycle_btn_html = ""
    if win_info.get("has_window"):
        cmd_val, cmd_lbl = ("cycle_stop", "Завершить цикл") if win_info.get("in_window") else ("cycle_start", "Запустить цикл")
        cycle_btn_html = f'<button type="submit" name="mode_cmd" value="{cmd_val}" class="btn btn-neutral">{cmd_lbl}</button>'

    return _render_device_selector("control", devices, did) + f"""
            <div class="card">
              <div class="card-head" style="margin-bottom:6px;">
                <div style="display:flex;flex-wrap:wrap;gap:6px;align-items:center;">
                  {on_badge} {auto_badge} {vac_badge} {season_badge}{ov_badge}
                </div>
                <div class="metrics" style="font-size:15px;"><strong>{html.escape(t_str)}</strong> · {html.escape(h_str)}</div>
              </div>
              <div class="muted">FSM: <code>{html.escape(fsm)}</code> · Телеметрия: <code>{html.escape(upd_str)}</code></div>
            </div>

            <div class="card">
              <h3 style="margin-bottom:10px;">Оперативные команды</h3>
              <form method="post" action="/settings?tab=control&device_id={did_q}">
                <input type="hidden" name="action" value="manual_control">
                <input type="hidden" name="device_id" value="{did_q}">
                <div class="btn-grid">
                  <button type="submit" name="power_cmd" value="on" class="btn btn-neutral{' is-active' if is_on else ''}">Включить</button>
                  <button type="submit" name="power_cmd" value="off" class="btn btn-neutral{' is-active' if not is_on else ''}">Выключить</button>
                </div>
              </form>
              <form method="post" action="/settings?tab=control&device_id={did_q}" style="margin-top:12px;">
                <input type="hidden" name="action" value="manual_control">
                <input type="hidden" name="device_id" value="{did_q}">
                <div class="grid2-ctrl">
                  <label>Режим:
                    <select name="season_mode">
                      <option value="winter" {'selected' if season != 'summer' else ''}>Обогрев</option>
                      <option value="summer" {'selected' if season == 'summer' else ''}>Охлаждение</option>
                    </select>
                  </label>
                  <label>Цель, °C:
                    <input type="number" name="target_temp_c" step="0.5" min="16" max="30" value="{target_t}">
                  </label>
                </div>
                <div style="margin-top:10px;">
                  <button type="submit" name="power_cmd" value="save" class="btn primary ctrl-apply-btn">Сохранить</button>
                </div>
              </form>
            </div>

            <div class="card">
              <h3 style="margin-bottom:10px;">Режимы автоматики</h3>
              <form method="post" action="/settings?tab=control&device_id={did_q}">
                <input type="hidden" name="action" value="control_modes">
                <input type="hidden" name="device_id" value="{did_q}">
                <div class="btn-grid">
                  <button type="submit" name="mode_cmd" value="{'vac_off' if vac else 'vac_on'}" class="btn btn-neutral{' is-active' if vac else ''}">Отпуск</button>
                  {cycle_btn_html}
                </div>
              </form>
            </div>
            """


def _render_history_tab(
    store: StateStore,
    devices: list[dict[str, Any]],
    sel_dev: dict[str, Any] | None,
    interval: str,
    tz: tzinfo,
    *,
    extra_sensors: bool = False,
) -> str:
    if not sel_dev:
        return '<div class="card"><p class="muted">Нет пар для отображения истории.</p></div>'
    did = str(sel_dev.get("device_id") or "")
    rule = store.get_regulation_rule(did) or default_ic_regulation_rule(did, str(sel_dev.get("device_name") or did))
    win_start = normalize_hhmm(rule.get("window_start"))
    win_end = normalize_hhmm(rule.get("window_end"))
    hyst = max(0.0, float(rule.get("hysteresis_c") if rule.get("hysteresis_c") is not None else 1.0))
    target_t = safe_float(sel_dev.get("target_temp_c"), 24.0)
    low_thr, high_thr = round(target_t - hyst, 2), round(target_t + hyst, 2)

    min_ts, max_ts = store.query_telemetry_bounds(did)
    intervals = _build_available_intervals(min_ts, max_ts, win_start, win_end, tz, max_items=8)
    rolling_iv = next((iv for iv in intervals if iv.get("is_rolling")), intervals[0])
    default_iv = next((iv for iv in intervals if not iv.get("is_rolling")), rolling_iv)
    active_iv = next((iv for iv in intervals if iv["key"] == interval), default_iv)
    pts = store.query_telemetry_range(
        did,
        active_iv["plot_start"].astimezone(timezone.utc),
        active_iv["plot_end"].astimezone(timezone.utc),
    )
    extra_series: list[dict[str, Any]] = []
    extra_legend_items: list[str] = []
    if extra_sensors:
        r_alias = str(sel_dev.get("room_alias") or "").strip()
        if r_alias:
            temp_room_sensors = [
                rs for rs in store.list_room_sensors(r_alias)
                if str(rs.get("sensor_type") or "") == "temperature"
            ]
            palette = ("#8250df", "#bf8700", "#0550ae")
            for idx_rs, rs in enumerate(temp_room_sensors):
                sid_rs = str(rs.get("sensor_id") or "")
                rs_pts_raw = store.query_room_sensor_telemetry_range(
                    active_iv["plot_start"].astimezone(timezone.utc),
                    active_iv["plot_end"].astimezone(timezone.utc),
                    sensor_id=sid_rs,
                )
                parsed_pts: list[tuple[datetime, float]] = []
                for rp in rs_pts_raw:
                    rv = rp.get("value_num")
                    if rv is None or isinstance(rv, bool):
                        continue
                    try:
                        vf = float(rv)
                    except (TypeError, ValueError):
                        continue
                    dt_p = parse_utc_dt(rp.get("ts"))
                    if dt_p is not None and math.isfinite(vf):
                        parsed_pts.append((dt_p, vf))
                col = palette[idx_rs % len(palette)]
                lbl_rs = str(rs.get("ha_name") or rs.get("entity_id") or sid_rs)
                if parsed_pts:
                    extra_series.append({"label": lbl_rs, "points": parsed_pts, "color": col})
                    extra_legend_items.append(
                        f'<span><i class="leg-sw" style="background:{col};height:2px;margin:4px 0;"></i>Доп.: {html.escape(lbl_rs)}</span>'
                    )

    svg_html, stats = _render_history_svg(
        pts,
        active_iv["plot_start"],
        active_iv["plot_end"],
        tz,
        low_thr,
        high_thr,
        win_start_local=None if active_iv.get("is_rolling") else active_iv["win_start"],
        win_end_local=None if active_iv.get("is_rolling") else active_iv["win_end"],
        extra_series=extra_series,
    )
    dev_opts = "".join(
        f'<option value="{html.escape(str(d.get("device_id") or ""), quote=True)}" {"selected" if d.get("device_id") == did else ""}>'
        f'{html.escape(_format_pair_short(d))}</option>'
        for d in devices
    )
    iv_opts = "".join(
        f'<option value="{html.escape(iv["key"], quote=True)}" {"selected" if iv["key"] == active_iv["key"] else ""}>{html.escape(iv["label"])}</option>'
        for iv in intervals
    )
    return f"""
            <div class="card">
              <form method="get" action="/settings" class="hist-filter-row" style="margin-bottom:10px;">
                <input type="hidden" name="tab" value="history">
                <label>Кондиционер:
                  <select name="device_id" onchange="this.form.submit()">{dev_opts}</select>
                </label>
                <label>Интервал (окно):
                  <select name="interval" onchange="this.form.submit()">{iv_opts}</select>
                </label>
                <label class="chk hist-extra-chk">
                  <input type="checkbox" name="extra_sensors" value="1" {"checked" if extra_sensors else ""} onchange="this.form.submit()">
                  <span>Доп. датчики</span>
                </label>
              </form>
              <div class="card-head" style="margin-bottom:8px;">
                <div class="muted">Коридор: <code>[{low_thr:.1f}; {high_thr:.1f}] °C</code> · Окно графика: <code>{active_iv["plot_start"].strftime("%d.%m %H:%M")} – {active_iv["plot_end"].strftime("%d.%m %H:%M")}</code></div>
              </div>
              <div class="hist-chart-wrap">
                {svg_html}
                <div class="hist-legend">
                  <span><i class="leg-sw" style="background:#1f6feb"></i>T контура</span>
                  <span><i class="leg-sw" style="background:#dafbe1;border:1px solid #4ac26b"></i>Коридор</span>
                  <span><i class="leg-sw" style="background:#ff8182;opacity:0.5"></i>Работа ON</span>
                  <span><i class="leg-sw" style="background:#0969da"></i>Границы окна</span>
                  {"".join(extra_legend_items)}
                </div>
              </div>
              <div class="hist-stats">
                <div class="stat-card"><div class="stat-lbl">Мин / Макс T</div><div class="stat-val">{html.escape(stats["min_max"])}</div></div>
                <div class="stat-card"><div class="stat-lbl">В коридоре</div><div class="stat-val">{html.escape(stats["in_corridor"])}</div></div>
                <div class="stat-card"><div class="stat-lbl">Доля ON</div><div class="stat-val">{html.escape(stats["on_pct"])}</div></div>
                <div class="stat-card"><div class="stat-lbl">Точек</div><div class="stat-val">{html.escape(stats["count"])}</div></div>
              </div>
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




_WEATHER_CONDITIONS_RU = {
    "clear-night": "Ясная ночь",
    "cloudy": "Облачно",
    "fog": "Туман",
    "hail": "Град",
    "lightning": "Гроза",
    "lightning-rainy": "Гроза с дождём",
    "partlycloudy": "Переменная облачность",
    "pouring": "Ливень",
    "rainy": "Дождь",
    "snowy": "Снег",
    "snowy-rainy": "Дождь со снегом",
    "sunny": "Ясно",
    "windy": "Ветрено",
    "windy-variant": "Ветрено",
    "exceptional": "Особые условия",
}


def _render_weather_tab(store: StateStore, ha_catalog: dict[str, Any] | None, *, base_path: str = "") -> str:
    w_cfg = store.get_weather_config()
    src = str(w_cfg.get("source") or "none")
    is_ignored = src == "none"
    ui_src = str(w_cfg.get("last_source") or "weather") if is_ignored else src
    if ui_src not in ("sensor", "weather", "manual"):
        ui_src = "weather"
    eid = str(w_cfg.get("entity_id") or "")
    manual_t = float(w_cfg.get("manual_temp_c") or 18.0)
    winter_warm = float(w_cfg.get("winter_warm_c") or 15.0)
    summer_cool = float(w_cfg.get("summer_cool_c") or 22.0)
    safety_en = bool(w_cfg.get("safety_enabled", False))
    safety_min = float(w_cfg.get("safety_min_temp_c") if w_cfg.get("safety_min_temp_c") is not None else -15.0)
    safety_max = float(w_cfg.get("safety_max_temp_c") if w_cfg.get("safety_max_temp_c") is not None else 43.0)
    safety_hyst = float(w_cfg.get("safety_hyst_c") if w_cfg.get("safety_hyst_c") is not None else 2.0)
    safety_blocked = bool(w_cfg.get("safety_blocked", False))
    safety_chk = " checked" if safety_en else ""
    safety_fs_dis = "" if safety_en else " disabled"

    cat = ha_catalog if isinstance(ha_catalog, dict) else {}
    sensors = list(cat.get("temperature_sensors") or [])
    weathers = list(cat.get("weather_entities") or [])

    cur_temp: float | None = None
    if src == "manual":
        cur_temp = manual_t
    elif src == "sensor":
        found = next((x for x in sensors if x.get("entity_id") == eid), None)
        if found and found.get("temperature") is not None:
            cur_temp = float(found["temperature"])
    elif src == "weather":
        found = next((x for x in weathers if x.get("entity_id") == eid), None)
        if found and found.get("temperature") is not None:
            cur_temp = float(found["temperature"])

    weather_details_html = ""
    if src == "weather":
        found_w = next((x for x in weathers if x.get("entity_id") == eid), None)
        if found_w and found_w.get("temperature") is not None:
            cond_raw = str(found_w.get("state") or "").strip().lower()
            cond_ru = _WEATHER_CONDITIONS_RU.get(cond_raw, cond_raw or "—")
            chips = [f"<b>{cur_temp:.1f} °C</b>", html.escape(cond_ru)]
            if found_w.get("humidity") is not None:
                chips.append(f"Влажность: {float(found_w['humidity']):.0f}%")
            if found_w.get("pressure") is not None:
                p_u = str(found_w.get("pressure_unit") or "hPa").replace("hPa", "гПа")
                chips.append(f"Давление: {float(found_w['pressure']):.0f} {html.escape(p_u)}")
            if found_w.get("wind_speed") is not None:
                w_u = str(found_w.get("wind_speed_unit") or "м/с")
                chips.append(f"Ветер: {float(found_w['wind_speed']):.1f} {html.escape(w_u)}")
            weather_details_html = '<div class="section-box" style="margin-top:10px;"><div class="section-title">Текущая погода</div><div class="inline-row">' + " · ".join(chips) + "</div></div>"
    elif src == "sensor" and cur_temp is not None:
        weather_details_html = f'<div class="section-box" style="margin-top:10px;"><div class="section-title">Текущая погода (датчик)</div><div><b>{cur_temp:.1f} °C</b> (<code>{html.escape(eid)}</code>)</div></div>'
    elif src == "manual" and cur_temp is not None:
        weather_details_html = f'<div class="section-box" style="margin-top:10px;"><div class="section-title">Текущая погода (ручной ввод)</div><div><b>{cur_temp:.1f} °C</b></div></div>'

    block_note = ""
    if cur_temp is not None:
        w_blk = "блокируется" if cur_temp >= winter_warm else "разрешено"
        s_blk = "блокируется" if cur_temp <= summer_cool else "разрешено"
        s_note = ""
        if safety_en:
            is_s_blk = (cur_temp <= safety_min or cur_temp >= safety_max) or (safety_blocked and not (cur_temp >= safety_min + safety_hyst and cur_temp <= safety_max - safety_hyst))
            s_note = f" Безопасность: пуски компрессора — <b>{'заблокированы' if is_s_blk else 'разрешены'}</b>."
        block_note = f'<p class="muted" style="margin:6px 0 0 0;">При {cur_temp:.1f} °C принудительное включение <code>max_off</code>: зимой — <b>{w_blk}</b>, летом — <b>{s_blk}</b>.{s_note}</p>'

    def _build_opts(items: list[dict[str, Any]], selected_id: str, empty_lbl: str) -> str:
        opts = [f'<option value="">{html.escape(empty_lbl)}</option>']
        seen = set()
        for it in items:
            it_id = str(it.get("entity_id") or "")
            if not it_id:
                continue
            seen.add(it_id)
            t_v = it.get("temperature")
            t_sfx = f" ({float(t_v):.1f} °C)" if t_v is not None else " (н/д)"
            lbl = f"{it.get('name') or it_id} [{it_id}]{t_sfx}"
            sel = " selected" if it_id == selected_id else ""
            opts.append(f'<option value="{html.escape(it_id, quote=True)}"{sel}>{html.escape(lbl)}</option>')
        if selected_id and selected_id not in seen:
            opts.append(f'<option value="{html.escape(selected_id, quote=True)}" selected>{html.escape(selected_id)} (не найден в HA)</option>')
        return "".join(opts)

    sensor_opts = _build_opts(sensors, eid if ui_src == "sensor" else "", "— Выберите температурный датчик —")
    weather_opts = _build_opts(weathers, eid if ui_src == "weather" else "", "— Выберите встроенный прогноз HA —")

    src_opts = "".join(
        f'<option value="{k}"{" selected" if ui_src == k else ""}>{html.escape(lbl)}</option>'
        for k, lbl in (
            ("sensor", "Физический датчик температуры (sensor.*)"),
            ("weather", "Встроенный прогноз погоды HA (weather.*)"),
            ("manual", "Ручной ввод (°C)"),
        )
    )
    disp_sensor = "block" if ui_src == "sensor" else "none"
    disp_weather = "block" if ui_src == "weather" else "none"
    disp_manual = "block" if ui_src == "manual" else "none"
    ign_chk = " checked" if is_ignored else ""
    fs_dis = " disabled" if is_ignored else ""

    return f"""
    <div class="card">
      <div class="card-head">
        <h3>Погода</h3>
      </div>
      <p class="muted" style="margin-top:0;">Глобальная настройка для всех контуров: отменяет принудительное включение по таймеру <code>max_off</code>, когда на улице достаточно тепло зимой или прохладно летом.</p>
      {weather_details_html}
      {block_note}
      <form method="post" action="/settings?tab=weather" style="margin-top:12px;">
        <input type="hidden" name="action" value="save_weather">
        <div style="margin-bottom:12px;">
          <label class="chk">
            <input type="checkbox" name="weather_ignore" id="chk-weather-ignore" value="1" onchange="onWeatherIgnoreChange(this)"{ign_chk}>
            <span>Не учитывать</span>
          </label>
        </div>
        <fieldset id="weather-fields-wrap" class="weather-fieldset"{fs_dis}>
          <div class="section-box" style="margin-bottom:12px;">
            <div class="section-title">Источник данных</div>
            <div class="grid2">
              <label class="lbl-nowrap">Тип источника
                <select name="weather_source" id="sel-weather-source" onchange="onWeatherSourceChange(this)">
                  {src_opts}
                </select>
              </label>
              <div id="weather-sensor-wrap" style="display:{disp_sensor};">
                <label class="lbl-nowrap">Сущность HA
                  <select name="weather_sensor_entity" id="sel-weather-sensor">
                    {sensor_opts}
                  </select>
                </label>
              </div>
              <div id="weather-forecast-wrap" style="display:{disp_weather};">
                <label class="lbl-nowrap">Сущность HA
                  <select name="weather_forecast_entity" id="sel-weather-forecast">
                    {weather_opts}
                  </select>
                </label>
              </div>
              <div id="weather-manual-wrap" style="display:{disp_manual};">
                <label class="lbl-nowrap">Температура (°C)
                  <input type="number" name="weather_manual_temp_c" step="0.5" min="-40" max="55" value="{manual_t:.1f}">
                </label>
              </div>
            </div>
          </div>
          <div class="section-box" style="margin-bottom:12px;">
            <div class="section-title">Критерии блокировки принудительного включения</div>
            <div class="grid2">
              <label class="lbl-nowrap">Блокировать зимой, если теплее, чем
                <input type="number" name="weather_winter_warm_c" step="0.5" min="-20" max="35" value="{winter_warm:.1f}">
              </label>
              <label class="lbl-nowrap">Блокировать летом, если холоднее, чем
                <input type="number" name="weather_summer_cool_c" step="0.5" min="0" max="40" value="{summer_cool:.1f}">
              </label>
            </div>
            <p class="muted" style="margin:8px 0 0 0;">Если выбранный датчик или прогноз временно недоступен (<code>unavailable</code> / <code>unknown</code>), блокировка не срабатывает и контур работает штатно.</p>
          </div>
          <div class="section-box" style="margin-bottom:12px;">
            <div class="card-head" style="margin-bottom:8px;">
              <div class="section-title" style="margin-bottom:0;">Безопасность</div>
              <label class="chk">
                <input type="checkbox" name="weather_safety_enabled" id="chk-weather-safety" value="1" onchange="onWeatherSafetyChange(this)"{safety_chk}>
                <span>Включить</span>
              </label>
            </div>
            <fieldset id="weather-safety-fieldset" class="weather-fieldset"{safety_fs_dis}>
              <div class="grid3">
                <label class="lbl-nowrap">Не включать при T ниже, чем (°C)
                  <input type="number" name="weather_safety_min_temp_c" step="0.5" min="-40" max="20" value="{safety_min:.1f}">
                </label>
                <label class="lbl-nowrap">Не включать при T выше, чем (°C)
                  <input type="number" name="weather_safety_max_temp_c" step="0.5" min="20" max="60" value="{safety_max:.1f}">
                </label>
                <label class="lbl-nowrap">Гистерезис возврата (°C)
                  <input type="number" name="weather_safety_hyst_c" step="0.5" min="0.5" max="10" value="{safety_hyst:.1f}">
                </label>
              </div>
              <p class="muted" style="margin:8px 0 0 0;">Глобальное ограничение независимо от сезона: блокирует новые пуски компрессора, не прерывая уже работающий цикл.</p>
            </fieldset>
          </div>
        </fieldset>
        <button type="submit" class="btn primary">Сохранить настройки погоды</button>
      </form>
    </div>
    """


_MONTH_NAMES_RU = (
    (1, "Январь"), (2, "Февраль"), (3, "Март"), (4, "Апрель"),
    (5, "Май"), (6, "Июнь"), (7, "Июль"), (8, "Август"),
    (9, "Сентябрь"), (10, "Октябрь"), (11, "Ноябрь"), (12, "Декабрь"),
)


def _month_select_opts(selected_month: int | None) -> str:
    parts = ['<option value="">— не задан —</option>']
    for m_num, m_name in _MONTH_NAMES_RU:
        sel = "selected" if selected_month == m_num else ""
        parts.append(f'<option value="{m_num}" {sel}>{m_name}</option>')
    return "".join(parts)


def _render_rooms_tab(
    store: StateStore,
    ha_catalog: dict[str, Any] | None,
    *,
    selected_room_alias: str = "",
    tz: tzinfo = timezone.utc,
    base_path: str = "",
) -> str:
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

    del_room_btn = (
        '<button type="button" class="btn danger" onclick="openConfirmModal(\'Удалить комнату и все её независимые датчики? Привязанные пары останутся в системе.\', function(){document.getElementById(\'room-delete-form\').submit();}, \'Удалить\');">Удалить комнату</button>'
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

            rows_html.append(
                f'<tr>'
                f'<td>{html.escape(type_disp)}</td>'
                f'<td><div>{html.escape(ha_nm)}</div><div class="muted"><code>{html.escape(eid)}</code></div></td>'
                f'<td>{cur_data_html}</td>'
                f'<td>'
                f'<form method="post" action="/settings?tab=rooms&room_alias={cur_alias_q}" style="margin:0;">'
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
                f'<button type="button" class="btn-icon" title="График за текущие сутки" aria-label="График за текущие сутки" onclick="openRoomSensorChart(&#39;{sid_q}&#39;);">&#128200;</button>'
                f'<form method="post" action="/settings?tab=rooms&room_alias={cur_alias_q}" style="margin:0;" id="del-rs-{sid_q}">'
                f'<input type="hidden" name="action" value="delete_room_sensor">'
                f'<input type="hidden" name="room_alias" value="{cur_alias_q}">'
                f'<input type="hidden" name="sensor_id" value="{sid_q}">'
                f'<button type="button" class="btn-icon danger" title="Удалить датчик" aria-label="Удалить датчик" onclick="openConfirmModal(&#39;Удалить датчик из комнаты?&#39;, function(){{document.getElementById(&#39;del-rs-{sid_q}&#39;).submit();}}, &#39;Удалить&#39;);">&#128465;</button>'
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
        cand_opts_parts = ['<option value="">— выберите сущность HA —</option>']
        for c in candidates:
            c_eid = str(c.get("entity_id") or "")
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
            <form method="post" action="/settings?tab=rooms&room_alias={cur_alias_q}" class="inline-row" style="gap:8px;flex-wrap:wrap;" onsubmit="return onAddRoomSensorSubmit(this);">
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
          <a class="btn primary" href="/settings?tab=rooms&room_alias=__new__">+ Добавить комнату</a>
        </div>
        <div class="inline-row" style="gap:8px;">
          <input type="date" id="rooms-report-date" value="{html.escape(today_str, quote=True)}" aria-label="Дата выгрузки" style="width:auto;">
          <a class="btn muted-btn" id="btn-rooms-report" href="/api/v1/rooms/report?download=1&date={html.escape(today_str, quote=True)}" onclick="onRoomsReportClick(this, '{bp}');">Скачать отчёт по комнатам (.md)</a>
        </div>
      </div>
    </div>

    <div class="card">
      <h3>{"Новая комната" if is_new else f"Описание комнаты: {html.escape(cur_name or cur_alias)}"}</h3>
      <form method="post" action="/settings?tab=rooms" id="room-form" onsubmit="return onRoomFormSubmit();">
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
      <form method="post" action="/settings?tab=rooms" id="room-delete-form" style="display:none;">
        <input type="hidden" name="action" value="delete_room">
        <input type="hidden" name="room_alias" value="{html.escape(cur_alias, quote=True)}">
      </form>
    </div>
    {sensors_card_html}
    """


def render_settings_page(
    store: StateStore,
    *,
    tab: str = "control",
    selected_device_id: str = "",
    room_alias: str = "",
    pair_id: str = "",
    view: str = "",
    interval: str = "",
    extra_sensors: bool = False,
    ac_alias: str = "",
    selected_remote_alias: str = "",
    selected_ac_alias: str = "",
    open_remote_box: bool = False,
    open_ac_box: bool = False,
    show_help: bool = False,
    ha_catalog: dict[str, Any] | None = None,
    flash_msg: str = "",
    flash_level: str = "ok",
    validation_result: dict[str, Any] | None = None,
    base_path: str = "",
    last_cron_at: str = "",
) -> str:
    active_tab = "profiles" if tab == "params" else (tab if tab in _VALID_TABS else "control")
    devices = [device_row_to_ui_dict(d) for d in store.list_device_states()]
    profiles = store.list_room_profiles()
    tz_name = store.get_active_tz_name()
    tz = store.get_active_tz()

    if not selected_device_id and devices:
        selected_device_id = str(devices[0].get("device_id") or "")
    sel_dev = next((d for d in devices if d.get("device_id") == selected_device_id), devices[0] if devices else None)

    nav_items = [
        ("control", "Управление", False),
        ("history", "История", False),
        ("rooms", "Комнаты", True),
        ("weather", "Погода", True),
        ("profiles", "Профили", True),
        ("settings", "Настройки", True),
    ]
    nav_html = "".join(
        f'<a class="tab {"active" if k == active_tab else ""}"{" data-pwa-hide=\"1\"" if pwa_hide else ""} href="/settings?tab={k}&device_id={html.escape(selected_device_id, quote=True)}">{label}</a>'
        for k, label, pwa_hide in nav_items
    ) + '<a class="tab" data-pwa-hide="1" title="Справка" href="/settings?tab=settings&help=1">?</a>'

    tab_titles = {k: label for k, label, _ in nav_items}
    bc_items: list[tuple[str, str]] = [(tab_titles.get(active_tab, "Управление"), "")]
    if active_tab in ("params", "profiles", "history") and sel_dev:
        bc_items = [
            (tab_titles[active_tab], f"/settings?tab={active_tab}"),
            (_format_pair_short(sel_dev), ""),
        ]

    flash_html = f'<div class="alert {html.escape(flash_level)}">{html.escape(flash_msg)}</div>' if flash_msg else ""
    onboarding_modal_html = _render_onboarding_modal_if_needed(
        store.is_empty_setup(), store.get_setting("onboarding_dismissed", "0") == "1", show_help
    )

    if active_tab == "control":
        body_html = _render_control_tab(store, devices, sel_dev, tz)
    elif active_tab == "profiles":
        body_html = _render_profiles_tab(store, devices, profiles, sel_dev, tz)
    elif active_tab == "history":
        body_html = _render_history_tab(store, devices, sel_dev, interval, tz, extra_sensors=extra_sensors)
    elif active_tab == "rooms":
        body_html = _render_rooms_tab(store, ha_catalog, selected_room_alias=room_alias, tz=tz, base_path=base_path)
    elif active_tab == "weather":
        body_html = _render_weather_tab(store, ha_catalog, base_path=base_path)
    else:
        body_html, custom_bc = _render_settings_tab_body(
            store, devices, sel_dev, tz_name,
            pair_id=pair_id, view=view, ac_alias=ac_alias,
            selected_remote_alias=selected_remote_alias, selected_ac_alias=selected_ac_alias,
            open_remote_box=open_remote_box, open_ac_box=open_ac_box,
            ha_catalog=ha_catalog, validation_result=validation_result, base_path=base_path,
        )
        if custom_bc:
            bc_items = custom_bc

    if show_help:
        bc_items = [("Настройки", "/settings?tab=settings"), ("Справка", "")]
    breadcrumbs_html = _render_breadcrumbs(bc_items)

    page_html = f"""<!DOCTYPE html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="default">
<meta name="apple-mobile-web-app-title" content="Smart-IC">
<link rel="apple-touch-icon" href="/smart-ic-192.png">
<title>Smart-IC Local Bridge</title>
<link rel="manifest" href="/manifest.json">
<link rel="icon" type="image/x-icon" href="/favicon.ico">
<link rel="stylesheet" href="/assets/app.css?v={html.escape(ADDON_VERSION, quote=True)}">
<script src="/assets/app.js?v={html.escape(ADDON_VERSION, quote=True)}"></script>
</head>
<body data-base-path="{html.escape(base_path.rstrip('/'), quote=True)}" data-active-tab="{html.escape(active_tab, quote=True)}" data-cron-interval="{CRON_INTERVAL_SEC}" data-last-cron-at="{html.escape(last_cron_at, quote=True)}">
  <div class="wrap{' wrap-narrow' if active_tab in ('control', 'history') else ''}">
    <header>
      <div class="brand" data-pwa-hide="1"><img src="/smart-ic-192.png" alt="">Smart-IC Local Bridge</div>
      <nav class="tabs">{nav_html}</nav>
    </header>
    <div id="pwaInstallWrap" class="pwa-bar" data-pwa-hide="1"><span>Установить Smart-IC как приложение</span><button type="button" id="pwaInstallBtn" class="btn sm primary">Установить</button></div>
    <div id="pwaIosHint" class="pwa-bar" data-pwa-hide="1"><span>Для установки на iPhone: <b>Поделиться</b> &rarr; <b>На экран &laquo;Домой&raquo;</b></span><button type="button" id="pwaIosClose" class="pwa-close" aria-label="Скрыть">&times;</button></div>
    {breadcrumbs_html}
    {flash_html}
    {onboarding_modal_html}
    {body_html}
  </div>
  <div id="irDirtyModal" class="modal-backdrop" style="display:none;" role="dialog" aria-modal="true" aria-label="Несохранённые изменения">
    <div class="modal-box" style="max-width:420px;">
      <h3 style="margin-top:0;">Несохранённые изменения</h3>
      <p class="muted" style="font-size:13px;margin:8px 0 14px;">В редакторе ИК-команд есть несохранённые правки. Сохранить их перед уходом со страницы?</p>
      <div class="row" style="justify-content:flex-end;">
        <button type="button" id="irDirtyStayBtn" class="btn">Остаться</button>
        <button type="button" id="irDirtyDiscardBtn" class="btn danger">Отказаться</button>
        <button type="button" id="irDirtySaveBtn" class="btn primary">Сохранить</button>
      </div>
    </div>
  </div>
  <div id="appConfirmModal" class="modal-backdrop" style="display:none;" role="dialog" aria-modal="true" aria-label="Подтверждение действия">
    <div class="modal-box" style="max-width:420px;">
      <h3 style="margin-top:0;">Подтверждение</h3>
      <p id="appConfirmMsg" class="muted" style="font-size:13px;margin:8px 0 14px;"></p>
      <div class="row" style="justify-content:flex-end;">
        <button type="button" id="appConfirmCancelBtn" class="btn">Отмена</button>
        <button type="button" id="appConfirmOkBtn" class="btn danger">Подтвердить</button>
      </div>
    </div>
  </div>
  <div id="histZoomOverlay" class="hist-zoom-ov" role="dialog" aria-modal="true" aria-label="Увеличенный график"><button type="button" id="histZoomClose" class="hist-zoom-close" aria-label="Закрыть">&times;</button><div id="histZoomStage" class="hist-zoom-stage"></div></div>
  <script>
  if ('serviceWorker' in navigator) {{
    const bpSw = (document.body.getAttribute('data-base-path') || '').replace(/[/]+$/, '');
    navigator.serviceWorker.register(bpSw + '/sw.js').catch(function() {{}});
  }}
  </script>
</body>
</html>"""
    return apply_ingress_prefix(page_html, base_path)
# BUILD_END: bld-20261224T1220Z-5d8f2a1c | smart_ic_local_bridge/src/settings_ui.py | add room sensor day chart SVG and history extra_sensors overlay
