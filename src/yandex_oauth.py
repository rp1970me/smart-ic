# FILE_BUILD: bld-20261214T0735Z-50fe9fa9 | src/yandex_oauth.py
import base64
import hashlib
import hmac
import html
import json
import math
import os
import time
import urllib.parse
from datetime import date, datetime, time as dt_time, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from config import DEFAULT_USER_ID, SECRET_KEY, SUPPORTED_TIMEZONES
from tuya_client import send_ir_ac_power
from storage import (
    append_log,
    default_ic_regulation_rule,
    get_active_tz,
    get_active_tz_name,
    get_secret,
    hash_password,
    load_ic_control_state,
    load_ic_devices,
    load_ic_regulation_rules,
    load_ic_telemetry_bounds,
    load_ic_telemetry_range,
    apply_ic_room_profile,
    compute_next_window_boundary_utc,
    is_rule_matching_profile,
    load_ic_room_profiles,
    save_ic_room_profile,
    normalize_hhmm,
    resolve_effective_window,
    resolve_seasonal_temp_offset,
    set_secret,
    sync_ic_devices,
    upsert_ic_control_state,
    upsert_ic_device,
    upsert_ic_regulation_rule,
)
from tuya_client import list_tuya_ir_hubs_with_acs
from yandex_ui_api import handle_action as uya_handle_action


def _token_key() -> bytes:
    key = get_secret("smart-ic", "token_secret_key", SECRET_KEY)
    return str(key or SECRET_KEY).encode("utf-8")


def _keystream(salt: bytes, length: int) -> bytes:
    key = _token_key()
    out = bytearray()
    counter = 0
    while len(out) < length:
        block = hmac.new(key, salt + counter.to_bytes(4, "big"), hashlib.sha256).digest()
        out.extend(block)
        counter += 1
    return bytes(out[:length])


def pack_token(payload: dict[str, Any]) -> str:
    raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    salt = os.urandom(16)
    stream = _keystream(salt, len(raw))
    cipher = bytes(a ^ b for a, b in zip(raw, stream))
    mac = hmac.new(_token_key(), salt + cipher, hashlib.sha256).digest()[:16]
    return base64.urlsafe_b64encode(salt + mac + cipher).decode("ascii")


def unpack_token(token: str) -> dict[str, Any] | None:
    if not token:
        return None
    try:
        blob = base64.urlsafe_b64decode(token.strip().encode("ascii"))
        if len(blob) < 33:
            return None
        salt, mac, cipher = blob[:16], blob[16:32], blob[32:]
        expected = hmac.new(_token_key(), salt + cipher, hashlib.sha256).digest()[:16]
        if not hmac.compare_digest(mac, expected):
            return None
        raw = bytes(a ^ b for a, b in zip(cipher, _keystream(salt, len(cipher))))
        data = json.loads(raw.decode("utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def parse_request_payload(
    event: dict[str, Any],
    allow_form_qs: bool = False,
) -> tuple[dict[str, Any] | None, bool]:
    body_raw = event.get("body")
    if body_raw is None or body_raw == "":
        return ({}, True) if allow_form_qs else (dict(event), True)
    if isinstance(body_raw, dict):
        return body_raw, True

    if event.get("isBase64Encoded") and isinstance(body_raw, str):
        try:
            body_raw = base64.b64decode(body_raw.encode("ascii")).decode("utf-8", errors="replace")
        except Exception:
            return None, False

    if isinstance(body_raw, str):
        s = body_raw.strip()
        if not s:
            return ({}, True) if allow_form_qs else (dict(event), True)

        if not allow_form_qs or s.startswith("{") or s.startswith("["):
            try:
                parsed = json.loads(s)
                return (parsed if isinstance(parsed, dict) else {}), True
            except Exception:
                return None, False

        try:
            parsed = {
                k: v[0] if len(v) == 1 else v
                for k, v in urllib.parse.parse_qs(s, keep_blank_values=True).items()
            }
            return parsed, True
        except Exception:
            return None, False

    return ({}, True) if allow_form_qs else (dict(event), True)


def _parse_form_or_json(event: dict[str, Any]) -> dict[str, Any]:
    parsed, ok = parse_request_payload(event, allow_form_qs=True)
    return parsed if (ok and isinstance(parsed, dict)) else {}


def _query_params(event: dict[str, Any]) -> dict[str, str]:
    q = dict(event.get("queryStringParameters") or {})
    raw_url = str(event.get("url") or event.get("path") or "")
    if "?" in raw_url:
        for k, v in urllib.parse.parse_qs(raw_url.split("?", 1)[1]).items():
            q.setdefault(k, v[0])
    return {str(k): str(v) for k, v in q.items()}


def _cookies(event: dict[str, Any]) -> dict[str, str]:
    headers = {str(k).lower(): str(v) for k, v in (event.get("headers") or {}).items()}
    raw = headers.get("cookie") or ""
    out: dict[str, str] = {}
    for part in raw.split(";"):
        if "=" in part:
            k, v = part.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def _resolve_user_id(login: str) -> str:
    if DEFAULT_USER_ID:
        return DEFAULT_USER_ID
    h = hashlib.sha256(login.strip().lower().encode("utf-8")).hexdigest()[:16]
    return f"ic-{h}"


def _verify_login(login: str, password: str) -> bool:
    expected_login = get_secret("smart-ic", "oauth_login", "")
    expected_hash = get_secret("smart-ic", "oauth_password_hash", "")
    if not expected_login or not expected_hash:
        return False
    if login.strip().lower() != expected_login.strip().lower():
        return False
    return hmac.compare_digest(hash_password(password), expected_hash)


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
.tabs{{display:flex;gap:8px;margin:12px 0 14px;border-bottom:1px solid #d0d7de;padding-bottom:8px}}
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
.tabs{{flex-wrap:wrap}}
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
</style>
</head>
<body><div class="card"><div id="pwaInstallWrap" class="pwa-bar"><span>Установить smart-ic как приложение</span><button type="button" id="pwaInstallBtn" class="pwa-btn">Установить</button></div><div id="pwaIosHint" class="pwa-bar"><span>Для установки на iPhone: <b>Поделиться</b> &rarr; <b>На экран &laquo;Домой&raquo;</b></span><button type="button" id="pwaIosClose" class="pwa-close" aria-label="Скрыть">&times;</button></div>{body_html}</div>
<script>
if('serviceWorker' in navigator){{navigator.serviceWorker.register('/settings?sw=1',{{scope:'/settings'}}).catch(function(){{}});}}
(function(){{
  var isStandalone=(window.matchMedia&&window.matchMedia('(display-mode: standalone)').matches)||window.navigator.standalone===true;
  if(isStandalone)return;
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
document.querySelectorAll('.toast').forEach(function(t){{
  var closeBtn=t.querySelector('.toast-close');
  function dismiss(){{t.classList.add('hide');setTimeout(function(){{if(t.parentNode)t.parentNode.style.display='none';}},320);}}
  if(closeBtn)closeBtn.addEventListener('click',function(e){{e.stopPropagation();dismiss();}});
  t.addEventListener('click',dismiss);
  if(t.getAttribute('data-toast-kind')==='ok'){{setTimeout(dismiss,3500);}}
}});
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
</script>
</body>
</html>"""
    headers = {"Content-Type": "text/html; charset=utf-8", **(extra_headers or {})}
    return {"statusCode": 200, "headers": headers, "body": page}


def _parse_temp_offset(raw: Any, fallback: float = 0.0) -> float:
    try:
        num = float(raw)
        if math.isfinite(num):
            return min(10.0, max(-10.0, round(num, 1)))
    except (TypeError, ValueError):
        pass
    return fallback


def _parse_target_temp(raw: Any, fallback: float = 24.0) -> float:
    try:
        num = float(raw)
        if math.isfinite(num):
            return min(30.0, max(16.0, round(num * 2.0) / 2.0))
    except (TypeError, ValueError):
        pass
    return fallback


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
            prev = existing_by_id.get(dev_id)
            checked = "checked" if prev is not None else ""
            dev_name = str((prev or {}).get("device_name") or ac.get("device_name") or dev_id)
            season = str((prev or {}).get("season_mode") or "winter").lower()
            target_t = _parse_target_temp((prev or {}).get("target_temp_c"), 24.0)
            sensor_id = str((prev or {}).get("sensor_id") or hub_id)
            brand = str(ac.get("brand_name") or "").strip()
            brand_txt = f" | Бренд: {html.escape(brand)}" if brand else ""
            window_html = _render_window_fields_html(idx, rules_map.get(dev_id)) if (show_window_fields and not binding_only) else ""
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

            ac_blocks.append(f"""<div class="dev">
<label><input type="checkbox" name="use_{idx}" value="1" {checked}> Добавить в Яндекс Дом</label>
<input type="hidden" name="id_{idx}" value="{html.escape(dev_id)}">
<input type="hidden" name="hub_{idx}" value="{html.escape(hub_id)}">
<input type="hidden" name="sensor_{idx}" value="{html.escape(sensor_id)}">
<div class="meta">ID: <code>{html.escape(dev_id)}</code>{brand_txt}</div>
<label>Название в Яндекс Доме</label>
<input type="text" name="name_{idx}" value="{html.escape(dev_name)}">
{mode_html}
{window_html}
</div>""")
            idx += 1

        inner = "".join(ac_blocks) if ac_blocks else '<div class="meta">Кондиционеры (infrared_ac) на этом пульте не найдены.</div>'
        parts.append(f"""<div class="hub">
<h2>Пульт: {html.escape(hub_name)}</h2>
<div class="meta">ID пульта / датчика: <code>{html.escape(hub_id)}</code></div>
{inner}
</div>""")

    orphan_blocks: list[str] = []
    for dev_id, prev in existing_by_id.items():
        if dev_id in seen_ids:
            continue
        dev_name = str(prev.get("device_name") or dev_id)
        hub_id = str(prev.get("ir_hub_id") or "")
        sensor_id = str(prev.get("sensor_id") or hub_id)
        season = str(prev.get("season_mode") or "winter").lower()
        target_t = _parse_target_temp(prev.get("target_temp_c"), 24.0)
        window_html = _render_window_fields_html(idx, rules_map.get(dev_id)) if (show_window_fields and not binding_only) else ""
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
        orphan_blocks.append(f"""<div class="dev">
<label><input type="checkbox" name="use_{idx}" value="1" checked> Сохранить в Яндекс Доме</label>
<input type="hidden" name="id_{idx}" value="{html.escape(dev_id)}">
<input type="hidden" name="hub_{idx}" value="{html.escape(hub_id)}">
<input type="hidden" name="sensor_{idx}" value="{html.escape(sensor_id)}">
<div class="meta">ID: <code>{html.escape(dev_id)}</code> | Пульт: <code>{html.escape(hub_id or '—')}</code></div>
<label>Название в Яндекс Доме</label>
<input type="text" name="name_{idx}" value="{html.escape(dev_name)}">
{mode_html}
{window_html}
</div>""")
        idx += 1

    if orphan_blocks:
        parts.append(f"""<div class="hub">
<h2>Сохранённые в БД (не найдены в текущем ответе Tuya)</h2>
{"".join(orphan_blocks)}
</div>""")

    if not parts:
        parts.append('<p>ИК-пульты категории <code>wnykq</code> в проекте Tuya не найдены.</p>')

    return "".join(parts), idx


def _collect_selected_devices(form: dict[str, Any]) -> list[dict[str, Any]]:
    try:
        count = max(0, int(form.get("count") or 0))
    except (TypeError, ValueError):
        count = 0
    selected: list[dict[str, Any]] = []
    for idx in range(count):
        if str(form.get(f"use_{idx}") or "") != "1":
            continue
        dev_id = str(form.get(f"id_{idx}") or "").strip()
        if not dev_id:
            continue
        hub_id = str(form.get(f"hub_{idx}") or "").strip()
        sensor_id = str(form.get(f"sensor_{idx}") or hub_id).strip()
        dev_name = str(form.get(f"name_{idx}") or f"AC {dev_id[:6]}").strip()
        entry: dict[str, Any] = {
            "device_id": dev_id,
            "device_name": dev_name,
            "ir_hub_id": hub_id,
            "sensor_id": sensor_id,
        }
        if f"season_{idx}" in form:
            season = str(form.get(f"season_{idx}") or "winter").strip().lower()
            entry["season_mode"] = season if season in ("winter", "summer") else "winter"
        if f"target_{idx}" in form:
            entry["target_temp_c"] = _parse_target_temp(form.get(f"target_{idx}"), 24.0)
        if f"win_start_{idx}" in form or f"win_end_{idx}" in form:
            win_start = normalize_hhmm(form.get(f"win_start_{idx}"))
            win_end = normalize_hhmm(form.get(f"win_end_{idx}"))
            if not win_start or not win_end:
                win_start = ""
                win_end = ""
            entry["window_start"] = win_start
            entry["window_end"] = win_end
        if f"offset_winter_{idx}" in form:
            entry["temp_offset_winter_c"] = _parse_temp_offset(form.get(f"offset_winter_{idx}"), 0.0)
        if f"offset_summer_{idx}" in form:
            entry["temp_offset_summer_c"] = _parse_temp_offset(form.get(f"offset_summer_{idx}"), 0.0)
        selected.append(entry)
    return selected


def handle_oauth_authorize(event: dict[str, Any]) -> dict[str, Any]:
    q = _query_params(event)
    redirect_uri = q.get("redirect_uri", "")
    state = q.get("state", "")
    body = f"""<h1>Подключение smart-ic к Яндекс Дому</h1>
<form method="post" action="/oauth/authorize">
<input type="hidden" name="step" value="login">
<input type="hidden" name="redirect_uri" value="{html.escape(redirect_uri)}">
<input type="hidden" name="state" value="{html.escape(state)}">
<label>Логин</label>
<input type="text" name="login" required>
<label>Пароль</label>
<input type="password" name="password" required>
<button type="submit">Найти устройства Tuya</button>
</form>"""
    return _html_page("Авторизация smart-ic", body)


def handle_oauth_authorize_post(event: dict[str, Any]) -> dict[str, Any]:
    form = _parse_form_or_json(event)
    step = str(form.get("step") or "login").strip().lower()
    redirect_uri = str(form.get("redirect_uri") or "")
    state = str(form.get("state") or "")

    if step == "select":
        auth_session = unpack_token(str(form.get("auth_token") or ""))
        if not auth_session or not auth_session.get("user_id"):
            return _html_page("Ошибка сессии", '<div class="err">Сессия авторизации истекла. Вернитесь назад и войдите снова.</div>')
        user_id = str(auth_session["user_id"])
        login = str(auth_session.get("login") or "")
        selected = _collect_selected_devices(form)
        saved_count, deleted_count = sync_ic_devices(user_id, selected, wait_timeout=2.0)
        append_log(
            user_id,
            "oauth_devices_linked",
            {"saved": saved_count, "deleted": deleted_count},
            level="info",
        )
        code = pack_token({"user_id": user_id, "login": login, "ts": int(time.time())})
        if redirect_uri:
            sep = "&" if "?" in redirect_uri else "?"
            loc = f"{redirect_uri}{sep}code={urllib.parse.quote(code)}&state={urllib.parse.quote(state)}"
            return {"statusCode": 302, "headers": {"Location": loc}, "body": ""}
        return _html_page("Готово", f"<h1>Устройства подключены ({saved_count})</h1><p>Код авторизации сформирован.</p>")

    login = str(form.get("login") or form.get("email") or "").strip()
    password = str(form.get("password") or "")
    if not _verify_login(login, password):
        append_log("system", "oauth_login_failed", {"login": login}, level="warn")
        body = f"""<h1>Подключение smart-ic</h1>
<div class="err">Неверный логин или пароль.</div>
<form method="post" action="/oauth/authorize">
<input type="hidden" name="step" value="login">
<input type="hidden" name="redirect_uri" value="{html.escape(redirect_uri)}">
<input type="hidden" name="state" value="{html.escape(state)}">
<label>Логин</label><input type="text" name="login" value="{html.escape(login)}" required>
<label>Пароль</label><input type="password" name="password" required>
<button type="submit">Повторить</button>
</form>"""
        return _html_page("Ошибка входа smart-ic", body)

    user_id = _resolve_user_id(login)
    append_log(user_id, "oauth_authorize_ok", {"login": login}, level="info")
    auth_token = pack_token({"user_id": user_id, "login": login, "ts": int(time.time())})

    hubs = list_tuya_ir_hubs_with_acs(user_id=user_id)
    existing = load_ic_devices(user_id, wait_timeout=1.5)
    blocks_html, total_count = _render_device_selection_blocks(hubs, existing)

    body = f"""<h1>Выбор кондиционеров для Яндекс Дома</h1>
<form method="post" action="/oauth/authorize">
<input type="hidden" name="step" value="select">
<input type="hidden" name="redirect_uri" value="{html.escape(redirect_uri)}">
<input type="hidden" name="state" value="{html.escape(state)}">
<input type="hidden" name="auth_token" value="{html.escape(auth_token)}">
<input type="hidden" name="count" value="{total_count}">
{blocks_html}
<button type="submit">Подключить к Яндекс Дому</button>
</form>"""
    return _html_page("Выбор устройств smart-ic", body)


def handle_oauth_token(event: dict[str, Any]) -> dict[str, Any]:
    form = _parse_form_or_json(event)
    raw_code = str(form.get("code") or form.get("refresh_token") or "")
    session = unpack_token(raw_code)
    if not session or not session.get("user_id"):
        return {
            "statusCode": 400,
            "headers": {"Content-Type": "application/json"},
            "body": json.dumps({"error": "invalid_grant"}),
        }
    user_id = str(session["user_id"])
    access_token = pack_token({"user_id": user_id, "ts": int(time.time())})
    append_log(user_id, "oauth_token_issued", {}, level="debug")
    resp = {
        "access_token": access_token,
        "token_type": "bearer",
        "expires_in": 31536000,
        "refresh_token": access_token,
    }
    return {
        "statusCode": 200,
        "headers": {"Content-Type": "application/json"},
        "body": json.dumps(resp),
    }


def _render_timezone_select(active_tz_name: str) -> str:
    options_list = list(SUPPORTED_TIMEZONES)
    if active_tz_name and active_tz_name not in options_list:
        options_list.insert(0, active_tz_name)
    opts_html = []
    for tz_item in options_list:
        sel = "selected" if tz_item == active_tz_name else ""
        opts_html.append(f'<option value="{html.escape(tz_item)}" {sel}>{html.escape(tz_item)}</option>')
    return "".join(opts_html)



def _fmt_num(val: Any, suffix: str = "", signed: bool = False, digits: int = 2) -> str:
    if val is None or isinstance(val, bool):
        return "—"
    try:
        num = float(val)
    except Exception:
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


def _fmt_local_ts(ts_iso: Any, tz: ZoneInfo) -> str:
    s = str(ts_iso or "").strip()
    if not s:
        return "—"
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            return s
        return dt.astimezone(tz).strftime("%Y-%m-%d %H:%M:%S %Z")
    except Exception:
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
    opts = []
    for d in ordered:
        did = str(d.get("device_id") or "").strip()
        dname = str(d.get("device_name") or did or "Устройство").strip()
        sel = "selected" if did == selected_dev_id else ""
        opts.append(f'<option value="{html.escape(did)}" {sel}>{html.escape(dname)}</option>')
    return f"""<form method="get" action="/settings" class="hist-box">
<input type="hidden" name="tab" value="{html.escape(tab_name)}">
<label for="sel_dev_{html.escape(tab_name)}" style="margin-top:0">{html.escape(label_text)}</label>
<select id="sel_dev_{html.escape(tab_name)}" name="device_id" onchange="this.form.submit()">{"".join(opts)}</select>
<noscript><button type="submit" style="margin-top:8px">Выбрать</button></noscript>
</form>"""


def _render_no_devices_notice() -> str:
    return (
        '<div class="hub">'
        '<p class="meta" style="margin:0 0 8px">Устройства ещё не привязаны. Сначала выполните привязку пары «кондиционер–датчик».</p>'
        '<a class="tab" href="/settings">Перейти в Настройки</a>'
        '</div>'
    )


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
    rule = rules_by_id.get(dev_id) or default_ic_regulation_rule(str(dev.get("user_id") or ""), dev_id, str(dev.get("device_name") or dev_id))
    ctrl = ctrl_by_id.get(dev_id) or {}

    is_on = bool(dev.get("assumed_is_on", False))
    vacation_mode = bool(dev.get("vacation_mode", False))
    auto_enabled = bool(rule.get("auto_enabled", True))
    season = str(dev.get("season_mode") or "winter").strip().lower()
    target_t = _parse_target_temp(dev.get("target_temp_c"), 24.0)
    win_start = normalize_hhmm(rule.get("window_start"))
    win_end = normalize_hhmm(rule.get("window_end"))
    off_winter = _parse_temp_offset(rule.get("temp_offset_winter_c"), 0.0)
    off_summer = _parse_temp_offset(rule.get("temp_offset_summer_c"), 0.0)
    try:
        hyst = round(float(rule.get("hysteresis_c") if rule.get("hysteresis_c") is not None else 1.0), 2)
        if not math.isfinite(hyst) or hyst <= 0:
            hyst = 1.0
    except Exception:
        hyst = 1.0

    raw_t = _fmt_num(dev.get("temperature_c"), " °C", digits=1)
    raw_h = _fmt_num(dev.get("humidity_pct"), "%", digits=0)
    fsm_state = str(ctrl.get("fsm_state") or "—")

    now_utc = datetime.now(timezone.utc)
    now_local = now_utc.astimezone(get_active_tz())
    win_info = resolve_effective_window(now_local, win_start, win_end, ctrl, now_utc=now_utc)
    eff_in_window = bool(win_info.get("in_window"))
    has_window = bool(win_info.get("has_window"))
    ov_mode = str(win_info.get("override_mode") or "")
    ov_until_iso = win_info.get("override_until")
    ov_badge = ""
    if win_info.get("override_active") and ov_until_iso:
        try:
            ov_local = datetime.fromisoformat(str(ov_until_iso).replace("Z", "+00:00")).astimezone(get_active_tz())
            ov_hhmm = ov_local.strftime("%H:%M")
        except Exception:
            ov_hhmm = str(ov_until_iso)
        if ov_mode == "force_in":
            ov_badge = f' <span class="badge on">Досрочный старт до {html.escape(ov_hhmm)}</span>'
        elif ov_mode == "force_out":
            ov_badge = f' <span class="badge vac">Досрочный стоп до {html.escape(ov_hhmm)}</span>'

    on_badge = '<span class="badge on">ВКЛ</span>' if is_on else '<span class="badge">ВЫКЛ</span>'
    auto_badge = '<span class="badge on">Авто: ВКЛ</span>' if auto_enabled else '<span class="badge vac">Пауза</span>'
    vac_badge = '<span class="badge vac">Отпуск: ВКЛ</span>' if vacation_mode else '<span class="badge">Отпуск: ВЫКЛ</span>'

    status_html = (
        f'<div class="hub">'
        f'<div style="display:flex;flex-wrap:wrap;gap:6px;margin-bottom:6px">{on_badge} {auto_badge} {vac_badge}{ov_badge}</div>'
        f'<div class="meta">Датчик: <code>{html.escape(raw_t)} / {html.escape(raw_h)}</code> | FSM: <code>{html.escape(fsm_state)}</code></div>'
        f'</div>'
    )

    is_paused = not auto_enabled
    cmd_html = f"""<div class="hub">
<h2 style="margin-top:0">Оперативные команды (УДЯ)</h2>
<form method="post" action="/settings?tab=control&device_id={urllib.parse.quote(dev_id)}">
<input type="hidden" name="action" value="control_cmd">
<input type="hidden" name="device_id" value="{html.escape(dev_id)}">
<div class="btn-grid">
  <button type="submit" name="power_cmd" value="on" class="btn-neutral{' is-active' if is_on else ''}">Включить</button>
  <button type="submit" name="power_cmd" value="off" class="btn-neutral{' is-active' if not is_on else ''}">Выключить</button>
</div>
</form>
<form method="post" action="/settings?tab=control&device_id={urllib.parse.quote(dev_id)}" style="margin-top:10px" data-dirty-guard="1">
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
    if has_window:
        if eff_in_window:
            cycle_btn_html = '<button type="submit" name="mode_cmd" value="cycle_stop" class="btn-neutral" style="margin-top:8px">Завершить цикл сейчас</button>'
        else:
            cycle_btn_html = '<button type="submit" name="mode_cmd" value="cycle_start" class="btn-neutral" style="margin-top:8px">Начать цикл сейчас</button>'

    modes_html = f"""<div class="hub">
<h2 style="margin-top:0">Режимы автоматики</h2>
<form method="post" action="/settings?tab=control&device_id={urllib.parse.quote(dev_id)}">
<input type="hidden" name="action" value="control_modes">
<input type="hidden" name="device_id" value="{html.escape(dev_id)}">
<div class="btn-grid">
  <button type="submit" name="mode_cmd" value="{'resume' if is_paused else 'pause'}" class="btn-neutral{' is-active' if is_paused else ''}">Пауза авто (Pause)</button>
  <button type="submit" name="mode_cmd" value="{'vac_off' if vacation_mode else 'vac_on'}" class="btn-neutral{' is-active' if vacation_mode else ''}">Отпуск (Vacation)</button>
</div>
{cycle_btn_html}
</form>
</div>"""

    return selector_html + status_html + cmd_html + modes_html


def _render_profiles_tab(
    devices: list[dict[str, Any]],
    rules_by_id: dict[str, dict[str, Any]],
    user_id: str,
    req_dev_id: str,
    active_tz: ZoneInfo,
) -> str:
    ordered, dev, dev_id = _select_active_device(devices, req_dev_id)
    if not dev:
        return _render_no_devices_notice()

    selector_html = _render_device_selector_form("profiles", ordered, dev_id)
    rule = rules_by_id.get(dev_id) or default_ic_regulation_rule(user_id, dev_id, str(dev.get("device_name") or dev_id))
    cur_profile_id = str(rule.get("profile_id") or "").strip()
    profiles = load_ic_room_profiles(user_id, wait_timeout=1.5)
    dev_q = urllib.parse.quote(dev_id)

    if profiles:
        matched_prof = next((p for p in profiles if str(p.get("profile_id") or "") == cur_profile_id), None)
        is_modified = bool(matched_prof and not is_rule_matching_profile(dev, rule, matched_prof))
        opts_list = [f'<option value="" {"selected" if not matched_prof else ""}>— Не выбран —</option>']
        prof_meta: dict[str, dict[str, str]] = {
            "": {"desc": "", "season": "—", "created": "—"},
        }
        for p in profiles:
            pid = str(p.get("profile_id") or "")
            pname = str(p.get("profile_name") or pid)
            sel = "selected" if matched_prof and pid == cur_profile_id else ""
            opts_list.append(f'<option value="{html.escape(pid)}" {sel}>{html.escape(pname)}</option>')
            p_season = str(p.get("season_mode") or "winter").strip().lower()
            s_lbl = "Лето (охлаждение)" if p_season == "summer" else "Зима (обогрев)"
            c_lbl = _fmt_local_ts(p.get("created_at") or p.get("updated_at"), active_tz)
            prof_meta[pid] = {
                "desc": str(p.get("description") or ""),
                "season": s_lbl,
                "created": c_lbl,
            }
        opts_html = "".join(opts_list)
        active_pid = cur_profile_id if matched_prof else ""
        first_info = prof_meta.get(active_pid, {"desc": "", "season": "—", "created": "—"})
        meta_json = html.escape(json.dumps(prof_meta, ensure_ascii=False))
        diff_badge = (
            '<div style="margin-top:6px"><span class="badge vac">Настройки изменены вручную</span></div>'
            if is_modified
            else ""
        )
        apply_disabled = "disabled" if not matched_prof else ""
        apply_html = f"""<div class="hub">
<h2 style="margin-top:0">Применить профиль комнаты</h2>
<form method="post" action="/settings?tab=profiles&device_id={dev_q}">
<input type="hidden" name="action" value="control_apply_profile">
<input type="hidden" name="device_id" value="{html.escape(dev_id)}">
<label for="ctrl_room_profile">Выберите профиль из БД</label>
<select id="ctrl_room_profile" name="profile_id" data-profiles="{meta_json}" onchange="var m=JSON.parse(this.getAttribute('data-profiles')||'{{}}');var x=m[this.value]||{{}};var d=document.getElementById('ctrl_profile_desc');if(d)d.textContent=x.desc||'';var s=document.getElementById('ctrl_profile_season');if(s)s.textContent=x.season||'—';var c=document.getElementById('ctrl_profile_created');if(c)c.textContent=x.created||'—';var b=document.getElementById('ctrl_profile_apply_btn');if(b)b.disabled=!this.value;">
{opts_html}
</select>
{diff_badge}
<div class="meta" style="margin-top:8px">Сезонный режим: <strong id="ctrl_profile_season">{html.escape(first_info["season"])}</strong> | Создан: <strong id="ctrl_profile_created">{html.escape(first_info["created"])}</strong></div>
<div id="ctrl_profile_desc" class="meta" style="margin-top:4px">{html.escape(first_info["desc"])}</div>
<button id="ctrl_profile_apply_btn" type="submit" class="btn-neutral" style="margin-top:8px" {apply_disabled}>Применить профиль</button>
</form>
</div>"""
    else:
        apply_html = '<div class="hub"><h2 style="margin-top:0">Применить профиль комнаты</h2><div class="meta">Сохранённых профилей в БД пока нет.</div></div>'

    cur_season = "Лето (охлаждение)" if str(dev.get("season_mode") or "winter").strip().lower() == "summer" else "Зима (обогрев)"
    cur_target = _parse_target_temp(dev.get("target_temp_c"), 24.0)
    save_html = f"""<div class="hub">
<h2 style="margin-top:0">Сохранить текущие настройки как профиль</h2>
<div class="meta">Будут сохранены все текущие правила контура выбранного устройства, целевая температура (<code>{cur_target} °C</code>) и сезонный режим (<code>{html.escape(cur_season)}</code>).</div>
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

    season = str(dev.get("season_mode") or "winter").strip().lower()
    target_t = _parse_target_temp(dev.get("target_temp_c"), 24.0)
    win_start = normalize_hhmm(rule.get("window_start"))
    win_end = normalize_hhmm(rule.get("window_end"))
    off_winter = _parse_temp_offset(rule.get("temp_offset_winter_c"), 0.0)
    off_summer = _parse_temp_offset(rule.get("temp_offset_summer_c"), 0.0)
    try:
        hyst = round(float(rule.get("hysteresis_c") if rule.get("hysteresis_c") is not None else 1.0), 2)
        if not math.isfinite(hyst) or hyst <= 0:
            hyst = 1.0
    except Exception:
        hyst = 1.0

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
    dev_name = str(dev.get("device_name") or dev_id or "Устройство").strip()
    rule = rules_by_id.get(dev_id) or {}
    ctrl = ctrl_by_id.get(dev_id) or {}

    win_start = normalize_hhmm(rule.get("window_start"))
    win_end = normalize_hhmm(rule.get("window_end"))
    win_str = f"{win_start} – {win_end}" if (win_start and win_end) else "24/7"

    raw_t = _fmt_num(dev.get("temperature_c"), " °C", digits=1)
    raw_h = _fmt_num(dev.get("humidity_pct"), "%", digits=0)
    sensor_str = f"{raw_t} / {raw_h}"

    startup_min = rule.get("startup_delay_minutes", 0)
    min_hold = rule.get("min_hold_minutes", 15)
    try:
        hold_on_total = int(min_hold or 15) + max(0, int(startup_min or 0))
    except Exception:
        hold_on_total = 15

    rows: list[tuple[str, str, str, bool]] = [
        ("Профиль устройства (ic_devices)", "", "", True),
        ("season_mode", str(dev.get("season_mode") or "winter"), "Сезонный режим (winter / summer)", False),
        ("target_temp_c", _fmt_num(dev.get("target_temp_c"), " °C", digits=1), "Целевая температура из Алисы", False),
        ("vacation_mode", _fmt_bool(dev.get("vacation_mode", False)), "Режим «Отпуск» (блокировка автоматики)", False),
        ("assumed_is_on", _fmt_bool(dev.get("assumed_is_on", False)), "Текущее предполагаемое состояние питания", False),
        ("temperature_c / humidity_pct", sensor_str, "Последние показания датчика (без поправки)", False),
        ("Контур и калибровка (ic_regulation_rules)", "", "", True),
        ("profile_id", str(rule.get("profile_id") or "—"), "Привязанный профиль комнаты (ic_room_profiles)", False),
        ("auto_enabled", _fmt_bool(rule.get("auto_enabled", True)), "Включено ли автоматическое регулирование", False),
        ("hysteresis_c", _fmt_num(rule.get("hysteresis_c", 1.0), " °C", digits=2), "Полуширина коридора комфорта (T_target ± hysteresis)", False),
        ("overshoot_margin_c", _fmt_num(rule.get("overshoot_margin_c", 2.0), " °C", digits=2), "Запас до жёсткого аварийного отключения (cut-off)", False),
        ("temp_offset_winter_c", _fmt_num(rule.get("temp_offset_winter_c", 0.0), " °C", signed=True, digits=2), "Поправка к датчику зимой (T_eff = T_raw + offset)", False),
        ("temp_offset_summer_c", _fmt_num(rule.get("temp_offset_summer_c", 0.0), " °C", signed=True, digits=2), "Поправка к датчику летом", False),
        ("window_start / window_end", win_str, "Разрешённое окно работы (пустые поля = 24/7)", False),
        ("Удержание и разгон инвертора", "", "", True),
        ("min_hold_minutes", _fmt_num(min_hold, " мин", digits=0), "Базовый охранный интервал (для OFF и основа ON)", False),
        ("startup_delay_minutes", _fmt_num(startup_min, " мин", digits=0), f"Доп. задержка разгона при ON (итого ON: {hold_on_total} мин)", False),
        ("Ограничение циклов и детектор плато", "", "", True),
        ("max_on_minutes", _fmt_num(rule.get("max_on_minutes", 0), " мин", digits=0), "Макс. непрерывная работа ON внутри коридора (0 — выключено)", False),
        ("max_off_minutes", _fmt_num(rule.get("max_off_minutes", 0), " мин", digits=0), "Макс. пауза OFF внутри окна (0 — выключено)", False),
        ("plateau_check_minutes", _fmt_num(rule.get("plateau_check_minutes", 0), " мин", digits=0), "Мин. время ON до проверки теплового плато (0 — выкл.)", False),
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

    tr_html: list[str] = []
    for var_name, val_str, desc_str, is_sec in rows:
        if is_sec:
            tr_html.append(f'<tr class="sec"><td colspan="3">{html.escape(var_name)}</td></tr>')
        else:
            tr_html.append(
                f'<tr><td><code>{html.escape(var_name)}</code></td>'
                f'<td class="val">{html.escape(val_str)}</td>'
                f'<td class="desc">{html.escape(desc_str)}</td></tr>'
            )

    return (
        selector_html
        + f'<h2>{html.escape(dev_name)} (<code>{html.escape(dev_id)}</code>)</h2>'
        '<div class="tbl-wrap"><table class="ptbl">'
        '<thead><tr><th>Переменная</th><th>Значение</th><th>Описание</th></tr></thead>'
        f'<tbody>{"".join(tr_html)}</tbody>'
        '</table></div>'
    )


def _parse_hhmm_tuple(hhmm: str) -> tuple[int, int] | None:
    s = normalize_hhmm(hhmm)
    if not s:
        return None
    try:
        hh, mm = s.split(":")
        return int(hh), int(mm)
    except Exception:
        return None


def _telemetry_dt_to_interval_date(local_dt: datetime, win_start: str, win_end: str) -> date:
    st = _parse_hhmm_tuple(win_start)
    en = _parse_hhmm_tuple(win_end)
    if st and en and st > en:
        start_t = dt_time(st[0], st[1])
        if local_dt.time() >= start_t:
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
    if st and en:
        if st > en:
            start_local = datetime.combine(target_date - timedelta(days=1), dt_time(st[0], st[1]), tzinfo=active_tz)
            end_local = datetime.combine(target_date, dt_time(en[0], en[1]), tzinfo=active_tz)
        elif st < en:
            start_local = datetime.combine(target_date, dt_time(st[0], st[1]), tzinfo=active_tz)
            end_local = datetime.combine(target_date, dt_time(en[0], en[1]), tzinfo=active_tz)
        else:
            start_local = datetime.combine(target_date, dt_time(0, 0), tzinfo=active_tz)
            end_local = start_local + timedelta(days=1)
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


def _render_history_svg(
    points: list[dict[str, Any]],
    start_local: datetime,
    end_local: datetime,
    active_tz: ZoneInfo,
    target_temp: float,
    hyst: float,
    temp_offset: float,
    win_start_local: datetime | None = None,
    win_end_local: datetime | None = None,
) -> tuple[str, dict[str, str]]:
    w, h = 560.0, 215.0
    ml, mr, mt, mb = 36.0, 12.0, 14.0, 26.0
    pw = w - ml - mr
    ph = h - mt - mb

    t_effs: list[float] = []
    local_pts: list[tuple[datetime, float, bool]] = []
    for pt in points:
        eff_t = pt.get("temperature_c")
        if eff_t is not None and not isinstance(eff_t, bool) and math.isfinite(float(eff_t)):
            t_eff = round(float(eff_t), 2)
        else:
            raw_t = pt.get("raw_temp_c")
            if raw_t is None or isinstance(raw_t, bool) or not math.isfinite(float(raw_t)):
                continue
            t_eff = round(float(raw_t) + temp_offset, 2)
        dt_loc = pt["ts"].astimezone(active_tz)
        is_on = bool(pt.get("assumed_is_on", False))
        t_effs.append(t_eff)
        local_pts.append((dt_loc, t_eff, is_on))

    band_low = target_temp - hyst
    band_high = target_temp + hyst
    all_vals = t_effs + [band_low, band_high, target_temp]
    y_min = math.floor((min(all_vals) - 0.3) * 2.0) / 2.0
    y_max = math.ceil((max(all_vals) + 0.3) * 2.0) / 2.0
    if y_max <= y_min:
        y_max = y_min + 1.0

    total_sec = max(60.0, (end_local - start_local).total_seconds())

    def sx(dt_val: datetime) -> float:
        ratio = (dt_val - start_local).total_seconds() / total_sec
        ratio = max(0.0, min(1.0, ratio))
        return ml + ratio * pw

    def sy(temp_val: float) -> float:
        ratio = (temp_val - y_min) / (y_max - y_min)
        return mt + (1.0 - ratio) * ph

    svg_parts: list[str] = [
        f'<svg viewBox="0 0 {int(w)} {int(h)}" width="100%" style="display:block;height:auto" role="img" aria-label="График температуры">',
        f'<rect x="{ml}" y="{mt}" width="{pw}" height="{ph}" fill="#fafbfc" stroke="#e1e4e8" stroke-width="1"/>',
    ]

    for idx, (dt_loc, _, is_on) in enumerate(local_pts):
        if not is_on:
            continue
        x1 = sx(dt_loc)
        if idx + 1 < len(local_pts):
            dt_next = min(end_local, local_pts[idx + 1][0])
        else:
            dt_next = min(end_local, dt_loc + timedelta(minutes=10))
        x2 = sx(dt_next)
        if x2 > x1:
            svg_parts.append(
                f'<rect x="{x1:.1f}" y="{mt:.1f}" width="{x2 - x1:.1f}" height="{ph:.1f}" fill="#dbeafe" opacity="0.75"/>'
            )

    y_bh = sy(band_high)
    y_bl = sy(band_low)
    svg_parts.append(
        f'<rect x="{ml:.1f}" y="{y_bh:.1f}" width="{pw:.1f}" height="{max(1.0, y_bl - y_bh):.1f}" fill="#dcfce7" opacity="0.65"/>'
    )

    y_tick = y_min
    while y_tick <= y_max + 1e-6:
        yy = sy(y_tick)
        svg_parts.append(
            f'<line x1="{ml:.1f}" y1="{yy:.1f}" x2="{ml + pw:.1f}" y2="{yy:.1f}" stroke="#e5e8ec" stroke-width="0.8"/>'
        )
        svg_parts.append(
            f'<text x="{ml - 4:.1f}" y="{yy + 3:.1f}" text-anchor="end" font-size="9.5" fill="#57606a">{y_tick:.1f}</text>'
        )
        y_tick += 0.5

    for step_i in range(5):
        frac = step_i / 4.0
        dt_tick = start_local + timedelta(seconds=total_sec * frac)
        xx = ml + pw * frac
        svg_parts.append(
            f'<line x1="{xx:.1f}" y1="{mt:.1f}" x2="{xx:.1f}" y2="{mt + ph:.1f}" stroke="#eef1f4" stroke-width="0.8"/>'
        )
        anchor = "start" if step_i == 0 else ("end" if step_i == 4 else "middle")
        svg_parts.append(
            f'<text x="{xx:.1f}" y="{mt + ph + 15:.1f}" text-anchor="{anchor}" font-size="9.5" fill="#57606a">{dt_tick.strftime("%H:%M")}</text>'
        )

    for bnd_dt in (win_start_local, win_end_local):
        if bnd_dt is not None and start_local < bnd_dt < end_local:
            bx = sx(bnd_dt)
            svg_parts.append(
                f'<line x1="{bx:.1f}" y1="{mt:.1f}" x2="{bx:.1f}" y2="{mt + ph:.1f}" stroke="#94a3b8" stroke-width="1" stroke-dasharray="3,3"/>'
            )

    y_tgt = sy(target_temp)
    svg_parts.append(
        f'<line x1="{ml:.1f}" y1="{y_tgt:.1f}" x2="{ml + pw:.1f}" y2="{y_tgt:.1f}" stroke="#16a34a" stroke-width="1.3" stroke-dasharray="4,3"/>'
    )

    if local_pts:
        poly_coords = " ".join(f"{sx(dt_loc):.1f},{sy(t_eff):.1f}" for dt_loc, t_eff, _ in local_pts)
        svg_parts.append(
            f'<polyline fill="none" stroke="#1d4ed8" stroke-width="2" stroke-linejoin="round" stroke-linecap="round" points="{poly_coords}"/>'
        )
        for dt_loc, t_eff, _ in local_pts:
            svg_parts.append(
                f'<circle cx="{sx(dt_loc):.1f}" cy="{sy(t_eff):.1f}" r="2.2" fill="#1d4ed8"/>'
            )

    svg_parts.append("</svg>")

    if win_start_local is not None and win_end_local is not None:
        stat_pts = [(dt_loc, t_eff, is_on) for dt_loc, t_eff, is_on in local_pts if win_start_local <= dt_loc <= win_end_local]
        if not stat_pts:
            stat_pts = local_pts
    else:
        stat_pts = local_pts

    n_pts = len(stat_pts)
    if n_pts > 0:
        stat_t = [t for _, t, _ in stat_pts]
        in_corr = sum(1 for _, t_eff, _ in stat_pts if band_low - 1e-6 <= t_eff <= band_high + 1e-6)
        on_cnt = sum(1 for _, _, is_on in stat_pts if is_on)
        stats = {
            "minmax": f"{min(stat_t):.1f} / {max(stat_t):.1f} °C",
            "corridor": f"{round(100.0 * in_corr / n_pts)}%",
            "on_pct": f"{round(100.0 * on_cnt / n_pts)}%",
            "count": str(n_pts),
        }
    else:
        stats = {"minmax": "—", "corridor": "—", "on_pct": "—", "count": "0"}

    return "".join(svg_parts), stats


def _render_history_tab(
    user_id: str,
    devices: list[dict[str, Any]],
    rules_by_id: dict[str, dict[str, Any]],
    q_params: dict[str, str],
    active_tz: ZoneInfo,
) -> str:
    ordered, selected_dev, dev_id = _select_active_device(devices, str(q_params.get("device_id") or ""))
    if not selected_dev:
        return _render_no_devices_notice()

    rule = rules_by_id.get(dev_id) or {}
    win_start = normalize_hhmm(rule.get("window_start"))
    win_end = normalize_hhmm(rule.get("window_end"))

    min_ts, max_ts = load_ic_telemetry_bounds(user_id, dev_id, wait_timeout=1.5)
    intervals = _build_available_intervals(min_ts, max_ts, win_start, win_end, active_tz, max_items=8)
    req_int = str(q_params.get("interval") or q_params.get("date") or "").strip()
    selected_int = next((it for it in intervals if it["key"] == req_int), intervals[0])

    win_s = selected_int["win_start"]
    win_e = selected_int["win_end"]
    plot_s = selected_int["plot_start"]
    plot_e = selected_int["plot_end"]

    points = load_ic_telemetry_range(
        user_id,
        dev_id,
        plot_s.astimezone(timezone.utc),
        plot_e.astimezone(timezone.utc),
        wait_timeout=2.0,
    )

    season_mode = str(selected_dev.get("season_mode") or "winter")
    temp_offset = resolve_seasonal_temp_offset(rule, season_mode)
    target_temp = _parse_target_temp(selected_dev.get("target_temp_c"), 24.0)
    try:
        hyst = float(rule.get("hysteresis_c") if rule.get("hysteresis_c") is not None else 1.0)
        if not math.isfinite(hyst) or hyst <= 0:
            hyst = 1.0
    except Exception:
        hyst = 1.0

    dev_options = []
    for d in ordered:
        did = str(d.get("device_id") or "").strip()
        dname = str(d.get("device_name") or did or "Устройство").strip()
        sel = "selected" if did == dev_id else ""
        dev_options.append(f'<option value="{html.escape(did)}" {sel}>{html.escape(dname)}</option>')

    int_options = []
    for it in intervals:
        sel = "selected" if it["key"] == selected_int["key"] else ""
        int_options.append(f'<option value="{html.escape(it["key"])}" {sel}>{html.escape(it["label"])}</option>')

    filter_html = f"""<form method="get" action="/settings" class="hist-box">
<input type="hidden" name="tab" value="history">
<div class="row">
  <div>
    <label for="hist_dev" style="margin-top:0">Кондиционер</label>
    <select id="hist_dev" name="device_id" onchange="this.form.submit()">{"".join(dev_options)}</select>
  </div>
  <div>
    <label for="hist_interval" style="margin-top:0">Интервал телеметрии</label>
    <select id="hist_interval" name="interval" onchange="this.form.submit()">{"".join(int_options)}</select>
  </div>
</div>
<noscript><button type="submit" style="margin-top:8px">Показать</button></noscript>
</form>"""

    win_desc = f"{win_start}–{win_end}" if (win_start and win_end) else "24/7"
    sub_html = (
        f'<div class="hist-sub">Интервал: <code>{html.escape(selected_int["label"])}</code> '
        f'(масштаб ±1 ч, окно {html.escape(win_desc)}, цель {target_temp:.1f} ± {hyst:.2f} °C, поправка {temp_offset:+.2f} °C)</div>'
    )

    if not points:
        chart_html = '<div class="hist-chart-wrap"><p class="meta" style="margin:12px 4px">Нет данных телеметрии за выбранный интервал.</p></div>'
        stats = {"minmax": "—", "corridor": "—", "on_pct": "—", "count": "0"}
    else:
        svg_html, stats = _render_history_svg(
            points,
            plot_s,
            plot_e,
            active_tz,
            target_temp,
            hyst,
            temp_offset,
            win_start_local=win_s,
            win_end_local=win_e,
        )
        chart_html = (
            '<div class="hist-chart-wrap">'
            f'{svg_html}'
            '<div class="hist-legend">'
            '<span><i class="leg-sw" style="background:#1d4ed8"></i>T_eff (°C)</span>'
            '<span><i class="leg-sw" style="background:#16a34a"></i>Цель</span>'
            '<span><i class="leg-sw" style="background:#dcfce7;border:1px solid #86efac"></i>Коридор</span>'
            '<span><i class="leg-sw" style="background:#dbeafe;border:1px solid #93c5fd"></i>Работа ON</span>'
            '</div></div>'
        )

    stats_html = (
        '<div class="hist-stats">'
        f'<div class="stat-card"><div class="stat-lbl">T_eff мин / макс</div><div class="stat-val">{html.escape(stats["minmax"])}</div></div>'
        f'<div class="stat-card"><div class="stat-lbl">В коридоре</div><div class="stat-val">{html.escape(stats["corridor"])}</div></div>'
        f'<div class="stat-card"><div class="stat-lbl">Работа ON</div><div class="stat-val">{html.escape(stats["on_pct"])}</div></div>'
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


def _extract_uya_action_error(res: dict[str, Any] | None) -> tuple[bool, str]:
    devs_out = ((res or {}).get("payload") or {}).get("devices") or []
    caps_out = devs_out[0].get("capabilities", []) if devs_out else []
    if not caps_out:
        return False, "нет ответа от устройства/УДЯ"
    errs: list[str] = []
    for c in caps_out:
        ar = (c.get("state") or {}).get("action_result") or {}
        if ar.get("status") != "DONE":
            code = str(ar.get("error_code") or "ERROR").strip()
            msg = str(ar.get("error_message") or "").strip()
            errs.append(f"{code}: {msg}" if msg else code)
    if errs:
        return False, "; ".join(errs)
    return True, ""


def _load_ico_bytes() -> bytes:
    ico_path = Path(__file__).resolve().parent / "assets" / "smart-ic.ico"
    if ico_path.is_file():
        return ico_path.read_bytes()
    return b""


def handle_settings(event: dict[str, Any]) -> dict[str, Any]:
    q_params = _query_params(event)
    if q_params.get("manifest") == "1":
        manifest = {
            "name": "smart-ic Управление",
            "short_name": "smart-ic",
            "start_url": "/settings?tab=control",
            "scope": "/settings",
            "display": "standalone",
            "background_color": "#f7f8fa",
            "theme_color": "#1f6feb",
            "icons": [
                {
                    "src": "/settings?icon=192",
                    "sizes": "192x192",
                    "type": "image/png",
                    "purpose": "any",
                },
                {
                    "src": "/settings?icon=512",
                    "sizes": "512x512",
                    "type": "image/png",
                    "purpose": "any",
                },
            ],
        }
        return {
            "statusCode": 200,
            "headers": {"Content-Type": "application/manifest+json; charset=utf-8"},
            "body": json.dumps(manifest, ensure_ascii=False),
        }
    icon_q = q_params.get("icon")
    if icon_q in ("ico", "192", "512", "180"):
        if icon_q == "ico":
            ico_bytes = _load_ico_bytes()
            if not ico_bytes:
                return {"statusCode": 404, "headers": {"Content-Type": "text/plain; charset=utf-8"}, "body": "icon_not_found"}
            return {
                "statusCode": 200,
                "headers": {
                    "Content-Type": "image/x-icon",
                    "Cache-Control": "public, max-age=86400",
                },
                "body": base64.b64encode(ico_bytes).decode("ascii"),
                "isBase64Encoded": True,
            }
        png_name = "smart-ic-512.png" if icon_q == "512" else "smart-ic-192.png"
        png_path = Path(__file__).resolve().parent / "assets" / png_name
        if not png_path.is_file():
            return {"statusCode": 404, "headers": {"Content-Type": "text/plain; charset=utf-8"}, "body": "icon_not_found"}
        return {
            "statusCode": 200,
            "headers": {
                "Content-Type": "image/png",
                "Cache-Control": "public, max-age=86400",
            },
            "body": base64.b64encode(png_path.read_bytes()).decode("ascii"),
            "isBase64Encoded": True,
        }
    if q_params.get("sw") == "1":
        sw_js = (
            "self.addEventListener('install', function(){self.skipWaiting();});"
            "self.addEventListener('activate', function(e){e.waitUntil(self.clients.claim());});"
            "self.addEventListener('fetch', function(){});"
        )
        return {
            "statusCode": 200,
            "headers": {"Content-Type": "application/javascript; charset=utf-8"},
            "body": sw_js,
        }

    method = str(event.get("httpMethod") or "GET").upper()
    cookies = _cookies(event)
    auth_cookie = unpack_token(cookies.get("smart_ic_settings_auth", ""))
    form = _parse_form_or_json(event) if method == "POST" else {}

    if method == "POST" and form.get("action") == "logout":
        clear_cookie = "smart_ic_settings_auth=; Path=/; Max-Age=0; HttpOnly; Secure; SameSite=Lax"
        return _html_page(
            "Настройки smart-ic",
            '<h1>Вы вышли из настроек</h1><p><a href="/settings">Войти снова</a></p>',
            {"Set-Cookie": clear_cookie},
        )

    extra_headers: dict[str, str] = {}
    if not auth_cookie or not auth_cookie.get("user_id"):
        if method == "POST" and form.get("action") == "login":
            login = str(form.get("login") or "").strip()
            password = str(form.get("password") or "")
            if not _verify_login(login, password):
                return _html_page(
                    "Вход в настройки smart-ic",
                    """<h1>Настройки smart-ic</h1>
<div class="err">Неверный логин или пароль.</div>
<form method="post" action="/settings">
<input type="hidden" name="action" value="login">
<label>Логин</label><input type="text" name="login" required>
<label>Пароль</label><input type="password" name="password" required>
<button type="submit">Войти</button>
</form>""",
                )
            user_id = _resolve_user_id(login)
            cookie_val = pack_token({"user_id": user_id, "ts": int(time.time())})
            extra_headers["Set-Cookie"] = (
                f"smart_ic_settings_auth={cookie_val}; Path=/; Max-Age=31536000; HttpOnly; Secure; SameSite=Lax"
            )
            auth_cookie = {"user_id": user_id}
        else:
            return _html_page(
                "Вход в настройки smart-ic",
                """<h1>Настройки smart-ic</h1>
<form method="post" action="/settings">
<input type="hidden" name="action" value="login">
<label>Логин</label><input type="text" name="login" required>
<label>Пароль</label><input type="password" name="password" required>
<button type="submit">Войти</button>
</form>""",
            )

    user_id = str(auth_cookie["user_id"])
    notice = ""
    post_action = str(form.get("action") or "").strip() if method == "POST" else ""
    post_tab = ""
    req_dev_id = str(q_params.get("device_id") or form.get("device_id") or "").strip()

    if method == "POST" and post_action == "save":
        post_tab = "settings"
        req_tz = str(form.get("tz_name") or "").strip()
        tz_msg = ""
        tz_err = ""
        if req_tz and req_tz != get_active_tz_name():
            try:
                ZoneInfo(req_tz)
                if set_secret("smart-ic", "tz_name", req_tz, wait_timeout=1.5):
                    append_log(user_id, "settings_timezone_updated", {"tz_name": req_tz}, level="info")
                    tz_msg = f" Часовой пояс: {req_tz}."
                else:
                    tz_err = " Не удалось сохранить часовой пояс в YDB."
            except Exception:
                tz_err = f" Некорректный часовой пояс: {req_tz}."
        selected = _collect_selected_devices(form)
        saved_count, deleted_count = sync_ic_devices(user_id, selected, wait_timeout=2.0)
        existing_rules_now = load_ic_regulation_rules(user_id, wait_timeout=1.5)
        rules_created = 0
        for item in selected:
            did = str(item.get("device_id") or "").strip()
            if did and did not in existing_rules_now:
                dname = str(item.get("device_name") or did).strip()
                if upsert_ic_regulation_rule(user_id, did, default_ic_regulation_rule(user_id, did, dname), wait_timeout=1.5):
                    rules_created += 1
        append_log(
            user_id,
            "settings_devices_saved",
            {"saved": saved_count, "deleted": deleted_count, "rules_created": rules_created},
            level="info",
        )
        if tz_err:
            notice = _toast_html("err", f"Привязки сохранены ({saved_count}), но возникла ошибка:{tz_err}")
        else:
            notice = _toast_html("ok", f"Привязки сохранены (устройств: {saved_count}, удалено: {deleted_count}).{tz_msg}")
    elif method == "POST" and post_action in ("control_cmd", "control_modes", "control_params", "control_apply_profile", "profile_save"):
        post_tab = "profiles" if post_action in ("control_apply_profile", "profile_save", "control_params") else "control"
        devs_now = load_ic_devices(user_id, wait_timeout=1.5)
        target_dev = next((d for d in devs_now if str(d.get("device_id") or "").strip() == req_dev_id), None)
        if not target_dev:
            notice = _toast_html("err", "Устройство не привязано или не найдено.")
        elif post_action == "control_cmd":
            caps: list[dict[str, Any]] = []
            power_cmd = str(form.get("power_cmd") or "").strip().lower()
            if power_cmd in ("on", "off"):
                caps.append({"type": "devices.capabilities.on_off", "state": {"instance": "on", "value": power_cmd == "on"}})
            if "thermostat_cmd" in form:
                tmode = str(form.get("thermostat_cmd") or "").strip().lower()
                if tmode in ("heat", "cool"):
                    caps.append({"type": "devices.capabilities.mode", "state": {"instance": "thermostat", "value": tmode}})
            if "target_cmd" in form:
                caps.append({"type": "devices.capabilities.range", "state": {"instance": "temperature", "value": _parse_target_temp(form.get("target_cmd"), 24.0)}})
            if not caps:
                notice = _toast_html("err", "Не переданы параметры команды.")
            else:
                res = uya_handle_action(
                    user_id=user_id,
                    request_id=f"ui-{int(time.time())}",
                    payload={"payload": {"devices": [{"id": req_dev_id, "capabilities": caps}]}},
                )
                all_done, err_diag = _extract_uya_action_error(res)
                if all_done:
                    notice = _toast_html("ok", "Команда выполнена.")
                else:
                    notice = _toast_html("err", f"Ошибка отправки команды на устройство: {err_diag}.")
        elif post_action == "control_modes":
            mode_cmd = str(form.get("mode_cmd") or "").strip().lower()
            if mode_cmd in ("pause", "resume"):
                rules_now = load_ic_regulation_rules(user_id, wait_timeout=1.5)
                cur_rule = rules_now.get(req_dev_id) or default_ic_regulation_rule(user_id, req_dev_id, str(target_dev.get("device_name") or req_dev_id))
                cur_rule["auto_enabled"] = (mode_cmd == "resume")
                saved_ok = upsert_ic_regulation_rule(user_id, req_dev_id, cur_rule, wait_timeout=1.5)
                if not saved_ok:
                    notice = _toast_html("err", "Ошибка: не удалось сохранить режим автоматики в YDB.")
                else:
                    notice = _toast_html("ok", "Автоматика поставлена на паузу." if mode_cmd == "pause" else "Автоматика возобновлена.")
            elif mode_cmd in ("vac_on", "vac_off"):
                res_vac = uya_handle_action(
                    user_id=user_id,
                    request_id=f"ui-vac-{int(time.time())}",
                    payload={"payload": {"devices": [{"id": req_dev_id, "capabilities": [{"type": "devices.capabilities.toggle", "state": {"instance": "pause", "value": mode_cmd == "vac_on"}}]}]}},
                )
                vac_done, vac_diag = _extract_uya_action_error(res_vac)
                if not vac_done:
                    notice = _toast_html("err", f"Ошибка переключения режима «Отпуск»: {vac_diag}.")
                else:
                    notice = _toast_html("ok", "Режим «Отпуск» включён." if mode_cmd == "vac_on" else "Режим «Отпуск» выключен.")
            elif mode_cmd in ("cycle_start", "cycle_stop"):
                rules_now = load_ic_regulation_rules(user_id, wait_timeout=1.5)
                cur_rule = rules_now.get(req_dev_id) or default_ic_regulation_rule(user_id, req_dev_id, str(target_dev.get("device_name") or req_dev_id))
                win_s = normalize_hhmm(cur_rule.get("window_start"))
                win_e = normalize_hhmm(cur_rule.get("window_end"))
                now_utc = datetime.now(timezone.utc)
                now_local = now_utc.astimezone(get_active_tz())
                target_boundary = "end" if mode_cmd == "cycle_start" else "start"
                until_dt = compute_next_window_boundary_utc(now_local, win_s, win_e, target_boundary)
                if until_dt is None:
                    notice = _toast_html("err", "Для круглосуточного режима (24/7) границы окна не заданы.")
                else:
                    until_iso = until_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
                    now_iso = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
                    until_hhmm = until_dt.astimezone(get_active_tz()).strftime("%H:%M")
                    cur_ctrl = load_ic_control_state(user_id, req_dev_id, wait_timeout=1.5)
                    if mode_cmd == "cycle_start":
                        new_ctrl = dict(cur_ctrl)
                        new_ctrl.update({
                            "fsm_state": "ACTIVE_ON" if bool(target_dev.get("assumed_is_on", False)) else "IDLE_OFF",
                            "hold_until": None,
                            "window_reset_at": now_iso,
                            "window_override_mode": "force_in",
                            "window_override_until": until_iso,
                            "last_reason": "manual_cycle_start",
                        })
                        saved_ok = upsert_ic_control_state(user_id, req_dev_id, new_ctrl, wait_timeout=1.5)
                        append_log(user_id, "ic_window_override", {"device_id": req_dev_id, "mode": "force_in", "until": until_iso, "ok": saved_ok})
                        if saved_ok:
                            notice = _toast_html("ok", f"Цикл запущен досрочно (до {until_hhmm}).")
                        else:
                            notice = _toast_html("err", "Ошибка: не удалось сохранить состояние цикла в YDB.")
                    else:
                        off_ok = True
                        if bool(target_dev.get("assumed_is_on", False)):
                            hub_id = str(target_dev.get("ir_hub_id") or "").strip()
                            season_raw = str(target_dev.get("season_mode") or "winter").strip().lower()
                            season_mode = "summer" if season_raw in ("summer", "cool") else "winter"
                            ir_res = send_ir_ac_power(hub_id, req_dev_id, turn_on=False, season_mode=season_mode, user_id=user_id, timeout=2.0)
                            off_ok = bool(ir_res.get("ok"))
                            if off_ok:
                                target_dev["assumed_is_on"] = False
                                upsert_ic_device(user_id, target_dev, wait_timeout=1.5)
                        new_ctrl = dict(cur_ctrl)
                        new_ctrl.update({
                            "fsm_state": "OUT_OF_WINDOW",
                            "hold_until": None,
                            "hold_started_at": None,
                            "hold_start_temp_c": None,
                            "window_reset_at": None,
                            "window_override_mode": "force_out",
                            "window_override_until": until_iso,
                            "last_reason": "manual_cycle_stop",
                        })
                        saved_ok = upsert_ic_control_state(user_id, req_dev_id, new_ctrl, wait_timeout=1.5)
                        append_log(user_id, "ic_window_override", {"device_id": req_dev_id, "mode": "force_out", "until": until_iso, "off_ok": off_ok, "ok": saved_ok})
                        if saved_ok and off_ok:
                            notice = _toast_html("ok", f"Цикл завершён досрочно (до {until_hhmm}).")
                        elif saved_ok:
                            notice = _toast_html("err", f"Цикл завершён (до {until_hhmm}), но команда OFF не прошла.")
                        else:
                            notice = _toast_html("err", "Ошибка: не удалось сохранить завершение цикла в YDB.")
            else:
                notice = _toast_html("err", f"Неизвестная команда режима: {mode_cmd or '—'}.")
        elif post_action == "control_apply_profile":
            profile_id = str(form.get("profile_id") or "").strip()
            ok, prof_label = apply_ic_room_profile(user_id, req_dev_id, profile_id, wait_timeout=1.5)
            if ok:
                notice = _toast_html("ok", f"Профиль «{prof_label}» применён.")
            else:
                notice = _toast_html("err", f"Не удалось применить профиль ({prof_label}).")
        elif post_action == "profile_save":
            prof_name = str(form.get("profile_name") or "").strip()
            prof_desc = str(form.get("description") or "").strip()
            ok, prof_label, _ = save_ic_room_profile(user_id, req_dev_id, prof_name, prof_desc, wait_timeout=1.5)
            if ok:
                notice = _toast_html("ok", f"Профиль «{prof_label}» сохранён в БД.")
            else:
                notice = _toast_html("err", f"Не удалось сохранить профиль ({prof_label}).")
        elif post_action == "control_params":
            rules_now = load_ic_regulation_rules(user_id, wait_timeout=1.5)
            cur_rule = rules_now.get(req_dev_id) or default_ic_regulation_rule(user_id, req_dev_id, str(target_dev.get("device_name") or req_dev_id))
            raw_ws = str(form.get("win_start") or "").strip()
            raw_we = str(form.get("win_end") or "").strip()
            win_s = normalize_hhmm(raw_ws)
            win_e = normalize_hhmm(raw_we)
            val_errs: list[str] = []
            if (raw_ws and not win_s) or (raw_we and not win_e):
                val_errs.append("некорректный формат времени окна (ожидается HH:MM)")
            elif bool(win_s) != bool(win_e):
                val_errs.append("укажите обе границы окна регулирования или очистите оба поля")
            else:
                cur_rule["window_start"] = win_s
                cur_rule["window_end"] = win_e
            for off_field, rule_key, off_lbl in (
                ("offset_winter", "temp_offset_winter_c", "калибровка Зима"),
                ("offset_summer", "temp_offset_summer_c", "калибровка Лето"),
            ):
                if off_field in form:
                    try:
                        ov = float(str(form.get(off_field) or "").strip())
                        if math.isfinite(ov) and -10.0 <= ov <= 10.0:
                            cur_rule[rule_key] = round(ov, 1)
                        else:
                            val_errs.append(f"{off_lbl} должна быть от -10 до 10 °C")
                    except (TypeError, ValueError):
                        val_errs.append(f"некорректный формат поля «{off_lbl}»")
            if "hysteresis_c" in form:
                try:
                    h_val = float(form.get("hysteresis_c") or 0)
                    if math.isfinite(h_val) and 0.1 <= h_val <= 5.0:
                        cur_rule["hysteresis_c"] = round(h_val, 2)
                    else:
                        val_errs.append("гистерезис должен быть от 0.1 до 5.0 °C")
                except (TypeError, ValueError):
                    val_errs.append("некорректный формат гистерезиса")
            new_target_t = float(target_dev.get("target_temp_c") or 24.0)
            if "target_temp_c" in form:
                try:
                    tv = float(str(form.get("target_temp_c") or "").strip())
                    if math.isfinite(tv) and 16.0 <= tv <= 30.0:
                        new_target_t = round(tv * 2.0) / 2.0
                    else:
                        val_errs.append("целевая температура должна быть от 16 до 30 °C")
                except (TypeError, ValueError):
                    val_errs.append("некорректный формат целевой температуры")
            if val_errs:
                notice = _toast_html("err", f"Параметры не сохранены: {'; '.join(val_errs)}.")
            else:
                rule_ok = upsert_ic_regulation_rule(user_id, req_dev_id, cur_rule, wait_timeout=1.5)
                season_val = str(form.get("season_mode") or target_dev.get("season_mode") or "winter").strip().lower()
                if season_val not in ("winter", "summer"):
                    season_val = "winter"
                target_dev["season_mode"] = season_val
                target_dev["target_temp_c"] = new_target_t
                dev_ok = upsert_ic_device(user_id, target_dev, wait_timeout=1.5)
                if not rule_ok or not dev_ok:
                    failed_parts = [p for p, ok_f in (("правило", rule_ok), ("профиль устройства", dev_ok)) if not ok_f]
                    notice = _toast_html("err", f"Ошибка записи в YDB ({', '.join(failed_parts)}).")
                else:
                    notice = _toast_html("ok", "Параметры контура сохранены.")

    raw_tab = post_tab or str(q_params.get("tab") or "").strip().lower()
    active_tab = raw_tab if raw_tab in ("control", "params", "profiles", "history", "settings") else "settings"

    active_tz_name = get_active_tz_name()
    active_tz = get_active_tz()
    now_local = datetime.now(active_tz)
    local_time_str = now_local.strftime("%Y-%m-%d %H:%M:%S %Z (UTC%z)")

    existing = load_ic_devices(user_id, wait_timeout=1.5)
    dev_suffix = f"&device_id={urllib.parse.quote(req_dev_id)}" if req_dev_id else ""

    tabs_html = (
        '<div class="tabs">'
        f'<a class="tab {"active" if active_tab == "control" else ""}" href="/settings?tab=control{dev_suffix}">Управление</a>'
        f'<a class="tab {"active" if active_tab == "params" else ""}" href="/settings?tab=params{dev_suffix}">Параметры</a>'
        f'<a class="tab {"active" if active_tab == "profiles" else ""}" href="/settings?tab=profiles{dev_suffix}">Профили</a>'
        f'<a class="tab {"active" if active_tab == "history" else ""}" href="/settings?tab=history{dev_suffix}">История</a>'
        f'<a class="tab {"active" if active_tab == "settings" else ""}" href="/settings">Настройки</a>'
        '</div>'
    )

    if active_tab == "control":
        if not existing:
            main_html = _render_no_devices_notice()
        else:
            rules_by_id = load_ic_regulation_rules(user_id, wait_timeout=1.5)
            _, _, active_dev_id = _select_active_device(existing, req_dev_id)
            ctrl_by_id = {active_dev_id: load_ic_control_state(user_id, active_dev_id, wait_timeout=1.5)} if active_dev_id else {}
            main_html = _render_control_tab(existing, rules_by_id, ctrl_by_id, req_dev_id)
    elif active_tab == "params":
        if not existing:
            main_html = _render_no_devices_notice()
        else:
            rules_by_id = load_ic_regulation_rules(user_id, wait_timeout=1.5)
            _, _, active_dev_id = _select_active_device(existing, req_dev_id)
            ctrl_by_id = {active_dev_id: load_ic_control_state(user_id, active_dev_id, wait_timeout=1.5)} if active_dev_id else {}
            main_html = _render_device_params_tables(existing, rules_by_id, ctrl_by_id, active_tz, req_dev_id=req_dev_id)
    elif active_tab == "profiles":
        if not existing:
            main_html = _render_no_devices_notice()
        else:
            rules_by_id = load_ic_regulation_rules(user_id, wait_timeout=1.5)
            main_html = _render_profiles_tab(existing, rules_by_id, user_id, req_dev_id, active_tz)
    elif active_tab == "history":
        if not existing:
            main_html = _render_no_devices_notice()
        else:
            rules_by_id = load_ic_regulation_rules(user_id, wait_timeout=1.5)
            main_html = _render_history_tab(user_id, existing, rules_by_id, q_params, active_tz)
    else:
        tz_options_html = _render_timezone_select(active_tz_name)
        hubs = list_tuya_ir_hubs_with_acs(user_id=user_id)
        blocks_html, total_count = _render_device_selection_blocks(
            hubs,
            existing,
            show_window_fields=False,
            binding_only=True,
        )
        main_html = f"""<form method="post" action="/settings">
<input type="hidden" name="action" value="save">
<input type="hidden" name="count" value="{total_count}">
<div class="hub">
  <label for="tz_name">Часовой пояс (для логов и окон времени)</label>
  <select id="tz_name" name="tz_name">{tz_options_html}</select>
</div>
{blocks_html}
<button type="submit">Сохранить настройки</button>
</form>"""

    body = f"""<h1>Настройки smart-ic</h1>
<p class="meta">Пользователь: <code>{html.escape(user_id)}</code></p>
<p class="meta">Локальное время: <code>{html.escape(local_time_str)}</code></p>
{tabs_html}
{notice}
{main_html}
<form method="post" action="/settings">
<input type="hidden" name="action" value="logout">
<button type="submit" class="sec">Выйти</button>
</form>"""
    return _html_page("Настройки smart-ic", body, extra_headers)
# BUILD_END: bld-20261214T0735Z-50fe9fa9 | src/yandex_oauth.py | add explicit validation errors for offsets, target_temp_c and window bounds
