# FILE_BUILD: bld-20261224T0950Z-4a8e2c1d | smart_ic_local_bridge/src/storage_rooms.py
import hashlib
import json
import math
from typing import Any

from storage_helpers import _parse_json_dict, _utc_iso, safe_float
import re


_CYR_MAP = {
    'а':'a','б':'b','в':'v','г':'g','д':'d','е':'e','ё':'e','ж':'zh','з':'z','и':'i','й':'y',
    'к':'k','л':'l','м':'m','н':'n','о':'o','п':'p','р':'r','с':'s','т':'t','у':'u','ф':'f',
    'х':'h','ц':'ts','ч':'ch','ш':'sh','щ':'sch','ъ':'','ы':'y','ь':'','э':'e','ю':'yu','я':'ya',
}
def _norm_room_alias(raw: str) -> str:
    s = ''.join(_CYR_MAP.get(ch, ch) for ch in str(raw or '').strip().lower())
    s = re.sub(r'[^a-z0-9_]+', '_', s).strip('_')
    return s

def _opt_pos_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool) or str(val).strip() == "":
        return None
    num = safe_float(val, float("nan"))
    if not math.isfinite(num) or num < 0:
        return None
    return round(num, 2)


class _RoomsMixin:
    def list_sensor_types(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM ic_sensor_types ORDER BY sort_order, type_key"
            ).fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                d = dict(r)
                try:
                    dc = json.loads(d.get("ha_device_classes_json") or "[]")
                    d["ha_device_classes"] = [str(x).strip().lower() for x in dc] if isinstance(dc, list) else []
                except Exception:
                    d["ha_device_classes"] = []
                out.append(d)
            return out

    def list_rooms(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM ic_rooms ORDER BY room_name, room_alias"
            ).fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                d = dict(r)
                d["meta"] = _parse_json_dict(d.get("meta_json"))
                out.append(d)
            return out

    def get_room(self, room_alias: str) -> dict[str, Any] | None:
        alias = str(room_alias or "").strip()
        if not alias:
            return None
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM ic_rooms WHERE room_alias = ?",
                (alias,),
            ).fetchone()
            if not row:
                return None
            d = dict(row)
            d["meta"] = _parse_json_dict(d.get("meta_json"))
            return d

    def upsert_room(self, data: dict[str, Any], *, old_alias: str = "") -> dict[str, Any]:
        room_name = str(data.get("room_name") or "").strip()
        raw_alias = str(data.get("room_alias") or "").strip()
        room_alias = _norm_room_alias(raw_alias or room_name)
        if not room_alias:
            raise ValueError("Алиас комнаты не может быть пустым.")
        if not room_name:
            room_name = room_alias

        old_a = str(old_alias or "").strip()
        ha_area_id = str(data.get("ha_area_id") or "").strip()
        ha_area_name = str(data.get("ha_area_name") or "").strip()
        area_m2 = _opt_pos_float(data.get("area_m2"))
        volume_m3 = _opt_pos_float(data.get("volume_m3"))

        meta_obj = data.get("meta") if isinstance(data.get("meta"), dict) else _parse_json_dict(data.get("meta_json"))
        meta_json = json.dumps(meta_obj, ensure_ascii=False)
        now_iso = _utc_iso()

        with self._lock, self._conn:
            if old_a and old_a != room_alias:
                dup = self._conn.execute(
                    "SELECT 1 FROM ic_rooms WHERE room_alias = ?",
                    (room_alias,),
                ).fetchone()
                if dup is not None:
                    raise ValueError(f"Комната с алиасом «{room_alias}» уже существует.")
                self._conn.execute("UPDATE ic_devices SET room_alias = ? WHERE room_alias = ?", (room_alias, old_a))
                self._conn.execute("UPDATE ic_room_sensors SET room_alias = ? WHERE room_alias = ?", (room_alias, old_a))
                self._conn.execute("UPDATE ic_room_sensor_telemetry SET room_alias = ? WHERE room_alias = ?", (room_alias, old_a))
                self._conn.execute("DELETE FROM ic_rooms WHERE room_alias = ?", (old_a,))

            self._conn.execute(
                """
                INSERT INTO ic_rooms (
                    room_alias, room_name, ha_area_id, ha_area_name,
                    area_m2, volume_m3, meta_json, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(room_alias) DO UPDATE SET
                    room_name=excluded.room_name,
                    ha_area_id=excluded.ha_area_id,
                    ha_area_name=excluded.ha_area_name,
                    area_m2=excluded.area_m2,
                    volume_m3=excluded.volume_m3,
                    meta_json=excluded.meta_json,
                    updated_at=excluded.updated_at
                """,
                (room_alias, room_name, ha_area_id, ha_area_name, area_m2, volume_m3, meta_json, now_iso),
            )
        return self.get_room(room_alias) or {}

    def delete_room(self, room_alias: str) -> bool:
        alias = str(room_alias or "").strip()
        if not alias:
            return False
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM ic_room_sensor_telemetry WHERE room_alias = ?", (alias,))
            self._conn.execute("DELETE FROM ic_room_sensors WHERE room_alias = ?", (alias,))
            self._conn.execute("UPDATE ic_devices SET room_alias = '' WHERE room_alias = ?", (alias,))
            cur = self._conn.execute("DELETE FROM ic_rooms WHERE room_alias = ?", (alias,))
            return int(cur.rowcount or 0) > 0

    def list_room_sensors(self, room_alias: str = "") -> list[dict[str, Any]]:
        alias = str(room_alias or "").strip()
        with self._lock:
            if alias:
                rows = self._conn.execute(
                    "SELECT * FROM ic_room_sensors WHERE room_alias = ? ORDER BY sensor_type, entity_id",
                    (alias,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM ic_room_sensors ORDER BY room_alias, sensor_type, entity_id"
                ).fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                d = dict(r)
                d["enabled"] = bool(d.get("enabled", 1))
                out.append(d)
            return out

    def get_room_sensor(self, sensor_id: str) -> dict[str, Any] | None:
        sid = str(sensor_id or "").strip()
        if not sid:
            return None
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM ic_room_sensors WHERE sensor_id = ?",
                (sid,),
            ).fetchone()
            if not row:
                return None
            d = dict(row)
            d["enabled"] = bool(d.get("enabled", 1))
            return d

    def upsert_room_sensor(self, data: dict[str, Any]) -> dict[str, Any]:
        room_alias = str(data.get("room_alias") or "").strip()
        sensor_type = str(data.get("sensor_type") or "").strip().lower()
        entity_id = str(data.get("entity_id") or "").strip()
        ha_device_id = str(data.get("ha_device_id") or "").strip()
        ha_name = str(data.get("ha_name") or "").strip()
        enabled = bool(data.get("enabled", True))
        if not room_alias:
            raise ValueError("room_alias is required")
        if not sensor_type:
            raise ValueError("sensor_type is required")
        if not entity_id:
            raise ValueError("entity_id is required")

        sid = str(data.get("sensor_id") or "").strip()
        if not sid:
            h = hashlib.sha1(f"{room_alias}|{sensor_type}|{entity_id}".encode("utf-8")).hexdigest()[:8]
            sid = f"{room_alias}__{sensor_type}__{h}"

        now_iso = _utc_iso()
        with self._lock, self._conn:
            r_exists = self._conn.execute("SELECT 1 FROM ic_rooms WHERE room_alias = ?", (room_alias,)).fetchone()
            if r_exists is None:
                raise ValueError(f"Комната «{room_alias}» не найдена.")
            t_exists = self._conn.execute("SELECT 1 FROM ic_sensor_types WHERE type_key = ?", (sensor_type,)).fetchone()
            if t_exists is None:
                raise ValueError(f"Неизвестный тип датчика «{sensor_type}».")
            dup = self._conn.execute(
                "SELECT sensor_id FROM ic_room_sensors WHERE room_alias = ? AND entity_id = ? AND sensor_id != ?",
                (room_alias, entity_id, sid),
            ).fetchone()
            if dup is not None:
                raise ValueError(f"Сущность «{entity_id}» уже добавлена в эту комнату.")

            self._conn.execute(
                """
                INSERT INTO ic_room_sensors (
                    sensor_id, room_alias, sensor_type, ha_device_id,
                    entity_id, ha_name, enabled, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(sensor_id) DO UPDATE SET
                    room_alias=excluded.room_alias,
                    sensor_type=excluded.sensor_type,
                    ha_device_id=excluded.ha_device_id,
                    entity_id=excluded.entity_id,
                    ha_name=excluded.ha_name,
                    enabled=excluded.enabled,
                    updated_at=excluded.updated_at
                """,
                (sid, room_alias, sensor_type, ha_device_id, entity_id, ha_name, 1 if enabled else 0, now_iso),
            )
        return self.get_room_sensor(sid) or {}

    def set_room_sensor_enabled(self, sensor_id: str, enabled: bool) -> bool:
        sid = str(sensor_id or "").strip()
        if not sid:
            return False
        now_iso = _utc_iso()
        with self._lock, self._conn:
            cur = self._conn.execute(
                "UPDATE ic_room_sensors SET enabled = ?, updated_at = ? WHERE sensor_id = ?",
                (1 if enabled else 0, now_iso, sid),
            )
            return int(cur.rowcount or 0) > 0

    def delete_room_sensor(self, sensor_id: str) -> bool:
        sid = str(sensor_id or "").strip()
        if not sid:
            return False
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM ic_room_sensor_telemetry WHERE sensor_id = ?", (sid,))
            cur = self._conn.execute("DELETE FROM ic_room_sensors WHERE sensor_id = ?", (sid,))
            return int(cur.rowcount or 0) > 0
# BUILD_END: bld-20261224T0950Z-4a8e2c1d | smart_ic_local_bridge/src/storage_rooms.py | add _RoomsMixin with rooms and independent room sensors CRUD
