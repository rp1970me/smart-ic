# FILE_BUILD: bld-20261231T1030Z-4d8e2b1f | smart_ic_local_bridge/src/report.py
import json
import math
from datetime import datetime, timedelta, timezone
from typing import Any

from local_storage import StateStore, default_ic_regulation_rule, read_recent_logs
from utils import parse_utc_dt, safe_float


def _esc_md(val: Any) -> str:
    s = str(val if val is not None else "")
    return s.replace("|", "\\|").replace("\r", " ").replace("\n", " ").strip()


def _fmt_num(val: Any, digits: int = 1) -> str:
    if val is None or isinstance(val, bool):
        return "—"
    try:
        num = float(val)
    except (TypeError, ValueError):
        return "—"
    if not math.isfinite(num):
        return "—"
    if digits <= 0:
        return str(int(round(num)))
    return f"{num:.{digits}f}"


def _opt_finite(val: Any) -> float | None:
    num = safe_float(val, float("nan"))
    return num if math.isfinite(num) else None


def build_report_filename(store: StateStore, now_utc: datetime | None = None) -> str:
    dt = (now_utc or datetime.now(timezone.utc)).astimezone(store.get_active_tz())
    return f"smart-ic_local_{dt.strftime('%Y-%m-%d-%H%M')}_telemetry.md"


def build_logs_filename(store: StateStore, now_utc: datetime | None = None) -> str:
    dt = (now_utc or datetime.now(timezone.utc)).astimezone(store.get_active_tz())
    return f"smart-ic_local_{dt.strftime('%Y-%m-%d-%H%M')}_logs.jsonl"


def _point_step_minutes(parsed_ts: list[datetime | None], idx: int) -> float:
    cur = parsed_ts[idx]
    nxt = parsed_ts[idx + 1] if idx + 1 < len(parsed_ts) else None
    if cur is not None and nxt is not None:
        dt_min = (nxt - cur).total_seconds() / 60.0
        if 0.0 < dt_min <= 30.0:
            return dt_min
    prv = parsed_ts[idx - 1] if idx > 0 else None
    if cur is not None and prv is not None:
        dt_min = (cur - prv).total_seconds() / 60.0
        if 0.0 < dt_min <= 30.0:
            return dt_min
    return 5.0


def _compute_device_metrics(
    points: list[dict[str, Any]],
    *,
    target_temp_c: float,
    hysteresis_c: float,
    overshoot_margin_c: float,
    season_mode: str,
) -> dict[str, Any]:
    is_summer = str(season_mode or "winter").strip().lower() in ("summer", "cool")
    low_thr = target_temp_c - hysteresis_c
    high_thr = target_temp_c + hysteresis_c
    cutoff_thr = (low_thr - overshoot_margin_c) if is_summer else (high_thr + overshoot_margin_c)

    parsed_ts = [parse_utc_dt(p.get("ts")) for p in points]
    win_min = 0.0
    win_on_min = 0.0
    win_temp_min = 0.0
    discomfort_min = 0.0
    under_min = 0.0
    over_min = 0.0
    total_on_min = 0.0
    cutoff_points = 0
    win_temps: list[float] = []
    all_temps: list[float] = []
    slopes_on: list[float] = []
    slopes_off: list[float] = []
    max_overshoot = 0.0

    cycles_on = 0
    cycle_durations: list[float] = []
    cur_cycle_min = 0.0
    prev_on = False

    for idx, p in enumerate(points):
        step_min = _point_step_minutes(parsed_ts, idx)
        fsm = str(p.get("fsm_state") or "")
        in_window = fsm not in ("OUT_OF_WINDOW", "VACATION")
        is_on = bool(p.get("assumed_is_on"))
        t_val = _opt_finite(p.get("temperature_c"))
        sl_val = _opt_finite(p.get("slope_c_h"))

        if is_on:
            total_on_min += step_min
            if not prev_on:
                cycles_on += 1
                cur_cycle_min = 0.0
            cur_cycle_min += step_min
        elif prev_on:
            cycle_durations.append(cur_cycle_min)
            cur_cycle_min = 0.0
        prev_on = is_on

        if t_val is not None:
            all_temps.append(t_val)

        if not in_window:
            continue

        win_min += step_min
        if is_on:
            win_on_min += step_min
            if sl_val is not None:
                slopes_on.append(sl_val)
        elif sl_val is not None:
            slopes_off.append(sl_val)

        if t_val is None:
            continue

        win_temps.append(t_val)
        win_temp_min += step_min
        is_under = (t_val > high_thr) if is_summer else (t_val < low_thr)
        is_over = (t_val < low_thr) if is_summer else (t_val > high_thr)
        if is_under:
            under_min += step_min
            discomfort_min += step_min
        elif is_over:
            over_min += step_min
            discomfort_min += step_min

        overshoot = (low_thr - t_val) if is_summer else (t_val - high_thr)
        if overshoot > max_overshoot:
            max_overshoot = overshoot

        if fsm == "CUTOFF_HOLD_OFF" or ((t_val <= cutoff_thr) if is_summer else (t_val >= cutoff_thr)):
            cutoff_points += 1

    if prev_on and cur_cycle_min > 0.0:
        cycle_durations.append(cur_cycle_min)

    t_series = win_temps if win_temps else all_temps
    return {
        "total_points": len(points),
        "window_minutes": round(win_min, 1),
        "total_on_minutes": round(total_on_min, 1),
        "window_on_minutes": round(win_on_min, 1),
        "window_on_pct": round(100.0 * win_on_min / win_min, 1) if win_min > 0 else 0.0,
        "discomfort_pct": round(100.0 * discomfort_min / win_temp_min, 1) if win_temp_min > 0 else 0.0,
        "under_pct": round(100.0 * under_min / win_temp_min, 1) if win_temp_min > 0 else 0.0,
        "over_pct": round(100.0 * over_min / win_temp_min, 1) if win_temp_min > 0 else 0.0,
        "comfort_pct": round(100.0 * (win_temp_min - discomfort_min) / win_temp_min, 1) if win_temp_min > 0 else 0.0,
        "cutoff_points": cutoff_points,
        "cycles_on": cycles_on,
        "avg_cycle_on_min": round(sum(cycle_durations) / len(cycle_durations), 1) if cycle_durations else None,
        "t_min": round(min(t_series), 2) if t_series else None,
        "t_avg": round(sum(t_series) / len(t_series), 2) if t_series else None,
        "t_max": round(max(t_series), 2) if t_series else None,
        "avg_slope_on_c_h": round(sum(slopes_on) / len(slopes_on), 2) if slopes_on else None,
        "avg_slope_off_c_h": round(sum(slopes_off) / len(slopes_off), 2) if slopes_off else None,
        "max_overshoot_c": round(max_overshoot, 2) if win_temps else None,
        "low_thr": round(low_thr, 2),
        "high_thr": round(high_thr, 2),
    }


def _count_device_events(
    logs: list[dict[str, Any]],
    device_id: str,
    cutoff_utc: datetime,
) -> dict[str, int]:
    counts = {
        "relay": 0,
        "predictive_off": 0,
        "plateau_off": 0,
        "max_on_off": 0,
        "cutoff": 0,
        "no_reaction": 0,
    }
    ev_map = {
        "ic_relay_decision": "relay",
        "ic_predictive_decision": "predictive_off",
        "ic_thermal_plateau_off": "plateau_off",
        "ic_max_on_off": "max_on_off",
        "ic_emergency_cutoff": "cutoff",
        "ic_command_no_reaction": "no_reaction",
    }
    for item in logs:
        ev = str(item.get("event") or "")
        key = ev_map.get(ev)
        if not key:
            continue
        data = item.get("data") if isinstance(item.get("data"), dict) else {}
        if str(data.get("device_id") or "") != device_id:
            continue
        ts_dt = parse_utc_dt(item.get("ts"))
        if ts_dt is not None and ts_dt < cutoff_utc:
            continue
        counts[key] += 1
    return counts


def build_markdown_report(
    store: StateStore,
    hours: int = 24,
    log_tail: int = 200,
    device_id: str = "",
    instance_name: str = "",
) -> str:
    tz = store.get_active_tz()
    now_utc = datetime.now(timezone.utc)
    now_local = now_utc.astimezone(tz)
    h_val = max(1, min(720, int(hours)))
    cutoff_utc = now_utc - timedelta(hours=h_val)
    all_devices = store.list_device_states()
    target_did = str(device_id or "").strip()
    devices = [d for d in all_devices if str(d.get("device_id") or "") == target_did] if target_did else all_devices
    logs = read_recent_logs(tail=log_tail)

    lines: list[str] = [
        f"# Smart-IC Local Bridge — Отчёт телеметрии ({now_local.strftime('%Y-%m-%d %H:%M %Z')})",
        "",
        *( [f"- Инстанс: **{instance_name.strip()}**"] if str(instance_name or "").strip() else [] ),
        f"- Период выборки: последние **{h_val} ч**",
        f"- Комнат в конфигурации: **{len(devices)}**",
        "",
        "## 1. Состояние и настройки комнат",
        "",
    ]

    rooms_by_alias = {str(r.get("room_alias") or ""): r for r in store.list_rooms()}
    pts_by_id: dict[str, list[dict[str, Any]]] = {}
    rules_by_id: dict[str, dict[str, Any]] = {}
    if not devices:
        lines.append("_Комнаты ещё не настроены._")
        lines.append("")
    else:
        for dev in devices:
            did = str(dev.get("device_id") or "")
            dname = _esc_md(dev.get("device_name") or did)
            rule = store.get_regulation_rule(did) or default_ic_regulation_rule(did, dname)
            rules_by_id[did] = rule
            pts_by_id[did] = store.query_telemetry_history(did, hours=h_val, now_utc=now_utc)
            ctrl = store.get_control_state(did) or {}
            t_str = f"{_fmt_num(dev.get('temperature_c'), 1)} °C" if dev.get("temperature_c") is not None else "—"
            h_str = f"{_fmt_num(dev.get('humidity_pct'), 0)} %" if dev.get("humidity_pct") is not None else "—"
            r_alias = str(dev.get("room_alias") or "").strip()
            r_obj = rooms_by_alias.get(r_alias) if r_alias else None
            room_line = f" | Комната: **{_esc_md((r_obj or {}).get('room_name') or r_alias)}** (`{_esc_md(r_alias)}`)" if r_alias else ""
            lines.extend(
                [
                    f"### {dname} (`{_esc_md(did)}`)",
                    f"- Питание (assumed): **{'ВКЛ' if dev.get('assumed_is_on') else 'ВЫКЛ'}** | Режим: **{_esc_md(dev.get('season_mode'))}** | Целевая температура: **{dev.get('target_temp_c')} °C**{room_line}",
                    f"- Температура: **{t_str}** | Влажность: **{h_str}** | FSM: `{_esc_md(ctrl.get('fsm_state') or 'IDLE_OFF')}` (`{_esc_md(ctrl.get('last_reason') or '')}`)",
                    f"- Окно: `{('вручную до ' + _esc_md(rule.get('window_end'))) if rule.get('manual_run') else (_esc_md(rule.get('window_start')) + '–' + _esc_md(rule.get('window_end')))}` | Авто: `{rule.get('auto_enabled')}` | Предиктор: `{rule.get('predictive_enabled')}` | Гистерезис: `{rule.get('hysteresis_c')} °C`",
                    "",
                ]
            )

    lines.extend(["## 2. Сводные метрики качества регулирования", ""])
    if not devices:
        lines.append("_Нет данных для расчёта метрик._")
        lines.append("")
    else:
        for dev in devices:
            did = str(dev.get("device_id") or "")
            dname = _esc_md(dev.get("device_name") or did)
            rule = rules_by_id[did]
            m = _compute_device_metrics(
                pts_by_id.get(did) or [],
                target_temp_c=safe_float(dev.get("target_temp_c"), 24.0),
                hysteresis_c=max(0.1, safe_float(rule.get("hysteresis_c"), 1.0)),
                overshoot_margin_c=max(0.0, safe_float(rule.get("overshoot_margin_c"), 2.0)),
                season_mode=str(dev.get("season_mode") or "winter"),
            )
            ev = _count_device_events(logs, did, cutoff_utc)
            lines.extend(
                [
                    f"### {dname} (`{_esc_md(did)}`)",
                    f"- **Коридор комфорта (`{m['low_thr']}–{m['high_thr']} °C`):** в норме **{m['comfort_pct']}%**, дискомфорт **{m['discomfort_pct']}%** (недогрев/перегрев `{m['under_pct']}%`, перелёт `{m['over_pct']}%`, точек cut-off `{m['cutoff_points']}`)",
                    f"- **Температура (окно):** мин `{_fmt_num(m['t_min'], 1)} °C`, средн `{_fmt_num(m['t_avg'], 1)} °C`, макс `{_fmt_num(m['t_max'], 1)} °C`, макс. выбег `{_fmt_num(m['max_overshoot_c'], 2)} °C`",
                    f"- **Работа и циклы:** в окне ВКЛ **{m['window_on_pct']}%** (`{_fmt_num(m['window_on_minutes'], 0)}` из `{_fmt_num(m['window_minutes'], 0)}` мин), всего ВКЛ `{_fmt_num(m['total_on_minutes'] / 60.0, 2)} ч`, циклов ON **{m['cycles_on']}**, средн. цикл `{_fmt_num(m['avg_cycle_on_min'], 0)} мин`",
                    f"- **Инерция и контроль команд:** наклон ВКЛ `{_fmt_num(m['avg_slope_on_c_h'], 2)} °C/ч`, пауза `{_fmt_num(m['avg_slope_off_c_h'], 2)} °C/ч`; срабатываний: реле `{ev['relay']}`, предиктор `{ev['predictive_off']}`, плато `{ev['plateau_off']}`, max_on `{ev['max_on_off']}`, cut-off `{ev['cutoff']}`, нет реакции `{ev['no_reaction']}`",
                    "",
                ]
            )

    lines.extend(["## 3. Журнал событий (последние записи)", ""])
    if not logs:
        lines.append("_Записей журнала нет._")
    else:
        lines.append("| Время | Уровень | Событие | Детали |")
        lines.append("|---|---|---|---|")
        for item in logs[-50:]:
            ts_dt = parse_utc_dt(item.get("ts"))
            ts_s = ts_dt.astimezone(tz).strftime("%Y-%m-%d %H:%M:%S") if ts_dt else str(item.get("ts") or "")
            lvl = str(item.get("level") or "info").upper()
            ev_s = _esc_md(item.get("event") or "")
            data_s = _esc_md(json.dumps(item.get("data") or {}, ensure_ascii=False)[:160])
            lines.append(f"| {ts_s} | {lvl} | `{ev_s}` | {data_s} |")

    lines.extend(["", f"## 4. Телеметрия за {h_val} ч", ""])
    for dev in devices:
        did = str(dev.get("device_id") or "")
        dname = _esc_md(dev.get("device_name") or did)
        pts = pts_by_id.get(did) or []
        lines.append(f"### {dname} (`{_esc_md(did)}`) — {len(pts)} точек")
        lines.append("")
        if not pts:
            lines.append("_Точек за выбранный период нет._")
            lines.append("")
            continue
        lines.append("| Время | T, °C | Влажность, % | ВКЛ | FSM | Наклон °C/ч | Статус |")
        lines.append("|---|---|---|---|---|---|---|")
        for p in pts[-120:]:
            ts_dt = parse_utc_dt(p.get("ts"))
            ts_s = ts_dt.astimezone(tz).strftime("%Y-%m-%d %H:%M:%S") if ts_dt else str(p.get("ts") or "")
            t_v = _fmt_num(p.get("temperature_c"), 1)
            h_v = _fmt_num(p.get("humidity_pct"), 0)
            sl_v = _fmt_num(p.get("slope_c_h"), 2)
            on_v = "да" if p.get("assumed_is_on") else "нет"
            lines.append(f"| {ts_s} | {t_v} | {h_v} | {on_v} | {_esc_md(p.get('fsm_state'))} | {sl_v} | {_esc_md(p.get('status'))} |")
        lines.append("")

    return "\n".join(lines)


def _fmt_local_dt(ts_raw: Any, tz: Any) -> str:
    dt = parse_utc_dt(ts_raw)
    if dt is None:
        return _esc_md(ts_raw or "—")
    return dt.astimezone(tz).strftime("%Y-%m-%d %H:%M:%S")


def build_rooms_telemetry_report(
    store: StateStore,
    *,
    date_str: str = "",
    now_utc: datetime | None = None,
    instance_name: str = "",
) -> str:
    now_utc = now_utc or datetime.now(timezone.utc)
    tz = store.get_active_tz()
    tz_name = store.get_active_tz_name()
    local_now = now_utc.astimezone(tz)
    target_date = str(date_str or "").strip() or local_now.strftime("%Y-%m-%d")
    try:
        day_d = datetime.strptime(target_date, "%Y-%m-%d").date()
    except ValueError:
        day_d = local_now.date()
        target_date = day_d.strftime("%Y-%m-%d")

    start_local = datetime(day_d.year, day_d.month, day_d.day, 0, 0, 0, tzinfo=tz)
    end_local = start_local + timedelta(days=1)
    start_utc = start_local.astimezone(timezone.utc)
    end_utc = end_local.astimezone(timezone.utc)

    rooms = store.list_rooms()
    sensors = store.list_room_sensors()
    sensors_by_room: dict[str, list[dict[str, Any]]] = {}
    for s in sensors:
        sensors_by_room.setdefault(str(s.get("room_alias") or ""), []).append(s)

    types_by_key = {str(st.get("type_key") or ""): st for st in store.list_sensor_types()}
    all_pts = store.query_room_sensor_telemetry_range(start_utc, end_utc)
    pts_by_sensor: dict[str, list[dict[str, Any]]] = {}
    pts_by_room: dict[str, list[dict[str, Any]]] = {}
    for p in all_pts:
        pts_by_sensor.setdefault(str(p.get("sensor_id") or ""), []).append(p)
        pts_by_room.setdefault(str(p.get("room_alias") or ""), []).append(p)

    lines: list[str] = [
        f"# Smart-IC — Отчёт по комнатам и независимым датчикам ({target_date}, {tz_name})",
        *( ["", f"- Инстанс: **{instance_name.strip()}**"] if str(instance_name or "").strip() else [] ),
        "",
        f"- Сформирован: **{local_now.strftime('%Y-%m-%d %H:%M')}**",
        f"- Сутки выборки: **{target_date}** (`00:00`–`24:00` {tz_name})",
        f"- Комнат в конфигурации: **{len(rooms)}** | Всего замеров за сутки: **{len(all_pts)}**",
        "",
    ]

    if not rooms:
        lines.append("_Комнаты ещё не настроены._")
        lines.append("")
        return "\n".join(lines)

    for r in rooms:
        r_alias = str(r.get("room_alias") or "")
        r_name = _esc_md(r.get("room_name") or r_alias)
        area_lbl = _esc_md(r.get("ha_area_name") or r.get("ha_area_id") or "—")
        dims = []
        if r.get("area_m2") is not None:
            dims.append(f"Площадь: **{r['area_m2']} м²**")
        if r.get("height_m") is not None:
            dims.append(f"Высота: **{r['height_m']:.2f} м**")
        dim_str = (" | " + " | ".join(dims)) if dims else ""
        lines.append(f"## {r_name} (`{_esc_md(r_alias)}`)")
        lines.append(f"- Область HA: {area_lbl}{dim_str}")
        r_sensors = sensors_by_room.get(r_alias, [])
        if not r_sensors:
            lines.append("- Независимые датчики: _не добавлены_")
            lines.append("")
            continue
        lines.append(f"- Независимых датчиков: **{len(r_sensors)}**")
        lines.append("")
        lines.append("| Тип | Сущность HA | Описание | Включён | Точек | Мин | Средн | Макс |")
        lines.append("|---|---|---|---|---|---|---|---|")
        sensors_map: dict[str, dict[str, Any]] = {}
        for s in r_sensors:
            sid = str(s.get("sensor_id") or "")
            sensors_map[sid] = s
            t_obj = types_by_key.get(str(s.get("sensor_type") or ""), {})
            t_lbl = _esc_md(t_obj.get("label") or s.get("sensor_type") or "—")
            t_unit = str(t_obj.get("unit") or "").strip()
            s_pts = pts_by_sensor.get(sid, [])
            nums = [
                float(p["value_num"])
                for p in s_pts
                if p.get("value_num") is not None and math.isfinite(float(p["value_num"]))
            ]
            u_sfx = f" {t_unit}" if t_unit else ""
            mn = f"{min(nums):.2f}{u_sfx}" if nums else "—"
            av = f"{(sum(nums) / len(nums)):.2f}{u_sfx}" if nums else "—"
            mx = f"{max(nums):.2f}{u_sfx}" if nums else "—"
            lines.append(
                f"| {t_lbl} | `{_esc_md(s.get('entity_id'))}` | {_esc_md(s.get('ha_name') or '—')} | "
                f"{'да' if s.get('enabled') else 'нет'} | {len(s_pts)} | {mn} | {av} | {mx} |"
            )
        lines.append("")
        r_pts = sorted(pts_by_room.get(r_alias, []), key=lambda x: str(x.get("ts") or ""))
        if not r_pts:
            lines.append("_За выбранные сутки замеров нет._")
            lines.append("")
        else:
            lines.append("### Замеры за сутки")
            lines.append("")
            lines.append("| Время | Тип | Сущность HA | Значение | Статус |")
            lines.append("|---|---|---|---|---|")
            for p in r_pts:
                sid = str(p.get("sensor_id") or "")
                s_obj = sensors_map.get(sid) or {}
                t_obj = types_by_key.get(str(p.get("sensor_type") or ""), {})
                t_lbl = _esc_md(t_obj.get("label") or p.get("sensor_type") or "—")
                t_unit = str(t_obj.get("unit") or "").strip()
                eid = _esc_md(s_obj.get("entity_id") or sid)
                ts_s = _fmt_local_dt(p.get("ts"), tz)
                if p.get("value_num") is not None and math.isfinite(float(p["value_num"])):
                    val_s = f"{float(p['value_num']):.2f}" + (f" {t_unit}" if t_unit else "")
                elif p.get("value_text") is not None:
                    val_s = _esc_md(p.get("value_text"))
                elif str(p.get("status") or "") != "ok":
                    val_s = "N/A"
                else:
                    val_s = "—"
                lines.append(f"| {ts_s} | {t_lbl} | `{eid}` | {val_s} | {_esc_md(p.get('status') or 'ok')} |")
            lines.append("")

    return "\n".join(lines)

# BUILD_END: bld-20261231T1030Z-4d8e2b1f | smart_ic_local_bridge/src/report.py | format manual_run window in telemetry report
