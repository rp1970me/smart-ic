# FILE_BUILD: bld-20270101T1025Z-7a4e2c1b | smart_ic_local_bridge/src/ui_control.py
import html
import json
from datetime import datetime, timezone, tzinfo
from typing import Any

from local_storage import (
    StateStore,
    default_ic_regulation_rule,
    get_daily_log_health,
    resolve_calendar_season,
    resolve_effective_window,
)
from ui_common import _fmt_local_ts, _render_device_selector
from utils import normalize_hhmm, parse_utc_dt

_FSM_STATE_LABELS: dict[str, str] = {
    "IDLE_OFF": "Ожидание (выключен)",
    "ACTIVE_ON": "Работает (включён)",
    "ACTIVE_HOLD_ON": "Работает (охранная пауза после включения)",
    "HOLD_OFF": "Пауза (охранная пауза после выключения)",
    "CUTOFF_HOLD_OFF": "Аварийная отсечка (пауза после перелёта)",
    "OUT_OF_WINDOW": "Вне расписания",
    "VACATION": "Режим «Отпуск»",
}


def _render_log_health_badge(health: dict[str, Any], tz: tzinfo) -> tuple[str, str]:
    status = str(health.get("status") or "healthy")
    ev = health.get("event")
    if status not in ("error", "warn") or not isinstance(ev, dict):
        return '<span class="badge on">ОК</span>', ""
    is_err = status == "error"
    badge_cls = "err" if is_err else "warn"
    badge_lbl = "Лог: Ошибки" if is_err else "Лог: Предупреждения"
    pop_cls = "diff-pop err" if is_err else "diff-pop"
    ev_name = str(ev.get("event") or "log")
    ev_lvl = str(ev.get("level") or status).upper()
    ev_ts = _fmt_local_ts(ev.get("ts"), tz)
    ev_data = ev.get("data")
    data_line = ""
    if isinstance(ev_data, dict) and ev_data:
        data_line = f'<div>Детали: <code>{html.escape(json.dumps(ev_data, ensure_ascii=False))}</code></div>'
    badge_html = (
        f'<button type="button" class="badge {badge_cls}" aria-expanded="false" '
        'onclick="var p=document.getElementById(\'logHealthPop\');if(!p)return;var o=p.classList.toggle(\'open\');this.setAttribute(\'aria-expanded\',o?\'true\':\'false\');">'
        f"{badge_lbl} &#9662;</button>"
    )
    pop_html = (
        f'<div id="logHealthPop" class="{pop_cls}">'
        f'<div><b>Последнее событие ({html.escape(ev_lvl)}):</b> <code>{html.escape(ev_name)}</code> · {html.escape(ev_ts)}</div>'
        f"{data_line}"
        "</div>"
    )
    return badge_html, pop_html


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
    fsm_label = _FSM_STATE_LABELS.get(fsm, fsm)
    now_utc = datetime.now(timezone.utc)
    win_info = resolve_effective_window(
        now_utc.astimezone(tz), normalize_hhmm(rule.get("window_start")), normalize_hhmm(rule.get("window_end")), ctrl, now_utc=now_utc, manual_run=bool(rule.get("manual_run", False))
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
    vac_badge = '<span class="badge warn">Отпуск: ВКЛ</span>' if vac else '<span class="badge off">Отпуск</span>'
    t_str = f"{sel_dev['temperature_c']:.1f} °C" if sel_dev.get("temperature_c") is not None else "—"
    h_str = f"{sel_dev['humidity_pct']:.0f} %" if sel_dev.get("humidity_pct") is not None else "—"
    upd_str = _fmt_local_ts(sel_dev.get("updated_at"), tz)
    log_badge_html, log_pop_html = _render_log_health_badge(
        get_daily_log_health(tz, device_id=did, room_alias=sel_dev.get("room_alias")),
        tz,
    )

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
              <div class="muted" style="display:flex;flex-direction:column;gap:4px;">
                <div style="display:flex;flex-wrap:wrap;gap:6px;align-items:center;">
                  <span>Статус контура: <strong title="{html.escape(fsm, quote=True)}">{html.escape(fsm_label)}</strong></span>
                  {log_badge_html}
                </div>
                {log_pop_html}
                <div>Телеметрия: <span>{html.escape(upd_str)}</span></div>
              </div>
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
# BUILD_END: bld-20270101T1025Z-7a4e2c1b | smart_ic_local_bridge/src/ui_control.py | pass device_id and room_alias to get_daily_log_health
