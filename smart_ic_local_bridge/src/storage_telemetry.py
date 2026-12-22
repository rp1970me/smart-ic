# FILE_BUILD: bld-20261222T1040Z-8c3f1a7d | smart_ic_local_bridge/src/storage_telemetry.py
import math
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from config import (
    DEFAULT_TARGET_TEMP_C,
    TELEMETRY_HEARTBEAT_SEC,
    TELEMETRY_HUM_DEADBAND_PCT,
    TELEMETRY_MIN_WRITE_SEC,
    TELEMETRY_TEMP_DEADBAND_C,
    TELEMETRY_TTL_DAYS,
)
from storage_helpers import _parse_ndjson_or_json_rows, _utc_iso, _utc_now
from utils import parse_utc_dt, safe_float, safe_int


class _TelemetryMixin:
    def write_telemetry_point_if_needed(
        self,
        *,
        device_id: str,
        device_name: str,
        raw_temp_c: float | None,
        t_eff: float | None,
        humidity_pct: float | None,
        assumed_is_on: bool,
        fsm_state: str,
        season_mode: str,
        slope_c_h: float | None,
        status: str = "ok",
        now_utc: datetime | None = None,
    ) -> bool:
        now_dt = now_utc or _utc_now()
        with self._lock:
            last = self._conn.execute(
                "SELECT * FROM ic_telemetry_points WHERE device_id=? ORDER BY ts DESC LIMIT 1",
                (device_id,),
            ).fetchone()
            should_write = last is None
            if last is not None:
                last_dt = parse_utc_dt(last["ts"])
                elapsed = (now_dt - last_dt).total_seconds() if last_dt else 999999.0
                if elapsed < TELEMETRY_MIN_WRITE_SEC:
                    return False
                if elapsed >= TELEMETRY_HEARTBEAT_SEC:
                    should_write = True
                elif bool(last["assumed_is_on"]) != bool(assumed_is_on) or str(last["fsm_state"]) != str(fsm_state):
                    should_write = True
                elif str(last["status"]) != str(status):
                    should_write = True
                elif t_eff is not None and last["temperature_c"] is not None:
                    if abs(float(t_eff) - float(last["temperature_c"])) >= TELEMETRY_TEMP_DEADBAND_C:
                        should_write = True
                elif humidity_pct is not None and last["humidity_pct"] is not None:
                    if abs(float(humidity_pct) - float(last["humidity_pct"])) >= TELEMETRY_HUM_DEADBAND_PCT:
                        should_write = True

            if not should_write:
                return False

            exp_ts = int(now_dt.timestamp()) + max(1, TELEMETRY_TTL_DAYS) * 86400
            self._conn.execute(
                """
                INSERT OR REPLACE INTO ic_telemetry_points (
                    device_id, ts, device_name, raw_temp_c, temperature_c,
                    humidity_pct, assumed_is_on, fsm_state, season_mode,
                    slope_c_h, status, expires_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    device_id,
                    _utc_iso(now_dt),
                    device_name,
                    float(raw_temp_c) if raw_temp_c is not None and math.isfinite(float(raw_temp_c)) else None,
                    float(t_eff) if t_eff is not None and math.isfinite(float(t_eff)) else None,
                    float(humidity_pct) if humidity_pct is not None and math.isfinite(float(humidity_pct)) else None,
                    1 if assumed_is_on else 0,
                    str(fsm_state),
                    str(season_mode),
                    float(slope_c_h) if slope_c_h is not None and math.isfinite(float(slope_c_h)) else None,
                    str(status),
                    exp_ts,
                ),
            )
            self._conn.execute("DELETE FROM ic_telemetry_points WHERE expires_at < ?", (int(time.time()),))
            self._conn.commit()
            return True

    def load_recent_temp_points(
        self,
        device_id: str,
        window_minutes: int,
        *,
        min_ts: str | None = None,
        now_utc: datetime | None = None,
    ) -> list[tuple[datetime, float]]:
        now_dt = now_utc or _utc_now()
        cutoff_dt = now_dt - timedelta(minutes=max(5, int(window_minutes)))
        min_dt = parse_utc_dt(min_ts)
        if min_dt is not None and min_dt > cutoff_dt:
            cutoff_dt = min_dt
        cutoff_iso = _utc_iso(cutoff_dt)
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT ts, temperature_c FROM ic_telemetry_points
                WHERE device_id = ? AND ts >= ? AND temperature_c IS NOT NULL
                ORDER BY ts ASC
                """,
                (device_id, cutoff_iso),
            ).fetchall()
        pts: list[tuple[datetime, float]] = []
        for r in rows:
            dt = parse_utc_dt(r["ts"])
            val = safe_float(r["temperature_c"], float("nan"))
            if dt is not None and math.isfinite(val):
                pts.append((dt, val))
        return pts

    def query_telemetry_bounds(self, device_id: str) -> tuple[datetime | None, datetime | None]:
        with self._lock:
            row = self._conn.execute(
                "SELECT MIN(ts) AS min_ts, MAX(ts) AS max_ts FROM ic_telemetry_points WHERE device_id = ?",
                (str(device_id or "").strip(),),
            ).fetchone()
            if not row:
                return None, None
            return parse_utc_dt(row["min_ts"]), parse_utc_dt(row["max_ts"])

    def query_telemetry_range(
        self,
        device_id: str,
        start_utc: datetime,
        end_utc: datetime,
    ) -> list[dict[str, Any]]:
        s_iso = _utc_iso(start_utc.astimezone(timezone.utc))
        e_iso = _utc_iso(end_utc.astimezone(timezone.utc))
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM ic_telemetry_points
                WHERE device_id = ? AND ts >= ? AND ts <= ?
                ORDER BY ts ASC
                """,
                (str(device_id or "").strip(), s_iso, e_iso),
            ).fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                d = dict(r)
                dt = parse_utc_dt(d.get("ts"))
                if dt is None:
                    continue
                d["ts"] = dt
                d["assumed_is_on"] = bool(d.get("assumed_is_on", 0))
                out.append(d)
            return out

    def query_telemetry_history(
        self,
        device_id: str,
        hours: int = 24,
        now_utc: datetime | None = None,
    ) -> list[dict[str, Any]]:
        now_dt = now_utc or _utc_now()
        cutoff_iso = _utc_iso(now_dt - timedelta(hours=max(1, int(hours))))
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM ic_telemetry_points
                WHERE device_id = ? AND ts >= ?
                ORDER BY ts ASC
                """,
                (device_id, cutoff_iso),
            ).fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                d = dict(r)
                d["assumed_is_on"] = bool(d.get("assumed_is_on", 0))
                out.append(d)
            return out

    def import_cloud_dump(self, files_map: dict[str, str]) -> dict[str, int]:
        """Import NDJSON/JSON dump files produced by dump-state.ps1 without hardcoded rooms."""
        counts = {"profiles": 0, "devices": 0, "rules": 0, "control_states": 0, "telemetry_points": 0}
        buckets: dict[str, list[dict[str, Any]]] = {
            "profiles": [],
            "devices": [],
            "rules": [],
            "control": [],
            "telemetry": [],
        }
        for fname, content in (files_map or {}).items():
            low = str(fname or "").lower()
            rows = _parse_ndjson_or_json_rows(content)
            if not rows:
                continue
            if "room_profiles" in low or "profiles" in low:
                buckets["profiles"].extend(rows)
            elif "regulation_rules" in low or "rules" in low:
                buckets["rules"].extend(rows)
            elif "control_state" in low or "control" in low:
                buckets["control"].extend(rows)
            elif "telemetry" in low:
                buckets["telemetry"].extend(rows)
            elif "devices" in low:
                buckets["devices"].extend(rows)

        for r in buckets["profiles"]:
            pid = str(r.get("profile_id") or "").strip()
            if not pid:
                continue
            pname = str(r.get("profile_name") or pid).strip()
            params = {k: v for k, v in r.items() if k not in ("user_id", "profile_id", "profile_name", "updated_at")}
            self.upsert_room_profile(pid, pname, params)
            counts["profiles"] += 1

        for r in buckets["devices"]:
            did = str(r.get("device_id") or "").strip()
            if not did:
                continue
            existing = self.get_device_state(did) or {}
            self.upsert_device(
                {
                    "device_id": did,
                    "device_name": str(r.get("device_name") or existing.get("device_name") or did),
                    "assumed_is_on": bool(r.get("assumed_is_on", existing.get("assumed_is_on", False))),
                    "season_mode": str(r.get("season_mode") or existing.get("season_mode") or "winter"),
                    "target_temp_c": r.get("target_temp_c", existing.get("target_temp_c", DEFAULT_TARGET_TEMP_C)),
                    "vacation_mode": bool(r.get("vacation_mode", existing.get("vacation_mode", False))),
                    "temperature_c": r.get("temperature_c", existing.get("temperature_c")),
                    "humidity_pct": r.get("humidity_pct", existing.get("humidity_pct")),
                    "last_command_at": r.get("last_command_at", existing.get("last_command_at")),
                }
            )
            counts["devices"] += 1

        for r in buckets["rules"]:
            did = str(r.get("device_id") or "").strip()
            if not did:
                continue
            cleaned = {k: v for k, v in r.items() if k not in ("user_id", "updated_at")}
            self.upsert_regulation_rule(cleaned)
            counts["rules"] += 1

        for r in buckets["control"]:
            did = str(r.get("device_id") or "").strip()
            if not did:
                continue
            cleaned = {k: v for k, v in r.items() if k not in ("user_id", "updated_at")}
            self.upsert_control_state(did, cleaned)
            counts["control_states"] += 1

        if buckets["telemetry"]:
            now_ts = int(time.time())
            with self._lock:
                for r in buckets["telemetry"]:
                    did = str(r.get("device_id") or "").strip()
                    ts = str(r.get("ts") or "").strip()
                    if not did or not ts:
                        continue
                    exp_ts = safe_int(r.get("expires_at"), now_ts + TELEMETRY_TTL_DAYS * 86400)
                    self._conn.execute(
                        """
                        INSERT OR IGNORE INTO ic_telemetry_points (
                            device_id, ts, device_name, raw_temp_c, temperature_c,
                            humidity_pct, assumed_is_on, fsm_state, season_mode,
                            slope_c_h, status, expires_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            did,
                            ts,
                            str(r.get("device_name") or did),
                            r.get("raw_temp_c"),
                            r.get("temperature_c"),
                            r.get("humidity_pct"),
                            1 if bool(r.get("assumed_is_on", False)) else 0,
                            str(r.get("fsm_state") or "IDLE_OFF"),
                            str(r.get("season_mode") or "winter"),
                            r.get("slope_c_h"),
                            str(r.get("status") or "ok"),
                            exp_ts,
                        ),
                    )
                    counts["telemetry_points"] += 1
                self._conn.commit()

        self._append_log("ic_cloud_dump_imported", counts, level="info")
        return counts
# BUILD_END: bld-20261222T1040Z-8c3f1a7d | smart_ic_local_bridge/src/storage_telemetry.py | extract telemetry queries, deadband writer, and cloud dump import from local_storage
