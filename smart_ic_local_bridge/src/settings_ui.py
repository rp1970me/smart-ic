# FILE_BUILD: bld-20261225T1232Z-7d4a2e8c | smart_ic_local_bridge/src/settings_ui.py
import html
from typing import Any

from config import ADDON_VERSION, CRON_INTERVAL_SEC
from local_storage import StateStore, device_row_to_ui_dict
from ui_common import (
    _VALID_TABS,
    _format_pair_short,
    _render_breadcrumbs,
    _render_onboarding_modal_if_needed,
    load_builtin_ir_presets,
    load_builtin_ir_presets_grouped,
)
from ui_control import _render_control_tab
from ui_history import _build_available_intervals, _render_history_tab
from ui_profiles import _render_profiles_tab
from ui_rooms import _render_rooms_tab, render_room_sensor_day_svg
from ui_settings import _compute_ac_dot_status, _compute_remote_dot_status, _render_settings_tab_body
from ui_weather import _render_weather_tab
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


def render_settings_page(
    store: StateStore,
    *,
    tab: str = "control",
    selected_device_id: str = "",
    room_alias: str = "",
    sensor_id: str = "",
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
        body_html, custom_bc = _render_rooms_tab(store, ha_catalog, selected_room_alias=room_alias, selected_sensor_id=sensor_id, tz=tz, base_path=base_path)
        if custom_bc:
            bc_items = custom_bc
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
# BUILD_END: bld-20261225T1232Z-7d4a2e8c | smart_ic_local_bridge/src/settings_ui.py | unpack custom breadcrumbs from _render_rooms_tab
