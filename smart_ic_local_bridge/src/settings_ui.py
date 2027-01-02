# FILE_BUILD: bld-20270102T0655Z-4f8b2c9a | smart_ic_local_bridge/src/settings_ui.py
import html
import json
from typing import Any

from config import ADDON_VERSION, CRON_INTERVAL_SEC, SANDBOX_MODE
from local_storage import StateStore, device_row_to_ui_dict, get_daily_log_health
from ui_common import (
    _VALID_TABS,
    _format_pair_short,
    _fmt_local_ts,
    _render_breadcrumbs,
    _render_onboarding_modal_if_needed,
    _render_pair_code_modal,
    load_builtin_ir_presets,
    load_builtin_ir_presets_grouped,
)
from ui_control import _render_control_tab
from ui_history import _build_available_intervals, _render_history_tab
from ui_rooms import render_room_sensor_day_svg
from ui_settings import _compute_ac_dot_status, _compute_remote_dot_status, _render_settings_tab_body
from utils import apply_ingress_prefix

__all__ = [
    "_VALID_TABS",
    "_build_available_intervals",
    "_compute_ac_dot_status",
    "_compute_remote_dot_status",
    "load_builtin_ir_presets",
    "load_builtin_ir_presets_grouped",
    "render_room_sensor_day_svg",
    "render_settings_page",
]




def _render_sys_log_health_badge(health: dict[str, Any], tz: Any) -> tuple[str, str]:
    status = str(health.get("status") or "healthy")
    ev = health.get("event")
    if status not in ("error", "warn") or not isinstance(ev, dict):
        return '<span class="badge on" style="margin-left:8px;">Система: ОК</span>', ""
    is_err = status == "error"
    badge_cls = "err" if is_err else "warn"
    badge_lbl = "Система: Ошибки" if is_err else "Система: Предупреждения"
    pop_cls = "diff-pop err" if is_err else "diff-pop"
    ev_name = str(ev.get("event") or "log")
    ev_lvl = str(ev.get("level") or status).upper()
    ev_ts = _fmt_local_ts(ev.get("ts"), tz)
    ev_data = ev.get("data")
    data_line = ""
    if isinstance(ev_data, dict) and ev_data:
        data_line = f'<div>Детали: <code>{html.escape(json.dumps(ev_data, ensure_ascii=False))}</code></div>'
    badge_html = (
        f'<button type="button" class="badge {badge_cls}" style="margin-left:8px;" aria-expanded="false" '
        'onclick="var p=document.getElementById(\'sysLogHealthPop\');if(!p)return;var o=p.classList.toggle(\'open\');this.setAttribute(\'aria-expanded\',o?\'true\':\'false\');">'
        f"{badge_lbl} &#9662;</button>"
    )
    pop_html = (
        f'<div id="sysLogHealthPop" class="{pop_cls}">'
        f'<div><b>Системное событие ({html.escape(ev_lvl)}):</b> <code>{html.escape(ev_name)}</code> · {html.escape(ev_ts)}</div>'
        f"{data_line}"
        "</div>"
    )
    return badge_html, pop_html


def render_settings_page(
    store: StateStore,
    *,
    tab: str = "control",
    section: str = "",
    selected_device_id: str = "",
    room_alias: str = "",
    sensor_id: str = "",
    remote_alias: str = "",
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
    pair_code: str = "",
    ha_catalog: dict[str, Any] | None = None,
    flash_msg: str = "",
    flash_level: str = "ok",
    validation_result: dict[str, Any] | None = None,
    base_path: str = "",
    last_cron_at: str = "",
    instance_info: dict[str, str] | None = None,
) -> str:
    raw_tab = "profiles" if tab == "params" else (tab if tab in _VALID_TABS else "control")
    eff_section = section
    if raw_tab in ("rooms", "weather", "profiles"):
        active_tab = "settings"
        if not eff_section:
            eff_section = raw_tab
    else:
        active_tab = raw_tab

    devices = [device_row_to_ui_dict(d) for d in store.list_device_states()]
    tz_name = store.get_active_tz_name()
    tz = store.get_active_tz()

    if not selected_device_id and devices:
        selected_device_id = str(devices[0].get("device_id") or "")
    sel_dev = next((d for d in devices if d.get("device_id") == selected_device_id), devices[0] if devices else None)

    nav_items = [
        ("control", "Управление", False),
        ("history", "История", False),
        ("settings", "Настройки", True),
    ]
    nav_html = "".join(
        f'<a class="tab {"active" if k == active_tab else ""}" data-testid="nav-tab-{k}"{" data-pwa-hide=\"1\"" if pwa_hide else ""} href="/settings?tab={k}&device_id={html.escape(selected_device_id, quote=True)}">{label}</a>'
        for k, label, pwa_hide in nav_items
    ) + '<a class="tab" data-pwa-hide="1" title="Справка" href="/settings?tab=settings&help=1">?</a>'

    tab_titles = {k: label for k, label, _ in nav_items}
    bc_items: list[tuple[str, str]] = [(tab_titles.get(active_tab, "Управление"), "")]
    if active_tab == "history" and sel_dev:
        bc_items = [
            (tab_titles[active_tab], f"/settings?tab={active_tab}"),
            (_format_pair_short(sel_dev), ""),
        ]

    flash_html = f'<div class="alert {html.escape(flash_level)}">{html.escape(flash_msg)}</div>' if flash_msg else ""
    onboarding_modal_html = _render_onboarding_modal_if_needed(
        store.is_empty_setup(), store.get_setting("onboarding_dismissed", "0") == "1", show_help
    )
    if pair_code and not show_help:
        onboarding_modal_html = _render_pair_code_modal(pair_code)

    if active_tab == "control":
        body_html = _render_control_tab(store, devices, sel_dev, tz)
    elif active_tab == "history":
        body_html = _render_history_tab(store, devices, sel_dev, interval, tz, extra_sensors=extra_sensors)
    else:
        body_html, custom_bc = _render_settings_tab_body(
            store, devices, sel_dev, tz_name,
            section=eff_section, room_alias=room_alias, sensor_id=sensor_id, remote_alias=remote_alias,
            pair_id=pair_id, view=view, ac_alias=ac_alias,
            selected_remote_alias=selected_remote_alias, selected_ac_alias=selected_ac_alias,
            open_remote_box=open_remote_box, open_ac_box=open_ac_box,
            ha_catalog=ha_catalog, validation_result=validation_result, base_path=base_path, tz=tz,
            instance_info=instance_info,
        )
        if custom_bc:
            bc_items = custom_bc

    if show_help:
        bc_items = [("Настройки", "/settings?tab=settings"), ("Справка", "")]
    breadcrumbs_html = _render_breadcrumbs(bc_items)
    ver_raw = str(ADDON_VERSION or "").strip()
    ver_base = (ver_raw if ver_raw.startswith("v") else f"v{ver_raw}") if ver_raw else ""
    ver_label = f"{ver_base} (SB)" if (ver_base and SANDBOX_MODE) else ("(SB)" if SANDBOX_MODE else ver_base)
    ver_bg = "#f59e0b" if SANDBOX_MODE else "#eef2ff"
    ver_fg = "#111" if SANDBOX_MODE else "#3730a3"
    ver_badge = (
        f'<span style="padding:2px 7px;border-radius:4px;background:{ver_bg};color:{ver_fg};font-size:11px;font-weight:600;white-space:nowrap;">{html.escape(ver_label)}</span>'
        if ver_label else ""
    )
    inst_name = str((instance_info or {}).get("instance_name") or store.get_setting("instance_name", "")).strip()
    inst_badge = (
        f'<span style="padding:2px 7px;border-radius:4px;background:#e5e7eb;color:#111;font-size:11px;font-weight:600;white-space:nowrap;">{html.escape(inst_name)}</span>'
        if inst_name else ""
    )
    sys_log_badge, sys_log_pop = _render_sys_log_health_badge(get_daily_log_health(tz, scope="global"), tz)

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
      <div class="brand" data-pwa-hide="1"><img src="/smart-ic-192.png" alt=""><span>Smart-IC Local Bridge</span>{ver_badge}{inst_badge}{sys_log_badge}</div>
      <nav class="tabs">{nav_html}</nav>
    </header>
    {sys_log_pop}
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
# BUILD_END: bld-20270102T0655Z-4f8b2c9a | smart_ic_local_bridge/src/settings_ui.py | merge sandbox indicator into orange (SB) version badge and prevent header wrapping glitches
