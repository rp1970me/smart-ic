# FILE_BUILD: bld-20261208T0926Z-8e4b2c19 | src/yandex_ui_api.py
import math
from typing import Any

from storage import append_log, load_ic_devices, upsert_ic_device

_UYA_ID_PREFIX = "ic:"


def _is_valid_number(val: Any, positive_only: bool = False) -> bool:
    if val is None or isinstance(val, bool):
        return False
    try:
        num = float(val)
        if not math.isfinite(num):
            return False
        if positive_only and num <= 0:
            return False
        return True
    except (TypeError, ValueError):
        return False


def _to_uya_id(device_id: str) -> str:
    clean = str(device_id or "").strip()
    if not clean:
        return ""
    if clean.startswith(_UYA_ID_PREFIX):
        return clean
    return f"{_UYA_ID_PREFIX}{clean}"


def _from_uya_id(external_id: str) -> str:
    clean = str(external_id or "").strip()
    if clean.startswith(_UYA_ID_PREFIX):
        return clean[len(_UYA_ID_PREFIX) :]
    return clean


def build_yandex_devices(devices: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for dev in devices:
        if not isinstance(dev, dict):
            continue
        raw_id = str(dev.get("device_id") or dev.get("id") or "").strip()
        internal_id = _from_uya_id(raw_id)
        if not internal_id:
            continue
        raw_name = str(dev.get("device_name") or f"AC {internal_id[:6]}").strip()
        if raw_name.lower().startswith(("умный ", "smart ")):
            display_name = raw_name
        else:
            display_name = f"Умный {raw_name}"
        out.append(
            {
                "id": _to_uya_id(internal_id),
                "name": display_name,
                "type": "devices.types.thermostat.ac",
                "capabilities": [
                    {
                        "type": "devices.capabilities.on_off",
                        "retrievable": True,
                        "reportable": True,
                    },
                ],
                "properties": [
                    {
                        "type": "devices.properties.float",
                        "retrievable": True,
                        "reportable": True,
                        "parameters": {"instance": "temperature", "unit": "unit.temperature.celsius"},
                    },
                ],
            }
        )
    return out


def handle_discovery(
    user_id: str,
    request_id: str,
    session: dict[str, Any] | None = None,
) -> dict[str, Any]:
    devices = load_ic_devices(user_id, wait_timeout=1.5)
    yandex_devices = build_yandex_devices(devices)
    append_log(
        user_id,
        "uya_discovery",
        {"request_id": request_id, "devices_count": len(yandex_devices)},
        level="debug",
    )
    return {
        "request_id": request_id,
        "payload": {
            "user_id": user_id,
            "devices": yandex_devices,
        },
    }


def handle_query(
    user_id: str,
    request_id: str,
    payload: dict[str, Any],
    session: dict[str, Any] | None = None,
) -> dict[str, Any]:
    devices = load_ic_devices(user_id, wait_timeout=1.5)
    by_id = {str(d["device_id"]): d for d in devices if d.get("device_id")}

    req_payload = payload.get("payload") if isinstance(payload.get("payload"), dict) else payload
    req_devices = req_payload.get("devices") if isinstance(req_payload.get("devices"), list) else []
    target_ext_ids = [str(d.get("id")).strip() for d in req_devices if isinstance(d, dict) and d.get("id")]
    if not target_ext_ids:
        target_ext_ids = [_to_uya_id(k) for k in by_id.keys()]

    out_devices: list[dict[str, Any]] = []
    for ext_id in target_ext_ids:
        internal_id = _from_uya_id(ext_id)
        dev = by_id.get(internal_id)
        if not dev:
            out_devices.append({"id": ext_id, "error_code": "DEVICE_NOT_FOUND"})
            continue

        is_on = bool(dev.get("assumed_is_on", False))

        caps: list[dict[str, Any]] = [
            {"type": "devices.capabilities.on_off", "state": {"instance": "on", "value": is_on}},
        ]

        props: list[dict[str, Any]] = []
        if _is_valid_number(dev.get("temperature_c"), positive_only=False):
            props.append(
                {
                    "type": "devices.properties.float",
                    "state": {"instance": "temperature", "value": float(dev["temperature_c"])},
                }
            )

        item: dict[str, Any] = {"id": ext_id, "capabilities": caps}
        if props:
            item["properties"] = props
        out_devices.append(item)

    append_log(
        user_id,
        "uya_query",
        {"request_id": request_id, "requested_ids": target_ext_ids, "found": len(out_devices)},
        level="debug",
    )
    return {
        "request_id": request_id,
        "payload": {"devices": out_devices},
    }


def handle_action(
    user_id: str,
    request_id: str,
    payload: dict[str, Any],
    session: dict[str, Any] | None = None,
) -> dict[str, Any]:
    devices = load_ic_devices(user_id, wait_timeout=1.5)
    by_id = {str(d["device_id"]): dict(d) for d in devices if d.get("device_id")}

    req_payload = payload.get("payload") if isinstance(payload.get("payload"), dict) else payload
    req_devices = req_payload.get("devices") if isinstance(req_payload.get("devices"), list) else []

    out_devices: list[dict[str, Any]] = []
    recorded_cmds: list[dict[str, Any]] = []

    for item in req_devices:
        if not isinstance(item, dict):
            continue
        ext_id = str(item.get("id") or "").strip()
        if not ext_id:
            continue
        internal_id = _from_uya_id(ext_id)
        dev = by_id.get(internal_id)
        if not dev:
            out_devices.append({"id": ext_id, "error_code": "DEVICE_NOT_FOUND"})
            continue

        caps_in = item.get("capabilities") if isinstance(item.get("capabilities"), list) else []
        cap_meta: list[tuple[str, str, Any]] = []

        for cap in caps_in:
            if not isinstance(cap, dict):
                continue
            cap_type = str(cap.get("type") or "")
            st = cap.get("state") if isinstance(cap.get("state"), dict) else {}
            instance = str(st.get("instance") or "")
            val = st.get("value")
            cap_meta.append((cap_type, instance, val))

            if cap_type == "devices.capabilities.on_off" and instance == "on":
                dev["assumed_is_on"] = bool(val)

        saved = upsert_ic_device(user_id, dev, wait_timeout=1.5)
        action_res = {"status": "DONE"} if saved else {"status": "ERROR", "error_code": "INTERNAL_ERROR"}
        caps_out = [
            {
                "type": c_type,
                "state": {"instance": inst, "action_result": action_res},
            }
            for c_type, inst, _ in cap_meta
        ]
        out_devices.append({"id": ext_id, "capabilities": caps_out})
        recorded_cmds.append(
            {
                "device_id": internal_id,
                "external_id": ext_id,
                "capabilities": [{"type": t, "instance": i, "value": v} for t, i, v in cap_meta],
                "saved_to_ydb": saved,
                "mode": "stub_no_ir",
            }
        )

    append_log(
        user_id,
        "uya_action",
        {"request_id": request_id, "commands": recorded_cmds},
        level="debug",
    )
    return {
        "request_id": request_id,
        "payload": {"devices": out_devices},
    }


def handle_unlink(user_id: str, request_id: str) -> dict[str, Any]:
    append_log(user_id, "uya_unlink", {"request_id": request_id}, level="info")
    return {"request_id": request_id}
# BUILD_END: bld-20261208T0926Z-8e4b2c19 | src/yandex_ui_api.py | isolate external UYA device IDs with ic: prefix