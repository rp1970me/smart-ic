# FILE_BUILD: bld-20261221T1415Z-c3e9a1f4 | smart_ic_local_bridge/src/report.py
import json
from datetime import datetime, timezone
from typing import Any

from local_storage import StateStore, default_ic_regulation_rule, read_recent_logs
from utils import parse_utc_dt


def build_report_filename(store: StateStore, now_utc: datetime | None = None) -> str:
    dt = (now_utc or datetime.now(timezone.utc)).astimezone(store.get_active_tz())
    return f"smart-ic_local_{dt.strftime('%Y-%m-%d-%H%M')}_telemetry.md"


def build_markdown_report(
    store: StateStore,
    hours: int = 24,
    log_tail: int = 200,
    device_id: str = "",
) -> str:
    tz = store.get_active_tz()
    now_utc = datetime.now(timezone.utc)
    now_local = now_utc.astimezone(tz)
    all_devices = store.list_device_states()
    target_did = str(device_id or "").strip()
    devices = [d for d in all_devices if str(d.get("device_id") or "") == target_did] if target_did else all_devices
    logs = read_recent_logs(tail=log_tail)

    lines: list[str] = [
        f"# Smart-IC Local Bridge — Отчёт телеметрии ({now_local.strftime('%Y-%m-%d %H:%M %Z')})",
        "",
        f"- Период выборки: последние **{int(hours)} ч**",
        f"- Комнат в конфигурации: **{len(devices)}**",
        "",
        "## 1. Состояние и настройки комнат",
        "",
    ]

    if not devices:
        lines.append("_Комнаты ещё не настроены._")
        lines.append("")
    else:
        for dev in devices:
            did = str(dev.get("device_id") or "")
            dname = str(dev.get("device_name") or did)
            rule = store.get_regulation_rule(did) or default_ic_regulation_rule(did, dname)
            ctrl = store.get_control_state(did) or {}
            t_str = f"{dev['temperature_c']:.1f} °C" if dev.get("temperature_c") is not None else "—"
            h_str = f"{dev['humidity_pct']:.0f} %" if dev.get("humidity_pct") is not None else "—"
            lines.extend(
                [
                    f"### {dname} (`{did}`)",
                    f"- Питание (assumed): **{'ВКЛ' if dev.get('assumed_is_on') else 'ВЫКЛ'}** | Режим: **{dev.get('season_mode')}** | Целевая температура: **{dev.get('target_temp_c')} °C**",
                    f"- Температура: **{t_str}** | Влажность: **{h_str}** | FSM: `{ctrl.get('fsm_state') or 'IDLE_OFF'}` (`{ctrl.get('last_reason') or ''}`)",
                    f"- Окно: `{rule.get('window_start')}–{rule.get('window_end')}` | Авто: `{rule.get('auto_enabled')}` | Предиктор: `{rule.get('predictive_enabled')}` | Гистерезис: `{rule.get('hysteresis_c')} °C`",
                    "",
                ]
            )

    lines.extend(["## 2. Журнал событий (последние записи)", ""])
    if not logs:
        lines.append("_Записей журнала нет._")
    else:
        lines.append("| Время | Уровень | Событие | Детали |")
        lines.append("|---|---|---|---|")
        for item in logs[-50:]:
            ts_dt = parse_utc_dt(item.get("ts"))
            ts_s = ts_dt.astimezone(tz).strftime("%Y-%m-%d %H:%M:%S") if ts_dt else str(item.get("ts") or "")
            lvl = str(item.get("level") or "info").upper()
            ev = str(item.get("event") or "")
            data_s = json.dumps(item.get("data") or {}, ensure_ascii=False)[:160].replace("|", "/")
            lines.append(f"| {ts_s} | {lvl} | `{ev}` | {data_s} |")

    lines.extend(["", f"## 3. Телеметрия за {int(hours)} ч", ""])
    for dev in devices:
        did = str(dev.get("device_id") or "")
        dname = str(dev.get("device_name") or did)
        pts = store.query_telemetry_history(did, hours=hours, now_utc=now_utc)
        lines.append(f"### {dname} (`{did}`) — {len(pts)} точек")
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
            t_v = f"{p['temperature_c']:.1f}" if p.get("temperature_c") is not None else "—"
            h_v = f"{p['humidity_pct']:.0f}" if p.get("humidity_pct") is not None else "—"
            sl_v = f"{p['slope_c_h']:.2f}" if p.get("slope_c_h") is not None else "—"
            on_v = "да" if p.get("assumed_is_on") else "нет"
            lines.append(f"| {ts_s} | {t_v} | {h_v} | {on_v} | {p.get('fsm_state')} | {sl_v} | {p.get('status')} |")
        lines.append("")

    return "\n".join(lines)
# BUILD_END: bld-20261221T1415Z-c3e9a1f4 | smart_ic_local_bridge/src/report.py | support device_id filter in markdown report
