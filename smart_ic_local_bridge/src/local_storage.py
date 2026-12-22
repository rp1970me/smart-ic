# FILE_BUILD: bld-20261222T0950Z-4c8a2e1d | smart_ic_local_bridge/src/local_storage.py
import json
import math
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Any

from config import (
    DEBUG_MODE,
    DEFAULT_TARGET_TEMP_C,
    LOCAL_DB_PATH,
    LOCAL_LOG_DIR,
    TELEMETRY_HEARTBEAT_SEC,
    TELEMETRY_HUM_DEADBAND_PCT,
    TELEMETRY_MIN_WRITE_SEC,
    TELEMETRY_TEMP_DEADBAND_C,
    TELEMETRY_TTL_DAYS,
    TZ_NAME,
    resolve_timezone,
)
from utils import normalize_hhmm, normalize_target_temp, parse_hhmm_tuple, parse_temp_offset, parse_utc_dt, safe_float, safe_int

_LOG_LOCK = threading.Lock()
_DEFAULT_LOG_MAX_BYTES = 10 * 1024 * 1024
SCHEMA_VERSION = 2
SCHEMA_BACKUP_KEEP = 5


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _utc_iso(dt: datetime | None = None) -> str:
    d = dt or _utc_now()
    return d.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _log_file_path() -> Path:
    return Path(LOCAL_LOG_DIR) / "smart_ic.jsonl"


def append_log(event: str, data: dict[str, Any] | None = None, level: str = "info") -> None:
    lvl = str(level or "info").lower()
    if lvl == "debug" and not DEBUG_MODE:
        return
    entry = {
        "ts": _utc_iso(),
        "level": lvl,
        "event": str(event or "log"),
        "data": data if isinstance(data, dict) else {},
    }
    line = json.dumps(entry, ensure_ascii=False) + "\n"
    fp = _log_file_path()
    with _LOG_LOCK:
        try:
            fp.parent.mkdir(parents=True, exist_ok=True)
            if fp.exists() and fp.stat().st_size > _DEFAULT_LOG_MAX_BYTES:
                bak = fp.with_suffix(".jsonl.1")
                if bak.exists():
                    bak.unlink(missing_ok=True)
                fp.replace(bak)
            with fp.open("a", encoding="utf-8") as fh:
                fh.write(line)
        except OSError:
            pass


def read_recent_logs(tail: int = 200) -> list[dict[str, Any]]:
    fp = _log_file_path()
    if not fp.exists():
        return []
    n = max(1, min(5000, int(tail)))
    with _LOG_LOCK:
        try:
            lines = fp.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return []
    out: list[dict[str, Any]] = []
    for raw in lines[-n:]:
        s = raw.strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
            if isinstance(obj, dict):
                out.append(obj)
        except json.JSONDecodeError:
            continue
    return out


def read_raw_log_text() -> str:
    fp = _log_file_path()
    if not fp.exists():
        return ""
    with _LOG_LOCK:
        try:
            return fp.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""


def default_ic_regulation_rule(device_id: str, device_name: str = "") -> dict[str, Any]:
    return {
        "device_id": str(device_id or "").strip(),
        "device_name": str(device_name or device_id or "").strip(),
        "profile_id": "custom",
        "auto_enabled": True,
        "predictive_enabled": True,
        "hysteresis_c": 1.0,
        "overshoot_margin_c": 2.0,
        "temp_offset_c": 0.0,
        "temp_offset_winter_c": 0.0,
        "temp_offset_summer_c": 0.0,
        "window_start": "22:00",
        "window_end": "10:00",
        "min_hold_minutes": 15,
        "startup_delay_minutes": 5,
        "max_on_minutes": 90,
        "max_off_minutes": 0,
        "plateau_check_minutes": 45,
        "plateau_slope_c_h": 0.08,
        "plateau_rest_minutes": 35,
        "ols_window_minutes": 30,
        "look_ahead_minutes": 15,
        "min_r2": 0.55,
        "min_slope_c_h": 0.15,
        "min_points": 5,
        "smooth_points": 3,
        "gradient_check_min_delta_c": 0.1,
        "max_retry_count": 3,
    }


def resolve_seasonal_temp_offset(rule: dict[str, Any] | None, season_mode: str) -> float:
    r = rule if isinstance(rule, dict) else {}
    season = "summer" if str(season_mode or "").strip().lower() in ("summer", "cool") else "winter"
    key = "temp_offset_summer_c" if season == "summer" else "temp_offset_winter_c"
    raw = r.get(key)
    if raw is not None and not isinstance(raw, bool):
        val = safe_float(raw, float("nan"))
        if math.isfinite(val):
            return parse_temp_offset(val, 0.0)
    return parse_temp_offset(r.get("temp_offset_c"), 0.0)


def compute_window_status(
    rule: dict[str, Any] | None,
    now_local: datetime,
    ctrl: dict[str, Any] | None = None,
    now_utc: datetime | None = None,
) -> tuple[bool, bool]:
    """Returns (in_window, clear_override)."""
    r = rule if isinstance(rule, dict) else {}
    c = ctrl if isinstance(ctrl, dict) else {}
    utc_ref = now_utc or now_local.astimezone(timezone.utc)

    ov_mode = str(c.get("window_override_mode") or "").strip().lower()
    ov_until = parse_utc_dt(c.get("window_override_until"))
    if ov_mode in ("force_in", "force_out"):
        if ov_until is None or utc_ref < ov_until:
            return (ov_mode == "force_in"), False
        clear_ov = True
    else:
        clear_ov = False

    ws = parse_hhmm_tuple(r.get("window_start"))
    we = parse_hhmm_tuple(r.get("window_end"))
    if ws is None or we is None:
        return True, clear_ov
    start_min = ws[0] * 60 + ws[1]
    end_min = we[0] * 60 + we[1]
    if start_min == end_min:
        return True, clear_ov
    now_min = now_local.hour * 60 + now_local.minute
    if start_min < end_min:
        return (start_min <= now_min < end_min), clear_ov
    return (now_min >= start_min or now_min < end_min), clear_ov


def compute_next_window_boundary_utc(
    now_local: datetime,
    window_start: str,
    window_end: str,
    target_boundary: str,
) -> datetime | None:
    start_hm = parse_hhmm_tuple(window_start)
    end_hm = parse_hhmm_tuple(window_end)
    if start_hm is None or end_hm is None or start_hm == end_hm:
        return None
    hm = end_hm if target_boundary == "end" else start_hm
    cand = now_local.replace(hour=hm[0], minute=hm[1], second=0, microsecond=0)
    if cand <= now_local:
        cand = cand + timedelta(days=1)
    return cand.astimezone(timezone.utc)


def resolve_effective_window(
    now_local: datetime,
    window_start: str,
    window_end: str,
    ctrl_state: dict[str, Any] | None = None,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    utc_ref = now_utc or now_local.astimezone(timezone.utc)
    start_hm = parse_hhmm_tuple(window_start)
    end_hm = parse_hhmm_tuple(window_end)
    has_window = start_hm is not None and end_hm is not None and start_hm != end_hm
    base_in, _ = compute_window_status(
        {"window_start": window_start, "window_end": window_end},
        now_local,
        ctrl=None,
        now_utc=utc_ref,
    )
    st = ctrl_state if isinstance(ctrl_state, dict) else {}
    mode = str(st.get("window_override_mode") or "").strip().lower()
    until_dt = parse_utc_dt(st.get("window_override_until"))
    override_active = False
    eff_in = base_in
    if has_window and mode in ("force_in", "force_out") and (until_dt is None or utc_ref < until_dt):
        override_active = True
        eff_in = mode == "force_in"
    return {
        "in_window": eff_in,
        "base_in_window": base_in,
        "has_window": has_window,
        "override_mode": mode if override_active else "",
        "override_until": _utc_iso(until_dt) if (override_active and until_dt is not None) else None,
        "override_active": override_active,
    }


def _parse_json_dict(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return dict(raw)
    if isinstance(raw, str) and raw.strip():
        try:
            obj = json.loads(raw)
            if isinstance(obj, dict):
                return obj
        except (json.JSONDecodeError, TypeError, ValueError):
            pass
    return {}


def device_row_to_ui_dict(row: dict[str, Any]) -> dict[str, Any]:
    d = dict(row or {})
    d["entity_mapping"] = _parse_json_dict(d.get("entity_mapping_json"))
    d["ir_tested"] = _parse_json_dict(d.get("ir_tested_json"))
    raw_modes = _parse_json_dict(d.get("ir_cmd_modes_json"))
    cmd_modes: dict[str, str] = {}
    for cmd_k, pf, bf in (
        ("on_winter", "ir_pronto_winter", "ir_b64_winter"),
        ("on_summer", "ir_pronto_summer", "ir_b64_summer"),
        ("off", "ir_pronto_off", "ir_b64_off"),
    ):
        m = str(raw_modes.get(cmd_k) or "").strip().lower()
        if m in ("existing", "learn", "manual"):
            cmd_modes[cmd_k] = m
        elif str(d.get(pf) or "").strip() or str(d.get(bf) or "").strip():
            cmd_modes[cmd_k] = "manual"
        else:
            cmd_modes[cmd_k] = "existing"
    d["ir_cmd_modes"] = cmd_modes
    d["assumed_is_on"] = bool(d.get("assumed_is_on", False))
    d["vacation_mode"] = bool(d.get("vacation_mode", False))
    d["target_temp_c"] = normalize_target_temp(d.get("target_temp_c"), DEFAULT_TARGET_TEMP_C)
    temp = d.get("temperature_c")
    d["temperature_c"] = round(float(temp), 2) if temp is not None and math.isfinite(float(temp)) else None
    hum = d.get("humidity_pct")
    d["humidity_pct"] = round(float(hum), 1) if hum is not None and math.isfinite(float(hum)) else None
    return d


def _parse_ndjson_or_json_rows(raw_text: str) -> list[dict[str, Any]]:
    text = str(raw_text or "").strip()
    if not text:
        return []
    if text.startswith("["):
        try:
            arr = json.loads(text)
            if isinstance(arr, list):
                return [x for x in arr if isinstance(x, dict)]
        except json.JSONDecodeError:
            pass
    rows: list[dict[str, Any]] = []
    for line in text.splitlines():
        s = line.strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
            if isinstance(obj, dict):
                if isinstance(obj.get("rows"), list):
                    rows.extend([x for x in obj["rows"] if isinstance(x, dict)])
                else:
                    rows.append(obj)
        except json.JSONDecodeError:
            continue
    return rows


class StateStore:
    def __init__(self, db_path: str = LOCAL_DB_PATH) -> None:
        self.db_path = str(db_path or LOCAL_DB_PATH)
        self._lock = threading.RLock()
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False, timeout=15.0)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def get_schema_version(self) -> int:
        with self._lock:
            row = self._conn.execute("PRAGMA user_version").fetchone()
            return int(row[0]) if row else 0

    def _create_base_tables_locked(self) -> None:
        ddl_statements = [
            """
            CREATE TABLE IF NOT EXISTS local_settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS ic_devices (
                device_id TEXT PRIMARY KEY,
                device_name TEXT NOT NULL,
                remote_alias TEXT NOT NULL DEFAULT '',
                ac_alias TEXT NOT NULL DEFAULT '',
                assumed_is_on INTEGER NOT NULL DEFAULT 0,
                season_mode TEXT NOT NULL DEFAULT 'winter',
                target_temp_c REAL NOT NULL DEFAULT 24.0,
                vacation_mode INTEGER NOT NULL DEFAULT 0,
                temperature_c REAL,
                humidity_pct REAL,
                last_command_at TEXT,
                updated_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS ic_room_profiles (
                profile_id TEXT PRIMARY KEY,
                profile_name TEXT NOT NULL,
                params_json TEXT NOT NULL DEFAULT '{}',
                updated_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS ic_regulation_rules (
                device_id TEXT PRIMARY KEY,
                device_name TEXT NOT NULL DEFAULT '',
                profile_id TEXT NOT NULL DEFAULT 'custom',
                auto_enabled INTEGER NOT NULL DEFAULT 1,
                predictive_enabled INTEGER NOT NULL DEFAULT 1,
                hysteresis_c REAL NOT NULL DEFAULT 1.0,
                overshoot_margin_c REAL NOT NULL DEFAULT 2.0,
                temp_offset_c REAL NOT NULL DEFAULT 0.0,
                temp_offset_winter_c REAL NOT NULL DEFAULT 0.0,
                temp_offset_summer_c REAL NOT NULL DEFAULT 0.0,
                window_start TEXT NOT NULL DEFAULT '22:00',
                window_end TEXT NOT NULL DEFAULT '10:00',
                min_hold_minutes INTEGER NOT NULL DEFAULT 15,
                startup_delay_minutes INTEGER NOT NULL DEFAULT 5,
                max_on_minutes INTEGER NOT NULL DEFAULT 90,
                max_off_minutes INTEGER NOT NULL DEFAULT 0,
                plateau_check_minutes INTEGER NOT NULL DEFAULT 45,
                plateau_slope_c_h REAL NOT NULL DEFAULT 0.08,
                plateau_rest_minutes INTEGER NOT NULL DEFAULT 35,
                ols_window_minutes INTEGER NOT NULL DEFAULT 30,
                look_ahead_minutes INTEGER NOT NULL DEFAULT 15,
                min_r2 REAL NOT NULL DEFAULT 0.55,
                min_slope_c_h REAL NOT NULL DEFAULT 0.15,
                min_points INTEGER NOT NULL DEFAULT 5,
                smooth_points INTEGER NOT NULL DEFAULT 3,
                gradient_check_min_delta_c REAL NOT NULL DEFAULT 0.1,
                max_retry_count INTEGER NOT NULL DEFAULT 3,
                updated_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS ic_control_state (
                device_id TEXT PRIMARY KEY,
                fsm_state TEXT NOT NULL DEFAULT 'IDLE_OFF',
                hold_until TEXT,
                hold_started_at TEXT,
                hold_start_temp_c REAL,
                retry_count INTEGER NOT NULL DEFAULT 0,
                command_mismatch INTEGER NOT NULL DEFAULT 0,
                window_reset_at TEXT,
                window_override_mode TEXT,
                window_override_until TEXT,
                last_slope_c_h REAL,
                last_r2 REAL,
                last_predicted_temp_c REAL,
                last_reason TEXT NOT NULL DEFAULT '',
                pending_window_off INTEGER NOT NULL DEFAULT 0,
                remote_unavailable_since TEXT,
                updated_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS ic_telemetry_points (
                device_id TEXT NOT NULL,
                ts TEXT NOT NULL,
                device_name TEXT NOT NULL DEFAULT '',
                raw_temp_c REAL,
                temperature_c REAL,
                humidity_pct REAL,
                assumed_is_on INTEGER NOT NULL DEFAULT 0,
                fsm_state TEXT NOT NULL DEFAULT 'IDLE_OFF',
                season_mode TEXT NOT NULL DEFAULT 'winter',
                slope_c_h REAL,
                status TEXT NOT NULL DEFAULT 'ok',
                expires_at INTEGER NOT NULL,
                PRIMARY KEY (device_id, ts)
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_ic_telemetry_expires
                ON ic_telemetry_points(expires_at)
            """,
            """
            CREATE TABLE IF NOT EXISTS ic_remotes (
                remote_alias TEXT PRIMARY KEY,
                remote_name TEXT NOT NULL DEFAULT '',
                ha_device_id TEXT NOT NULL DEFAULT '',
                remote_entity TEXT NOT NULL DEFAULT '',
                sensor_ha_device_id TEXT NOT NULL DEFAULT '',
                sensor_ha_device_name TEXT NOT NULL DEFAULT '',
                temperature_sensor TEXT NOT NULL DEFAULT '',
                humidity_sensor TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS ic_air_conditioners (
                ac_alias TEXT PRIMARY KEY,
                ac_name TEXT NOT NULL DEFAULT '',
                ir_vendor TEXT NOT NULL DEFAULT '',
                ir_pronto_winter TEXT NOT NULL DEFAULT '',
                ir_pronto_summer TEXT NOT NULL DEFAULT '',
                ir_pronto_off TEXT NOT NULL DEFAULT '',
                ir_b64_winter TEXT NOT NULL DEFAULT '',
                ir_b64_summer TEXT NOT NULL DEFAULT '',
                ir_b64_off TEXT NOT NULL DEFAULT '',
                ir_cmd_modes_json TEXT NOT NULL DEFAULT '{}',
                ir_tested_json TEXT NOT NULL DEFAULT '{}',
                updated_at TEXT NOT NULL
            )
            """,
        ]
        for stmt in ddl_statements:
            self._conn.execute(stmt)

    def _backup_before_migration_locked(self, from_version: int) -> Path | None:
        if self.db_path == ":memory:":
            return None
        src_path = Path(self.db_path)
        if not src_path.exists():
            return None
        bak_dir = src_path.parent / "backups"
        bak_dir.mkdir(parents=True, exist_ok=True)
        ts_tag = _utc_now().strftime("%Y%m%dT%H%M%SZ")
        bak_path = bak_dir / f"{src_path.stem}_pre_v{SCHEMA_VERSION}_from_v{from_version}_{ts_tag}.db"
        bak_conn = sqlite3.connect(str(bak_path), timeout=15.0)
        try:
            self._conn.backup(bak_conn)
            bak_conn.commit()
        finally:
            bak_conn.close()
        existing_baks = sorted(
            bak_dir.glob(f"{src_path.stem}_pre_v*.db"),
            key=lambda p: (p.stat().st_mtime, p.name),
            reverse=True,
        )
        for old_bak in existing_baks[SCHEMA_BACKUP_KEEP:]:
            try:
                old_bak.unlink()
            except OSError:
                pass
        return bak_path

    def _migrate_v0_to_v1_locked(self) -> None:
        self._create_base_tables_locked()
        cols = {str(r["name"]) for r in self._conn.execute("PRAGMA table_info(ic_devices)").fetchall()}
        if "ir_vendor" not in cols:
            self._conn.execute("ALTER TABLE ic_devices ADD COLUMN ir_vendor TEXT NOT NULL DEFAULT ''")
        if "ir_cmd_modes_json" not in cols:
            self._conn.execute("ALTER TABLE ic_devices ADD COLUMN ir_cmd_modes_json TEXT NOT NULL DEFAULT '{}'")
        if "remote_alias" not in cols:
            self._conn.execute("ALTER TABLE ic_devices ADD COLUMN remote_alias TEXT NOT NULL DEFAULT ''")
        if "ac_alias" not in cols:
            self._conn.execute("ALTER TABLE ic_devices ADD COLUMN ac_alias TEXT NOT NULL DEFAULT ''")
        self._migrate_split_objects_locked()

    def _migrate_v1_to_v2_locked(self) -> None:
        cols = {str(r["name"]) for r in self._conn.execute("PRAGMA table_info(ic_devices)").fetchall()}
        target_cols = {
            "device_id",
            "device_name",
            "remote_alias",
            "ac_alias",
            "assumed_is_on",
            "season_mode",
            "target_temp_c",
            "vacation_mode",
            "temperature_c",
            "humidity_pct",
            "last_command_at",
            "updated_at",
        }
        if cols == target_cols:
            return
        # Ensure any remaining split objects from legacy columns are migrated before dropping them
        if "entity_mapping_json" in cols or "ir_pronto_winter" in cols:
            self._migrate_split_objects_locked()
        self._conn.execute("DROP TABLE IF EXISTS ic_devices_v2")
        self._conn.execute(
            """
            CREATE TABLE ic_devices_v2 (
                device_id TEXT PRIMARY KEY,
                device_name TEXT NOT NULL,
                remote_alias TEXT NOT NULL DEFAULT '',
                ac_alias TEXT NOT NULL DEFAULT '',
                assumed_is_on INTEGER NOT NULL DEFAULT 0,
                season_mode TEXT NOT NULL DEFAULT 'winter',
                target_temp_c REAL NOT NULL DEFAULT 24.0,
                vacation_mode INTEGER NOT NULL DEFAULT 0,
                temperature_c REAL,
                humidity_pct REAL,
                last_command_at TEXT,
                updated_at TEXT NOT NULL
            )
            """
        )
        self._conn.execute(
            """
            INSERT INTO ic_devices_v2 (
                device_id, device_name, remote_alias, ac_alias,
                assumed_is_on, season_mode, target_temp_c, vacation_mode,
                temperature_c, humidity_pct, last_command_at, updated_at
            )
            SELECT
                device_id, device_name, remote_alias, ac_alias,
                assumed_is_on, season_mode, target_temp_c, vacation_mode,
                temperature_c, humidity_pct, last_command_at, updated_at
            FROM ic_devices
            """
        )
        self._conn.execute("DROP TABLE ic_devices")
        self._conn.execute("ALTER TABLE ic_devices_v2 RENAME TO ic_devices")

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn.execute("PRAGMA busy_timeout=5000;")

            tbl_row = self._conn.execute(
                "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            ).fetchone()
            has_tables = bool(tbl_row and int(tbl_row[0]) > 0)
            current_ver = int(self._conn.execute("PRAGMA user_version").fetchone()[0])

            if not has_tables and current_ver == 0:
                self._create_base_tables_locked()
                self._conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
                self._conn.commit()
                return

            if current_ver > SCHEMA_VERSION:
                append_log(
                    "db_schema_version_ahead",
                    {"current_version": current_ver, "expected_version": SCHEMA_VERSION},
                    level="warn",
                )
                return

            if current_ver == SCHEMA_VERSION:
                return

            bak_path = self._backup_before_migration_locked(current_ver)
            if bak_path is not None:
                append_log(
                    "db_migration_backup_created",
                    {"from_version": current_ver, "to_version": SCHEMA_VERSION, "backup_file": str(bak_path.name)},
                )

            migrations = {
                1: self._migrate_v0_to_v1_locked,
                2: self._migrate_v1_to_v2_locked,
            }
            for target_ver in range(current_ver + 1, SCHEMA_VERSION + 1):
                fn = migrations.get(target_ver)
                if fn is None:
                    raise RuntimeError(f"Missing DB migration step for version {target_ver}")
                try:
                    if not self._conn.in_transaction:
                        self._conn.execute("BEGIN")
                    fn()
                    self._conn.execute(f"PRAGMA user_version = {int(target_ver)}")
                    self._conn.commit()
                    append_log(
                        "db_migration_step_ok",
                        {"from_version": target_ver - 1, "to_version": target_ver},
                    )
                except Exception as exc:
                    if self._conn.in_transaction:
                        self._conn.rollback()
                    append_log(
                        "db_migration_failed",
                        {"from_version": target_ver - 1, "to_version": target_ver, "error": str(exc)},
                        level="error",
                    )
                    raise

    def _migrate_split_objects_locked(self) -> None:
        now_iso = _utc_iso()
        rows = self._conn.execute("SELECT * FROM ic_devices").fetchall()
        for r in rows:
            d = dict(r)
            did = str(d.get("device_id") or "").strip()
            em = _parse_json_dict(d.get("entity_mapping_json"))
            ac_alias = str(d.get("ac_alias") or d.get("ir_device_name") or did).strip()
            if ac_alias:
                self._conn.execute(
                    """
                    INSERT OR IGNORE INTO ic_air_conditioners (
                        ac_alias, ac_name, ir_vendor,
                        ir_pronto_winter, ir_pronto_summer, ir_pronto_off,
                        ir_b64_winter, ir_b64_summer, ir_b64_off,
                        ir_cmd_modes_json, ir_tested_json, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        ac_alias,
                        str(d.get("device_name") or ac_alias).strip(),
                        str(d.get("ir_vendor") or "").strip(),
                        str(d.get("ir_pronto_winter") or "").strip(),
                        str(d.get("ir_pronto_summer") or "").strip(),
                        str(d.get("ir_pronto_off") or "").strip(),
                        str(d.get("ir_b64_winter") or "").strip(),
                        str(d.get("ir_b64_summer") or "").strip(),
                        str(d.get("ir_b64_off") or "").strip(),
                        str(d.get("ir_cmd_modes_json") or "{}"),
                        str(d.get("ir_tested_json") or "{}"),
                        str(d.get("updated_at") or now_iso),
                    ),
                )
                if not str(d.get("ac_alias") or "").strip():
                    self._conn.execute("UPDATE ic_devices SET ac_alias=? WHERE device_id=?", (ac_alias, did))

            rem_eid = str(em.get("remote_entity") or "").strip()
            rem_ha_id = str(d.get("remote_ha_device_id") or "").strip()
            rem_alias = str(d.get("remote_alias") or "").strip()
            if not rem_alias and (rem_ha_id or rem_eid):
                rem_alias = rem_eid.split(".", 1)[-1] if rem_eid else rem_ha_id
            if rem_alias:
                self._conn.execute(
                    """
                    INSERT OR IGNORE INTO ic_remotes (
                        remote_alias, remote_name, ha_device_id, remote_entity,
                        sensor_ha_device_id, sensor_ha_device_name,
                        temperature_sensor, humidity_sensor, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        rem_alias,
                        str(d.get("remote_ha_device_name") or rem_alias).strip(),
                        rem_ha_id,
                        rem_eid,
                        str(d.get("sensor_ha_device_id") or "").strip(),
                        str(d.get("sensor_ha_device_name") or "").strip(),
                        str(em.get("temperature_sensor") or "").strip(),
                        str(em.get("humidity_sensor") or "").strip(),
                        str(d.get("updated_at") or now_iso),
                    ),
                )
                if not str(d.get("remote_alias") or "").strip():
                    self._conn.execute("UPDATE ic_devices SET remote_alias=? WHERE device_id=?", (rem_alias, did))

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
            except sqlite3.Error:
                pass
            try:
                self._conn.close()
            except sqlite3.Error:
                pass

    def health_check(self) -> bool:
        with self._lock:
            try:
                row = self._conn.execute("SELECT 1").fetchone()
                return row is not None and int(row[0]) == 1
            except sqlite3.Error:
                return False

    def get_setting(self, key: str, default: str = "") -> str:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM local_settings WHERE key = ?",
                (str(key),),
            ).fetchone()
            return str(row["value"]) if row else default

    def set_setting(self, key: str, value: str) -> None:
        now_iso = _utc_iso()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO local_settings(key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
                """,
                (str(key), str(value), now_iso),
            )
            self._conn.commit()

    def get_active_tz_name(self) -> str:
        return self.get_setting("tz_name", TZ_NAME) or TZ_NAME

    def get_active_tz(self) -> tzinfo:
        return resolve_timezone(self.get_active_tz_name())

    def is_empty_setup(self) -> bool:
        with self._lock:
            dev_cnt = int(self._conn.execute("SELECT COUNT(*) FROM ic_devices").fetchone()[0])
            return dev_cnt == 0

    def _enrich_pair_row_locked(self, d: dict[str, Any]) -> dict[str, Any]:
        rem_alias = str(d.get("remote_alias") or "").strip()
        ac_alias = str(d.get("ac_alias") or d.get("ir_device_name") or "").strip()
        d.setdefault("remote_ha_device_id", "")
        d.setdefault("remote_ha_device_name", "")
        d.setdefault("sensor_ha_device_id", "")
        d.setdefault("sensor_ha_device_name", "")
        d.setdefault("entity_mapping_json", "{}")
        d.setdefault("ir_device_name", ac_alias)
        d.setdefault("ir_vendor", "")
        d.setdefault("ir_pronto_winter", "")
        d.setdefault("ir_pronto_summer", "")
        d.setdefault("ir_pronto_off", "")
        d.setdefault("ir_b64_winter", "")
        d.setdefault("ir_b64_summer", "")
        d.setdefault("ir_b64_off", "")
        d.setdefault("ir_cmd_modes_json", "{}")
        d.setdefault("ir_tested_json", "{}")
        em = _parse_json_dict(d.get("entity_mapping_json"))
        if rem_alias:
            r_row = self._conn.execute("SELECT * FROM ic_remotes WHERE remote_alias=?", (rem_alias,)).fetchone()
            if r_row:
                rr = dict(r_row)
                d["remote_ha_device_id"] = str(rr.get("ha_device_id") or "")
                d["remote_ha_device_name"] = str(rr.get("remote_name") or rem_alias)
                d["sensor_ha_device_id"] = str(rr.get("sensor_ha_device_id") or "")
                d["sensor_ha_device_name"] = str(rr.get("sensor_ha_device_name") or "")
                em["remote_entity"] = str(rr.get("remote_entity") or "")
                em["temperature_sensor"] = str(rr.get("temperature_sensor") or "")
                em["humidity_sensor"] = str(rr.get("humidity_sensor") or "")
                d["entity_mapping_json"] = json.dumps(em, ensure_ascii=False)
        if ac_alias:
            a_row = self._conn.execute("SELECT * FROM ic_air_conditioners WHERE ac_alias=?", (ac_alias,)).fetchone()
            if a_row:
                ar = dict(a_row)
                d["ac_alias"] = ac_alias
                d["ir_device_name"] = ac_alias
                if ar.get("ac_name"):
                    d["device_name"] = str(ar["ac_name"])
                d["ir_vendor"] = str(ar.get("ir_vendor") or "")
                d["ir_pronto_winter"] = str(ar.get("ir_pronto_winter") or "")
                d["ir_pronto_summer"] = str(ar.get("ir_pronto_summer") or "")
                d["ir_pronto_off"] = str(ar.get("ir_pronto_off") or "")
                d["ir_b64_winter"] = str(ar.get("ir_b64_winter") or "")
                d["ir_b64_summer"] = str(ar.get("ir_b64_summer") or "")
                d["ir_b64_off"] = str(ar.get("ir_b64_off") or "")
                d["ir_cmd_modes_json"] = str(ar.get("ir_cmd_modes_json") or "{}")
                d["ir_tested_json"] = str(ar.get("ir_tested_json") or "{}")
        return d

    def list_device_states(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM ic_devices ORDER BY device_name, device_id").fetchall()
            return [self._enrich_pair_row_locked(dict(r)) for r in rows]

    def get_device_state(self, device_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM ic_devices WHERE device_id = ?",
                (str(device_id or "").strip(),),
            ).fetchone()
            return self._enrich_pair_row_locked(dict(row)) if row else None

    def list_remotes(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM ic_remotes ORDER BY remote_name, remote_alias").fetchall()
            return [dict(r) for r in rows]

    def get_remote(self, remote_alias: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM ic_remotes WHERE remote_alias = ?",
                (str(remote_alias or "").strip(),),
            ).fetchone()
            return dict(row) if row else None

    def upsert_remote(self, data: dict[str, Any], old_alias: str = "") -> str:
        alias = str(data.get("remote_alias") or "").strip()
        if not alias:
            raise ValueError("remote_alias is required")
        old_a = str(old_alias or "").strip()
        now_iso = _utc_iso()
        with self._lock:
            existing = self.get_remote(old_a or alias) or {}
            rname = str(data.get("remote_name") or existing.get("remote_name") or alias).strip()
            ha_did = str(data.get("ha_device_id", existing.get("ha_device_id", "")) or "").strip()
            rem_eid = str(data.get("remote_entity", existing.get("remote_entity", "")) or "").strip()
            sens_did = str(data.get("sensor_ha_device_id", existing.get("sensor_ha_device_id", "")) or "").strip()
            sens_name = str(data.get("sensor_ha_device_name", existing.get("sensor_ha_device_name", "")) or "").strip()
            temp_s = str(data.get("temperature_sensor", existing.get("temperature_sensor", "")) or "").strip()
            hum_s = str(data.get("humidity_sensor", existing.get("humidity_sensor", "")) or "").strip()
            if old_a and old_a != alias:
                if self._conn.execute("SELECT 1 FROM ic_remotes WHERE remote_alias=?", (alias,)).fetchone():
                    raise ValueError(f"Пульт с алиасом '{alias}' уже существует.")
                self._conn.execute("DELETE FROM ic_remotes WHERE remote_alias=?", (old_a,))
                self._conn.execute("UPDATE ic_devices SET remote_alias=? WHERE remote_alias=?", (alias, old_a))
            self._conn.execute(
                """
                INSERT INTO ic_remotes (
                    remote_alias, remote_name, ha_device_id, remote_entity,
                    sensor_ha_device_id, sensor_ha_device_name,
                    temperature_sensor, humidity_sensor, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(remote_alias) DO UPDATE SET
                    remote_name=excluded.remote_name,
                    ha_device_id=excluded.ha_device_id,
                    remote_entity=excluded.remote_entity,
                    sensor_ha_device_id=excluded.sensor_ha_device_id,
                    sensor_ha_device_name=excluded.sensor_ha_device_name,
                    temperature_sensor=excluded.temperature_sensor,
                    humidity_sensor=excluded.humidity_sensor,
                    updated_at=excluded.updated_at
                """,
                (alias, rname, ha_did, rem_eid, sens_did, sens_name, temp_s, hum_s, now_iso),
            )
            self._conn.commit()
        return alias

    def delete_remote(self, remote_alias: str) -> tuple[bool, str]:
        alias = str(remote_alias or "").strip()
        if not alias:
            return False, "Не указан алиас пульта."
        with self._lock:
            used = self._conn.execute(
                "SELECT device_name, device_id FROM ic_devices WHERE remote_alias=?",
                (alias,),
            ).fetchall()
            if used:
                names = ", ".join(str(r["device_name"] or r["device_id"]) for r in used)
                return False, f"Нельзя удалить пульт «{alias}»: он используется в паре ({names})."
            self._conn.execute("DELETE FROM ic_remotes WHERE remote_alias=?", (alias,))
            self._conn.commit()
        return True, f"Пульт «{alias}» удалён."

    def list_air_conditioners(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM ic_air_conditioners ORDER BY ac_name, ac_alias").fetchall()
            return [dict(r) for r in rows]

    def get_air_conditioner(self, ac_alias: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM ic_air_conditioners WHERE ac_alias = ?",
                (str(ac_alias or "").strip(),),
            ).fetchone()
            return dict(row) if row else None

    def upsert_air_conditioner(self, data: dict[str, Any], old_alias: str = "") -> str:
        alias = str(data.get("ac_alias") or data.get("ir_device_name") or "").strip()
        if not alias:
            raise ValueError("ac_alias is required")
        old_a = str(old_alias or "").strip()
        now_iso = _utc_iso()
        with self._lock:
            existing = self.get_air_conditioner(old_a or alias) or {}
            ac_name = str(data.get("ac_name") or data.get("device_name") or existing.get("ac_name") or alias).strip()
            vendor = str(data.get("ir_vendor", existing.get("ir_vendor", "")) or "").strip()
            ir_cmd_modes = data.get("ir_cmd_modes")
            modes_json = json.dumps(ir_cmd_modes, ensure_ascii=False) if isinstance(ir_cmd_modes, dict) else str(data.get("ir_cmd_modes_json") or existing.get("ir_cmd_modes_json") or "{}")
            ir_tested = data.get("ir_tested")
            tested_json = json.dumps(ir_tested, ensure_ascii=False) if isinstance(ir_tested, dict) else str(data.get("ir_tested_json") or existing.get("ir_tested_json") or "{}")
            if old_a and old_a != alias:
                if self._conn.execute("SELECT 1 FROM ic_air_conditioners WHERE ac_alias=?", (alias,)).fetchone():
                    raise ValueError(f"Кондиционер с алиасом '{alias}' уже существует.")
                self._conn.execute("DELETE FROM ic_air_conditioners WHERE ac_alias=?", (old_a,))
                self._conn.execute(
                    "UPDATE ic_devices SET ac_alias=?, device_name=? WHERE ac_alias=?",
                    (alias, ac_name, old_a),
                )
                if (
                    self._conn.execute("SELECT 1 FROM ic_devices WHERE device_id=?", (old_a,)).fetchone()
                    and not self._conn.execute("SELECT 1 FROM ic_devices WHERE device_id=?", (alias,)).fetchone()
                ):
                    self._conn.execute("UPDATE ic_devices SET device_id=? WHERE device_id=?", (alias, old_a))
                    self._conn.execute("UPDATE ic_regulation_rules SET device_id=? WHERE device_id=?", (alias, old_a))
                    self._conn.execute("UPDATE ic_control_state SET device_id=? WHERE device_id=?", (alias, old_a))
                    self._conn.execute("UPDATE ic_telemetry_points SET device_id=? WHERE device_id=?", (alias, old_a))
            else:
                self._conn.execute(
                    "UPDATE ic_devices SET device_name=? WHERE ac_alias=?",
                    (ac_name, alias),
                )
            self._conn.execute(
                """
                INSERT INTO ic_air_conditioners (
                    ac_alias, ac_name, ir_vendor,
                    ir_pronto_winter, ir_pronto_summer, ir_pronto_off,
                    ir_b64_winter, ir_b64_summer, ir_b64_off,
                    ir_cmd_modes_json, ir_tested_json, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(ac_alias) DO UPDATE SET
                    ac_name=excluded.ac_name,
                    ir_vendor=excluded.ir_vendor,
                    ir_pronto_winter=excluded.ir_pronto_winter,
                    ir_pronto_summer=excluded.ir_pronto_summer,
                    ir_pronto_off=excluded.ir_pronto_off,
                    ir_b64_winter=excluded.ir_b64_winter,
                    ir_b64_summer=excluded.ir_b64_summer,
                    ir_b64_off=excluded.ir_b64_off,
                    ir_cmd_modes_json=excluded.ir_cmd_modes_json,
                    ir_tested_json=excluded.ir_tested_json,
                    updated_at=excluded.updated_at
                """,
                (
                    alias,
                    ac_name,
                    vendor,
                    str(data.get("ir_pronto_winter", existing.get("ir_pronto_winter", "")) or "").strip(),
                    str(data.get("ir_pronto_summer", existing.get("ir_pronto_summer", "")) or "").strip(),
                    str(data.get("ir_pronto_off", existing.get("ir_pronto_off", "")) or "").strip(),
                    str(data.get("ir_b64_winter", existing.get("ir_b64_winter", "")) or "").strip(),
                    str(data.get("ir_b64_summer", existing.get("ir_b64_summer", "")) or "").strip(),
                    str(data.get("ir_b64_off", existing.get("ir_b64_off", "")) or "").strip(),
                    modes_json,
                    tested_json,
                    now_iso,
                ),
            )
            self._conn.commit()
        return alias

    def delete_air_conditioner(self, ac_alias: str) -> tuple[bool, str]:
        alias = str(ac_alias or "").strip()
        if not alias:
            return False, "Не указан алиас кондиционера."
        with self._lock:
            used = self._conn.execute(
                "SELECT device_name, device_id FROM ic_devices WHERE ac_alias=?",
                (alias,),
            ).fetchall()
            if used:
                names = ", ".join(str(r["device_name"] or r["device_id"]) for r in used)
                return False, f"Нельзя удалить кондиционер «{alias}»: он используется в паре ({names})."
            self._conn.execute("DELETE FROM ic_air_conditioners WHERE ac_alias=?", (alias,))
            self._conn.commit()
        return True, f"Кондиционер «{alias}» удалён."

    def clone_ir_button_for_ac(self, target_ac_alias: str, target_cmd: str, source_ac_alias: str, source_cmd: str) -> bool:
        cmd_fields = {
            "on_winter": ("ir_pronto_winter", "ir_b64_winter"),
            "on_summer": ("ir_pronto_summer", "ir_b64_summer"),
            "off": ("ir_pronto_off", "ir_b64_off"),
        }
        if target_cmd not in cmd_fields or source_cmd not in cmd_fields:
            return False
        src = self.get_air_conditioner(source_ac_alias)
        tgt = self.get_air_conditioner(target_ac_alias)
        if not src or not tgt:
            return False
        sp_f, sb_f = cmd_fields[source_cmd]
        tp_f, tb_f = cmd_fields[target_cmd]
        pronto = str(src.get(sp_f) or "").strip()
        if not pronto:
            return False
        b64 = str(src.get(sb_f) or "").strip()
        modes = _parse_json_dict(tgt.get("ir_cmd_modes_json"))
        modes[target_cmd] = "manual"
        self.upsert_air_conditioner(
            {
                "ac_alias": target_ac_alias,
                tp_f: pronto,
                tb_f: b64,
                "ir_cmd_modes": modes,
            }
        )
        return True

    def upsert_device(self, data: dict[str, Any]) -> None:
        dev_id = str(data.get("device_id") or "").strip()
        if not dev_id:
            raise ValueError("device_id is required")
        now_iso = _utc_iso()
        with self._lock:
            existing = self.get_device_state(dev_id) or {}
            season_raw = str(data.get("season_mode") or existing.get("season_mode") or "winter").strip().lower()
            season = "summer" if season_raw in ("summer", "cool") else "winter"

            temp_val = data["temperature_c"] if "temperature_c" in data else existing.get("temperature_c")
            if temp_val is not None and not math.isfinite(safe_float(temp_val, float("nan"))):
                temp_val = None
            hum_val = data["humidity_pct"] if "humidity_pct" in data else existing.get("humidity_pct")
            if hum_val is not None and not math.isfinite(safe_float(hum_val, float("nan"))):
                hum_val = None

            ac_alias_val = str(
                data["ac_alias"]
                if "ac_alias" in data
                else (data["ir_device_name"] if "ir_device_name" in data else (existing.get("ac_alias") or existing.get("ir_device_name") or ""))
            ).strip()
            rem_alias_val = str(data.get("remote_alias", existing.get("remote_alias", "")) or "").strip()
            has_legacy_rem_fields = any(
                k in data
                for k in (
                    "entity_mapping",
                    "entity_mapping_json",
                    "remote_ha_device_id",
                    "remote_entity",
                    "temperature_sensor",
                    "humidity_sensor",
                )
            )
            if not rem_alias_val and has_legacy_rem_fields:
                rem_alias_val = f"rem_{dev_id}"

            dev_name = str(data.get("device_name") or existing.get("device_name") or dev_id).strip()
            params = (
                dev_id,
                dev_name,
                rem_alias_val,
                ac_alias_val,
                1 if bool(data.get("assumed_is_on", existing.get("assumed_is_on", False))) else 0,
                season,
                normalize_target_temp(data.get("target_temp_c", existing.get("target_temp_c")), DEFAULT_TARGET_TEMP_C),
                1 if bool(data.get("vacation_mode", existing.get("vacation_mode", False))) else 0,
                float(temp_val) if temp_val is not None else None,
                float(hum_val) if hum_val is not None else None,
                data.get("last_command_at", existing.get("last_command_at")),
                now_iso,
            )
            self._conn.execute(
                """
                INSERT INTO ic_devices (
                    device_id, device_name, remote_alias, ac_alias,
                    assumed_is_on, season_mode, target_temp_c, vacation_mode,
                    temperature_c, humidity_pct, last_command_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(device_id) DO UPDATE SET
                    device_name=excluded.device_name,
                    remote_alias=excluded.remote_alias,
                    ac_alias=excluded.ac_alias,
                    assumed_is_on=excluded.assumed_is_on,
                    season_mode=excluded.season_mode,
                    target_temp_c=excluded.target_temp_c,
                    vacation_mode=excluded.vacation_mode,
                    temperature_c=excluded.temperature_c,
                    humidity_pct=excluded.humidity_pct,
                    last_command_at=excluded.last_command_at,
                    updated_at=excluded.updated_at
                """,
                params,
            )
            if ac_alias_val and not self.get_air_conditioner(ac_alias_val):
                ir_tested = data.get("ir_tested")
                it_json = json.dumps(ir_tested, ensure_ascii=False) if isinstance(ir_tested, dict) else str(data.get("ir_tested_json") or "{}")
                ir_cmd_modes = data.get("ir_cmd_modes")
                modes_json = json.dumps(ir_cmd_modes, ensure_ascii=False) if isinstance(ir_cmd_modes, dict) else str(data.get("ir_cmd_modes_json") or "{}")
                self._conn.execute(
                    """
                    INSERT OR IGNORE INTO ic_air_conditioners (
                        ac_alias, ac_name, ir_vendor,
                        ir_pronto_winter, ir_pronto_summer, ir_pronto_off,
                        ir_b64_winter, ir_b64_summer, ir_b64_off,
                        ir_cmd_modes_json, ir_tested_json, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        ac_alias_val,
                        dev_name,
                        str(data.get("ir_vendor") or "").strip(),
                        str(data.get("ir_pronto_winter") or "").strip(),
                        str(data.get("ir_pronto_summer") or "").strip(),
                        str(data.get("ir_pronto_off") or "").strip(),
                        str(data.get("ir_b64_winter") or "").strip(),
                        str(data.get("ir_b64_summer") or "").strip(),
                        str(data.get("ir_b64_off") or "").strip(),
                        modes_json,
                        it_json,
                        now_iso,
                    ),
                )
            if rem_alias_val and has_legacy_rem_fields and not self.get_remote(rem_alias_val):
                em = data.get("entity_mapping")
                if not isinstance(em, dict):
                    em = _parse_json_dict(data.get("entity_mapping_json"))
                self._conn.execute(
                    """
                    INSERT OR IGNORE INTO ic_remotes (
                        remote_alias, remote_name, ha_device_id, remote_entity,
                        sensor_ha_device_id, sensor_ha_device_name,
                        temperature_sensor, humidity_sensor, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        rem_alias_val,
                        str(data.get("remote_ha_device_name") or rem_alias_val).strip(),
                        str(data.get("remote_ha_device_id") or "").strip(),
                        str(data.get("remote_entity") or em.get("remote_entity") or "").strip(),
                        str(data.get("sensor_ha_device_id") or "").strip(),
                        str(data.get("sensor_ha_device_name") or "").strip(),
                        str(data.get("temperature_sensor") or em.get("temperature_sensor") or "").strip(),
                        str(data.get("humidity_sensor") or em.get("humidity_sensor") or "").strip(),
                        now_iso,
                    ),
                )
            self._conn.commit()

    def update_device_power(self, device_id: str, assumed_is_on: bool, mark_command: bool = True) -> None:
        now_iso = _utc_iso()
        with self._lock:
            if mark_command:
                self._conn.execute(
                    "UPDATE ic_devices SET assumed_is_on=?, last_command_at=?, updated_at=? WHERE device_id=?",
                    (1 if assumed_is_on else 0, now_iso, now_iso, str(device_id)),
                )
            else:
                self._conn.execute(
                    "UPDATE ic_devices SET assumed_is_on=?, updated_at=? WHERE device_id=?",
                    (1 if assumed_is_on else 0, now_iso, str(device_id)),
                )
            self._conn.commit()

    def update_device_readings(self, device_id: str, temp_c: float | None, hum_pct: float | None) -> None:
        now_iso = _utc_iso()
        t_val = float(temp_c) if temp_c is not None and math.isfinite(float(temp_c)) else None
        h_val = float(hum_pct) if hum_pct is not None and math.isfinite(float(hum_pct)) else None
        with self._lock:
            self._conn.execute(
                "UPDATE ic_devices SET temperature_c=?, humidity_pct=?, updated_at=? WHERE device_id=?",
                (t_val, h_val, now_iso, str(device_id)),
            )
            self._conn.commit()

    def rename_device_id(self, old_id: str, new_id: str) -> bool:
        src = str(old_id or "").strip()
        dst = str(new_id or "").strip()
        if not src or not dst:
            return False
        if src == dst:
            return True
        with self._lock:
            exists_src = self._conn.execute("SELECT 1 FROM ic_devices WHERE device_id=?", (src,)).fetchone()
            exists_dst = self._conn.execute("SELECT 1 FROM ic_devices WHERE device_id=?", (dst,)).fetchone()
            if not exists_src or exists_dst:
                return False
            self._conn.execute("UPDATE ic_devices SET device_id=?, ac_alias=? WHERE device_id=?", (dst, dst, src))
            self._conn.execute("UPDATE ic_regulation_rules SET device_id=? WHERE device_id=?", (dst, src))
            self._conn.execute("UPDATE ic_control_state SET device_id=? WHERE device_id=?", (dst, src))
            self._conn.execute("UPDATE ic_telemetry_points SET device_id=? WHERE device_id=?", (dst, src))
            self._conn.commit()
            return True

    def delete_device(self, device_id: str) -> None:
        did = str(device_id or "").strip()
        with self._lock:
            self._conn.execute("DELETE FROM ic_devices WHERE device_id=?", (did,))
            self._conn.execute("DELETE FROM ic_regulation_rules WHERE device_id=?", (did,))
            self._conn.execute("DELETE FROM ic_control_state WHERE device_id=?", (did,))
            self._conn.execute("DELETE FROM ic_telemetry_points WHERE device_id=?", (did,))
            self._conn.commit()

    def is_onboarding_dismissed(self) -> bool:
        return self.get_setting("onboarding_dismissed", "0") == "1"

    def set_onboarding_dismissed(self, dismissed: bool = True) -> None:
        self.set_setting("onboarding_dismissed", "1" if dismissed else "0")

    def clone_ir_button(self, target_device_id: str, target_cmd: str, source_device_id: str, source_cmd: str) -> bool:
        cmd_fields = {
            "on_winter": ("ir_pronto_winter", "ir_b64_winter"),
            "on_summer": ("ir_pronto_summer", "ir_b64_summer"),
            "off": ("ir_pronto_off", "ir_b64_off"),
        }
        if target_cmd not in cmd_fields or source_cmd not in cmd_fields:
            return False
        src = self.get_device_state(source_device_id)
        tgt = self.get_device_state(target_device_id)
        if not src or not tgt:
            return False
        sp_f, sb_f = cmd_fields[source_cmd]
        tp_f, tb_f = cmd_fields[target_cmd]
        pronto = str(src.get(sp_f) or "").strip()
        if not pronto:
            return False
        b64 = str(src.get(sb_f) or "").strip()
        tgt_ui = device_row_to_ui_dict(tgt)
        modes = dict(tgt_ui.get("ir_cmd_modes") or {})
        modes[target_cmd] = "manual"
        tgt_ac = str(tgt.get("ac_alias") or tgt.get("ir_device_name") or tgt.get("device_id") or "").strip()
        if not tgt_ac:
            return False
        self.upsert_air_conditioner(
            {
                "ac_alias": tgt_ac,
                "ac_name": str(tgt.get("device_name") or tgt_ac),
                tp_f: pronto,
                tb_f: b64,
                "ir_cmd_modes": modes,
            }
        )
        if not str(tgt.get("ac_alias") or "").strip():
            self.upsert_device({"device_id": str(tgt["device_id"]), "ac_alias": tgt_ac})
        return True

    def clone_ir_settings(self, target_device_id: str, source_device_id: str) -> bool:
        src = self.get_device_state(source_device_id)
        tgt = self.get_device_state(target_device_id)
        if not src or not tgt:
            return False
        tgt_ac = str(tgt.get("ac_alias") or tgt.get("ir_device_name") or tgt.get("device_id") or "").strip()
        if not tgt_ac:
            return False
        self.upsert_air_conditioner(
            {
                "ac_alias": tgt_ac,
                "ac_name": str(tgt.get("device_name") or tgt_ac),
                "ir_vendor": str(src.get("ir_vendor") or ""),
                "ir_pronto_winter": str(src.get("ir_pronto_winter") or ""),
                "ir_pronto_summer": str(src.get("ir_pronto_summer") or ""),
                "ir_pronto_off": str(src.get("ir_pronto_off") or ""),
                "ir_b64_winter": str(src.get("ir_b64_winter") or ""),
                "ir_b64_summer": str(src.get("ir_b64_summer") or ""),
                "ir_b64_off": str(src.get("ir_b64_off") or ""),
                "ir_cmd_modes_json": str(src.get("ir_cmd_modes_json") or "{}"),
                "ir_tested_json": "{}",
            }
        )
        if not str(tgt.get("ac_alias") or "").strip():
            self.upsert_device({"device_id": str(tgt["device_id"]), "ac_alias": tgt_ac})
        return True

    def list_room_profiles(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM ic_room_profiles ORDER BY profile_name, profile_id").fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                d = dict(r)
                params = _parse_json_dict(d.get("params_json"))
                merged = {**params, **d}
                merged["params"] = params
                out.append(merged)
            return out

    def get_room_profile(self, profile_id: str) -> dict[str, Any] | None:
        pid = str(profile_id or "").strip()
        if not pid:
            return None
        for p in self.list_room_profiles():
            if str(p.get("profile_id") or "") == pid:
                return p
        return None

    def export_room_profiles_backup(self) -> str:
        profs = self.list_room_profiles()
        items = []
        for p in profs:
            params = dict(p.get("params") or {})
            items.append(
                {
                    "profile_id": str(p.get("profile_id") or ""),
                    "profile_name": str(p.get("profile_name") or ""),
                    "updated_at": str(p.get("updated_at") or ""),
                    **params,
                }
            )
        return json.dumps(
            {"schema": "smart-ic-profiles-v1", "exported_at": _utc_iso(), "profiles": items},
            ensure_ascii=False,
            indent=2,
        )

    def restore_room_profiles(self, raw_text: str) -> int:
        s = str(raw_text or "").strip()
        if not s:
            return 0
        rows: list[dict[str, Any]] = []
        try:
            parsed = json.loads(s)
            if isinstance(parsed, dict) and isinstance(parsed.get("profiles"), list):
                rows = [x for x in parsed["profiles"] if isinstance(x, dict)]
            elif isinstance(parsed, list):
                rows = [x for x in parsed if isinstance(x, dict)]
            elif isinstance(parsed, dict):
                rows = [parsed]
        except (json.JSONDecodeError, TypeError, ValueError):
            rows = _parse_ndjson_or_json_rows(s)

        existing = self.list_room_profiles()
        existing_ids = {str(p.get("profile_id") or "").strip() for p in existing}
        existing_names = {str(p.get("profile_name") or "").strip() for p in existing}

        count = 0
        skip_keys = {"user_id", "profile_id", "profile_name", "updated_at", "device_id", "ir_hub_id", "sensor_id"}
        for r in rows:
            pid = str(r.get("profile_id") or "").strip() or str(uuid.uuid4())
            if pid in existing_ids:
                pid = str(uuid.uuid4())
            pname = str(r.get("profile_name") or pid).strip()
            if pname in existing_names:
                pname = f"{pname} ({pid})"
            params = {k: v for k, v in r.items() if k not in skip_keys}
            self.upsert_room_profile(pid, pname, params)
            existing_ids.add(pid)
            existing_names.add(pname)
            count += 1
        append_log("ic_profiles_restored", {"count": count, "mode": "append"}, level="info")
        return count

    def upsert_room_profile(self, profile_id: str, profile_name: str, params: dict[str, Any]) -> None:
        pid = str(profile_id or "").strip()
        if not pid:
            raise ValueError("profile_id is required")
        now_iso = _utc_iso()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO ic_room_profiles(profile_id, profile_name, params_json, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(profile_id) DO UPDATE SET
                    profile_name=excluded.profile_name,
                    params_json=excluded.params_json,
                    updated_at=excluded.updated_at
                """,
                (pid, str(profile_name or pid).strip(), json.dumps(params or {}, ensure_ascii=False), now_iso),
            )
            self._conn.commit()

    def rename_room_profile(self, profile_id: str, new_name: str) -> bool:
        pid = str(profile_id or "").strip()
        clean_name = str(new_name or "").strip()
        if not pid or not clean_name:
            return False
        now_iso = _utc_iso()
        with self._lock:
            cur = self._conn.execute(
                "UPDATE ic_room_profiles SET profile_name=?, updated_at=? WHERE profile_id=?",
                (clean_name, now_iso, pid),
            )
            self._conn.commit()
            return cur.rowcount > 0

    def update_room_profile_description(self, profile_id: str, new_description: str) -> bool:
        pid = str(profile_id or "").strip()
        if not pid:
            return False
        desc = str(new_description or "").strip()
        now_iso = _utc_iso()
        with self._lock:
            row = self._conn.execute(
                "SELECT params_json FROM ic_room_profiles WHERE profile_id=?",
                (pid,),
            ).fetchone()
            if not row:
                return False
            try:
                params = json.loads(str(row["params_json"] or "{}"))
            except (json.JSONDecodeError, TypeError):
                params = {}
            if not isinstance(params, dict):
                params = {}
            params["description"] = desc
            cur = self._conn.execute(
                "UPDATE ic_room_profiles SET params_json=?, updated_at=? WHERE profile_id=?",
                (json.dumps(params, ensure_ascii=False), now_iso, pid),
            )
            self._conn.commit()
            return cur.rowcount > 0

    def export_all_settings_backup(self) -> str:
        with self._lock:
            local_settings = {
                str(r["key"]): str(r["value"] or "")
                for r in self._conn.execute("SELECT key, value FROM local_settings ORDER BY key").fetchall()
            }
            remotes = [dict(r) for r in self._conn.execute("SELECT * FROM ic_remotes ORDER BY remote_alias").fetchall()]
            air_conditioners = [dict(r) for r in self._conn.execute("SELECT * FROM ic_air_conditioners ORDER BY ac_alias").fetchall()]
            devices = [dict(r) for r in self._conn.execute("SELECT * FROM ic_devices ORDER BY device_id").fetchall()]
            room_profiles = [dict(r) for r in self._conn.execute("SELECT * FROM ic_room_profiles ORDER BY profile_name, profile_id").fetchall()]
            regulation_rules = [dict(r) for r in self._conn.execute("SELECT * FROM ic_regulation_rules ORDER BY device_id").fetchall()]
        return json.dumps(
            {
                "schema": "smart-ic-settings-v1",
                "exported_at": _utc_iso(),
                "local_settings": local_settings,
                "remotes": remotes,
                "air_conditioners": air_conditioners,
                "devices": devices,
                "room_profiles": room_profiles,
                "regulation_rules": regulation_rules,
            },
            ensure_ascii=False,
            indent=2,
        )

    def import_all_settings_backup(self, raw_text: str) -> dict[str, int]:
        s = str(raw_text or "").strip()
        if not s:
            raise ValueError("Файл настроек пуст.")
        try:
            parsed = json.loads(s)
        except (json.JSONDecodeError, TypeError, ValueError) as exc:
            raise ValueError(f"Некорректный JSON в файле настроек: {exc}") from exc
        if not isinstance(parsed, dict) or parsed.get("schema") != "smart-ic-settings-v1":
            raise ValueError("Неверный формат файла настроек (ожидается schema: smart-ic-settings-v1).")

        local_settings = parsed.get("local_settings") if isinstance(parsed.get("local_settings"), dict) else {}
        remotes = [r for r in (parsed.get("remotes") or []) if isinstance(r, dict) and str(r.get("remote_alias") or "").strip()]
        acs = [a for a in (parsed.get("air_conditioners") or []) if isinstance(a, dict) and str(a.get("ac_alias") or "").strip()]
        devices = [d for d in (parsed.get("devices") or []) if isinstance(d, dict) and str(d.get("device_id") or "").strip()]
        profiles = [p for p in (parsed.get("room_profiles") or []) if isinstance(p, dict) and str(p.get("profile_id") or "").strip()]
        rules = [r for r in (parsed.get("regulation_rules") or []) if isinstance(r, dict) and str(r.get("device_id") or "").strip()]

        now_iso = _utc_iso()
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM ic_regulation_rules")
            self._conn.execute("DELETE FROM ic_devices")
            self._conn.execute("DELETE FROM ic_air_conditioners")
            self._conn.execute("DELETE FROM ic_remotes")
            self._conn.execute("DELETE FROM ic_room_profiles")

            for k, v in local_settings.items():
                key_s = str(k or "").strip()
                if key_s:
                    self._conn.execute(
                        "INSERT OR REPLACE INTO local_settings(key, value, updated_at) VALUES (?, ?, ?)",
                        (key_s, "" if v is None else str(v), now_iso),
                    )

            def _bulk_restore(table: str, items: list[dict[str, Any]]) -> None:
                cols = [str(c[1]) for c in self._conn.execute(f"PRAGMA table_info({table})").fetchall()]
                if not cols:
                    return
                for item in items:
                    row_map = {c: item[c] for c in cols if c in item}
                    if "updated_at" in cols and not row_map.get("updated_at"):
                        row_map["updated_at"] = now_iso
                    if not row_map:
                        continue
                    use_cols = list(row_map.keys())
                    cols_sql = ", ".join(use_cols)
                    ph_sql = ", ".join("?" for _ in use_cols)
                    self._conn.execute(
                        f"INSERT OR REPLACE INTO {table} ({cols_sql}) VALUES ({ph_sql})",
                        tuple(row_map[c] for c in use_cols),
                    )

            _bulk_restore("ic_remotes", remotes)
            _bulk_restore("ic_air_conditioners", acs)
            _bulk_restore("ic_devices", devices)
            _bulk_restore("ic_room_profiles", profiles)
            _bulk_restore("ic_regulation_rules", rules)

            valid_dids = [str(d.get("device_id") or "").strip() for d in devices if str(d.get("device_id") or "").strip()]
            if valid_dids:
                ph = ",".join("?" for _ in valid_dids)
                self._conn.execute(f"DELETE FROM ic_telemetry_points WHERE device_id NOT IN ({ph})", tuple(valid_dids))
                self._conn.execute(f"DELETE FROM ic_control_state WHERE device_id NOT IN ({ph})", tuple(valid_dids))
            else:
                self._conn.execute("DELETE FROM ic_telemetry_points")
                self._conn.execute("DELETE FROM ic_control_state")

        return {
            "remotes": len(remotes),
            "air_conditioners": len(acs),
            "devices": len(devices),
            "profiles": len(profiles),
            "rules": len(rules),
        }

    def delete_room_profile(self, profile_id: str) -> None:
        pid = str(profile_id or "").strip()
        with self._lock:
            self._conn.execute("DELETE FROM ic_room_profiles WHERE profile_id=?", (pid,))
            self._conn.execute(
                "UPDATE ic_regulation_rules SET profile_id='custom' WHERE profile_id=?",
                (pid,),
            )
            self._conn.commit()

    def get_regulation_rule(self, device_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM ic_regulation_rules WHERE device_id = ?",
                (str(device_id or "").strip(),),
            ).fetchone()
            if not row:
                return None
            d = dict(row)
            d["auto_enabled"] = bool(d.get("auto_enabled", 1))
            d["predictive_enabled"] = bool(d.get("predictive_enabled", 1))
            return d

    def upsert_regulation_rule(self, rule: dict[str, Any]) -> None:
        did = str(rule.get("device_id") or "").strip()
        if not did:
            raise ValueError("device_id is required")
        base = default_ic_regulation_rule(did, str(rule.get("device_name") or did))
        merged = {**base, **{k: v for k, v in rule.items() if v is not None}}
        now_iso = _utc_iso()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO ic_regulation_rules (
                    device_id, device_name, profile_id, auto_enabled, predictive_enabled,
                    hysteresis_c, overshoot_margin_c, temp_offset_c, temp_offset_winter_c,
                    temp_offset_summer_c, window_start, window_end, min_hold_minutes,
                    startup_delay_minutes, max_on_minutes, max_off_minutes, plateau_check_minutes,
                    plateau_slope_c_h, plateau_rest_minutes, ols_window_minutes, look_ahead_minutes,
                    min_r2, min_slope_c_h, min_points, smooth_points, gradient_check_min_delta_c,
                    max_retry_count, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(device_id) DO UPDATE SET
                    device_name=excluded.device_name,
                    profile_id=excluded.profile_id,
                    auto_enabled=excluded.auto_enabled,
                    predictive_enabled=excluded.predictive_enabled,
                    hysteresis_c=excluded.hysteresis_c,
                    overshoot_margin_c=excluded.overshoot_margin_c,
                    temp_offset_c=excluded.temp_offset_c,
                    temp_offset_winter_c=excluded.temp_offset_winter_c,
                    temp_offset_summer_c=excluded.temp_offset_summer_c,
                    window_start=excluded.window_start,
                    window_end=excluded.window_end,
                    min_hold_minutes=excluded.min_hold_minutes,
                    startup_delay_minutes=excluded.startup_delay_minutes,
                    max_on_minutes=excluded.max_on_minutes,
                    max_off_minutes=excluded.max_off_minutes,
                    plateau_check_minutes=excluded.plateau_check_minutes,
                    plateau_slope_c_h=excluded.plateau_slope_c_h,
                    plateau_rest_minutes=excluded.plateau_rest_minutes,
                    ols_window_minutes=excluded.ols_window_minutes,
                    look_ahead_minutes=excluded.look_ahead_minutes,
                    min_r2=excluded.min_r2,
                    min_slope_c_h=excluded.min_slope_c_h,
                    min_points=excluded.min_points,
                    smooth_points=excluded.smooth_points,
                    gradient_check_min_delta_c=excluded.gradient_check_min_delta_c,
                    max_retry_count=excluded.max_retry_count,
                    updated_at=excluded.updated_at
                """,
                (
                    did,
                    str(merged["device_name"]),
                    str(merged["profile_id"] or "custom"),
                    1 if bool(merged["auto_enabled"]) else 0,
                    1 if bool(merged["predictive_enabled"]) else 0,
                    safe_float(merged["hysteresis_c"], 1.0),
                    safe_float(merged["overshoot_margin_c"], 2.0),
                    parse_temp_offset(merged["temp_offset_c"], 0.0),
                    parse_temp_offset(merged["temp_offset_winter_c"], 0.0),
                    parse_temp_offset(merged["temp_offset_summer_c"], 0.0),
                    normalize_hhmm(merged["window_start"]) or "22:00",
                    normalize_hhmm(merged["window_end"]) or "10:00",
                    max(1, safe_int(merged["min_hold_minutes"], 15)),
                    max(0, safe_int(merged["startup_delay_minutes"], 5)),
                    max(0, safe_int(merged["max_on_minutes"], 90)),
                    max(0, safe_int(merged["max_off_minutes"], 0)),
                    max(0, safe_int(merged["plateau_check_minutes"], 45)),
                    max(0.0, safe_float(merged["plateau_slope_c_h"], 0.08)),
                    max(1, safe_int(merged["plateau_rest_minutes"], 35)),
                    max(10, safe_int(merged["ols_window_minutes"], 30)),
                    max(0, safe_int(merged["look_ahead_minutes"], 15)),
                    min(1.0, max(0.0, safe_float(merged["min_r2"], 0.55))),
                    max(0.0, safe_float(merged["min_slope_c_h"], 0.15)),
                    max(3, safe_int(merged["min_points"], 5)),
                    max(1, safe_int(merged["smooth_points"], 3)),
                    max(0.0, safe_float(merged["gradient_check_min_delta_c"], 0.1)),
                    max(0, safe_int(merged["max_retry_count"], 3)),
                    now_iso,
                ),
            )
            self._conn.commit()

    def get_control_state(self, device_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM ic_control_state WHERE device_id = ?",
                (str(device_id or "").strip(),),
            ).fetchone()
            if not row:
                return None
            d = dict(row)
            d["command_mismatch"] = bool(d.get("command_mismatch", 0))
            d["pending_window_off"] = bool(d.get("pending_window_off", 0))
            return d

    def upsert_control_state(self, device_id: str, ctrl: dict[str, Any]) -> None:
        did = str(device_id or "").strip()
        now_iso = _utc_iso()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO ic_control_state (
                    device_id, fsm_state, hold_until, hold_started_at, hold_start_temp_c,
                    retry_count, command_mismatch, window_reset_at, window_override_mode,
                    window_override_until, last_slope_c_h, last_r2, last_predicted_temp_c,
                    last_reason, pending_window_off, remote_unavailable_since, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(device_id) DO UPDATE SET
                    fsm_state=excluded.fsm_state,
                    hold_until=excluded.hold_until,
                    hold_started_at=excluded.hold_started_at,
                    hold_start_temp_c=excluded.hold_start_temp_c,
                    retry_count=excluded.retry_count,
                    command_mismatch=excluded.command_mismatch,
                    window_reset_at=excluded.window_reset_at,
                    window_override_mode=excluded.window_override_mode,
                    window_override_until=excluded.window_override_until,
                    last_slope_c_h=excluded.last_slope_c_h,
                    last_r2=excluded.last_r2,
                    last_predicted_temp_c=excluded.last_predicted_temp_c,
                    last_reason=excluded.last_reason,
                    pending_window_off=excluded.pending_window_off,
                    remote_unavailable_since=excluded.remote_unavailable_since,
                    updated_at=excluded.updated_at
                """,
                (
                    did,
                    str(ctrl.get("fsm_state") or "IDLE_OFF"),
                    ctrl.get("hold_until"),
                    ctrl.get("hold_started_at"),
                    ctrl.get("hold_start_temp_c"),
                    max(0, safe_int(ctrl.get("retry_count"), 0)),
                    1 if bool(ctrl.get("command_mismatch", False)) else 0,
                    ctrl.get("window_reset_at"),
                    ctrl.get("window_override_mode"),
                    ctrl.get("window_override_until"),
                    ctrl.get("last_slope_c_h"),
                    ctrl.get("last_r2"),
                    ctrl.get("last_predicted_temp_c"),
                    str(ctrl.get("last_reason") or ""),
                    1 if bool(ctrl.get("pending_window_off", False)) else 0,
                    ctrl.get("remote_unavailable_since"),
                    now_iso,
                ),
            )
            self._conn.commit()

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

        append_log("ic_cloud_dump_imported", counts, level="info")
        return counts


def _opt_double(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        num = float(val)
        return num if math.isfinite(num) else None
    except (TypeError, ValueError):
        return None


def diff_rule_from_profile(
    dev: dict[str, Any] | None,
    rule: dict[str, Any] | None,
    prof: dict[str, Any] | None,
) -> list[dict[str, str]]:
    if not isinstance(prof, dict) or not prof:
        return []
    d = dev if isinstance(dev, dict) else {}
    r = rule if isinstance(rule, dict) else {}
    diffs: list[dict[str, str]] = []
    labels = {
        "target_temp_c": "Целевая T (°C)",
        "season_mode": "Сезонный режим",
        "auto_enabled": "Автоматика",
        "predictive_enabled": "OLS-предиктор",
        "window_start": "Начало окна",
        "window_end": "Конец окна",
        "hysteresis_c": "Гистерезис (°C)",
        "overshoot_margin_c": "Запас cut-off (°C)",
        "temp_offset_c": "Базовая калибровка (°C)",
        "temp_offset_winter_c": "Калибровка Зима (°C)",
        "temp_offset_summer_c": "Калибровка Лето (°C)",
        "plateau_slope_c_h": "Порог плато (°C/ч)",
        "min_r2": "Мин. R²",
        "min_slope_c_h": "Мин. скорость (°C/ч)",
        "gradient_check_min_delta_c": "Мин. сдвиг T (°C)",
        "min_hold_minutes": "Мин. удержание (мин)",
        "startup_delay_minutes": "Задержка старта (мин)",
        "max_on_minutes": "Макс. ON (мин)",
        "max_off_minutes": "Макс. OFF (мин)",
        "plateau_check_minutes": "Проверка плато (мин)",
        "plateau_rest_minutes": "Пауза плато (мин)",
        "ols_window_minutes": "Окно OLS (мин)",
        "look_ahead_minutes": "Горизонт (мин)",
        "min_points": "Мин. точек",
        "smooth_points": "Сглаживание",
        "max_retry_count": "Макс. повторов",
    }

    p_target = _opt_double(prof.get("target_temp_c"))
    if p_target is not None:
        d_target = _opt_double(d.get("target_temp_c"))
        if d_target is None or abs(d_target - p_target) > 1e-3:
            diffs.append({
                "field": "target_temp_c",
                "label": labels["target_temp_c"],
                "old": f"{p_target:g}",
                "new": f"{d_target:g}" if d_target is not None else "—",
            })

    p_season = str(prof.get("season_mode") or "").strip().lower()
    if p_season in ("winter", "summer"):
        d_season_raw = str(d.get("season_mode") or "winter").strip().lower()
        d_season = "summer" if d_season_raw in ("summer", "cool") else "winter"
        if d_season != p_season:
            diffs.append({"field": "season_mode", "label": labels["season_mode"], "old": p_season, "new": d_season})

    for k in ("auto_enabled", "predictive_enabled"):
        if prof.get(k) is not None and bool(r.get(k, True)) != bool(prof[k]):
            diffs.append({
                "field": k,
                "label": labels.get(k, k),
                "old": "вкл" if bool(prof[k]) else "выкл",
                "new": "вкл" if bool(r.get(k, True)) else "выкл",
            })

    for k in ("window_start", "window_end"):
        if prof.get(k) is not None:
            pv_s = normalize_hhmm(prof.get(k))
            rv_s = normalize_hhmm(r.get(k))
            if rv_s != pv_s:
                diffs.append({"field": k, "label": labels.get(k, k), "old": pv_s or "—", "new": rv_s or "—"})

    float_fields = (
        "hysteresis_c", "overshoot_margin_c", "temp_offset_c",
        "temp_offset_winter_c", "temp_offset_summer_c",
        "plateau_slope_c_h", "min_r2", "min_slope_c_h", "gradient_check_min_delta_c",
    )
    for k in float_fields:
        pv = _opt_double(prof.get(k))
        if pv is not None:
            rv = _opt_double(r.get(k))
            if rv is None or abs(rv - pv) > 1e-3:
                diffs.append({
                    "field": k,
                    "label": labels.get(k, k),
                    "old": f"{pv:g}",
                    "new": f"{rv:g}" if rv is not None else "—",
                })

    int_fields = (
        "min_hold_minutes", "startup_delay_minutes", "max_on_minutes", "max_off_minutes",
        "plateau_check_minutes", "plateau_rest_minutes", "ols_window_minutes",
        "look_ahead_minutes", "min_points", "smooth_points", "max_retry_count",
    )
    for k in int_fields:
        if prof.get(k) is not None:
            p_raw = prof[k]
            r_raw = r.get(k)
            try:
                p_i = int(p_raw)
                r_i = int(r_raw) if r_raw is not None else None
                if r_i != p_i:
                    diffs.append({"field": k, "label": labels.get(k, k), "old": str(p_i), "new": str(r_i) if r_i is not None else "—"})
            except (TypeError, ValueError):
                diffs.append({"field": k, "label": labels.get(k, k), "old": str(p_raw), "new": str(r_raw)})

    return diffs


def is_rule_matching_profile(
    dev: dict[str, Any] | None,
    rule: dict[str, Any] | None,
    prof: dict[str, Any] | None,
) -> bool:
    if not isinstance(prof, dict) or not prof:
        return False
    return len(diff_rule_from_profile(dev, rule, prof)) == 0


def load_builtin_ir_presets() -> dict[str, dict[str, Any]]:
    base_dir = Path(__file__).resolve().parent.parent / "ir_presets"
    if not base_dir.is_dir():
        return {}
    out: dict[str, dict[str, Any]] = {}
    for p in sorted(base_dir.glob("*.json")):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("profiles"), dict):
                for prof_id, prof_obj in data["profiles"].items():
                    if isinstance(prof_obj, dict):
                        out[f"{p.stem}:{prof_id}"] = {
                            "file": p.name,
                            "profile_id": prof_id,
                            "label": str(prof_obj.get("label") or prof_id),
                            "commands": prof_obj.get("commands") or {},
                        }
        except (OSError, json.JSONDecodeError, TypeError, ValueError):
            continue
    return out

# BUILD_END: bld-20261222T0950Z-4c8a2e1d | smart_ic_local_bridge/src/local_storage.py | fix v2 remote rename, local_settings backup restore, and clone_ir_* via ic_air_conditioners
