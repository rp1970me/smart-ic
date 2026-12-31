# FILE_BUILD: bld-20261231T1210Z-7b2e4d9a | smart_ic_local_bridge/src/ui_common.py
import html
import json
from pathlib import Path
from typing import Any

from utils import parse_utc_dt


_VALID_TABS = ("control", "profiles", "history", "rooms", "weather", "settings")
_IR_PRESETS_DIR = Path(__file__).resolve().parent.parent / "ir_presets"
_ONBOARDING_HTML_PATH = Path(__file__).resolve().parent / "assets" / "onboarding.html"

_IR_BUTTONS = (
    ("on_winter", "Обогрев (зима)"),
    ("on_summer", "Охлаждение (лето)"),
    ("off", "Выключение"),
)


def _load_onboarding_html() -> str:
    if _ONBOARDING_HTML_PATH.exists():
        try:
            return _ONBOARDING_HTML_PATH.read_text(encoding="utf-8")
        except OSError as exc:
            return f"<p>Ошибка загрузки памятки ({html.escape(str(exc))}). Добавьте первую пару «пульт + кондиционер» на вкладке «Настройки».</p>" 
    return "<p>Добавьте первую пару «пульт + кондиционер» на вкладке «Настройки».</p>"


def load_builtin_ir_presets_grouped() -> dict[str, dict[str, Any]]:
    grouped: dict[str, dict[str, Any]] = {}
    if not _IR_PRESETS_DIR.exists():
        return grouped
    for fp in sorted(_IR_PRESETS_DIR.glob("*.json")):
        try:
            data = json.loads(fp.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, ValueError):
            continue
        profs = data.get("profiles") if isinstance(data, dict) else None
        if isinstance(profs, dict) and profs:
            grouped[fp.stem] = {
                "filename": fp.name,
                "profiles": profs,
            }
    return grouped


def load_builtin_ir_presets() -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for stem, item in load_builtin_ir_presets_grouped().items():
        for k, v in (item.get("profiles") or {}).items():
            if isinstance(v, dict):
                out[f"{stem}:{k}"] = {"file": item["filename"], "key": k, **v}
    return out


def _fmt_local_ts(iso_str: Any, tz: Any) -> str:
    dt = parse_utc_dt(iso_str)
    if not dt:
        return "—"
    return dt.astimezone(tz).strftime("%Y-%m-%d %H:%M")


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


def _format_pair_label(d: dict[str, Any]) -> str:
    em = d.get("entity_mapping") or {}
    rem_name = str(d.get("remote_ha_device_name") or em.get("remote_entity") or "—").strip()
    rem_alias = str(d.get("remote_alias") or em.get("remote_entity") or "").strip()
    ac_name = str(d.get("device_name") or d.get("device_id") or "—").strip()
    ac_alias = str(d.get("ac_alias") or d.get("ir_device_name") or d.get("device_id") or "").strip()
    rem_part = f"{rem_name} ({rem_alias})" if rem_alias else rem_name
    ac_part = f"{ac_name} ({ac_alias})" if ac_alias else ac_name
    return f"{rem_part} — {ac_part}"


def _format_pair_short(d: dict[str, Any]) -> str:
    em = d.get("entity_mapping") or {}
    rem_name = str(d.get("remote_ha_device_name") or em.get("remote_entity") or "—").strip()
    ac_name = str(d.get("device_name") or d.get("device_id") or "—").strip()
    return f"{rem_name} — {ac_name}"


def _render_breadcrumbs(items: list[tuple[str, str]]) -> str:
    if not items:
        return ""
    parts: list[str] = []
    last_idx = len(items) - 1
    for idx, (label, href) in enumerate(items):
        if idx > 0:
            parts.append('<span class="bc-sep">/</span>')
        lbl_esc = html.escape(label)
        if href and idx < last_idx:
            parts.append(f'<a href="{html.escape(href, quote=True)}">{lbl_esc}</a>')
        else:
            parts.append(f'<span class="bc-cur">{lbl_esc}</span>')
    return f'<nav class="breadcrumbs" data-pwa-hide="1" aria-label="Навигация">{"".join(parts)}</nav>'


def _render_device_selector(
    tab: str,
    devices: list[dict[str, Any]],
    sel_id: str,
    extra_html: str = "",
    *,
    section: str = "",
) -> str:
    opts = "".join(
        f'<option value="{html.escape(str(d["device_id"]), quote=True)}" {"selected" if d["device_id"] == sel_id else ""}>{html.escape(_format_pair_short(d))}</option>'
        for d in devices
    )
    sec_inp = f'<input type="hidden" name="section" value="{html.escape(section, quote=True)}">' if section else ""
    return (
        f'<div class="card">'
        f'<form method="get" action="/settings" class="inline-row">'
        f'<input type="hidden" name="tab" value="{html.escape(tab, quote=True)}">'
        f"{sec_inp}"
        f'<span class="inline-lbl">Пара:</span>'
        f'<select name="device_id" onchange="this.form.submit()" style="width:auto;min-width:min(280px,100%);max-width:100%;">{opts}</select>'
        f"</form>"
        f"{extra_html}"
        f"</div>"
    )


def _render_pair_code_modal(code: str) -> str:
    esc_code = html.escape(code, quote=True)
    copy_js = (
        "var inp=document.getElementById('pairCodeInput'),btn=this;"
        "if(inp){inp.focus();inp.select();}"
        "var ok=function(){btn.textContent='Скопировано';};"
        "if(navigator.clipboard&&navigator.clipboard.writeText){"
        "navigator.clipboard.writeText(inp?inp.value:'').then(ok,function(){try{document.execCommand('copy');ok();}catch(e){}});"
        "}else{try{document.execCommand('copy');ok();}catch(e){}}"
    )
    close_js = (
        "try{var u=new window.URL(window.location.href);if(u.searchParams.has('pair_code')){u.searchParams.delete('pair_code');window.history.replaceState({},'',u.pathname+u.search);}}catch(e){console.error('pairCodeModal close_js error:',e);}"
        "var m=document.getElementById('pairCodeModal');if(m&&m.parentNode)m.parentNode.removeChild(m);"
    )
    return f"""
        <div id="pairCodeModal" class="modal-backdrop" role="dialog" aria-modal="true" aria-label="Одноразовый код привязки">
          <div class="modal-box">
            <h3 style="margin-top:0;">Одноразовый код привязки</h3>
            <p class="muted" style="margin-top:0;font-size:13px;">Скопируйте код и вставьте его в суперадминке. Код одноразовый и действует 2 минуты.</p>
            <div class="inline-row" style="margin:12px 0;gap:8px;align-items:center;">
              <input id="pairCodeInput" type="text" readonly value="{esc_code}" onclick="this.select();" style="font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:18px;font-weight:700;letter-spacing:0.06em;text-align:center;flex:1;min-width:0;">
              <button type="button" id="copyPairCodeBtn" class="btn primary" style="white-space:nowrap;" onclick="{html.escape(copy_js, quote=True)}">Скопировать</button>
            </div>
            <div style="margin-top:12px;text-align:right;">
              <button type="button" id="closePairCodeBtn" class="btn muted-btn" onclick="{html.escape(close_js, quote=True)}">Закрыть</button>
            </div>
          </div>
        </div>
        """


def _render_onboarding_modal_if_needed(is_empty: bool, onboarding_dismissed: bool, show_help: bool) -> str:
    if not ((is_empty and not onboarding_dismissed) or show_help):
        return ""
    return f"""
        <div class="modal-backdrop">
          <div class="modal-box">
            <h3 style="margin-top:0;">Памятка Smart-IC Local Bridge</h3>
            <div class="modal-scroll">{_load_onboarding_html()}</div>
            <form method="post" action="/settings?tab=settings" style="margin-top:12px;text-align:right;">
              <input type="hidden" name="action" value="dismiss_onboarding">
              <button type="submit" class="btn primary">ОК</button>
            </form>
          </div>
        </div>
        """


_MONTH_NAMES_RU = (
    (1, "Январь"), (2, "Февраль"), (3, "Март"), (4, "Апрель"),
    (5, "Май"), (6, "Июнь"), (7, "Июль"), (8, "Август"),
    (9, "Сентябрь"), (10, "Октябрь"), (11, "Ноябрь"), (12, "Декабрь"),
)


def _month_select_opts(selected_month: int | None) -> str:
    parts = ['<option value="">— не задан —</option>']
    for m_num, m_name in _MONTH_NAMES_RU:
        sel = "selected" if selected_month == m_num else ""
        parts.append(f'<option value="{m_num}" {sel}>{m_name}</option>')
    return "".join(parts)
# BUILD_END: bld-20261231T1210Z-7b2e4d9a | smart_ic_local_bridge/src/ui_common.py | surface onboarding.html read error instead of silent pass
