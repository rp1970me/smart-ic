# FILE_BUILD: bld-20261231T1210Z-7b2e4d9a | smart_ic_local_bridge/src/web_ui_common.py
import json
import urllib.parse
from dataclasses import dataclass
from typing import Any

from ha_client import DeviceGateway
from local_storage import StateStore


_CMD_FIELDS = {
    "on_winter": ("ir_pronto_winter", "ir_b64_winter"),
    "on_summer": ("ir_pronto_summer", "ir_b64_summer"),
    "off": ("ir_pronto_off", "ir_b64_off"),
}


def _html_response(body: str, status_code: int = 200, headers: dict[str, str] | None = None) -> dict[str, Any]:
    hdrs = {"Content-Type": "text/html; charset=utf-8"}
    if headers:
        hdrs.update(headers)
    return {"statusCode": status_code, "headers": hdrs, "body": body}


def _redirect_response(location: str, extra_headers: dict[str, str] | None = None) -> dict[str, Any]:
    hdrs = {"Location": location, "Content-Type": "text/plain; charset=utf-8"}
    if extra_headers:
        hdrs.update(extra_headers)
    return {"statusCode": 302, "headers": hdrs, "body": ""}


def _parse_form(body_text: str) -> dict[str, str]:
    raw = urllib.parse.parse_qs(str(body_text or ""), keep_blank_values=True)
    return {k: v[0] if v else "" for k, v in raw.items()}


@dataclass
class _PostCtx:
    store: StateStore
    gateway: DeviceGateway
    form: dict[str, str]
    action: str
    base_path: str
    tab: str
    interval: str
    dev_id: str
    pair_id: str
    view: str
    ac_alias: str
    selected_remote_alias: str
    selected_ac_alias: str
    open_remote_box: bool = False
    open_ac_box: bool = False
    room_alias: str = ""
    section: str = ""
    remote_alias: str = ""
    msg: str = ""
    lvl: str = "ok"
    pair_code: str = ""
    val_res: dict[str, Any] | None = None


def _resolve_target_ac(ctx: _PostCtx) -> str:
    if ctx.ac_alias:
        return ctx.ac_alias
    if not ctx.dev_id:
        return ""
    dev = ctx.store.get_device_state(ctx.dev_id) or {}
    return str(dev.get("ac_alias") or dev.get("ir_device_name") or ctx.dev_id).strip()


def _parse_json_dict_safe(raw: Any) -> dict[str, Any]:
    try:
        obj = json.loads(raw or "{}")
        return obj if isinstance(obj, dict) else {}
    except (json.JSONDecodeError, TypeError):
        return {}

# BUILD_END: bld-20261231T1210Z-7b2e4d9a | smart_ic_local_bridge/src/web_ui_common.py | extract shared web_ui context and response helpers
