# FILE_BUILD: bld-20270102T0915Z-6b8e3d1a | smart_ic_local_bridge/src/storage_rooms.py
import hashlib
import json
import math
import re
from datetime import datetime, timezone
from typing import Any

from config import TELEMETRY_TTL_DAYS
from storage_helpers import _parse_json_dict, _utc_iso, _utc_now, parse_utc_dt, safe_float

_CYR_MAP = {
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e",
    "ж": "zh", "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m",
    "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
    "ф": "f", "х": "h", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "sch",
    "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya",
}


def _norm_room_alias(raw: str) -> str:
    s = "".join(_CYR_MAP.get(ch, ch) for ch in str(raw or "").strip().lower())
    s = re.sub(r"[^a-z0-9_]+", "_", s).strip("_")
    return s


def _opt_pos_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool) or str(val).strip() == "":
        return None
    num = safe_float(val, float("nan"))
    if not math.isfinite(num) or num < 0:
        return None
    return round(num, 2)



def normalize_room_sensor_rules(raw: Any, *, sensor_type: str = "temperature") -> dict[str, Any]:
    stype = str(sensor_type or "").strip().lower()
    src = _parse_json_dict(raw) if isinstance(raw, str) else (dict(raw) if isinstance(raw, dict) else {})
    if stype in ("co2", "humidity"):
        rec_raw = src.get("record_telemetry", True)
        if isinstance(rec_raw, str):
            rec_tel = rec_raw.strip().lower() in ("1", "true", "yes", "on")
        else:
            rec_tel = bool(rec_raw)

        log_raw = src.get("log_unsafe", False)
        if isinstance(log_raw, str):
            log_unsafe = log_raw.strip().lower() in ("1", "true", "yes", "on")
        else:
            log_unsafe = bool(log_raw)

        def _parse_bound(key: str, default_val: float | None, lo: float, hi: float) -> float | None:
            if key not in src:
                return default_val
            raw_b = src.get(key)
            if raw_b is None or isinstance(raw_b, bool) or str(raw_b).strip() == "":
                return None
            num = safe_float(raw_b, float("nan"))
            if not math.isfinite(num):
                return default_val
            num = max(lo, min(hi, num))
            return round(num, 1)

        if stype == "co2":
            s_min = _parse_bound("safe_min", None, 0.0, 10000.0)
            s_max = _parse_bound("safe_max", 1000.0, 0.0, 10000.0)
        else:
            s_min = _parse_bound("safe_min", 30.0, 0.0, 100.0)
            s_max = _parse_bound("safe_max", 60.0, 0.0, 100.0)
        if s_min is not None and s_max is not None and s_min > s_max:
            s_min, s_max = s_max, s_min
        return {
            "mode": "monitor",
            "record_telemetry": rec_tel,
            "log_unsafe": log_unsafe,
            "safe_min": s_min,
            "safe_max": s_max,
        }

    if stype != "temperature":
        return {
            "mode": "monitor",
            "diff_threshold_c": 2.5,
            "confirm_minutes": 30,
            "emergency_cutoff": False,
            "confirm_samples": 3,
            "smooth_samples": 3,
        }
    mode = str(src.get("mode") or "monitor").strip().lower()
    if mode not in ("monitor", "guard", "fallback"):
        mode = "monitor"
    diff_raw = safe_float(src.get("diff_threshold_c"), 2.5)
    if not math.isfinite(diff_raw):
        diff_raw = 2.5
    diff_thr = round(max(0.5, min(10.0, diff_raw)), 1)

    try:
        conf_min = int(float(src.get("confirm_minutes", 30)))
    except (TypeError, ValueError):
        conf_min = 30
    conf_min = max(5, min(180, conf_min))

    try:
        conf_samples = int(float(src.get("confirm_samples", 3)))
    except (TypeError, ValueError):
        conf_samples = 3
    conf_samples = max(1, min(12, conf_samples))

    try:
        smooth_samples = int(float(src.get("smooth_samples", 3)))
    except (TypeError, ValueError):
        smooth_samples = 3
    smooth_samples = max(1, min(5, smooth_samples))

    em_raw = src.get("emergency_cutoff", False)
    if isinstance(em_raw, str):
        em_cut = em_raw.strip().lower() in ("1", "true", "yes", "on")
    else:
        em_cut = bool(em_raw)

    return {
        "mode": mode,
        "diff_threshold_c": diff_thr,
        "confirm_minutes": conf_min,
        "emergency_cutoff": em_cut,
        "confirm_samples": conf_samples,
        "smooth_samples": smooth_samples,
    }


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
        height_m = _opt_pos_float(data.get("height_m"))

        meta_obj = data.get("meta") if isinstance(data.get("meta"), dict) else _parse_json_dict(data.get("meta_json"))
        meta_json = json.dumps(meta_obj, ensure_ascii=False)
        now_iso = _utc_iso()

        with self._lock, self._conn:
            if ha_area_id:
                dup_area = self._conn.execute(
                    "SELECT room_alias, room_name FROM ic_rooms WHERE ha_area_id = ? AND room_alias NOT IN (?, ?)",
                    (ha_area_id, room_alias, old_a or room_alias),
                ).fetchone()
                if dup_area is not None:
                    raise ValueError(
                        f"Область HA «{ha_area_id}» уже привязана к комнате «{dup_area['room_name']}» ({dup_area['room_alias']})."
                    )

            if old_a and old_a != room_alias:
                dup = self._conn.execute(
                    "SELECT 1 FROM ic_rooms WHERE room_alias = ?",
                    (room_alias,),
                ).fetchone()
                if dup is not None:
                    raise ValueError(f"Комната с алиасом «{room_alias}» уже существует.")
                self._conn.execute("UPDATE ic_rooms SET room_alias = ? WHERE room_alias = ?", (room_alias, old_a))
                self._conn.execute("UPDATE ic_room_sensor_telemetry SET room_alias = ? WHERE room_alias = ?", (room_alias, old_a))

            self._conn.execute(
                """
                INSERT INTO ic_rooms (
                    room_alias, room_name, ha_area_id, ha_area_name,
                    area_m2, height_m, meta_json, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(room_alias) DO UPDATE SET
                    room_name=excluded.room_name,
                    ha_area_id=excluded.ha_area_id,
                    ha_area_name=excluded.ha_area_name,
                    area_m2=excluded.area_m2,
                    height_m=excluded.height_m,
                    meta_json=excluded.meta_json,
                    updated_at=excluded.updated_at
                """,
                (room_alias, room_name, ha_area_id, ha_area_name, area_m2, height_m, meta_json, now_iso),
            )
        return self.get_room(room_alias) or {}

    def delete_room(self, room_alias: str) -> bool:
        alias = str(room_alias or "").strip()
        if not alias:
            return False
        with self._lock, self._conn:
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
                d["rules"] = normalize_room_sensor_rules(
                    _parse_json_dict(d.get("rules_json")),
                    sensor_type=str(d.get("sensor_type") or ""),
                )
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
            d["rules"] = normalize_room_sensor_rules(
                _parse_json_dict(d.get("rules_json")),
                sensor_type=str(d.get("sensor_type") or ""),
            )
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

            has_rules = "rules" in data or "rules_json" in data
            if has_rules:
                raw_r = data.get("rules") if "rules" in data else _parse_json_dict(data.get("rules_json"))
                norm_r = normalize_room_sensor_rules(raw_r, sensor_type=sensor_type)
                rules_str = json.dumps(norm_r, ensure_ascii=False)
                if norm_r["mode"] == "fallback":
                    self._demote_other_fallback_sensors_locked(room_alias, sid, now_iso)
                self._conn.execute(
                    """
                    INSERT INTO ic_room_sensors (
                        sensor_id, room_alias, sensor_type, ha_device_id,
                        entity_id, ha_name, enabled, rules_json, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(sensor_id) DO UPDATE SET
                        room_alias=excluded.room_alias,
                        sensor_type=excluded.sensor_type,
                        ha_device_id=excluded.ha_device_id,
                        entity_id=excluded.entity_id,
                        ha_name=excluded.ha_name,
                        enabled=excluded.enabled,
                        rules_json=excluded.rules_json,
                        updated_at=excluded.updated_at
                    """,
                    (sid, room_alias, sensor_type, ha_device_id, entity_id, ha_name, 1 if enabled else 0, rules_str, now_iso),
                )
            else:
                self._conn.execute(
                    """
                    INSERT INTO ic_room_sensors (
                        sensor_id, room_alias, sensor_type, ha_device_id,
                        entity_id, ha_name, enabled, rules_json, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, '{}', ?)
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

    def _demote_other_fallback_sensors_locked(self, room_alias: str, keep_sensor_id: str, now_iso: str) -> None:
        rows = self._conn.execute(
            "SELECT sensor_id, rules_json FROM ic_room_sensors WHERE room_alias = ? AND sensor_type = 'temperature' AND sensor_id != ?",
            (room_alias, keep_sensor_id),
        ).fetchall()
        for r in rows:
            r_dict = normalize_room_sensor_rules(_parse_json_dict(r["rules_json"]), sensor_type="temperature")
            if r_dict.get("mode") == "fallback":
                r_dict["mode"] = "guard"
                self._conn.execute(
                    "UPDATE ic_room_sensors SET rules_json = ?, updated_at = ? WHERE sensor_id = ?",
                    (json.dumps(r_dict, ensure_ascii=False), now_iso, str(r["sensor_id"])),
                )

    def update_room_sensor_rules(self, sensor_id: str, rules: dict[str, Any]) -> dict[str, Any]:
        sid = str(sensor_id or "").strip()
        if not sid:
            raise ValueError("sensor_id is required")
        now_iso = _utc_iso()
        with self._lock, self._conn:
            row = self._conn.execute(
                "SELECT sensor_id, room_alias, sensor_type FROM ic_room_sensors WHERE sensor_id = ?",
                (sid,),
            ).fetchone()
            if row is None:
                raise ValueError(f"Датчик «{sid}» не найден.")
            stype = str(row["sensor_type"] or "")
            r_alias = str(row["room_alias"] or "")
            norm_r = normalize_room_sensor_rules(rules, sensor_type=stype)
            if norm_r["mode"] == "fallback":
                self._demote_other_fallback_sensors_locked(r_alias, sid, now_iso)
            self._conn.execute(
                "UPDATE ic_room_sensors SET rules_json = ?, updated_at = ? WHERE sensor_id = ?",
                (json.dumps(norm_r, ensure_ascii=False), now_iso, sid),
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

    def append_room_sensor_telemetry_batch(
        self,
        rows: list[dict[str, Any]],
        *,
        now_utc: datetime | None = None,
    ) -> int:
        now_dt = now_utc or _utc_now()
        exp_ts = int(now_dt.timestamp()) + max(1, TELEMETRY_TTL_DAYS) * 86400
        written = 0
        with self._lock, self._conn:
            for item in rows:
                sid = str(item.get("sensor_id") or "").strip()
                r_alias = str(item.get("room_alias") or "").strip()
                s_type = str(item.get("sensor_type") or "").strip()
                if not sid or not r_alias or not s_type:
                    continue
                ts_dt = parse_utc_dt(item.get("ts")) or now_dt
                ts_iso = _utc_iso(ts_dt)
                raw_num = item.get("value_num")
                val_num: float | None = None
                if raw_num is not None and not isinstance(raw_num, bool):
                    try:
                        f_val = float(raw_num)
                        if math.isfinite(f_val):
                            val_num = f_val
                    except (TypeError, ValueError):
                        val_num = None
                raw_txt = item.get("value_text")
                val_text = str(raw_txt) if raw_txt is not None else None
                st = str(item.get("status") or "ok").strip() or "ok"
                self._conn.execute(
                    """
                    INSERT OR REPLACE INTO ic_room_sensor_telemetry (
                        sensor_id, room_alias, sensor_type, ts,
                        value_num, value_text, status, expires_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (sid, r_alias, s_type, ts_iso, val_num, val_text, st, exp_ts),
                )
                written += 1
            self._conn.execute(
                "DELETE FROM ic_room_sensor_telemetry WHERE expires_at < ?",
                (int(now_dt.timestamp()),),
            )
        return written

    def query_room_sensor_telemetry_range(
        self,
        start_utc: datetime,
        end_utc: datetime,
        *,
        room_alias: str = "",
        sensor_id: str = "",
    ) -> list[dict[str, Any]]:
        s_iso = start_utc.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        e_iso = end_utc.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        r_al = str(room_alias or "").strip()
        s_id = str(sensor_id or "").strip()
        with self._lock:
            if s_id:
                rows = self._conn.execute(
                    """
                    SELECT * FROM ic_room_sensor_telemetry
                    WHERE sensor_id = ? AND ts >= ? AND ts < ?
                    ORDER BY ts
                    """,
                    (s_id, s_iso, e_iso),
                ).fetchall()
            elif r_al:
                rows = self._conn.execute(
                    """
                    SELECT * FROM ic_room_sensor_telemetry
                    WHERE room_alias = ? AND ts >= ? AND ts < ?
                    ORDER BY room_alias, sensor_type, sensor_id, ts
                    """,
                    (r_al, s_iso, e_iso),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT * FROM ic_room_sensor_telemetry
                    WHERE ts >= ? AND ts < ?
                    ORDER BY room_alias, sensor_type, sensor_id, ts
                    """,
                    (s_iso, e_iso),
                ).fetchall()
            return [dict(r) for r in rows]
    def list_latest_room_sensor_telemetry(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT t.* FROM ic_room_sensor_telemetry t
                INNER JOIN (
                    SELECT sensor_id, MAX(ts) AS max_ts
                    FROM ic_room_sensor_telemetry
                    GROUP BY sensor_id
                ) m ON t.sensor_id = m.sensor_id AND t.ts = m.max_ts
                """
            ).fetchall()
            return {str(r["sensor_id"]): dict(r) for r in rows}

# BUILD_END: bld-20270102T0915Z-6b8e3d1a | smart_ic_local_bridge/src/storage_rooms.py | add list_latest_room_sensor_telemetry
