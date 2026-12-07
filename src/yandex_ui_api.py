# FILE_BUILD: bld-20261207T1248Z-5e2a7c91 | src/yandex_ui_api.py
import math
from typing import Any

from storage import append_log, load_ic_devices, upsert_ic_device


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


def build_yandex_devices(devices: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for dev in devices:
        if not isinstance(dev, dict):
            continue
        dev_id = str(dev.get("device_id") or dev.get("id") or "").strip()
        if not dev_id:
            continue
        out.append(
            {
                "id": dev_id,
                "name": str(dev.get("device_name") or f"AC {dev_id[:6]}").strip(),
                "type": "devices.types.thermostat.ac",
                "capabilities": [
                    {
                        "type": "devices.capabilities.on_off",
                        "retrievable": True,
                        "reportable": True,
                    },
                    {
                        "type": "devices.capabilities.range",
                        "retrievable": True,
                        "reportable": True,
                        "parameters": {
                            "instance": "temperature",
                            "unit": "unit.temperature.celsius",
                            "range": {"min": 16, "max": 30, "precision": 0.5},
                        },
                    },
                    {
                        "type": "devices.capabilities.mode",
                        "retrievable": True,
                        "reportable": True,
                        "parameters": {
                            "instance": "thermostat",
                            "modes": [
                                {"value": "heat"},
                                {"value": "cool"},
                            ],
                        },
                    },
                    {
                        "type": "devices.capabilities.toggle",
                        "retrievable": True,
                        "reportable": True,
                        "parameters": {
                            "instance": "pause",
                        },
                    },
                ],
                "properties": [
                    {
                        "type": "devices.properties.float",
                        "retrievable": True,
                        "reportable": True,
                        "parameters": {"instance": "temperature", "unit": "unit.temperature.celsius"},
                    },
                    {
                        "type": "devices.properties.float",
                        "retrievable": True,
                        "reportable": True,
                        "parameters": {"instance": "humidity", "unit": "unit.percent"},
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
    target_ids = [str(d.get("id")) for d in req_devices if isinstance(d, dict) and d.get("id")]
    if not target_ids:
        target_ids = list(by_id.keys())

    out_devices: list[dict[str, Any]] = []
    for dev_id in target_ids:
        dev = by_id.get(dev_id)
        if not dev:
            out_devices.append({"id": dev_id, "error_code": "DEVICE_NOT_FOUND"})
            continue

        is_on = bool(dev.get("assumed_is_on", False))
        season = str(dev.get("season_mode") or "winter").lower()
        thermostat_mode = "cool" if season == "summer" else "heat"
        target_temp = dev.get("target_temp_c")
        if not _is_valid_number(target_temp):
            target_temp = 24.0
        vacation = bool(dev.get("vacation_mode", False))

        caps: list[dict[str, Any]] = [
            {"type": "devices.capabilities.on_off", "state": {"instance": "on", "value": is_on}},
            {
                "type": "devices.capabilities.range",
                "state": {"instance": "temperature", "value": float(target_temp)},
            },
            {
                "type": "devices.capabilities.mode",
                "state": {"instance": "thermostat", "value": thermostat_mode},
            },
            {
                "type": "devices.capabilities.toggle",
                "state": {"instance": "pause", "value": vacation},
            },
        ]

        props: list[dict[str, Any]] = []
        if _is_valid_number(dev.get("temperature_c"), positive_only=False):
            props.append(
                {
                    "type": "devices.properties.float",
                    "state": {"instance": "temperature", "value": float(dev["temperature_c"])},
                }
            )
        if _is_valid_number(dev.get("humidity_pct"), positive_only=True):
            props.append(
                {
                    "type": "devices.properties.float",
                    "state": {"instance": "humidity", "value": float(dev["humidity_pct"])},
                }
            )

        item: dict[str, Any] = {"id": dev_id, "capabilities": caps}
        if props:
            item["properties"] = props
        out_devices.append(item)

    append_log(
        user_id,
        "uya_query",
        {"request_id": request_id, "requested_ids": target_ids, "found": len(out_devices)},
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
        dev_id = str(item.get("id") or "").strip()
        if not dev_id:
            continue
        dev = by_id.get(dev_id)
        if not dev:
            out_devices.append({"id": dev_id, "error_code": "DEVICE_NOT_FOUND"})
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
            elif cap_type == "devices.capabilities.range" and instance == "temperature":
                if _is_valid_number(val):
                    dev["target_temp_c"] = float(val)
            elif cap_type == "devices.capabilities.mode" and instance == "thermostat":
                mode_val = str(val or "").strip().lower()
                if mode_val in ("heat", "cool"):
                    dev["season_mode"] = "summer" if mode_val == "cool" else "winter"
            elif cap_type == "devices.capabilities.toggle" and instance == "pause":
                dev["vacation_mode"] = bool(val)
                if dev["vacation_mode"]:
                    dev["assumed_is_on"] = False

        saved = upsert_ic_device(user_id, dev, wait_timeout=1.5)
        action_res = {"status": "DONE"} if saved else {"status": "ERROR", "error_code": "INTERNAL_ERROR"}
        caps_out = [
            {
                "type": c_type,
                "state": {"instance": inst, "action_result": action_res},
            }
            for c_type, inst, _ in cap_meta
        ]
        out_devices.append({"id": dev_id, "capabilities": caps_out})
        recorded_cmds.append(
            {
                "device_id": dev_id,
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
# BUILD_END: bld-20261207T1248Z-5e2a7c91 | src/yandex_ui_api.py | Yandex Smart Home discovery, query, action, unlink handlers for smart-ic
