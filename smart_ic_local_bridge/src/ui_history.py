# FILE_BUILD: bld-20261231T1210Z-7b2e4d9a | smart_ic_local_bridge/src/ui_history.py
import html
import math
from datetime import date, datetime, time as dt_time, timedelta, timezone, tzinfo
from typing import Any

from local_storage import StateStore, default_ic_regulation_rule
from ui_common import _format_pair_short
from utils import normalize_hhmm, parse_hhmm_tuple, parse_utc_dt, safe_float


def _telemetry_dt_to_interval_date(
    local_dt: datetime,
    win_start: str,
    win_end: str,
    *,
    manual_run: bool = False,
) -> date:
    st = parse_hhmm_tuple(normalize_hhmm(win_start))
    en = parse_hhmm_tuple(normalize_hhmm(win_end))
    if manual_run:
        if en and local_dt.time() >= dt_time(en[0], en[1]):
            return local_dt.date() + timedelta(days=1)
        return local_dt.date()
    if st and en and st > en and local_dt.time() >= dt_time(st[0], st[1]):
        return local_dt.date() + timedelta(days=1)
    return local_dt.date()


def _interval_bounds_for_date(
    target_date: date,
    win_start: str,
    win_end: str,
    active_tz: tzinfo,
    *,
    manual_run: bool = False,
) -> tuple[datetime, datetime, str]:
    st = parse_hhmm_tuple(normalize_hhmm(win_start))
    en = parse_hhmm_tuple(normalize_hhmm(win_end))
    if manual_run and en:
        end_local = datetime.combine(target_date, dt_time(en[0], en[1]), tzinfo=active_tz)
        start_local = end_local - timedelta(days=1)
    elif st and en and st > en:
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
    *,
    manual_run: bool = False,
) -> list[dict[str, Any]]:
    if min_ts is not None and max_ts is not None:
        min_d = _telemetry_dt_to_interval_date(min_ts.astimezone(active_tz), win_start, win_end, manual_run=manual_run)
        max_d = _telemetry_dt_to_interval_date(max_ts.astimezone(active_tz), win_start, win_end, manual_run=manual_run)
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
        win_s, win_e, label = _interval_bounds_for_date(cur_d, win_start, win_end, active_tz, manual_run=manual_run)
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
    for b_dt in (win_start_local, win_end_local):
        if b_dt is not None and start_local <= b_dt <= end_local:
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
        pts_ser = ser["points"]
        if len(pts_ser) == 1:
            dt_v, tv = pts_ser[0]
            extra_layers.append(
                f'<circle cx="{_x(dt_v):.1f}" cy="{_y(tv):.1f}" r="2.2" fill="{col}" opacity="0.75"/>'
            )
        else:
            e_poly = " ".join(f"{_x(dt_v):.1f},{_y(tv):.1f}" for dt_v, tv in pts_ser)
            extra_layers.append(
                f'<polyline fill="none" stroke="{col}" stroke-width="1.2" opacity="0.7" points="{e_poly}"/>'
            )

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
        + main_layer
        + "".join(extra_layers)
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
    manual_run = bool(rule.get("manual_run", False))
    win_start = normalize_hhmm(rule.get("window_start"))
    win_end = normalize_hhmm(rule.get("window_end"))
    hyst = max(0.0, float(rule.get("hysteresis_c") if rule.get("hysteresis_c") is not None else 1.0))
    target_t = safe_float(sel_dev.get("target_temp_c"), 24.0)
    low_thr, high_thr = round(target_t - hyst, 2), round(target_t + hyst, 2)

    min_ts, max_ts = store.query_telemetry_bounds(did)
    intervals = _build_available_intervals(min_ts, max_ts, win_start, win_end, tz, max_items=8, manual_run=manual_run)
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
        win_start_local=None if (active_iv.get("is_rolling") or manual_run) else active_iv["win_start"],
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
# BUILD_END: bld-20261231T1210Z-7b2e4d9a | smart_ic_local_bridge/src/ui_history.py | render window_end marker and 24h intervals for manual_run
