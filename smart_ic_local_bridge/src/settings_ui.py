# FILE_BUILD: bld-20261221T0800Z-7a4e9c12 | smart_ic_local_bridge/src/settings_ui.py
import html
import json
import math
from datetime import datetime, timezone
from typing import Any

from config import SUPPORTED_TIMEZONES
from local_storage import StateStore, default_ic_regulation_rule, device_row_to_ui_dict
from utils import apply_ingress_prefix, parse_utc_dt

_VALID_TABS = ("control", "params", "profiles", "history", "settings")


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


def render_settings_page(
    store: StateStore,
    *,
    tab: str = "control",
    selected_device_id: str = "",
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
    )

    flash_html = (
        f'<div class="alert {html.escape(flash_level)}">{html.escape(flash_msg)}</div>'
        if flash_msg
        else ""
    )

    onboarding_html = ""
    if is_empty:
        onboarding_html = (
            '<div class="card onboarding">'
            "<h2>Добро пожаловать в Smart-IC Local Bridge</h2>"
            "<p>Настройки комнат и профилей пока не заданы. Вы можете <strong>импортировать готовую конфигурацию из файлов облачной выгрузки</strong> "
            "(<code>ydb_ic_*.txt</code>) или <strong>добавить первую комнату вручную</strong>.</p>"
            '<div class="row">'
            '<a class="btn primary" href="/settings?tab=settings#cloud-import">Импортировать из облака</a>'
            '<a class="btn" href="/settings?tab=settings#add-room">Настроить вручную</a>'
            "</div></div>"
        )

    body_html = ""
    if active_tab == "control":
        if not devices:
            body_html = '<div class="card"><p class="muted">Нет настроенных комнат. Перейдите во вкладку «Настройки».</p></div>'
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
            body_html = '<div class="card"><p class="muted">Сначала добавьте комнату на вкладке «Настройки».</p></div>'
        else:
            did = str(sel_dev.get("device_id") or "")
            rule = store.get_regulation_rule(did) or default_ic_regulation_rule(did, str(sel_dev.get("device_name") or did))
            dev_opts = "".join(
                f'<option value="{html.escape(str(d["device_id"]), quote=True)}" {"selected" if d["device_id"] == did else ""}>{html.escape(str(d["device_name"]))}</option>'
                for d in devices
            )
            prof_opts = '<option value="custom">custom</option>' + "".join(
                f'<option value="{html.escape(str(p["profile_id"]), quote=True)}" {"selected" if rule.get("profile_id") == p["profile_id"] else ""}>{html.escape(str(p["profile_name"]))}</option>'
                for p in profiles
            )
            body_html = f"""
            <div class="card">
              <form method="get" action="/settings" class="row" style="margin-bottom:12px;">
                <input type="hidden" name="tab" value="params">
                <label>Комната: <select name="device_id" onchange="this.form.submit()">{dev_opts}</select></label>
              </form>
              <form method="post" action="/settings?tab=params&device_id={html.escape(did, quote=True)}">
                <input type="hidden" name="action" value="save_rule">
                <input type="hidden" name="device_id" value="{html.escape(did, quote=True)}">
                <div class="grid2">
                  <label>Профиль: <select name="profile_id">{prof_opts}</select></label>
                  <label class="chk"><input type="checkbox" name="auto_enabled" value="1" {'checked' if rule.get('auto_enabled') else ''}> Авторегулирование</label>
                  <label class="chk"><input type="checkbox" name="predictive_enabled" value="1" {'checked' if rule.get('predictive_enabled') else ''}> OLS-предиктор</label>
                  <label>Гистерезис (°C): <input type="number" step="0.1" name="hysteresis_c" value="{rule.get('hysteresis_c')}"></label>
                  <label>Запас cut-off (°C): <input type="number" step="0.1" name="overshoot_margin_c" value="{rule.get('overshoot_margin_c')}"></label>
                  <label>Смещение зима (°C): <input type="number" step="0.1" name="temp_offset_winter_c" value="{rule.get('temp_offset_winter_c')}"></label>
                  <label>Смещение лето (°C): <input type="number" step="0.1" name="temp_offset_summer_c" value="{rule.get('temp_offset_summer_c')}"></label>
                  <label>Окно начало: <input type="text" name="window_start" value="{html.escape(str(rule.get('window_start')))}"></label>
                  <label>Окно конец: <input type="text" name="window_end" value="{html.escape(str(rule.get('window_end')))}"></label>
                </div>
                <details class="adv">
                  <summary>Расширенно (тайминги, плато, OLS, градиент)</summary>
                  <div class="grid2" style="margin-top:10px;">
                    <label>min_hold_minutes: <input type="number" name="min_hold_minutes" value="{rule.get('min_hold_minutes')}"></label>
                    <label>startup_delay_minutes: <input type="number" name="startup_delay_minutes" value="{rule.get('startup_delay_minutes')}"></label>
                    <label>max_on_minutes: <input type="number" name="max_on_minutes" value="{rule.get('max_on_minutes')}"></label>
                    <label>max_off_minutes: <input type="number" name="max_off_minutes" value="{rule.get('max_off_minutes')}"></label>
                    <label>plateau_check_minutes: <input type="number" name="plateau_check_minutes" value="{rule.get('plateau_check_minutes')}"></label>
                    <label>plateau_slope_c_h: <input type="number" step="0.01" name="plateau_slope_c_h" value="{rule.get('plateau_slope_c_h')}"></label>
                    <label>plateau_rest_minutes: <input type="number" name="plateau_rest_minutes" value="{rule.get('plateau_rest_minutes')}"></label>
                    <label>ols_window_minutes: <input type="number" name="ols_window_minutes" value="{rule.get('ols_window_minutes')}"></label>
                    <label>look_ahead_minutes: <input type="number" name="look_ahead_minutes" value="{rule.get('look_ahead_minutes')}"></label>
                    <label>min_r2: <input type="number" step="0.05" name="min_r2" value="{rule.get('min_r2')}"></label>
                    <label>min_slope_c_h: <input type="number" step="0.05" name="min_slope_c_h" value="{rule.get('min_slope_c_h')}"></label>
                    <label>min_points: <input type="number" name="min_points" value="{rule.get('min_points')}"></label>
                    <label>smooth_points: <input type="number" name="smooth_points" value="{rule.get('smooth_points')}"></label>
                    <label>gradient_check_min_delta_c: <input type="number" step="0.05" name="gradient_check_min_delta_c" value="{rule.get('gradient_check_min_delta_c')}"></label>
                    <label>max_retry_count: <input type="number" name="max_retry_count" value="{rule.get('max_retry_count')}"></label>
                  </div>
                </details>
                <div class="row" style="margin-top:12px;">
                  <button type="submit" class="btn primary">Сохранить параметры</button>
                </div>
              </form>
            </div>
            """

    elif active_tab == "profiles":
        prof_rows = "".join(
            f"<tr><td><code>{html.escape(p['profile_id'])}</code></td><td>{html.escape(p['profile_name'])}</td>"
            f"<td><code>{html.escape(json.dumps(p.get('params') or {}, ensure_ascii=False)[:140])}</code></td></tr>"
            for p in profiles
        ) or '<tr><td colspan="3" class="muted">Профилей пока нет.</td></tr>'
        body_html = f"""
        <div class="card">
          <h3>Профили комнат</h3>
          <table><thead><tr><th>ID</th><th>Название</th><th>Параметры</th></tr></thead><tbody>{prof_rows}</tbody></table>
          <form method="post" action="/settings?tab=profiles" style="margin-top:14px;">
            <input type="hidden" name="action" value="save_profile">
            <div class="grid2">
              <label>ID профиля: <input type="text" name="profile_id" placeholder="bedroom_night" required></label>
              <label>Название: <input type="text" name="profile_name" placeholder="Спальня (ночь)" required></label>
            </div>
            <label style="display:block;margin-top:8px;">Параметры (JSON):
              <textarea name="params_json" rows="3">{{"hysteresis_c": 1.0, "window_start": "22:00", "window_end": "10:00"}}</textarea>
            </label>
            <button type="submit" class="btn primary" style="margin-top:10px;">Сохранить профиль</button>
          </form>
        </div>
        """

    elif active_tab == "history":
        if not sel_dev:
            body_html = '<div class="card"><p class="muted">Нет комнат для отображения истории.</p></div>'
        else:
            did = str(sel_dev.get("device_id") or "")
            pts = store.query_telemetry_history(did, hours=24, now_utc=datetime.now(timezone.utc))
            svg_html = _build_temp_svg(pts, tz)
            body_html = f"""
            <div class="card">
              <div class="card-head">
                <h3>История за 24 ч — {html.escape(str(sel_dev.get('device_name') or did))}</h3>
                <a class="btn" href="/api/v1/report?download=1&hours=24">Скачать отчёт (.md)</a>
              </div>
              {svg_html}
            </div>
            """

    elif active_tab == "settings":
        cat = ha_catalog or {"ir_remotes": [], "climate_sensors": []}
        rem_opts = '<option value="">— не выбран —</option>' + "".join(
            f'<option value="{html.escape(str(r["ha_device_id"]), quote=True)}">{html.escape(str(r["name"]))} ({html.escape(str(r.get("default_remote_entity") or ""))})</option>'
            for r in cat.get("ir_remotes", [])
        )
        sens_opts = '<option value="">— не выбран —</option>' + "".join(
            f'<option value="{html.escape(str(s["ha_device_id"]), quote=True)}">{html.escape(str(s["name"]))} ({html.escape(str(s.get("default_temperature_sensor") or ""))})</option>'
            for s in cat.get("climate_sensors", [])
        )
        tz_opts = "".join(
            f'<option value="{html.escape(t, quote=True)}" {"selected" if t == tz_name else ""}>{html.escape(t)}</option>'
            for t in SUPPORTED_TIMEZONES
        )

        room_cards: list[str] = []
        for d in devices:
            did = str(d.get("device_id") or "")
            em = d.get("entity_mapping") or {}
            ir_mode = str(d.get("ir_mode") or "learn")
            val_html = _render_validation_box(validation_result) if (validation_result and validation_result.get("device_id") == did) else ""
            room_cards.append(
                f"""
                <div class="card">
                  <div class="card-head">
                    <h3>{html.escape(str(d.get("device_name") or did))} (<code>{html.escape(did)}</code>)</h3>
                    <form method="post" action="/settings?tab=settings&device_id={html.escape(did, quote=True)}" style="margin:0;">
                      <input type="hidden" name="action" value="validate_room">
                      <input type="hidden" name="device_id" value="{html.escape(did, quote=True)}">
                      <button type="submit" class="btn">Проверить настройки</button>
                    </form>
                  </div>
                  {val_html}
                  <form method="post" action="/settings?tab=settings&device_id={html.escape(did, quote=True)}">
                    <input type="hidden" name="action" value="save_room">
                    <input type="hidden" name="device_id" value="{html.escape(did, quote=True)}">
                    <div class="grid2">
                      <label>Название комнаты: <input type="text" name="device_name" value="{html.escape(str(d.get('device_name') or did))}"></label>
                      <label>Имя ИК-устройства в tuya-local (ir_device_name): <input type="text" name="ir_device_name" value="{html.escape(str(d.get('ir_device_name') or ''))}" placeholder="lg_bedroom"></label>
                      <label>Сущность пульта (remote.*): <input type="text" name="remote_entity" value="{html.escape(str(em.get('remote_entity') or ''))}" placeholder="remote.bedroom_smartir_bedroom"></label>
                      <label>Датчик температуры (sensor.*): <input type="text" name="temperature_sensor" value="{html.escape(str(em.get('temperature_sensor') or ''))}" placeholder="sensor.bedroom_smartir_bedroom_temperature"></label>
                      <label>Датчик влажности (опц.): <input type="text" name="humidity_sensor" value="{html.escape(str(em.get('humidity_sensor') or ''))}"></label>
                    </div>
                    <div class="ir-box">
                      <strong>Настройка ИК-команд кондиционера:</strong>
                      <div class="row" style="margin-top:6px;">
                        <label class="chk"><input type="radio" name="ir_mode" value="learn" {'checked' if ir_mode == 'learn' else ''}> Обучить с пульта</label>
                        <label class="chk"><input type="radio" name="ir_mode" value="existing" {'checked' if ir_mode == 'existing' else ''}> Использовать ранее прошедшее обучение</label>
                        <label class="chk"><input type="radio" name="ir_mode" value="file" {'checked' if ir_mode == 'file' else ''}> Загрузить из файла (smart-ic-ir-v1)</label>
                      </div>
                      <details class="adv" style="margin-top:8px;">
                        <summary>Расширенно: коды Pronto Hex (HAIR) и b64:</summary>
                        <div class="grid2" style="margin-top:8px;">
                          <label>Pronto on_winter: <textarea name="ir_pronto_winter" rows="2">{html.escape(str(d.get('ir_pronto_winter') or ''))}</textarea></label>
                          <label>b64 on_winter (опц.): <input type="text" name="ir_b64_winter" value="{html.escape(str(d.get('ir_b64_winter') or ''))}"></label>
                          <label>Pronto on_summer: <textarea name="ir_pronto_summer" rows="2">{html.escape(str(d.get('ir_pronto_summer') or ''))}</textarea></label>
                          <label>b64 on_summer (опц.): <input type="text" name="ir_b64_summer" value="{html.escape(str(d.get('ir_b64_summer') or ''))}"></label>
                          <label>Pronto off: <textarea name="ir_pronto_off" rows="2">{html.escape(str(d.get('ir_pronto_off') or ''))}</textarea></label>
                          <label>b64 off (опц.): <input type="text" name="ir_b64_off" value="{html.escape(str(d.get('ir_b64_off') or ''))}"></label>
                        </div>
                      </details>
                    </div>
                    <div class="row" style="margin-top:10px;">
                      <button type="submit" class="btn primary">Сохранить комнату</button>
                    </div>
                  </form>
                  <div class="row" style="margin-top:10px;">
                    <form method="post" action="/settings?tab=settings&device_id={html.escape(did, quote=True)}" class="row">
                      <input type="hidden" name="action" value="ir_action">
                      <input type="hidden" name="device_id" value="{html.escape(did, quote=True)}">
                      <button type="submit" name="ir_op" value="learn:on_winter" class="btn">Обучить ЗИМА</button>
                      <button type="submit" name="ir_op" value="learn:on_summer" class="btn">Обучить ЛЕТО</button>
                      <button type="submit" name="ir_op" value="learn:off" class="btn">Обучить ВЫКЛ</button>
                      <button type="submit" name="ir_op" value="test:on_winter" class="btn">Тест ЗИМА</button>
                      <button type="submit" name="ir_op" value="test:on_summer" class="btn">Тест ЛЕТО</button>
                      <button type="submit" name="ir_op" value="test:off" class="btn">Тест ВЫКЛ</button>
                    </form>
                  </div>
                  <form method="post" action="/settings?tab=settings&device_id={html.escape(did, quote=True)}" class="row" style="margin-top:10px;" onsubmit="return preparePresetSubmit(this);">
                    <input type="hidden" name="action" value="apply_ir_preset">
                    <input type="hidden" name="device_id" value="{html.escape(did, quote=True)}">
                    <input type="hidden" name="preset_profile_json" value="">
                    <label>Файл пресетов (<code>smart-ic-ir-v1</code>): <input type="file" accept=".json" onchange="loadIrPresetFile(this);"></label>
                    <label>Профиль: <select class="preset-select"><option value="">— выберите файл —</option></select></label>
                    <button type="submit" class="btn">Применить пресет</button>
                  </form>
                </div>
                """
            )

        body_html = f"""
        {''.join(room_cards)}
        <div class="card" id="add-room">
          <h3>Добавить комнату вручную</h3>
          <form method="post" action="/settings?tab=settings">
            <input type="hidden" name="action" value="add_room">
            <div class="grid2">
              <label>ID комнаты (slug): <input type="text" name="device_id" placeholder="bedroom" required></label>
              <label>Название: <input type="text" name="device_name" placeholder="Спальня" required></label>
              <label>ИК-пульт HA: <select name="remote_ha_device_id">{rem_opts}</select></label>
              <label>Датчик температуры HA: <select name="sensor_ha_device_id">{sens_opts}</select></label>
            </div>
            <button type="submit" class="btn primary" style="margin-top:10px;">Добавить комнату</button>
          </form>
        </div>

        <div class="card" id="cloud-import">
          <h3>Импорт из облака (набор файлов <code>ydb_ic_*.txt</code>)</h3>
          <p class="muted">Выберите файлы выгрузки из <code>dump-state.ps1</code> (<code>ydb_ic_devices_*.txt</code>, <code>ydb_ic_regulation_rules_*.txt</code>, <code>ydb_ic_room_profiles_*.txt</code>, <code>ydb_ic_control_state_*.txt</code>, <code>ydb_ic_telemetry_points_*.txt</code>).</p>
          <form method="post" action="/settings?tab=settings" onsubmit="return submitCloudFiles(this);">
            <input type="hidden" name="action" value="import_cloud_dump">
            <input type="hidden" name="cloud_files_json" value="">
            <input type="file" multiple accept=".txt,.json" id="cloud-files-input">
            <button type="submit" class="btn primary" style="margin-top:10px;">Импортировать</button>
          </form>
        </div>

        <div class="card">
          <h3>Общие настройки</h3>
          <form method="post" action="/settings?tab=settings" class="row">
            <input type="hidden" name="action" value="save_tz">
            <label>Часовой пояс: <select name="tz_name">{tz_opts}</select></label>
            <button type="submit" class="btn">Сохранить часовой пояс</button>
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
  .onboarding{{border-color:#1f6feb;background:#f0f6ff;}}
  .card-head{{display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:10px;margin-bottom:10px;}}
  h2,h3{{margin:0 0 8px 0;}}
  .grid2{{display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:10px;}}
  label{{font-size:12px;font-weight:600;color:#24292f;display:flex;flex-direction:column;gap:4px;}}
  label.chk{{flex-direction:row;align-items:center;gap:6px;}}
  input[type=text],input[type=number],select,textarea{{padding:7px 9px;border:1px solid #d0d7de;border-radius:6px;font-size:13px;background:#fff;}}
  .row{{display:flex;flex-wrap:wrap;gap:8px;align-items:center;}}
  .btn{{padding:7px 12px;border-radius:6px;border:1px solid #d0d7de;background:#fff;color:#24292f;font-size:13px;font-weight:600;cursor:pointer;text-decoration:none;}}
  .btn.primary{{background:#1f6feb;border-color:#1f6feb;color:#fff;}}
  .btn.danger{{background:#cf222e;border-color:#cf222e;color:#fff;}}
  .badge{{display:inline-block;padding:2px 8px;border-radius:12px;font-size:11px;font-weight:600;background:#eaeef2;}}
  .badge.on{{background:#dafbe1;color:#116329;}}
  .badge.off{{background:#eaeef2;color:#57606a;}}
  .alert{{padding:10px 12px;border-radius:8px;margin-bottom:12px;font-size:13px;}}
  .alert.ok{{background:#dafbe1;border:1px solid #4ac26b;color:#116329;}}
  .alert.warn{{background:#fff8c5;border:1px solid #d4a72c;color:#6f4f00;}}
  .alert.err{{background:#ffebe9;border:1px solid #ff8182;color:#a40e26;}}
  .ir-box{{margin-top:12px;padding:10px;background:#f6f8fa;border:1px solid #d0d7de;border-radius:8px;}}
  .adv{{margin-top:10px;padding:8px 10px;background:#f6f8fa;border:1px solid #d0d7de;border-radius:8px;}}
  .muted{{color:#57606a;font-size:12px;}}
  table{{width:100%;border-collapse:collapse;font-size:13px;}}
  th,td{{padding:7px;border-bottom:1px solid #d0d7de;text-align:left;}}
</style>
<script>
async function submitCloudFiles(form) {{
  const inp = document.getElementById('cloud-files-input');
  if (!inp || !inp.files || inp.files.length === 0) {{ alert('Выберите файлы ydb_ic_*.txt'); return false; }}
  const payload = {{}};
  for (const f of inp.files) {{ payload[f.name] = await f.text(); }}
  form.querySelector('input[name="cloud_files_json"]').value = JSON.stringify(payload);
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
    {onboarding_html}
    {body_html}
  </div>
</body>
</html>"""
    return apply_ingress_prefix(page_html, base_path)
# BUILD_END: bld-20261221T0800Z-7a4e9c12 | smart_ic_local_bridge/src/settings_ui.py | web UI templates for control, parameters, profiles, history, and IR settings
