# FILE_BUILD: bld-20270101T1025Z-7a4e2c1b | smart_ic_local_bridge/src/ha_client.py
import base64
import contextlib
import json
import math
import os
import socket
import ssl
import struct
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from config import SANDBOX_MODE


def _parse_ha_float(raw: Any) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    s = str(raw).strip().lower()
    if not s or s in ("unavailable", "unknown", "none", "null", "nan"):
        return None
    try:
        val = float(s)
        return val if math.isfinite(val) else None
    except (TypeError, ValueError):
        return None


def _is_state_available(state_obj: dict[str, Any] | None) -> bool:
    if not isinstance(state_obj, dict):
        return False
    st = str(state_obj.get("state") or "").strip().lower()
    return st not in ("", "unavailable", "unknown")


def pronto_to_tuya_b64(pronto_hex: str) -> str:
    """Convert Pronto Hex string (HAIR native format) to Tuya raw b64:... command."""
    tokens = str(pronto_hex or "").strip().split()
    if len(tokens) < 6:
        raise ValueError("Pronto Hex too short")
    try:
        words = [int(tok, 16) for tok in tokens]
    except ValueError as exc:
        raise ValueError(f"Invalid hex token in Pronto code: {exc}") from exc
    if words[0] != 0 or words[1] <= 0:
        raise ValueError("Unsupported Pronto Hex header")
    period_us = words[1] * 0.241246
    timings = words[4:]
    if len(timings) < 2:
        raise ValueError("Pronto Hex contains no pulse timings")
    raw_bytes = bytearray()
    for w in timings:
        us = max(1, min(65535, round(w * period_us)))
        raw_bytes.extend(struct.pack("<H", us))
    return "b64:" + base64.b64encode(bytes(raw_bytes)).decode("ascii")


def resolve_ir_b64(pronto_hex: str = "", b64_code: str = "") -> str:
    b64_clean = str(b64_code or "").strip()
    if b64_clean:
        return b64_clean if b64_clean.startswith("b64:") else f"b64:{b64_clean}"
    pronto_clean = str(pronto_hex or "").strip()
    if pronto_clean:
        return pronto_to_tuya_b64(pronto_clean)
    return ""


def _ws_read_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("WebSocket connection closed unexpectedly")
        buf.extend(chunk)
    return bytes(buf)


def _ws_send_frame(sock: socket.socket, payload: bytes, opcode: int = 0x1) -> None:
    mask_key = os.urandom(4)
    length = len(payload)
    header = bytearray([0x80 | (opcode & 0x0F)])
    if length < 126:
        header.append(0x80 | length)
    elif length < 65536:
        header.append(0x80 | 126)
        header.extend(struct.pack("!H", length))
    else:
        header.append(0x80 | 127)
        header.extend(struct.pack("!Q", length))
    header.extend(mask_key)
    masked = bytes(b ^ mask_key[i % 4] for i, b in enumerate(payload))
    sock.sendall(bytes(header) + masked)


def _ws_recv_frame(sock: socket.socket) -> tuple[bool, int, bytes]:
    b1, b2 = _ws_read_exact(sock, 2)
    fin = bool(b1 & 0x80)
    opcode = b1 & 0x0F
    masked = bool(b2 & 0x80)
    length = b2 & 0x7F
    if length == 126:
        length = struct.unpack("!H", _ws_read_exact(sock, 2))[0]
    elif length == 127:
        length = struct.unpack("!Q", _ws_read_exact(sock, 8))[0]
    mask_key = _ws_read_exact(sock, 4) if masked else b""
    payload = _ws_read_exact(sock, length) if length > 0 else b""
    if masked and mask_key:
        payload = bytes(b ^ mask_key[i % 4] for i, b in enumerate(payload))
    return fin, opcode, payload


def _ws_recv_text(sock: socket.socket) -> str:
    chunks: list[bytes] = []
    while True:
        fin, opcode, payload = _ws_recv_frame(sock)
        if opcode == 0x8:
            raise ConnectionError("WebSocket closed by server")
        if opcode == 0x9:
            _ws_send_frame(sock, payload, opcode=0xA)
            continue
        if opcode == 0xA:
            continue
        if opcode in (0x0, 0x1, 0x2):
            chunks.append(payload)
            if fin:
                return b"".join(chunks).decode("utf-8", errors="replace")


class DeviceGateway:
    """Thin Home Assistant REST & WebSocket adapter for IR remotes and climate sensors."""

    def __init__(
        self,
        ha_url: str | None = None,
        ha_token: str | None = None,
        timeout: float = 10.0,
        sandbox_mode: bool | None = None,
    ) -> None:
        env_ha_url = os.environ.get("HA_URL", "").strip()
        env_sup_tok = os.environ.get("SUPERVISOR_TOKEN", "").strip()
        default_url = env_ha_url or "http://supervisor/core"
        default_token = os.environ.get("HA_TOKEN", "").strip() or env_sup_tok
        self._ha_url_explicit = bool((ha_url if ha_url is not None else env_ha_url).strip() or env_sup_tok)
        self.ha_url = (ha_url if ha_url is not None else default_url).rstrip("/")
        self.ha_token = ha_token if ha_token is not None else default_token
        self.timeout = float(timeout)
        self.sandbox_mode = SANDBOX_MODE if sandbox_mode is None else bool(sandbox_mode)
        self._catalog_lock = threading.Lock()
        self._catalog_cache: dict[str, Any] | None = None
        self._catalog_cache_ts: float = 0.0
        self._catalog_ttl_sec: float = 60.0
        self._location_name_cache: str = ""
        self._location_name_ts: float = 0.0
        self._location_ttl_sec: float = 300.0

    def invalidate_catalog_cache(self) -> None:
        with self._catalog_lock:
            self._catalog_cache = None
            self._catalog_cache_ts = 0.0

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if self.ha_token:
            headers["Authorization"] = f"Bearer {self.ha_token}"
        return headers

    def _rest_json(
        self,
        path: str,
        method: str = "GET",
        body: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> tuple[int, Any]:
        url = f"{self.ha_url}{path}"
        req_timeout = self.timeout if timeout is None else max(0.2, float(timeout))
        data_bytes = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        req = urllib.request.Request(url, data=data_bytes, headers=self._headers(), method=method.upper())
        try:
            with urllib.request.urlopen(req, timeout=req_timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                return resp.status, json.loads(raw) if raw.strip() else {}
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
            try:
                parsed = json.loads(raw) if raw.strip() else {"error": raw}
            except (json.JSONDecodeError, TypeError, ValueError):
                parsed = {"error": raw or str(exc)}
            return exc.code, parsed
        except Exception as exc:
            return 0, {"error": str(exc)}

    def _safe_ha_target(self) -> str:
        raw = str(self.ha_url or "").strip()
        if not raw:
            return ""
        try:
            parts = urllib.parse.urlsplit(raw)
            if parts.scheme and parts.hostname:
                port_s = f":{parts.port}" if parts.port else ""
                base_p = parts.path.rstrip("/")
                return f"{parts.scheme}://{parts.hostname}{port_s}{base_p}"
        except ValueError:
            pass
        return raw

    def ping_status(self, timeout: float = 2.5) -> dict[str, Any]:
        if not self._ha_url_explicit:
            return {"ha_ok": None, "ha_target": "", "ha_error": "Не настроен HA_URL"}
        target = self._safe_ha_target()
        req_timeout = max(0.2, float(timeout))
        status, data = self._rest_json("/api/", timeout=req_timeout)
        if status == 200 and isinstance(data, dict):
            return {"ha_ok": True, "ha_target": target, "ha_error": ""}
        if status in (401, 403):
            return {"ha_ok": False, "ha_target": target, "ha_error": f"HTTP {status}: проверьте HA_TOKEN"}
        if status > 0:
            err_msg = str((data or {}).get("error") or "ошибка ответа HA") if isinstance(data, dict) else "ошибка ответа HA"
            return {"ha_ok": False, "ha_target": target, "ha_error": f"HTTP {status}: {err_msg[:120]}"}
        raw_err = str((data or {}).get("error") or "") if isinstance(data, dict) else ""
        low = raw_err.lower()
        if "timed out" in low or "timeout" in low:
            ha_err = f"Таймаут ({req_timeout:g} с)"
        elif any(k in low for k in ("name or service not known", "temporary failure in name resolution", "nodename nor servname", "getaddrinfo")):
            try:
                host = urllib.parse.urlsplit(self.ha_url).hostname or self.ha_url
            except ValueError:
                host = self.ha_url
            ha_err = f"DNS: не найден хост {host}"
        elif "connection refused" in low:
            ha_err = "Соединение отклонено"
        else:
            ha_err = raw_err[:140] or "Ошибка соединения"
        return {"ha_ok": False, "ha_target": target, "ha_error": ha_err}

    def ping(self) -> bool:
        status, data = self._rest_json("/api/")
        return status == 200 and isinstance(data, dict)

    def get_location_name(self) -> str:
        now = time.monotonic()
        with self._catalog_lock:
            if self._location_name_ts > 0 and (now - self._location_name_ts) < self._location_ttl_sec:
                return self._location_name_cache
        status, data = self._rest_json("/api/config")
        if status == 200 and isinstance(data, dict):
            loc = str(data.get("location_name") or "").strip()
            with self._catalog_lock:
                self._location_name_cache = loc
                self._location_name_ts = time.monotonic()
            return loc
        with self._catalog_lock:
            return self._location_name_cache

    def get_states(self) -> list[dict[str, Any]]:
        status, data = self._rest_json("/api/states")
        if status == 200 and isinstance(data, list):
            return [x for x in data if isinstance(x, dict)]
        return []

    def get_state(self, entity_id: str) -> dict[str, Any] | None:
        eid = str(entity_id or "").strip()
        if not eid:
            return None
        status, data = self._rest_json(f"/api/states/{urllib.parse.quote(eid, safe='.')}")
        if status == 200 and isinstance(data, dict):
            return data
        return None

    def call_service(
        self,
        domain: str,
        service: str,
        data: dict[str, Any],
        *,
        max_attempts: int = 3,
    ) -> tuple[bool, dict[str, Any]]:
        if self.sandbox_mode:
            return True, {"status": 200, "elapsed_ms": 0.0, "sandbox": True, "resp": {"sandbox_blocked": True, "domain": domain, "service": service, "data": data}}
        t0 = time.monotonic()
        attempts = max(1, int(max_attempts))
        status = 0
        resp: Any = {}
        used = 0
        for attempt in range(1, attempts + 1):
            used = attempt
            status, resp = self._rest_json(f"/api/services/{domain}/{service}", method="POST", body=data)
            if status in (200, 201):
                break
            if status != 0 and status < 500:
                break
            if attempt < attempts:
                time.sleep(0.5 * attempt)
        elapsed_ms = round((time.monotonic() - t0) * 1000.0, 1)
        ok = status in (200, 201)
        meta: dict[str, Any] = {"status": status, "elapsed_ms": elapsed_ms, "resp": resp}
        if used > 1:
            meta["attempts"] = used
        return ok, meta

    def _ws_url_parts(self) -> tuple[bool, str, int, str]:
        parsed = urllib.parse.urlparse(self.ha_url)
        use_tls = parsed.scheme == "https"
        host = parsed.hostname or "localhost"
        port = parsed.port or (443 if use_tls else 80)
        base_path = parsed.path.rstrip("/")
        ws_path = f"{base_path}/api/websocket" if base_path else "/api/websocket"
        return use_tls, host, port, ws_path

    def ws_commands(self, commands: list[dict[str, Any]]) -> list[Any]:
        if not commands:
            return []
        use_tls, host, port, ws_path = self._ws_url_parts()
        raw_sock = socket.create_connection((host, port), timeout=self.timeout)
        sock: socket.socket = raw_sock
        if use_tls:
            sock = ssl.create_default_context().wrap_socket(raw_sock, server_hostname=host)
        try:
            key = base64.b64encode(os.urandom(16)).decode("ascii")
            handshake = (
                f"GET {ws_path} HTTP/1.1\r\n"
                f"Host: {host}:{port}\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {key}\r\n"
                "Sec-WebSocket-Version: 13\r\n\r\n"
            )
            sock.sendall(handshake.encode("ascii"))
            resp_buf = bytearray()
            while b"\r\n\r\n" not in resp_buf:
                chunk = sock.recv(4096)
                if not chunk:
                    raise ConnectionError("WebSocket handshake failed")
                resp_buf.extend(chunk)
            if b"101" not in bytes(resp_buf).split(b"\r\n", 1)[0]:
                raise ConnectionError("WebSocket upgrade rejected by Home Assistant")

            hello = json.loads(_ws_recv_text(sock))
            if hello.get("type") != "auth_required":
                raise RuntimeError(f"Unexpected HA WS greeting: {hello.get('type')}")

            _ws_send_frame(sock, json.dumps({"type": "auth", "access_token": self.ha_token}).encode("utf-8"))
            auth_res = json.loads(_ws_recv_text(sock))
            if auth_res.get("type") != "auth_ok":
                raise PermissionError("Home Assistant WebSocket authentication failed")

            results: list[Any] = []
            for idx, cmd in enumerate(commands, start=1):
                _ws_send_frame(sock, json.dumps({**cmd, "id": idx}).encode("utf-8"))
                while True:
                    msg = json.loads(_ws_recv_text(sock))
                    if msg.get("id") == idx and msg.get("type") == "result":
                        if not msg.get("success", False):
                            raise RuntimeError(f"HA WS command {cmd.get('type')} failed: {msg.get('error')}")
                        results.append(msg.get("result"))
                        break
            return results
        finally:
            with contextlib.suppress(OSError):
                sock.close()

    def fetch_registries(self) -> dict[str, Any]:
        devices, entities, areas = self.ws_commands(
            [
                {"type": "config/device_registry/list"},
                {"type": "config/entity_registry/list"},
                {"type": "config/area_registry/list"},
            ]
        )
        return {
            "devices": [x for x in (devices or []) if isinstance(x, dict)],
            "entities": [x for x in (entities or []) if isinstance(x, dict)],
            "areas": [x for x in (areas or []) if isinstance(x, dict)],
        }

    def list_available_devices(
        self,
        registries: dict[str, Any] | None = None,
        *,
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        if registries is None and not force_refresh:
            with self._catalog_lock:
                if (
                    self._catalog_cache is not None
                    and (time.monotonic() - self._catalog_cache_ts) < self._catalog_ttl_sec
                ):
                    return self._catalog_cache

        regs = registries or self.fetch_registries()
        states = {str(s.get("entity_id") or ""): s for s in self.get_states()}
        areas_by_id = {str(a.get("area_id") or ""): str(a.get("name") or "") for a in regs.get("areas", [])}
        entities_by_dev: dict[str, list[dict[str, Any]]] = {}
        for ent in regs.get("entities", []):
            did = str(ent.get("device_id") or "").strip()
            if did and not ent.get("disabled_by"):
                entities_by_dev.setdefault(did, []).append(ent)

        ir_remotes: list[dict[str, Any]] = []
        climate_sensors: list[dict[str, Any]] = []
        dev_meta_by_id: dict[str, dict[str, str]] = {}

        for dev in regs.get("devices", []):
            if dev.get("disabled_by"):
                continue
            did = str(dev.get("id") or "").strip()
            if not did:
                continue
            dev_name = str(dev.get("name_by_user") or dev.get("name") or did).strip()
            dev_area_id = str(dev.get("area_id") or "").strip()
            area_name = areas_by_id.get(dev_area_id, "")
            dev_meta_by_id[did] = {"area_id": dev_area_id, "area_name": area_name, "name": dev_name}
            ents = entities_by_dev.get(did, [])

            remotes: list[str] = []
            temp_sensors: list[str] = []
            hum_sensors: list[str] = []
            for e in ents:
                eid = str(e.get("entity_id") or "").strip()
                if not eid:
                    continue
                domain = eid.split(".", 1)[0]
                st_obj = states.get(eid) or {}
                attrs = st_obj.get("attributes") if isinstance(st_obj.get("attributes"), dict) else {}
                dclass = str(attrs.get("device_class") or e.get("original_device_class") or "").strip().lower()
                if domain == "remote":
                    remotes.append(eid)
                elif domain == "sensor":
                    if dclass == "temperature" or eid.endswith("_temperature"):
                        temp_sensors.append(eid)
                    elif dclass == "humidity" or eid.endswith("_humidity"):
                        hum_sensors.append(eid)

            if remotes:
                remotes.sort(key=lambda x: (0 if x.startswith("remote.") else 1, x))
                ir_remotes.append(
                    {
                        "ha_device_id": did,
                        "name": dev_name,
                        "area_id": dev_area_id,
                        "area_name": area_name,
                        "remote_entities": remotes,
                        "default_remote_entity": remotes[0],
                        "needs_mapping": len(remotes) > 1,
                    }
                )
            if temp_sensors:
                climate_sensors.append(
                    {
                        "ha_device_id": did,
                        "name": dev_name,
                        "area_id": dev_area_id,
                        "area_name": area_name,
                        "temperature_entities": temp_sensors,
                        "humidity_entities": hum_sensors,
                        "default_temperature_sensor": temp_sensors[0],
                        "default_humidity_sensor": hum_sensors[0] if hum_sensors else "",
                        "needs_mapping": len(temp_sensors) > 1,
                    }
                )

        remote_states = {
            eid: str((st_obj or {}).get("state") or "unknown").strip().lower()
            for eid, st_obj in states.items()
            if eid.startswith("remote.")
        }
        sensor_states = {
            eid: str((st_obj or {}).get("state") or "unknown").strip().lower()
            for eid, st_obj in states.items()
            if eid.startswith("sensor.")
        }
        ent_meta_by_id = {
            str(e.get("entity_id") or "").strip(): {
                "device_id": str(e.get("device_id") or "").strip(),
                "entity_category": str(e.get("entity_category") or "").strip().lower(),
                "original_device_class": str(e.get("original_device_class") or "").strip().lower(),
                "area_id": str(e.get("area_id") or "").strip(),
            }
            for e in regs.get("entities", [])
            if e.get("entity_id") and not e.get("disabled_by")
        }
        weather_entities: list[dict[str, Any]] = []
        temperature_sensors: list[dict[str, Any]] = []
        room_sensor_candidates: list[dict[str, Any]] = []
        for eid, st_obj in sorted(states.items()):
            attrs = st_obj.get("attributes") if isinstance(st_obj.get("attributes"), dict) else {}
            fname = str(attrs.get("friendly_name") or eid).strip()
            st_str = str(st_obj.get("state") or "unknown").strip()
            if eid.startswith("weather."):
                avail = _is_state_available(st_obj)
                t_val = _parse_ha_float(attrs.get("temperature")) if avail else None
                weather_entities.append(
                    {
                        "entity_id": eid,
                        "name": fname,
                        "state": st_str,
                        "temperature": t_val,
                        "humidity": _parse_ha_float(attrs.get("humidity")) if avail else None,
                        "pressure": _parse_ha_float(attrs.get("pressure")) if avail else None,
                        "pressure_unit": str(attrs.get("pressure_unit") or "hPa"),
                        "wind_speed": _parse_ha_float(attrs.get("wind_speed")) if avail else None,
                        "wind_speed_unit": str(attrs.get("wind_speed_unit") or "м/с"),
                    }
                )
            elif eid.startswith("sensor."):
                emeta = ent_meta_by_id.get(eid) or {}
                dclass = str(attrs.get("device_class") or emeta.get("original_device_class") or "").strip().lower()
                unit = str(attrs.get("unit_of_measurement") or "").strip()
                ecat = str(attrs.get("entity_category") or emeta.get("entity_category") or "").strip().lower()
                low_eid = eid.lower()
                is_sys = any(tok in low_eid for tok in ("cpu_", "_cpu", "processor", "battery_", "_battery", "inside_"))
                unit_ok = (not unit) or (unit in ("°C", "°F", "C", "F", "K", "℃", "℉"))
                if dclass == "temperature" and unit_ok and ecat not in ("diagnostic", "config") and not is_sys:
                    t_val = _parse_ha_float(st_obj.get("state")) if _is_state_available(st_obj) else None
                    temperature_sensors.append(
                        {
                            "entity_id": eid,
                            "name": fname,
                            "state": st_str,
                            "temperature": t_val,
                        }
                    )
                if ecat not in ("diagnostic", "config") and (
                    dclass in ("temperature", "humidity", "carbon_dioxide") or unit.lower() == "ppm"
                ):
                    dev_id = str(emeta.get("device_id") or "")
                    dmeta = dev_meta_by_id.get(dev_id) or {}
                    a_id = str(emeta.get("area_id") or dmeta.get("area_id") or "")
                    a_name = areas_by_id.get(a_id, "") or str(dmeta.get("area_name") or "")
                    room_sensor_candidates.append(
                        {
                            "entity_id": eid,
                            "name": fname,
                            "device_class": dclass or ("carbon_dioxide" if unit.lower() == "ppm" else ""),
                            "unit": unit,
                            "ha_device_id": dev_id,
                            "area_id": a_id,
                            "area_name": a_name,
                            "state": st_str,
                        }
                    )

        catalog_out = {
            "ir_remotes": ir_remotes,
            "climate_sensors": climate_sensors,
            "weather_entities": weather_entities,
            "temperature_sensors": temperature_sensors,
            "room_sensor_candidates": room_sensor_candidates,
            "areas": regs.get("areas", []),
            "remote_states": remote_states,
            "sensor_states": sensor_states,
        }
        if registries is None:
            with self._catalog_lock:
                self._catalog_cache = catalog_out
                self._catalog_cache_ts = time.monotonic()
        return catalog_out

    def resolve_pair_entities(
        self,
        remote_ha_device_id: str,
        sensor_ha_device_id: str,
        catalog: dict[str, Any] | None = None,
        entity_mapping: dict[str, Any] | None = None,
    ) -> dict[str, str]:
        em = entity_mapping if isinstance(entity_mapping, dict) else {}
        out = {
            "remote_entity": str(em.get("remote_entity") or "").strip(),
            "temperature_sensor": str(em.get("temperature_sensor") or "").strip(),
            "humidity_sensor": str(em.get("humidity_sensor") or "").strip(),
        }
        if out["remote_entity"] and out["temperature_sensor"]:
            return out
        cat = catalog or self.list_available_devices()
        if not out["remote_entity"] and remote_ha_device_id:
            for item in cat.get("ir_remotes", []):
                if item.get("ha_device_id") == remote_ha_device_id:
                    out["remote_entity"] = str(item.get("default_remote_entity") or "")
                    break
        sens_lookup_id = sensor_ha_device_id or remote_ha_device_id
        if sens_lookup_id:
            for item in cat.get("climate_sensors", []):
                if item.get("ha_device_id") == sens_lookup_id:
                    if not out["temperature_sensor"]:
                        out["temperature_sensor"] = str(item.get("default_temperature_sensor") or "")
                    if not out["humidity_sensor"]:
                        out["humidity_sensor"] = str(item.get("default_humidity_sensor") or "")
                    break
        return out

    def read_pair_telemetry(
        self,
        pair_entities: dict[str, str],
        states_by_id: dict[str, dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        def _get(eid: str) -> dict[str, Any] | None:
            if not eid:
                return None
            if states_by_id is not None:
                return states_by_id.get(eid)
            return self.get_state(eid)

        rem_eid = str(pair_entities.get("remote_entity") or "").strip()
        temp_eid = str(pair_entities.get("temperature_sensor") or "").strip()
        hum_eid = str(pair_entities.get("humidity_sensor") or "").strip()

        rem_obj = _get(rem_eid)
        temp_obj = _get(temp_eid)
        hum_obj = _get(hum_eid)

        rem_available = _is_state_available(rem_obj)
        rem_state = str((rem_obj or {}).get("state") or "unknown").strip().lower()
        temp_c = _parse_ha_float((temp_obj or {}).get("state")) if _is_state_available(temp_obj) else None
        hum_pct = _parse_ha_float((hum_obj or {}).get("state")) if _is_state_available(hum_obj) else None

        return {
            "remote_available": rem_available,
            "remote_state": rem_state,
            "temperature_c": temp_c,
            "humidity_pct": hum_pct,
        }

    def learn_ir_command(
        self,
        remote_entity: str,
        ir_device_name: str,
        command_name: str,
    ) -> dict[str, Any]:
        eid = str(remote_entity or "").strip()
        dev_name = str(ir_device_name or "").strip()
        cmd = str(command_name or "").strip()
        if not eid or not dev_name or not cmd:
            return {"ok": False, "error": "missing_ir_learn_params"}
        st = self.get_state(eid)
        if not _is_state_available(st):
            return {"ok": False, "unavailable": True, "error": "remote_unavailable"}
        ok, meta = self.call_service("remote", "learn_command", {"entity_id": eid, "device": dev_name, "command": cmd})
        return {"ok": ok, **meta}

    def send_ir_command(
        self,
        remote_entity: str,
        ir_device_name: str = "",
        command_name: str = "",
        *,
        pronto_hex: str = "",
        b64_code: str = "",
        states_by_id: dict[str, dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        eid = str(remote_entity or "").strip()
        if not eid:
            return {"ok": False, "error": "missing_remote_entity"}
        st = states_by_id.get(eid) if states_by_id is not None else self.get_state(eid)
        if not _is_state_available(st):
            return {"ok": False, "unavailable": True, "error": "remote_unavailable"}

        try:
            eff_b64 = resolve_ir_b64(pronto_hex=pronto_hex, b64_code=b64_code)
        except ValueError as exc:
            return {"ok": False, "error": f"invalid_pronto_hex: {exc}"}

        if eff_b64:
            ok, meta = self.call_service("remote", "send_command", {"entity_id": eid, "command": eff_b64})
            return {"ok": ok, "mode": "b64", **meta}

        dev_name = str(ir_device_name or "").strip()
        cmd = str(command_name or "").strip()
        if not dev_name or not cmd:
            return {"ok": False, "error": "missing_ir_command_config"}
        ok, meta = self.call_service("remote", "send_command", {"entity_id": eid, "device": dev_name, "command": cmd})
        return {"ok": ok, "mode": "named", **meta}
# BUILD_END: bld-20270101T1025Z-7a4e2c1b | smart_ic_local_bridge/src/ha_client.py | add ping_status(timeout=2.5) with ha_target and ha_error
