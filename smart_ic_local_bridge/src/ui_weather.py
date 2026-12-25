# FILE_BUILD: bld-20261225T1310Z-8f2d4a9c | smart_ic_local_bridge/src/ui_weather.py
import html
from typing import Any

from local_storage import StateStore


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
      <form method="post" action="/settings?tab=settings&section=weather" style="margin-top:12px;">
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
# BUILD_END: bld-20261225T1310Z-8f2d4a9c | smart_ic_local_bridge/src/ui_weather.py | weather tab renderer
