# FILE_BUILD: bld-20261216T0952Z-8e9f0a1b | src/settings_ui.py
import html
import json
import math
import urllib.parse
from datetime import date, datetime, time as dt_time, timedelta, timezone
from typing import Any, Callable
from zoneinfo import ZoneInfo

from config import SUPPORTED_TIMEZONES
from utils import normalize_target_temp, parse_hhmm_tuple, parse_temp_offset
from storage import (
    default_ic_regulation_rule,
    diff_rule_from_profile,
    get_active_tz,
    normalize_hhmm,
    resolve_effective_window,
)


def _html_page(title: str, body_html: str, extra_headers: dict[str, str] | None = None) -> dict[str, Any]:
    page = f"""<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="theme-color" content="#1f6feb">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="default">
<meta name="apple-mobile-web-app-title" content="smart-ic">
<link rel="manifest" href="/settings?manifest=1">
<link rel="icon" type="image/x-icon" href="/settings?icon=ico">
<link rel="shortcut icon" type="image/x-icon" href="/settings?icon=ico">
<link rel="apple-touch-icon" href="/settings?icon=192">
<title>{html.escape(title)}</title>
<style>
body{{font-family:-apple-system,BlinkMacSystemFont,Segoe UI,Roboto,sans-serif;max-width:600px;margin:24px auto;padding:0 16px;background:#f7f8fa;color:#1f2328}}
.card{{background:#fff;border:1px solid #d0d7de;border-radius:12px;padding:20px;box-shadow:0 2px 8px rgba(0,0,0,.04)}}
h1{{font-size:20px;margin:0 0 14px}}
h2{{font-size:15px;margin:16px 0 8px;color:#0969da}}
label{{display:block;font-size:13px;font-weight:600;margin:10px 0 4px}}
input[type=text],input[type=password],input[type=number],input[type=time],input[type=date],select{{width:100%;box-sizing:border-box;padding:8px 10px;border:1px solid #d0d7de;border-radius:8px;font-size:14px}}
.hub{{border:1px solid #d0d7de;border-radius:10px;padding:12px;margin:12px 0;background:#f6f8fa}}
.dev{{border:1px solid #e5e8ec;border-radius:8px;padding:10px;margin:8px 0;background:#fff}}
.meta{{font-size:12px;color:#57606a;margin-bottom:6px}}
.row{{display:grid;grid-template-columns:1fr 1fr;gap:8px}}
button{{margin-top:16px;width:100%;padding:11px;border:0;border-radius:8px;background:#1f6feb;color:#fff;font-size:15px;font-weight:600;cursor:pointer}}
button.sec{{background:#6e7781}}
.err{{color:#cf222e;font-size:13px;margin-bottom:10px}}
.ok{{color:#1a7f37;font-size:13px;margin-bottom:10px}}
.tabs{{display:flex;gap:8px;margin:12px 0 14px;border-bottom:1px solid #d0d7de;padding-bottom:8px;flex-wrap:wrap}}
.tab{{font-size:13px;font-weight:600;padding:6px 12px;border-radius:6px;text-decoration:none;color:#57606a;background:#f6f8fa;border:1px solid #d0d7de}}
.tab.active{{color:#fff;background:#1f6feb;border-color:#1f6feb}}
.tbl-wrap{{overflow-x:auto}}
.ptbl{{width:100%;border-collapse:collapse;margin:8px 0 16px;font-size:11px;line-height:1.35}}
.ptbl th,.ptbl td{{border:1px solid #d0d7de;padding:4px 6px;text-align:left;vertical-align:top}}
.ptbl th{{background:#f6f8fa;font-size:11px;font-weight:600}}
.ptbl tr.sec td{{background:#f0f3f6;font-weight:600;font-size:10.5px;color:#24292f}}
.ptbl code{{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:10.5px;white-space:nowrap}}
.ptbl td.val{{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:10.5px;white-space:nowrap}}
.ptbl td.desc{{font-size:11px;color:#424a53;word-break:break-word}}
.hist-box{{border:1px solid #d0d7de;border-radius:10px;padding:12px;margin:10px 0 14px;background:#f6f8fa}}
.hist-sub{{font-size:11.5px;color:#57606a;margin:4px 0 10px}}
.hist-chart-wrap{{border:1px solid #d0d7de;border-radius:10px;padding:8px;background:#fff;margin-bottom:10px}}
.hist-legend{{display:flex;flex-wrap:wrap;gap:10px;font-size:10.5px;color:#57606a;margin:6px 4px 2px}}
.hist-legend span{{display:inline-flex;align-items:center;gap:4px}}
.leg-sw{{display:inline-block;width:10px;height:10px;border-radius:2px}}
.hist-stats{{display:grid;grid-template-columns:repeat(4,1fr);gap:8px;margin-top:8px}}
@media (max-width:520px){{.hist-stats{{grid-template-columns:repeat(2,1fr)}}}}
.stat-card{{border:1px solid #d0d7de;border-radius:8px;padding:8px 10px;background:#f6f8fa}}
.stat-lbl{{font-size:10px;color:#57606a;margin-bottom:2px}}
.stat-val{{font-size:13px;font-weight:700;color:#1f2328}}
.btn-grid{{display:grid;grid-template-columns:1fr 1fr;gap:8px;margin-top:8px}}
.btn-grid button{{margin-top:0}}
button.ok-btn{{background:#1a7f37}}
button.warn-btn{{background:#bf8700}}
button.off-btn{{background:#cf222e}}
button.btn-neutral{{background:#f6f8fa;color:#24292f;border:2px solid #d0d7de}}
button.btn-neutral.is-active{{background:#ddf4ff;color:#0969da;border-color:#1f6feb;box-shadow:0 0 0 1px rgba(31,111,235,.25)}}
button:disabled{{opacity:0.48;cursor:not-allowed}}
.badge{{display:inline-block;padding:2px 8px;border-radius:999px;font-size:11px;font-weight:600;background:#eef1f4;color:#24292f}}
.badge.on{{background:#dafbe1;color:#1a7f37}}
.badge.vac{{background:#fff8c5;color:#9a6700}}
.toast-wrap{{position:fixed;top:12px;left:50%;transform:translateX(-50%);width:calc(100% - 24px);max-width:560px;z-index:9999;pointer-events:none}}
.toast{{pointer-events:auto;display:flex;align-items:flex-start;justify-content:space-between;gap:10px;padding:11px 14px;border-radius:10px;font-size:13px;font-weight:600;box-shadow:0 6px 20px rgba(0,0,0,.16);border:1px solid transparent;transition:opacity .3s ease,transform .3s ease}}
.toast.ok{{background:#dafbe1;color:#116329;border-color:#4ac26b}}
.toast.err{{background:#ffebe9;color:#a40e26;border-color:#ff8182}}
.toast.hide{{opacity:0;transform:translateY(-8px);pointer-events:none}}
.toast-close{{margin:0;padding:0 4px;width:auto;background:transparent;color:inherit;font-size:16px;line-height:1;font-weight:700;cursor:pointer;border:0;flex-shrink:0}}
.pwa-bar{{display:none;align-items:center;justify-content:space-between;gap:10px;margin:0 0 12px;padding:8px 12px;border:1px solid #bfdbfe;border-radius:10px;background:#eff6ff;font-size:12.5px;color:#1e3a8a}}
.pwa-bar.show{{display:flex}}
.pwa-btn{{margin:0;width:auto;padding:6px 12px;font-size:12.5px;border-radius:7px;background:#1f6feb;color:#fff;flex-shrink:0}}
.pwa-close{{margin:0;width:auto;padding:2px 6px;background:transparent;color:#1e3a8a;font-size:15px;line-height:1;border:0}}
@media (display-mode: standalone){{[data-pwa-hide="1"]{{display:none}}}}
body.is-pwa{{max-width:100%;margin:0;padding:0}}
body.is-pwa .card{{border:0;border-radius:0;padding:12px;min-height:100vh;box-shadow:none}}
body.is-pwa [data-pwa-hide="1"]{{display:none}}
body.is-pwa .tabs{{flex-wrap:nowrap;overflow-x:auto;gap:6px;padding-bottom:8px}}
body.is-pwa .tab{{flex:1 0 auto;text-align:center;padding:8px 10px}}
body.is-pwa .row{{grid-template-columns:1fr}}
body.is-pwa input[type=text],body.is-pwa input[type=password],body.is-pwa input[type=email],body.is-pwa input[type=number],body.is-pwa input[type=time],body.is-pwa input[type=date],body.is-pwa select{{font-size:16px;padding:10px 12px}}
body.is-pwa:not(.pwa-tab-settings) .logout-form{{display:none}}
.hist-chart-wrap svg{{cursor:zoom-in}}
.hist-zoom-ov{{display:none;position:fixed;inset:0;z-index:9998;background:rgba(15,23,42,.92);align-items:center;justify-content:center;padding:14px}}
.hist-zoom-ov.open{{display:flex}}
.hist-zoom-stage{{position:relative;background:#fff;border-radius:10px;padding:10px 12px;width:94vw;max-width:1100px;max-height:92vh;overflow:auto;box-shadow:0 12px 32px rgba(0,0,0,.35)}}
.hist-zoom-stage svg{{width:100%;height:auto;display:block}}
.hist-zoom-close{{position:fixed;top:12px;right:14px;z-index:9999;width:36px;height:36px;margin:0;padding:0;border-radius:999px;background:#fff;color:#1f2328;font-size:22px;line-height:1;font-weight:700;border:1px solid #d0d7de;box-shadow:0 4px 12px rgba(0,0,0,.22)}}
@media (orientation:portrait){{
  .hist-zoom-stage{{width:92vh;max-width:none;max-height:92vw;transform:rotate(90deg)}}
}}
.nav-spin-ov{{display:none;position:fixed;inset:0;z-index:9998;background:rgba(255,255,255,.55);align-items:center;justify-content:center}}
.nav-spin-ov.show{{display:flex}}
.badge-btn{{cursor:pointer;border:1px solid #d4a72c;margin:0;width:auto;display:inline-flex;align-items:center;gap:4px;padding:3px 9px;font-size:11px;font-weight:600}}
.diff-pop{{display:none;margin-top:6px;padding:8px 10px;border:1px solid #d4a72c;border-radius:8px;background:#fffdf2;font-size:11.5px;color:#24292f}}
.diff-pop.open{{display:block}}
.diff-pop ul{{margin:4px 0 0;padding-left:16px}}
.diff-pop li{{margin:2px 0}}
.adv-box{{margin:16px 0 8px;border:1.5px dashed #1f6feb;border-radius:10px;padding:0;background:#f8fbff;overflow:hidden}}
.adv-box[open]{{border-style:solid;background:#fff}}
.adv-box summary{{list-style:none;display:flex;align-items:center;justify-content:space-between;gap:8px;padding:10px 12px;cursor:pointer;font-size:13px;font-weight:700;color:#0969da;background:#eef6ff;user-select:none}}
.adv-box summary::-webkit-details-marker{{display:none}}
.adv-box summary::after{{content:"▸ Развернуть";font-size:11.5px;font-weight:600;padding:2px 8px;border-radius:999px;background:#ddf4ff;color:#0969da;flex-shrink:0}}
.adv-box[open] summary::after{{content:"▾ Свернуть"}}
.adv-box[open] summary{{border-bottom:1px solid #d0d7de}}
.adv-body{{padding:10px 12px 12px}}
.adv-sec{{margin:12px 0 4px;padding-top:8px;border-top:1px solid #eaeef2;font-size:12px;font-weight:700;color:#0969da}}
.adv-hint{{font-size:11px;color:#57606a;margin:3px 0 6px;line-height:1.35}}
.chk-row{{display:flex;align-items:center;gap:8px;margin-top:8px}}
.chk-row input[type=checkbox]{{width:18px;height:18px;margin:0;flex-shrink:0}}
.chk-row label{{margin:0;font-size:13px;font-weight:600;cursor:pointer}}
.nav-spin-ring{{width:34px;height:34px;border:3px solid #d0d7de;border-top-color:#1f6feb;border-radius:50%;animation:navspin .7s linear infinite}}
@keyframes navspin{{to{{transform:rotate(360deg)}}}}
</style>
</head>
<body><div class="card"><div id="pwaInstallWrap" class="pwa-bar"><span>Установить smart-ic как приложение</span><button type="button" id="pwaInstallBtn" class="pwa-btn">Установить</button></div><div id="pwaIosHint" class="pwa-bar"><span>Для установки на iPhone: <b>Поделиться</b> &rarr; <b>На экран &laquo;Домой&raquo;</b></span><button type="button" id="pwaIosClose" class="pwa-close" aria-label="Скрыть">&times;</button></div>{body_html}</div>
<div id="histZoomOverlay" class="hist-zoom-ov" role="dialog" aria-modal="true" aria-label="Увеличенный график"><button type="button" id="histZoomClose" class="hist-zoom-close" aria-label="Закрыть">&times;</button><div id="histZoomStage" class="hist-zoom-stage"></div></div>
<div id="navSpinner" class="nav-spin-ov" aria-hidden="true"><div class="nav-spin-ring"></div></div>
<script>
if('serviceWorker' in navigator){{navigator.serviceWorker.register('/settings?sw=1',{{scope:'/settings'}}).catch(function(){{}});}}
(function(){{
  var isStandalone=(window.matchMedia&&window.matchMedia('(display-mode: standalone)').matches)||window.navigator.standalone===true;
  if(isStandalone){{
    document.body.classList.add('is-pwa');
    var activeTabLink=document.querySelector('.tabs .tab.active');
    var activeHref=activeTabLink?(activeTabLink.getAttribute('href')||''):'';
    var isSettingsTab=activeTabLink&&(activeHref==='/settings'||activeHref.indexOf('tab=settings')!==-1);
    if(isSettingsTab){{document.body.classList.add('pwa-tab-settings');}}
    return;
  }}
  var wrap=document.getElementById('pwaInstallWrap');
  var btn=document.getElementById('pwaInstallBtn');
  var iosHint=document.getElementById('pwaIosHint');
  var iosClose=document.getElementById('pwaIosClose');
  var deferredPrompt=null;
  window.addEventListener('beforeinstallprompt',function(e){{
    e.preventDefault();
    deferredPrompt=e;
    if(wrap)wrap.classList.add('show');
    if(iosHint)iosHint.classList.remove('show');
  }});
  if(btn){{
    btn.addEventListener('click',function(){{
      if(!deferredPrompt)return;
      deferredPrompt.prompt();
      deferredPrompt.userChoice.then(function(){{deferredPrompt=null;if(wrap)wrap.classList.remove('show');}}).catch(function(){{}});
    }});
  }}
  var isIos=/iphone|ipad|ipod/i.test(navigator.userAgent||'');
  var dismissed=false;
  try{{dismissed=localStorage.getItem('smart_ic_pwa_ios_dismissed')==='1';}}catch(_e){{}}
  if(isIos&&!dismissed&&iosHint){{iosHint.classList.add('show');}}
  if(iosClose&&iosHint){{
    iosClose.addEventListener('click',function(){{
      iosHint.classList.remove('show');
      try{{localStorage.setItem('smart_ic_pwa_ios_dismissed','1');}}catch(_e){{}}
    }});
  }}
}})();
(function(){{
  var wraps=document.querySelectorAll('.toast-wrap');
  function clearToasts(){{
    document.querySelectorAll('.toast-wrap').forEach(function(w){{if(w&&w.parentNode)w.parentNode.removeChild(w);}});
  }}
  window.addEventListener('pageshow',function(e){{if(e.persisted)clearToasts();}});
  try{{
    var nav=window.performance&&performance.getEntriesByType?performance.getEntriesByType('navigation')[0]:null;
    if(nav&&nav.type==='back_forward'){{clearToasts();}}
  }}catch(_e){{}}
  wraps.forEach(function(w){{
    var t=w.querySelector('.toast');
    if(!t)return;
    var closeBtn=t.querySelector('.toast-close');
    function dismiss(){{t.classList.add('hide');setTimeout(function(){{if(w&&w.parentNode)w.parentNode.removeChild(w);}},320);}}
    if(closeBtn)closeBtn.addEventListener('click',function(e){{e.stopPropagation();dismiss();}});
    t.addEventListener('click',dismiss);
    if(t.getAttribute('data-toast-kind')==='ok'){{setTimeout(dismiss,3500);}}
  }});
}})();
document.querySelectorAll('form[data-dirty-guard="1"]').forEach(function(form){{
  var btn=form.querySelector('button[type="submit"]');
  if(!btn)return;
  var fields=Array.prototype.slice.call(form.querySelectorAll('select,input:not([type=hidden])'));
  var init=fields.map(function(el){{return el.type==='checkbox'?String(el.checked):String(el.value);}});
  function sync(){{
    var dirty=fields.some(function(el,i){{
      var cur=el.type==='checkbox'?String(el.checked):String(el.value);
      return cur!==init[i];
    }});
    btn.disabled=!dirty;
  }}
  fields.forEach(function(el){{
    el.addEventListener('change',sync);
    el.addEventListener('input',sync);
  }});
  sync();
}});
(function(){{
  var ov=document.getElementById('histZoomOverlay');
  var st=document.getElementById('histZoomStage');
  var cl=document.getElementById('histZoomClose');
  if(!ov||!st)return;
  function closeOv(){{ov.classList.remove('open');st.innerHTML='';}}
  document.querySelectorAll('.hist-chart-wrap svg').forEach(function(svg){{
    svg.addEventListener('click',function(){{
      st.innerHTML='';
      st.appendChild(svg.cloneNode(true));
      ov.classList.add('open');
    }});
  }});
  if(cl)cl.addEventListener('click',closeOv);
  ov.addEventListener('click',function(e){{if(e.target===ov)closeOv();}});
  document.addEventListener('keydown',function(e){{if(e.key==='Escape'&&ov.classList.contains('open'))closeOv();}});
}})();
(function(){{
  var sp=document.getElementById('navSpinner');
  if(!sp)return;
  var tm=null;
  function startSpin(){{
    if(tm)clearTimeout(tm);
    tm=setTimeout(function(){{sp.classList.add('show');}},180);
  }}
  function stopSpin(){{
    if(tm){{clearTimeout(tm);tm=null;}}
    sp.classList.remove('show');
  }}
  document.querySelectorAll('.tabs .tab').forEach(function(a){{
    a.addEventListener('click',function(e){{
      if(e.metaKey||e.ctrlKey||e.shiftKey||e.altKey||e.button!==0)return;
      startSpin();
    }});
  }});
  document.querySelectorAll('form').forEach(function(f){{
    f.addEventListener('submit',startSpin);
  }});
  document.querySelectorAll('form.hist-box select').forEach(function(s){{
    s.addEventListener('change',startSpin);
  }});
  window.addEventListener('pageshow',stopSpin);
}})();
</script>
</body>
</html>"""
    headers = {"Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store", **(extra_headers or {})}
    return {"statusCode": 200, "headers": headers, "body": page}


_parse_temp_offset = parse_temp_offset
_parse_target_temp = normalize_target_temp


def _render_window_fields_html(idx: int, rule: dict[str, Any] | None) -> str:
    win_start = normalize_hhmm((rule or {}).get("window_start"))
    win_end = normalize_hhmm((rule or {}).get("window_end"))
    off_winter = _parse_temp_offset((rule or {}).get("temp_offset_winter_c"), 0.0)
    off_summer = _parse_temp_offset((rule or {}).get("temp_offset_summer_c"), 0.0)
    return f"""<div class="row">
  <div>
    <label>Начало окна регулирования</label>
    <input type="time" name="win_start_{idx}" value="{html.escape(win_start)}">
  </div>
  <div>
    <label>Конец окна регулирования</label>
    <input type="time" name="win_end_{idx}" value="{html.escape(win_end)}">
  </div>
</div>
<div class="meta">Период регулирования (пустые поля = круглосуточно 24/7; поддерживается ночное окно, например 22:00 – 08:00).</div>
<div class="row">
  <div>
    <label>Калибровка Зима (°C)</label>
    <input type="number" name="offset_winter_{idx}" min="-10" max="10" step="0.1" value="{off_winter}">
  </div>
  <div>
    <label>Калибровка Лето (°C)</label>
    <input type="number" name="offset_summer_{idx}" min="-10" max="10" step="0.1" value="{off_summer}">
  </div>
</div>
<div class="meta">Поправка к датчику для расчёта регулирования (T_контура = T_датчика + поправка; на карточке Алисы остаётся реальное значение датчика).</div>"""


def _render_ac_card_html(
    ac: dict[str, Any],
    idx: int,
    hub_id: str,
    prev: dict[str, Any] | None,
    rule: dict[str, Any] | None,
    show_window_fields: bool,
    binding_only: bool,
) -> str:
    dev_id = str(ac.get("device_id") or "").strip()
    checked = "checked" if prev is not None else ""
    dev_name = str((prev or {}).get("device_name") or ac.get("device_name") or dev_id)
    season = str((prev or {}).get("season_mode") or "winter").lower()
    target_t = _parse_target_temp((prev or {}).get("target_temp_c"), 24.0)
    sensor_id = str((prev or {}).get("sensor_id") or hub_id)
    brand = str(ac.get("brand_name") or "").strip()
    brand_txt = f" | Бренд: {html.escape(brand)}" if brand else ""
    window_html = _render_window_fields_html(idx, rule) if (show_window_fields and not binding_only) else ""
    mode_html = "" if binding_only else f"""<div class="row">
  <div>
    <label>Сезонный режим</label>
    <select name="season_{idx}">
      <option value="winter" {'selected' if season != 'summer' else ''}>Зима (обогрев)</option>
      <option value="summer" {'selected' if season == 'summer' else ''}>Лето (охлаждение)</option>
    </select>
  </div>
  <div>
    <label>Целевая температура (°C)</label>
    <input type="number" name="target_{idx}" min="16" max="30" step="0.5" value="{target_t}">
  </div>
</div>"""
    return f"""<div class="dev">
<label><input type="checkbox" name="use_{idx}" value="1" {checked}> Добавить в Яндекс Дом</label>
<input type="hidden" name="id_{idx}" value="{html.escape(dev_id)}">
<input type="hidden" name="hub_{idx}" value="{html.escape(hub_id)}">
<input type="hidden" name="sensor_{idx}" value="{html.escape(sensor_id)}">
<div class="meta">ID: <code>{html.escape(dev_id)}</code>{brand_txt}</div>
<label>Название в Яндекс Доме</label>
<input type="text" name="name_{idx}" value="{html.escape(dev_name)}">
{mode_html}
{window_html}
</div>"""


def _render_device_selection_blocks(
    hubs: list[dict[str, Any]],
    existing_devices: list[dict[str, Any]],
    rules_by_id: dict[str, dict[str, Any]] | None = None,
    show_window_fields: bool = False,
    binding_only: bool = False,
) -> tuple[str, int]:
    existing_by_id = {str(d.get("device_id") or ""): d for d in existing_devices if d.get("device_id")}
    rules_map = rules_by_id or {}
    seen_ids: set[str] = set()
    idx = 0
    parts: list[str] = []

    for hub in hubs:
        hub_id = str(hub.get("hub_id") or "")
        hub_name = str(hub.get("hub_name") or hub_id)
        acs = hub.get("acs") if isinstance(hub.get("acs"), list) else []
        ac_blocks: list[str] = []
        for ac in acs:
            dev_id = str(ac.get("device_id") or "").strip()
            if not dev_id:
                continue
            seen_ids.add(dev_id)
            ac_blocks.append(
                _render_ac_card_html(
                    ac, idx, hub_id, existing_by_id.get(dev_id), rules_map.get(dev_id), show_window_fields, binding_only
                )
            )
            idx += 1

        inner = "".join(ac_blocks) if ac_blocks else '<div class="meta">Кондиционеры (infrared_ac) на этом пульте не найдены.</div>'
        parts.append(
            f'<div class="hub"><strong>ИК-пульт: {html.escape(hub_name)}</strong> '
            f'<span class="meta">(<code>{html.escape(hub_id)}</code>)</span>{inner}</div>'
        )

    orphan_blocks: list[str] = []
    for d in existing_devices:
        dev_id = str(d.get("device_id") or "").strip()
        if not dev_id or dev_id in seen_ids:
            continue
        orphan_blocks.append(
            _render_ac_card_html(
                {"device_id": dev_id, "device_name": d.get("device_name")},
                idx, str(d.get("ir_hub_id") or ""), d, rules_map.get(dev_id), show_window_fields, binding_only,
            )
        )
        idx += 1

    if orphan_blocks:
        parts.append('<div class="hub"><strong>Ранее сохранённые устройства (нет в текущем ответе Tuya)</strong>' + "".join(orphan_blocks) + "</div>")
    if not parts:
        parts.append('<p class="meta">Подключённые ИК-пульты и кондиционеры Tuya не найдены. Вы всё равно можете сохранить часовой пояс.</p>')
    return "".join(parts), idx


def _render_timezone_select(active_tz_name: str) -> str:
    options_list = list(SUPPORTED_TIMEZONES)
    if active_tz_name and active_tz_name not in options_list:
        options_list.insert(0, active_tz_name)
    return "".join(
        f'<option value="{html.escape(tz_item)}" {"selected" if tz_item == active_tz_name else ""}>{html.escape(tz_item)}</option>'
        for tz_item in options_list
    )


def _fmt_num(val: Any, suffix: str = "", signed: bool = False, digits: int = 2) -> str:
    if val is None or isinstance(val, bool):
        return "—"
    try:
        num = float(val)
    except (ValueError, TypeError):
        return "—"
    if not math.isfinite(num):
        return "—"
    if digits == 0:
        txt = f"{int(round(num)):+d}" if signed else f"{int(round(num))}"
    else:
        fmt = f"{{:{'+' if signed else ''}.{digits}f}}"
        txt = fmt.format(num).rstrip("0").rstrip(".")
        if txt in ("", "-", "+"):
            txt = "0"
    return f"{txt}{suffix}"


def _fmt_bool(val: Any) -> str:
    if val is None:
        return "—"
    return "true" if bool(val) else "false"


def _fmt_local_ts(ts_iso: Any, tz: ZoneInfo, fmt: str = "%Y-%m-%d %H:%M:%S %Z") -> str:
    s = str(ts_iso or "").strip()
    if not s:
        return "—"
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return s if dt.tzinfo is None else dt.astimezone(tz).strftime(fmt)
    except (ValueError, TypeError):
        return s


def _select_active_device(
    devices: list[dict[str, Any]],
    req_dev_id: str,
) -> tuple[list[dict[str, Any]], dict[str, Any] | None, str]:
    ordered = sorted(
        devices,
        key=lambda d: (str(d.get("device_name") or "").lower(), str(d.get("device_id") or "")),
    )
    if not ordered:
        return [], None, ""
    req_id = str(req_dev_id or "").strip()
    selected = next((d for d in ordered if str(d.get("device_id") or "").strip() == req_id), ordered[0])
    dev_id = str(selected.get("device_id") or "").strip()
    return ordered, selected, dev_id


def _render_device_selector_form(
    tab_name: str,
    ordered: list[dict[str, Any]],
    selected_dev_id: str,
    label_text: str = "Кондиционер",
) -> str:
    opts = "".join(
        f'<option value="{html.escape(str(d.get("device_id") or "").strip())}" '
        f'{"selected" if str(d.get("device_id") or "").strip() == selected_dev_id else ""}>'
        f'{html.escape(str(d.get("device_name") or d.get("device_id") or "Устройство").strip())}</option>'
        for d in ordered
    )
    return (
        '<form method="get" action="/settings" class="hub" style="margin:8px 0 12px">'
        f'<input type="hidden" name="tab" value="{html.escape(tab_name)}">'
        f'<label for="sel_dev_{html.escape(tab_name)}" style="margin-top:0">{html.escape(label_text)}</label>'
        f'<select id="sel_dev_{html.escape(tab_name)}" name="device_id" onchange="this.form.submit()">{opts}</select>'
        '</form>'
    )


def _render_no_devices_notice() -> str:
    return (
        '<div class="hub">'
        '<div class="meta" style="margin:0">Устройства ещё не привязаны. Перейдите на вкладку «Настройки», чтобы выбрать кондиционер.</div>'
        '</div>'
    )


def _format_override_badge(win_info: dict[str, Any], active_tz: ZoneInfo) -> str:
    if not (win_info.get("override_active") and win_info.get("override_until")):
        return ""
    ov_until_iso = str(win_info["override_until"])
    try:
        ov_hhmm = datetime.fromisoformat(ov_until_iso.replace("Z", "+00:00")).astimezone(active_tz).strftime("%H:%M")
    except (ValueError, TypeError):
        ov_hhmm = ov_until_iso
    ov_mode = str(win_info.get("override_mode") or "")
    if ov_mode == "force_in":
        return f' <span class="badge on">Досрочный старт до {html.escape(ov_hhmm)}</span>'
    if ov_mode == "force_out":
        return f' <span class="badge vac">Досрочный стоп до {html.escape(ov_hhmm)}</span>'
    return ""


def _render_control_tab(
    devices: list[dict[str, Any]],
    rules_by_id: dict[str, dict[str, Any]],
    ctrl_by_id: dict[str, dict[str, Any]],
    req_dev_id: str,
) -> str:
    ordered, dev, dev_id = _select_active_device(devices, req_dev_id)
    if not dev:
        return _render_no_devices_notice()

    selector_html = _render_device_selector_form("control", ordered, dev_id)
    rule = rules_by_id.get(dev_id) or {}
    ctrl = ctrl_by_id.get(dev_id) or {}
    is_on = bool(dev.get("assumed_is_on", False))
    season = str(dev.get("season_mode") or "winter").strip().lower()
    target_t = _parse_target_temp(dev.get("target_temp_c"), 24.0)
    auto_enabled = bool(rule.get("auto_enabled", True))
    vacation_mode = bool(dev.get("vacation_mode", False))
    fsm_state = str(ctrl.get("fsm_state") or "—")

    now_utc = datetime.now(timezone.utc)
    active_tz_raw = get_active_tz()
    active_tz = active_tz_raw if isinstance(active_tz_raw, ZoneInfo) else ZoneInfo("UTC")
    win_info = resolve_effective_window(
        now_utc.astimezone(active_tz), normalize_hhmm(rule.get("window_start")), normalize_hhmm(rule.get("window_end")), ctrl, now_utc=now_utc
    )
    ov_badge = _format_override_badge(win_info, active_tz)
    on_badge = '<span class="badge on">ВКЛ</span>' if is_on else '<span class="badge">ВЫКЛ</span>'
    auto_badge = '<span class="badge on">Авто: ВКЛ</span>' if auto_enabled else '<span class="badge vac">Авто: ВЫКЛ</span>'
    vac_badge = '<span class="badge vac">Отпуск: ВКЛ</span>' if vacation_mode else '<span class="badge">Отпуск: ВЫКЛ</span>'

    telemetry_ts_str = _fmt_local_ts(dev.get("updated_at"), active_tz, fmt="%d.%m %H:%M")
    status_html = (
        '<div class="hub">'
        f'<div style="display:flex;flex-wrap:wrap;gap:6px;margin-bottom:6px">{on_badge} {auto_badge} {vac_badge}{ov_badge}</div>'
        f'<div class="meta">Датчик: <code>{html.escape(_fmt_num(dev.get("temperature_c"), " °C", digits=1))} / {html.escape(_fmt_num(dev.get("humidity_pct"), "%", digits=0))}</code> | FSM: <code>{html.escape(fsm_state)}</code> | Телеметрия: <code>{html.escape(telemetry_ts_str)}</code></div>'
        '</div>'
    )

    dev_q = urllib.parse.quote(dev_id)
    cmd_html = f"""<div class="hub">
<h2 style="margin-top:0">Оперативные команды (УДЯ)</h2>
<form method="post" action="/settings?tab=control&device_id={dev_q}">
<input type="hidden" name="action" value="control_cmd">
<input type="hidden" name="device_id" value="{html.escape(dev_id)}">
<div class="btn-grid">
  <button type="submit" name="power_cmd" value="on" class="btn-neutral{' is-active' if is_on else ''}">Включить</button>
  <button type="submit" name="power_cmd" value="off" class="btn-neutral{' is-active' if not is_on else ''}">Выключить</button>
</div>
</form>
<form method="post" action="/settings?tab=control&device_id={dev_q}" style="margin-top:10px" data-dirty-guard="1">
<input type="hidden" name="action" value="control_cmd">
<input type="hidden" name="device_id" value="{html.escape(dev_id)}">
<div class="row">
  <div>
    <label for="ctrl_thermostat">Режим термостата</label>
    <select id="ctrl_thermostat" name="thermostat_cmd">
      <option value="heat" {'selected' if season != 'summer' else ''}>Обогрев (heat)</option>
      <option value="cool" {'selected' if season == 'summer' else ''}>Охлаждение (cool)</option>
    </select>
  </div>
  <div>
    <label for="ctrl_temp">Целевая температура (°C)</label>
    <input id="ctrl_temp" type="number" name="target_cmd" min="16" max="30" step="0.5" value="{target_t}">
  </div>
</div>
<button type="submit" disabled>Применить режим и температуру</button>
</form>
</div>"""

    cycle_btn_html = ""
    if win_info.get("has_window"):
        cmd_val, cmd_lbl = ("cycle_stop", "Завершить цикл") if win_info.get("in_window") else ("cycle_start", "Запустить цикл")
        cycle_btn_html = f'\n  <button type="submit" name="mode_cmd" value="{cmd_val}" class="btn-neutral">{cmd_lbl}</button>'

    modes_html = f"""<div class="hub">
<h2 style="margin-top:0">Режимы автоматики</h2>
<form method="post" action="/settings?tab=control&device_id={dev_q}">
<input type="hidden" name="action" value="control_modes">
<input type="hidden" name="device_id" value="{html.escape(dev_id)}">
<div class="btn-grid">
  <button type="submit" name="mode_cmd" value="{'vac_off' if vacation_mode else 'vac_on'}" class="btn-neutral{' is-active' if vacation_mode else ''}">Отпуск</button>{cycle_btn_html}
</div>
</form>
</div>"""

    return selector_html + status_html + cmd_html + modes_html


def _render_profile_apply_card(
    dev: dict[str, Any],
    dev_id: str,
    rule: dict[str, Any],
    profiles: list[dict[str, Any]],
    active_tz: ZoneInfo,
    is_matching_fn: Callable[[dict[str, Any] | None, dict[str, Any] | None, dict[str, Any] | None], bool],
) -> str:
    if not profiles:
        return '<div class="hub"><h2 style="margin-top:0">Применить профиль комнаты</h2><div class="meta">Сохранённых профилей в БД пока нет.</div></div>'
    dev_q = urllib.parse.quote(dev_id)
    cur_profile_id = str(rule.get("profile_id") or "").strip()
    matched_prof = next((p for p in profiles if str(p.get("profile_id") or "") == cur_profile_id), None)
    is_modified = bool(matched_prof and not is_matching_fn(dev, rule, matched_prof))
    opts_list = [f'<option value="" {"selected" if not matched_prof else ""}>— Не выбран —</option>']
    prof_meta: dict[str, dict[str, str]] = {"": {"desc": "", "season": "—", "created": "—"}}
    for p in profiles:
        pid = str(p.get("profile_id") or "")
        pname = str(p.get("profile_name") or pid)
        sel = "selected" if matched_prof and pid == cur_profile_id else ""
        opts_list.append(f'<option value="{html.escape(pid)}" {sel}>{html.escape(pname)}</option>')
        p_season = str(p.get("season_mode") or "winter").strip().lower()
        prof_meta[pid] = {
            "desc": str(p.get("description") or ""),
            "season": "Лето (охлаждение)" if p_season == "summer" else "Зима (обогрев)",
            "created": _fmt_local_ts(p.get("created_at") or p.get("updated_at"), active_tz),
        }
    active_pid = cur_profile_id if matched_prof else ""
    first_info = prof_meta.get(active_pid, {"desc": "", "season": "—", "created": "—"})
    meta_json = html.escape(json.dumps(prof_meta, ensure_ascii=False))
    diffs = diff_rule_from_profile(dev, rule, matched_prof) if is_modified else []
    if is_modified:
        diff_items = "".join(
            f'<li><code>{html.escape(d["field"])}</code> ({html.escape(d["label"])}): '
            f'<b>{html.escape(d["old"])}</b> &rarr; <b>{html.escape(d["new"])}</b></li>'
            for d in diffs
        )
        diff_body = f'<ul>{diff_items}</ul>' if diff_items else '<div>Параметры отличаются от сохранённого профиля.</div>'
        cnt_lbl = f" ({len(diffs)})" if diffs else ""
        diff_badge = (
            '<div style="margin-top:6px">'
            f'<button type="button" class="badge vac badge-btn" aria-expanded="false" onclick="var p=document.getElementById(\'profDiffPop\');if(!p)return;var o=p.classList.toggle(\'open\');this.setAttribute(\'aria-expanded\',o?\'true\':\'false\');">Настройки изменены вручную{cnt_lbl} &#9662;</button>'
            f'<div id="profDiffPop" class="diff-pop"><div>Отличия от профиля (<b>было</b> &rarr; <b>стало</b>):</div>{diff_body}</div>'
            '</div>'
        )
    else:
        diff_badge = ""
    apply_disabled = "disabled" if not matched_prof else ""
    return f"""<div class="hub">
<h2 style="margin-top:0">Применить профиль комнаты</h2>
<form method="post" action="/settings?tab=profiles&device_id={dev_q}">
<input type="hidden" name="action" value="control_apply_profile">
<input type="hidden" name="device_id" value="{html.escape(dev_id)}">
<label for="ctrl_room_profile">Выберите профиль из БД</label>
<select id="ctrl_room_profile" name="profile_id" data-profiles="{meta_json}" onchange="var m=JSON.parse(this.getAttribute('data-profiles')||'{{}}');var x=m[this.value]||{{}};var d=document.getElementById('ctrl_profile_desc');if(d)d.textContent=x.desc||'';var s=document.getElementById('ctrl_profile_season');if(s)s.textContent=x.season||'—';var c=document.getElementById('ctrl_profile_created');if(c)c.textContent=x.created||'—';var b=document.getElementById('ctrl_profile_apply_btn');if(b)b.disabled=!this.value;">
{"".join(opts_list)}
</select>
{diff_badge}
<div class="meta" style="margin-top:8px">Сезонный режим: <strong id="ctrl_profile_season">{html.escape(first_info["season"])}</strong> | Создан: <strong id="ctrl_profile_created">{html.escape(first_info["created"])}</strong></div>
<div id="ctrl_profile_desc" class="meta" style="margin-top:4px">{html.escape(first_info["desc"])}</div>
<button id="ctrl_profile_apply_btn" type="submit" class="btn-neutral" style="margin-top:8px" {apply_disabled}>Применить профиль</button>
</form>
</div>"""


def _render_profiles_tab(
    devices: list[dict[str, Any]],
    rules_by_id: dict[str, dict[str, Any]],
    user_id: str,
    req_dev_id: str,
    active_tz: ZoneInfo,
    profiles: list[dict[str, Any]],
    is_matching_fn: Callable[[dict[str, Any] | None, dict[str, Any] | None, dict[str, Any] | None], bool],
) -> str:
    ordered, dev, dev_id = _select_active_device(devices, req_dev_id)
    if not dev:
        return _render_no_devices_notice()

    selector_html = _render_device_selector_form("profiles", ordered, dev_id)
    rule = rules_by_id.get(dev_id) or default_ic_regulation_rule(user_id, dev_id, str(dev.get("device_name") or dev_id))
    dev_q = urllib.parse.quote(dev_id)
    apply_html = _render_profile_apply_card(dev, dev_id, rule, profiles, active_tz, is_matching_fn)

    season = str(dev.get("season_mode") or "winter").strip().lower()
    cur_season = "Лето (охлаждение)" if season == "summer" else "Зима (обогрев)"
    target_t = _parse_target_temp(dev.get("target_temp_c"), 24.0)
    save_html = f"""<div class="hub">
<h2 style="margin-top:0">Сохранить текущие настройки как профиль</h2>
<div class="meta">Будут сохранены все текущие правила контура выбранного устройства, целевая температура (<code>{target_t} °C</code>) и сезонный режим (<code>{html.escape(cur_season)}</code>).</div>
<form method="post" action="/settings?tab=profiles&device_id={dev_q}">
<input type="hidden" name="action" value="profile_save">
<input type="hidden" name="device_id" value="{html.escape(dev_id)}">
<label for="prof_new_name">Название профиля</label>
<input id="prof_new_name" type="text" name="profile_name" required maxlength="80" placeholder="Например: Гостиная (зима)">
<label for="prof_new_desc">Описание</label>
<input id="prof_new_desc" type="text" name="description" maxlength="400" placeholder="Необязательно — если оставить пустым, заполнится сводкой параметров">
<button type="submit" style="margin-top:10px">Сохранить профиль</button>
</form>
</div>"""

    win_start = normalize_hhmm(rule.get("window_start"))
    win_end = normalize_hhmm(rule.get("window_end"))
    off_winter = _parse_temp_offset(rule.get("temp_offset_winter_c"), 0.0)
    off_summer = _parse_temp_offset(rule.get("temp_offset_summer_c"), 0.0)
    try:
        hyst = round(float(rule.get("hysteresis_c") if rule.get("hysteresis_c") is not None else 1.0), 2)
        if not math.isfinite(hyst) or hyst <= 0:
            hyst = 1.0
    except (ValueError, TypeError):
        hyst = 1.0

    try:
        overshoot_m = round(float(rule.get("overshoot_margin_c") if rule.get("overshoot_margin_c") is not None else 2.0), 2)
        if not math.isfinite(overshoot_m) or overshoot_m < 0.2:
            overshoot_m = 2.0
    except (ValueError, TypeError):
        overshoot_m = 2.0
    pred_on = bool(rule.get("predictive_enabled", True))
    look_ahead_m = int(rule.get("look_ahead_minutes") if rule.get("look_ahead_minutes") is not None else 15)
    ols_win_m = int(rule.get("ols_window_minutes") if rule.get("ols_window_minutes") is not None else 30)
    min_r2_v = round(float(rule.get("min_r2") if rule.get("min_r2") is not None else 0.6), 2)
    min_slope_v = round(float(rule.get("min_slope_c_h") if rule.get("min_slope_c_h") is not None else 0.2), 2)
    min_pts_v = int(rule.get("min_points") if rule.get("min_points") is not None else 5)
    smooth_pts_v = int(rule.get("smooth_points") if rule.get("smooth_points") is not None else 3)
    min_hold_m = int(rule.get("min_hold_minutes") if rule.get("min_hold_minutes") is not None else 15)
    startup_delay_m = int(rule.get("startup_delay_minutes") if rule.get("startup_delay_minutes") is not None else 5)
    max_on_m = int(rule.get("max_on_minutes") if rule.get("max_on_minutes") is not None else 90)
    max_off_m = int(rule.get("max_off_minutes") if rule.get("max_off_minutes") is not None else 0)
    plateau_chk_m = int(rule.get("plateau_check_minutes") if rule.get("plateau_check_minutes") is not None else 50)
    plateau_slope_v = round(float(rule.get("plateau_slope_c_h") if rule.get("plateau_slope_c_h") is not None else 0.08), 2)
    plateau_rest_m = int(rule.get("plateau_rest_minutes") if rule.get("plateau_rest_minutes") is not None else 35)
    grad_delta_v = round(float(rule.get("gradient_check_min_delta_c") if rule.get("gradient_check_min_delta_c") is not None else 0.1), 2)
    max_retry_v = int(rule.get("max_retry_count") if rule.get("max_retry_count") is not None else 3)

    params_html = f"""<div class="hub">
<h2 style="margin-top:0">Параметры контура регулирования</h2>
<form method="post" action="/settings?tab=profiles&device_id={dev_q}">
<input type="hidden" name="action" value="control_params">
<input type="hidden" name="device_id" value="{html.escape(dev_id)}">
<div class="row">
  <div>
    <label for="ctrl_win_start">Начало окна регулирования</label>
    <input id="ctrl_win_start" type="time" name="win_start" value="{html.escape(win_start)}">
  </div>
  <div>
    <label for="ctrl_win_end">Конец окна регулирования</label>
    <input id="ctrl_win_end" type="time" name="win_end" value="{html.escape(win_end)}">
  </div>
</div>
<div class="meta">Пустые поля = круглосуточно 24/7; поддерживается ночное окно (например, 21:00 – 10:00).</div>
<div class="row">
  <div>
    <label for="ctrl_season">Сезонный режим</label>
    <select id="ctrl_season" name="season_mode">
      <option value="winter" {'selected' if season != 'summer' else ''}>Зима (обогрев)</option>
      <option value="summer" {'selected' if season == 'summer' else ''}>Лето (охлаждение)</option>
    </select>
  </div>
  <div>
    <label for="ctrl_target_p">Целевая температура (°C)</label>
    <input id="ctrl_target_p" type="number" name="target_temp_c" min="16" max="30" step="0.5" value="{target_t}">
  </div>
</div>
<div class="row">
  <div>
    <label for="ctrl_off_w">Калибровка Зима (°C)</label>
    <input id="ctrl_off_w" type="number" name="offset_winter" min="-10" max="10" step="0.1" value="{off_winter}">
  </div>
  <div>
    <label for="ctrl_off_s">Калибровка Лето (°C)</label>
    <input id="ctrl_off_s" type="number" name="offset_summer" min="-10" max="10" step="0.1" value="{off_summer}">
  </div>
</div>
<div>
  <label for="ctrl_hyst">Гистерезис (°C)</label>
  <input id="ctrl_hyst" type="number" name="hysteresis_c" min="0.1" max="5" step="0.1" value="{hyst}">
</div>
<details class="adv-box">
  <summary>Advanced: предиктор, циклы и плато</summary>
  <div class="adv-body">
  <div class="adv-sec">OLS-предиктор</div>
  <input type="hidden" name="predictive_enabled_present" value="1">
  <div class="chk-row">
    <input id="adv_pred" type="checkbox" name="predictive_enabled" value="1" {'checked' if pred_on else ''}>
    <label for="adv_pred">predictive_enabled — упреждающее выключение по тренду dT/dt</label>
  </div>
  <div class="adv-hint">Заблаговременный OFF по линейной регрессии, чтобы гасить тепловую инерцию комнаты до перелёта.</div>
  <div class="row">
    <div>
      <label for="adv_la">look_ahead_minutes (мин)</label>
      <input id="adv_la" type="number" name="look_ahead_minutes" min="0" max="60" step="1" value="{look_ahead_m}">
      <div class="adv-hint">Горизонт прогноза температуры вперёд (при быстром нагреве лучше 3–5 мин).</div>
    </div>
    <div>
      <label for="adv_ols_w">ols_window_minutes (мин)</label>
      <input id="adv_ols_w" type="number" name="ols_window_minutes" min="10" max="180" step="5" value="{ols_win_m}">
      <div class="adv-hint">Глубина выборки телеметрии для расчёта скорости dT/dt.</div>
    </div>
  </div>
  <div class="row">
    <div>
      <label for="adv_r2">min_r2</label>
      <input id="adv_r2" type="number" name="min_r2" min="0.1" max="0.99" step="0.05" value="{min_r2_v}">
      <div class="adv-hint">Мин. достоверность тренда (R²) для принятия прогноза OLS.</div>
    </div>
    <div>
      <label for="adv_slope">min_slope_c_h (°C/ч)</label>
      <input id="adv_slope" type="number" name="min_slope_c_h" min="0.05" max="5" step="0.05" value="{min_slope_v}">
      <div class="adv-hint">Мин. скорость изменения T для учёта прогноза.</div>
    </div>
  </div>
  <div class="row">
    <div>
      <label for="adv_mpts">min_points</label>
      <input id="adv_mpts" type="number" name="min_points" min="3" max="30" step="1" value="{min_pts_v}">
      <div class="adv-hint">Мин. число валидных замеров в окне OLS.</div>
    </div>
    <div>
      <label for="adv_spts">smooth_points</label>
      <input id="adv_spts" type="number" name="smooth_points" min="1" max="10" step="1" value="{smooth_pts_v}">
      <div class="adv-hint">Число последних замеров для сглаживания шума датчика.</div>
    </div>
  </div>
  <div class="adv-sec">Удержание и циклы</div>
  <div class="row">
    <div>
      <label for="adv_hold">min_hold_minutes (мин)</label>
      <input id="adv_hold" type="number" name="min_hold_minutes" min="5" max="120" step="1" value="{min_hold_m}">
      <div class="adv-hint">Базовое защитное удержание компрессора и длительность паузы HOLD_OFF.</div>
    </div>
    <div>
      <label for="adv_start">startup_delay_minutes (мин)</label>
      <input id="adv_start" type="number" name="startup_delay_minutes" min="0" max="60" step="1" value="{startup_delay_m}">
      <div class="adv-hint">Добавка на разгон при ON (итого HOLD_ON = min_hold + startup_delay).</div>
    </div>
  </div>
  <div class="row">
    <div>
      <label for="adv_maxon">max_on_minutes (мин)</label>
      <input id="adv_maxon" type="number" name="max_on_minutes" min="0" max="360" step="5" value="{max_on_m}">
      <div class="adv-hint">Макс. непрерывная работа ON в коридоре до паузы (0 — выкл.).</div>
    </div>
    <div>
      <label for="adv_maxoff">max_off_minutes (мин)</label>
      <input id="adv_maxoff" type="number" name="max_off_minutes" min="0" max="360" step="5" value="{max_off_m}">
      <div class="adv-hint">Макс. простой OFF внутри окна до профилактического ON (0 — выкл.).</div>
    </div>
  </div>
  <div>
    <label for="adv_over">overshoot_margin_c (°C)</label>
    <input id="adv_over" type="number" name="overshoot_margin_c" min="0.2" max="5" step="0.1" value="{overshoot_m}">
    <div class="adv-hint">Запас сверх коридора для аварийного отключения (cut-off).</div>
  </div>
  <div class="adv-sec">Тепловое плато и контроль команд</div>
  <div class="row">
    <div>
      <label for="adv_pchk">plateau_check_minutes (мин)</label>
      <input id="adv_pchk" type="number" name="plateau_check_minutes" min="0" max="180" step="5" value="{plateau_chk_m}">
      <div class="adv-hint">Мин. время работы ON до проверки теплового плато (0 — выкл.).</div>
    </div>
    <div>
      <label for="adv_pslp">plateau_slope_c_h (°C/ч)</label>
      <input id="adv_pslp" type="number" name="plateau_slope_c_h" min="0.01" max="1" step="0.01" value="{plateau_slope_v}">
      <div class="adv-hint">Порог скорости, ниже которого фиксируется выход на плато.</div>
    </div>
  </div>
  <div class="row">
    <div>
      <label for="adv_prest">plateau_rest_minutes (мин)</label>
      <input id="adv_prest" type="number" name="plateau_rest_minutes" min="5" max="120" step="5" value="{plateau_rest_m}">
      <div class="adv-hint">Принудительная пауза отдыха после фиксации плато.</div>
    </div>
    <div>
      <label for="adv_grad">gradient_check_min_delta_c (°C)</label>
      <input id="adv_grad" type="number" name="gradient_check_min_delta_c" min="0.05" max="1" step="0.05" value="{grad_delta_v}">
      <div class="adv-hint">Мин. сдвиг T за hold для подтверждения реакции на ИК-команду.</div>
    </div>
  </div>
  <div>
    <label for="adv_retry">max_retry_count</label>
    <input id="adv_retry" type="number" name="max_retry_count" min="0" max="10" step="1" value="{max_retry_v}">
    <div class="adv-hint">Лимит повторов ИК-команды при отсутствии реакции.</div>
  </div>
  </div>
</details>
<button type="submit">Сохранить параметры контура</button>
</form>
</div>"""

    return selector_html + apply_html + params_html + save_html


def _render_device_params_tables(
    devices: list[dict[str, Any]],
    rules_by_id: dict[str, dict[str, Any]],
    ctrl_by_id: dict[str, dict[str, Any]],
    active_tz: ZoneInfo,
    req_dev_id: str = "",
) -> str:
    ordered, dev, dev_id = _select_active_device(devices, req_dev_id)
    if not dev:
        return _render_no_devices_notice()

    selector_html = _render_device_selector_form("params", ordered, dev_id)
    dev_name = str(dev.get("device_name") or dev_id or "Кондиционер").strip()
    rule = rules_by_id.get(dev_id) or {}
    ctrl = ctrl_by_id.get(dev_id) or {}

    win_start = normalize_hhmm(rule.get("window_start"))
    win_end = normalize_hhmm(rule.get("window_end"))
    win_str = f"{win_start} – {win_end}" if (win_start and win_end) else "24/7"
    min_hold = int(rule.get("min_hold_minutes") or 15)
    startup_delay = int(rule.get("startup_delay_minutes") if rule.get("startup_delay_minutes") is not None else 5)
    max_on = int(rule.get("max_on_minutes") or 0)
    max_off = int(rule.get("max_off_minutes") or 0)
    plateau_chk = int(rule.get("plateau_check_minutes") or 0)

    rows: list[tuple[str, str, str, bool]] = [
        ("Профиль устройства (ic_devices)", "", "", True),
        ("season_mode", str(dev.get("season_mode") or "winter"), "Сезонный режим: winter (обогрев) или summer (охлаждение)", False),
        ("target_temp_c", _fmt_num(dev.get("target_temp_c"), " °C", digits=1), "Целевая температура из Алисы (центр комфортного коридора)", False),
        ("assumed_is_on", _fmt_bool(dev.get("assumed_is_on", False)), "Расчётное состояние питания кондиционера (true — включён)", False),
        ("vacation_mode", _fmt_bool(dev.get("vacation_mode", False)), "Режим «Отпуск» (блокировка автоматики и принудительный OFF)", False),
        ("temperature_c / humidity_pct", f"{_fmt_num(dev.get('temperature_c'), ' °C', digits=1)} / {_fmt_num(dev.get('humidity_pct'), '%', digits=0)}", "Последние сырые показания датчика хаба", False),
        ("Правила контура (ic_regulation_rules)", "", "", True),
        ("profile_id", str(rule.get("profile_id") or "—"), "Идентификатор привязанного профиля комнаты", False),
        ("auto_enabled", _fmt_bool(rule.get("auto_enabled", True)), "Включено ли автоматическое регулирование в окне", False),
        ("window_start / window_end", win_str, "Локальное окно разрешённой работы (пустые поля = 24/7)", False),
        ("hysteresis_c", _fmt_num(rule.get("hysteresis_c", 1.0), " °C", digits=2), "Полуширина комфортного коридора (± от целевой температуры)", False),
        ("overshoot_margin_c", _fmt_num(rule.get("overshoot_margin_c", 2.0), " °C", digits=2), "Запас сверх коридора для аварийного отключения (cut-off)", False),
        ("temp_offset_winter_c", _fmt_num(rule.get("temp_offset_winter_c", 0.0), " °C", signed=True, digits=1), "Зимняя калибровка датчика к эталону (T_контура = T_датчика + поправка)", False),
        ("temp_offset_summer_c", _fmt_num(rule.get("temp_offset_summer_c", 0.0), " °C", signed=True, digits=1), "Летняя калибровка датчика к эталону (T_контура = T_датчика + поправка)", False),
        ("Удержание и циклы", "", "", True),
        ("min_hold_minutes", f"{min_hold} мин", "Базовое защитное удержание компрессора (длительность паузы HOLD_OFF)", False),
        ("startup_delay_minutes", f"{startup_delay} мин", f"Добавка на разгон при ON (итого ON: {min_hold + startup_delay} мин)", False),
        ("max_on_minutes", f"{max_on} мин" if max_on > 0 else "0 (выкл.)", "Макс. непрерывная работа ON в коридоре до паузы", False),
        ("max_off_minutes", f"{max_off} мин" if max_off > 0 else "0 (выкл.)", "Макс. простой OFF внутри окна до профилактического ON", False),
        ("plateau_check_minutes", f"{plateau_chk} мин" if plateau_chk > 0 else "0 (выкл.)", "Мин. время работы ON до проверки теплового плато (0 — выкл.)", False),
        ("plateau_slope_c_h", _fmt_num(rule.get("plateau_slope_c_h", 0.08), " °C/ч", digits=2), "Порог скорости, ниже которого фиксируется плато", False),
        ("plateau_rest_minutes", _fmt_num(rule.get("plateau_rest_minutes", 30), " мин", digits=0), "Принудительная пауза после фиксации плато", False),
        ("OLS-предиктор", "", "", True),
        ("predictive_enabled", _fmt_bool(rule.get("predictive_enabled", True)), "Упреждающее выключение по линейной регрессии dT/dt", False),
        ("ols_window_minutes", _fmt_num(rule.get("ols_window_minutes", 30), " мин", digits=0), "Окно истории из ic_telemetry_points для тренда", False),
        ("look_ahead_minutes", _fmt_num(rule.get("look_ahead_minutes", 15), " мин", digits=0), "Горизонт прогноза температуры вперёд", False),
        ("min_r2", _fmt_num(rule.get("min_r2", 0.6), "", digits=2), "Мин. достоверность тренда (R²) для предиктора", False),
        ("min_slope_c_h", _fmt_num(rule.get("min_slope_c_h", 0.2), " °C/ч", digits=2), "Мин. скорость изменения T для учёта прогноза", False),
        ("min_points / smooth_points", f"{_fmt_num(rule.get('min_points', 5), digits=0)} / {_fmt_num(rule.get('smooth_points', 3), digits=0)}", "Мин. точек в окне / окно сглаживания", False),
        ("Контроль команд", "", "", True),
        ("gradient_check_min_delta_c", _fmt_num(rule.get("gradient_check_min_delta_c", 0.1), " °C", digits=2), "Мин. сдвиг T за hold для подтверждения реакции", False),
        ("max_retry_count", _fmt_num(rule.get("max_retry_count", 3), "", digits=0), "Лимит повторов при отсутствии реакции", False),
        ("Текущее состояние (ic_control_state)", "", "", True),
        ("fsm_state", str(ctrl.get("fsm_state") or "—"), "Текущее состояние конечного автомата", False),
        ("hold_until", _fmt_local_ts(ctrl.get("hold_until"), active_tz), "Время окончания активного удержания (hold)", False),
        ("last_slope_c_h", _fmt_num(ctrl.get("last_slope_c_h"), " °C/ч", signed=True, digits=2), "Последняя оценённая скорость изменения T", False),
        ("last_predicted_temp_c", _fmt_num(ctrl.get("last_predicted_temp_c"), " °C", digits=2), "Последняя прогнозная T на горизонте", False),
        ("last_reason", str(ctrl.get("last_reason") or "—"), "Причина последнего перехода или решения", False),
    ]

    tr_html = [
        f'<tr class="sec"><td colspan="3">{html.escape(v)}</td></tr>'
        if is_sec
        else f'<tr><td><code>{html.escape(v)}</code></td><td class="val">{html.escape(val_s)}</td><td class="desc">{html.escape(desc)}</td></tr>'
        for v, val_s, desc, is_sec in rows
    ]
    return (
        selector_html
        + f'<h2>{html.escape(dev_name)} (<code>{html.escape(dev_id)}</code>)</h2>'
        '<div class="tbl-wrap"><table class="ptbl">'
        '<thead><tr><th>Переменная</th><th>Значение</th><th>Описание</th></tr></thead>'
        f'<tbody>{"".join(tr_html)}</tbody></table></div>'
    )


def _parse_hhmm_tuple(hhmm: str) -> tuple[int, int] | None:
    return parse_hhmm_tuple(normalize_hhmm(hhmm))


def _telemetry_dt_to_interval_date(local_dt: datetime, win_start: str, win_end: str) -> date:
    st = _parse_hhmm_tuple(win_start)
    en = _parse_hhmm_tuple(win_end)
    if st and en and st > en and local_dt.time() >= dt_time(st[0], st[1]):
        return local_dt.date() + timedelta(days=1)
    return local_dt.date()


def _interval_bounds_for_date(
    target_date: date,
    win_start: str,
    win_end: str,
    active_tz: ZoneInfo,
) -> tuple[datetime, datetime, str]:
    st = _parse_hhmm_tuple(win_start)
    en = _parse_hhmm_tuple(win_end)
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
    active_tz: ZoneInfo,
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

    items: list[dict[str, Any]] = []
    cur_d = max_d
    while cur_d >= min_d and len(items) < max(1, int(max_items)):
        win_s, win_e, label = _interval_bounds_for_date(cur_d, win_start, win_end, active_tz)
        items.append({
            "key": cur_d.isoformat(),
            "label": label,
            "win_start": win_s,
            "win_end": win_e,
            "plot_start": win_s - timedelta(hours=1),
            "plot_end": win_e + timedelta(hours=1),
        })
        cur_d -= timedelta(days=1)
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
) -> tuple[str, float, float, float, float]:
    pw, ph = w - ml - mr, h - mt - mb
    temps = [p[1] for p in local_pts] + [low_thr, high_thr]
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
    active_tz: ZoneInfo,
    low_thr: float,
    high_thr: float,
    win_start_local: datetime | None = None,
    win_end_local: datetime | None = None,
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

    if not local_pts:
        empty_svg = (
            f'<svg viewBox="0 0 {int(w)} {int(h)}" width="100%" style="display:block;max-height:220px">'
            f'<rect x="0" y="0" width="{int(w)}" height="{int(h)}" fill="#fff"/>'
            f'<text x="{w / 2:.1f}" y="{h / 2:.1f}" text-anchor="middle" font-size="13" fill="#57606a">'
            'Нет точек телеметрии за выбранный интервал</text></svg>'
        )
        return empty_svg, {"min_max": "—", "in_corridor": "—", "on_pct": "—", "count": "0"}

    axes_svg, y_min, y_max, t0, span_s = _build_history_svg_axes(
        local_pts, low_thr, high_thr, start_local, end_local, win_start_local, win_end_local, w, h, ml, mr, mt, mb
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

    poly_pts = " ".join(f"{_x(dt_v):.1f},{_y(tv):.1f}" for dt_v, tv, _ in local_pts)
    dots = "".join(
        f'<circle cx="{_x(dt_v):.1f}" cy="{_y(tv):.1f}" r="2.1" fill="{"#cf222e" if is_on else "#0969da"}"/>'
        for dt_v, tv, is_on in local_pts
    )
    svg = (
        f'<svg viewBox="0 0 {int(w)} {int(h)}" width="100%" style="display:block;height:auto">'
        + "".join(on_bands)
        + axes_svg
        + f'<polyline fill="none" stroke="#1f6feb" stroke-width="2" points="{poly_pts}"/>'
        + dots
        + "</svg>"
    )

    t_vals = [p[1] for p in local_pts]
    in_corr = sum(1 for v in t_vals if low_thr <= v <= high_thr)
    on_cnt = sum(1 for _, _, on_f in local_pts if on_f)
    stats = {
        "min_max": f"{min(t_vals):.1f} / {max(t_vals):.1f} °C",
        "in_corridor": f"{round(100.0 * in_corr / len(local_pts))}%",
        "on_pct": f"{round(100.0 * on_cnt / len(local_pts))}%",
        "count": str(len(local_pts)),
    }
    return svg, stats


def _render_history_tab(
    user_id: str,
    devices: list[dict[str, Any]],
    rules_by_id: dict[str, dict[str, Any]],
    q_params: dict[str, str],
    active_tz: ZoneInfo,
    load_bounds_fn: Callable[..., tuple[datetime | None, datetime | None]],
    load_range_fn: Callable[..., list[dict[str, Any]]],
    preloaded_bounds: tuple[datetime | None, datetime | None] | None = None,
) -> str:
    ordered, dev, dev_id = _select_active_device(devices, str(q_params.get("device_id") or ""))
    if not dev:
        return _render_no_devices_notice()

    rule = rules_by_id.get(dev_id) or {}
    win_start = normalize_hhmm(rule.get("window_start"))
    win_end = normalize_hhmm(rule.get("window_end"))
    hyst = max(0.0, float(rule.get("hysteresis_c") if rule.get("hysteresis_c") is not None else 1.0))
    target_t = _parse_target_temp(dev.get("target_temp_c"), 24.0)
    low_thr, high_thr = round(target_t - hyst, 2), round(target_t + hyst, 2)

    min_ts, max_ts = preloaded_bounds if preloaded_bounds is not None else load_bounds_fn(user_id, dev_id, wait_timeout=1.5)
    intervals = _build_available_intervals(min_ts, max_ts, win_start, win_end, active_tz, max_items=8)
    req_key = str(q_params.get("interval") or "").strip()
    active_iv = next((iv for iv in intervals if iv["key"] == req_key), intervals[0])

    pts = load_range_fn(
        user_id, dev_id,
        active_iv["plot_start"].astimezone(timezone.utc),
        active_iv["plot_end"].astimezone(timezone.utc),
        wait_timeout=1.5,
    )
    svg_html, stats = _render_history_svg(
        pts, active_iv["plot_start"], active_iv["plot_end"], active_tz, low_thr, high_thr,
        win_start_local=active_iv["win_start"], win_end_local=active_iv["win_end"],
    )

    dev_opts = "".join(
        f'<option value="{html.escape(str(d.get("device_id") or "").strip())}" '
        f'{"selected" if str(d.get("device_id") or "").strip() == dev_id else ""}>'
        f'{html.escape(str(d.get("device_name") or d.get("device_id") or "Кондиционер").strip())}</option>'
        for d in ordered
    )
    iv_opts = "".join(
        f'<option value="{html.escape(iv["key"])}" {"selected" if iv["key"] == active_iv["key"] else ""}>{html.escape(iv["label"])}</option>'
        for iv in intervals
    )
    filter_html = (
        '<form method="get" action="/settings" class="hist-box">'
        '<input type="hidden" name="tab" value="history"><div class="row">'
        f'<div><label for="hist_dev" style="margin-top:0">Кондиционер</label><select id="hist_dev" name="device_id" onchange="this.form.submit()">{dev_opts}</select></div>'
        f'<div><label for="hist_iv" style="margin-top:0">Интервал (окно)</label><select id="hist_iv" name="interval" onchange="this.form.submit()">{iv_opts}</select></div>'
        '</div></form>'
    )
    sub_html = (
        f'<div class="hist-sub">Коридор: <code>[{low_thr:.1f}; {high_thr:.1f}] °C</code> | '
        f'Окно графика: <code>{active_iv["plot_start"].strftime("%d.%m %H:%M")} – {active_iv["plot_end"].strftime("%d.%m %H:%M")}</code></div>'
    )
    chart_html = (
        f'<div class="hist-chart-wrap">{svg_html}'
        '<div class="hist-legend">'
        '<span><i class="leg-sw" style="background:#1f6feb"></i>T контура</span>'
        '<span><i class="leg-sw" style="background:#dafbe1;border:1px solid #4ac26b"></i>Коридор</span>'
        '<span><i class="leg-sw" style="background:#ff8182;opacity:0.5"></i>Работа ON</span>'
        '<span><i class="leg-sw" style="background:#0969da"></i>Границы окна</span>'
        '</div></div>'
    )
    stats_html = (
        '<div class="hist-stats">'
        f'<div class="stat-card"><div class="stat-lbl">Мин / Макс T</div><div class="stat-val">{html.escape(stats["min_max"])}</div></div>'
        f'<div class="stat-card"><div class="stat-lbl">В коридоре</div><div class="stat-val">{html.escape(stats["in_corridor"])}</div></div>'
        f'<div class="stat-card"><div class="stat-lbl">Доля ON</div><div class="stat-val">{html.escape(stats["on_pct"])}</div></div>'
        f'<div class="stat-card"><div class="stat-lbl">Точек</div><div class="stat-val">{html.escape(stats["count"])}</div></div>'
        '</div>'
    )
    return filter_html + sub_html + chart_html + stats_html


def _toast_html(kind: str, msg: str) -> str:
    k = "err" if kind == "err" else "ok"
    return (
        '<div class="toast-wrap" role="status" aria-live="polite">'
        f'<div class="toast {k}" data-toast-kind="{k}">'
        f'<span>{html.escape(msg)}</span>'
        '<button type="button" class="toast-close" aria-label="Закрыть">&times;</button>'
        '</div></div>'
    )
# BUILD_END: bld-20261216T0952Z-8e9f0a1b | src/settings_ui.py | add clickable profile diff popover and distinct Advanced accordion styling
