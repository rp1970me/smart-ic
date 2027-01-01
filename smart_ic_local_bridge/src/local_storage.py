# FILE_BUILD: bld-20270101T1130Z-8c3e1a4f | smart_ic_local_bridge/src/local_storage.py
import hashlib
import ipaddress
import contextlib
import json
import sys
import os
import secrets
import socket
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timezone, tzinfo
from pathlib import Path
from typing import Any

from config import DEBUG_MODE, INSTANCE_NAME, LOCAL_DB_PATH, LOCAL_LOG_DIR, TZ_NAME, resolve_timezone
from storage_devices import _DevicesMixin
from utils import parse_utc_dt
from storage_helpers import (
    _opt_double,
    _parse_json_dict,
    _parse_ndjson_or_json_rows,
    _utc_iso,
    _utc_now,
    compute_next_window_boundary_utc,
    compute_window_status,
    default_ic_regulation_rule,
    device_row_to_ui_dict,
    diff_rule_from_profile,
    is_rule_matching_profile,
    load_builtin_ir_presets,
    resolve_effective_window,
    resolve_seasonal_temp_offset,
)
from storage_profiles import _ProfilesRulesMixin
from storage_rooms import _RoomsMixin
from storage_schema import SCHEMA_BACKUP_KEEP, SCHEMA_VERSION, _SchemaMixin
from storage_telemetry import _TelemetryMixin

__all__ = [
    "SCHEMA_BACKUP_KEEP",
    "SCHEMA_VERSION",
    "StateStore",
    "_opt_double",
    "_parse_json_dict",
    "_parse_ndjson_or_json_rows",
    "_utc_iso",
    "_utc_now",
    "append_log",
    "compute_next_window_boundary_utc",
    "compute_window_status",
    "default_ic_regulation_rule",
    "device_row_to_ui_dict",
    "normalize_cidr_entries",
    "resolve_host_id",
    "resolve_instance_uuid",
    "resolve_runtime_mode",
    "get_daily_log_health",
    "diff_rule_from_profile",
    "is_rule_matching_profile",
    "load_builtin_ir_presets",
    "read_raw_log_text",
    "read_recent_logs",
    "resolve_calendar_season",
    "resolve_effective_window",
    "resolve_seasonal_temp_offset",
]

_LOG_LOCK = threading.Lock()
_DEFAULT_LOG_MAX_BYTES = 10 * 1024 * 1024


def _log_file_path() -> Path:
    return Path(LOCAL_LOG_DIR) / "smart_ic.jsonl"


def _log_health_file_path() -> Path:
    return Path(LOCAL_LOG_DIR) / "log_health.json"


def _normalize_log_severity(level: Any) -> str | None:
    lvl = str(level or "").strip().lower()
    if lvl in ("error", "err", "critical"):
        return "error"
    if lvl in ("warn", "warning"):
        return "warn"
    return None


def _record_log_health_entry(health: dict[str, Any], entry: dict[str, Any]) -> None:
    sev = _normalize_log_severity(entry.get("level"))
    if sev not in ("error", "warn"):
        return
    slot_key = "last_error" if sev == "error" else "last_warn"
    health[slot_key] = entry
    data = entry.get("data") if isinstance(entry.get("data"), dict) else {}
    dev_id = str(data.get("device_id") or "").strip()
    room_alias = str(data.get("room_alias") or "").strip()
    if dev_id:
        by_dev = health.setdefault("by_device", {})
        if isinstance(by_dev, dict):
            bucket = by_dev.setdefault(dev_id, {})
            if isinstance(bucket, dict):
                bucket[slot_key] = entry
    if room_alias:
        by_room = health.setdefault("by_room", {})
        if isinstance(by_room, dict):
            bucket = by_room.setdefault(room_alias, {})
            if isinstance(bucket, dict):
                bucket[slot_key] = entry
    if not dev_id and not room_alias:
        glob = health.setdefault("global", {})
        if isinstance(glob, dict):
            glob[slot_key] = entry


def _read_log_health_unlocked() -> dict[str, Any]:
    hp = _log_health_file_path()
    if hp.exists():
        try:
            raw = json.loads(hp.read_text(encoding="utf-8", errors="replace"))
            if isinstance(raw, dict) and any(k in raw for k in ("global", "by_device", "by_room")):
                return raw
        except (OSError, json.JSONDecodeError) as exc:
            sys.stderr.write(f"[log_health] failed to read cache: {exc}\n")
    fp = _log_file_path()
    health: dict[str, Any] = {"global": {}, "by_device": {}, "by_room": {}}
    if fp.exists():
        try:
            lines = fp.read_text(encoding="utf-8", errors="replace").splitlines()
            for ln in lines[-2000:]:
                s = ln.strip()
                if not s:
                    continue
                try:
                    obj = json.loads(s)
                except json.JSONDecodeError:
                    continue
                if not isinstance(obj, dict):
                    continue
                _record_log_health_entry(health, obj)
        except OSError as exc:
            sys.stderr.write(f"[log_health] failed to scan log file: {exc}\n")
    return health


def _write_log_health_unlocked(health: dict[str, Any]) -> None:
    hp = _log_health_file_path()
    try:
        hp.parent.mkdir(parents=True, exist_ok=True)
        hp.write_text(json.dumps(health, ensure_ascii=False), encoding="utf-8")
    except OSError as exc:
        sys.stderr.write(f"[log_health] failed to write cache: {exc}\n")


def get_daily_log_health(
    tz: tzinfo,
    device_id: str | None = None,
    room_alias: str | None = None,
    *,
    scope: str = "auto",
) -> dict[str, Any]:
    with _LOG_LOCK:
        health = _read_log_health_unlocked()
    today_date = datetime.now(timezone.utc).astimezone(tz).date()

    def _today_dt(item: Any) -> datetime | None:
        if not isinstance(item, dict):
            return None
        dt = parse_utc_dt(item.get("ts"))
        if dt and dt.astimezone(tz).date() == today_date:
            return dt
        return None

    dev_q = str(device_id or "").strip()
    room_q = str(room_alias or "").strip()
    eff_scope = str(scope or "auto").strip().lower()
    if eff_scope == "auto":
        eff_scope = "device" if (dev_q or room_q) else "all"

    if eff_scope == "all":
        last_err = health.get("last_error")
        if _today_dt(last_err) is not None:
            return {"status": "error", "event": last_err}
        last_warn = health.get("last_warn")
        if _today_dt(last_warn) is not None:
            return {"status": "warn", "event": last_warn}
        return {"status": "healthy", "event": None}

    buckets: list[dict[str, Any]] = []
    if eff_scope == "global":
        if isinstance(health.get("global"), dict):
            buckets.append(health["global"])
    else:
        if dev_q and isinstance(health.get("by_device"), dict):
            b_dev = health["by_device"].get(dev_q)
            if isinstance(b_dev, dict):
                buckets.append(b_dev)
        if room_q and isinstance(health.get("by_room"), dict):
            b_room = health["by_room"].get(room_q)
            if isinstance(b_room, dict):
                buckets.append(b_room)

    def _pick_latest(slot_key: str) -> dict[str, Any] | None:
        best_ev: dict[str, Any] | None = None
        best_dt: datetime | None = None
        for b in buckets:
            cand = b.get(slot_key)
            dt = _today_dt(cand)
            if dt is None:
                continue
            if best_dt is None or dt >= best_dt:
                best_dt = dt
                best_ev = cand
        return best_ev

    best_err = _pick_latest("last_error")
    if best_err is not None:
        return {"status": "error", "event": best_err}
    best_warn = _pick_latest("last_warn")
    if best_warn is not None:
        return {"status": "warn", "event": best_warn}
    return {"status": "healthy", "event": None}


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
    sev = _normalize_log_severity(lvl)
    with _LOG_LOCK:
        try:
            fp.parent.mkdir(parents=True, exist_ok=True)
            if fp.exists() and fp.stat().st_size > _DEFAULT_LOG_MAX_BYTES:
                bak = fp.with_suffix(".jsonl.1")
                if bak.exists():
                    bak.unlink()
                fp.replace(bak)
            with fp.open("a", encoding="utf-8") as f:
                f.write(line)
            if sev in ("error", "warn"):
                health = _read_log_health_unlocked()
                _record_log_health_entry(health, entry)
                _write_log_health_unlocked(health)
        except OSError as exc:
            sys.stderr.write(f"[log] failed to write log entry: {exc}\n")


def read_recent_logs(tail: int = 200) -> list[dict[str, Any]]:
    fp = _log_file_path()
    if not fp.exists():
        return []
    n = max(1, min(2000, int(tail)))
    with _LOG_LOCK:
        try:
            lines = fp.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return []
    out: list[dict[str, Any]] = []
    for ln in lines[-n:]:
        s = ln.strip()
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


def _norm_month(raw: Any) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    s = str(raw).strip()
    if not s:
        return None
    try:
        m = int(s)
    except (TypeError, ValueError):
        return None
    return m if 1 <= m <= 12 else None


def _month_in_range(cur: int, start: int, end: int) -> bool:
    if start <= end:
        return start <= cur <= end
    return cur >= start or cur <= end


def resolve_calendar_season(now_local: Any, season_cfg: dict[str, Any]) -> str | None:
    cur = int(now_local.month)
    ws = _norm_month(season_cfg.get("winter_start"))
    we = _norm_month(season_cfg.get("winter_end"))
    ss = _norm_month(season_cfg.get("summer_start"))
    se = _norm_month(season_cfg.get("summer_end"))
    if ws is not None and we is not None and _month_in_range(cur, ws, we):
        return "winter"
    if ss is not None and se is not None and _month_in_range(cur, ss, se):
        return "summer"
    return None


class StateStore(_SchemaMixin, _DevicesMixin, _ProfilesRulesMixin, _TelemetryMixin, _RoomsMixin):
    @staticmethod
    def _append_log(event: str, data: dict[str, Any] | None = None, level: str = "info") -> None:
        append_log(event, data, level=level)

    def __init__(self, db_path: str = LOCAL_DB_PATH) -> None:
        self.db_path = str(db_path or LOCAL_DB_PATH)
        self._lock = threading.RLock()
        self._conns_lock = threading.Lock()
        self._conns: dict[int, tuple[threading.Thread, sqlite3.Connection]] = {}
        self._local = threading.local()
        self._mem_conn: sqlite3.Connection | None = None
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        else:
            self._mem_conn = self._open_connection()
        self._init_schema()

    def _prune_dead_connections(self) -> None:
        dead: list[sqlite3.Connection] = []
        with self._conns_lock:
            for tid in list(self._conns.keys()):
                thr, conn = self._conns[tid]
                if not thr.is_alive():
                    dead.append(conn)
                    del self._conns[tid]
        for conn in dead:
            with contextlib.suppress(sqlite3.Error):
                conn.close()

    def _open_connection(self) -> sqlite3.Connection:
        self._prune_dead_connections()
        conn = sqlite3.connect(self.db_path, check_same_thread=False, timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.execute("PRAGMA foreign_keys=ON;")
        thr = threading.current_thread()
        tid = thr.ident or id(thr)
        with self._conns_lock:
            old = self._conns.get(tid)
            self._conns[tid] = (thr, conn)
        if old is not None and old[1] is not conn:
            with contextlib.suppress(sqlite3.Error):
                old[1].close()
        return conn

    @property
    def _conn(self) -> sqlite3.Connection:
        if self._mem_conn is not None:
            return self._mem_conn
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = self._open_connection()
            self._local.conn = conn
        return conn

    def close_thread_connection(self) -> None:
        if self._mem_conn is not None:
            return
        conn = getattr(self._local, "conn", None)
        if conn is None:
            return
        delattr(self._local, "conn")
        thr = threading.current_thread()
        tid = thr.ident or id(thr)
        with self._conns_lock:
            cur = self._conns.get(tid)
            if cur is not None and cur[1] is conn:
                del self._conns[tid]
        with contextlib.suppress(sqlite3.Error):
            conn.close()

    def close(self) -> None:
        with self._lock:
            with self._conns_lock:
                conns = [c for _, c in self._conns.values()]
                self._conns.clear()
            checkpointed = False
            for conn in conns:
                if not checkpointed and self.db_path != ":memory:":
                    try:
                        conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
                        checkpointed = True
                    except sqlite3.Error as exc:
                        self._append_log("sqlite_wal_checkpoint_error", {"error": str(exc)}, level="warn")
                with contextlib.suppress(sqlite3.Error):
                    conn.close()
            self._mem_conn = None
            if hasattr(self._local, "conn"):
                delattr(self._local, "conn")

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

    def is_onboarding_dismissed(self) -> bool:
        return self.get_setting("onboarding_dismissed", "0") == "1"

    def set_onboarding_dismissed(self, dismissed: bool = True) -> None:
        self.set_setting("onboarding_dismissed", "1" if dismissed else "0")

    def get_weather_config(self) -> dict[str, Any]:
        src = str(self.get_setting("weather_source", "none") or "none").strip().lower()
        if src not in ("none", "sensor", "weather", "manual"):
            src = "none"
        last_src = str(self.get_setting("weather_last_source", "weather") or "weather").strip().lower()
        if last_src not in ("sensor", "weather", "manual"):
            last_src = "weather"

        def _f(key: str, default: float) -> float:
            try:
                v = float(self.get_setting(key, str(default)))
                return v if v == v else default
            except (TypeError, ValueError):
                return default

        return {
            "source": src,
            "last_source": last_src,
            "entity_id": str(self.get_setting("weather_entity_id", "") or "").strip(),
            "manual_temp_c": _f("weather_manual_temp_c", 18.0),
            "winter_warm_c": _f("weather_winter_warm_c", 15.0),
            "summer_cool_c": _f("weather_summer_cool_c", 22.0),
            "safety_enabled": self.get_setting("weather_safety_enabled", "0") == "1",
            "safety_min_temp_c": _f("weather_safety_min_temp_c", -15.0),
            "safety_max_temp_c": _f("weather_safety_max_temp_c", 43.0),
            "safety_hyst_c": _f("weather_safety_hyst_c", 2.0),
            "safety_blocked": self.get_setting("weather_safety_blocked", "0") == "1",
        }

    def set_weather_safety_blocked(self, blocked: bool) -> None:
        self.set_setting("weather_safety_blocked", "1" if blocked else "0")

    def set_weather_config(self, cfg: dict[str, Any]) -> dict[str, Any]:
        src = str(cfg.get("source") or "none").strip().lower()
        if src not in ("none", "sensor", "weather", "manual"):
            src = "none"
        eid = str(cfg.get("entity_id") or "").strip()

        def _clamp(val: Any, default: float, lo: float, hi: float) -> float:
            try:
                v = float(val)
                if v != v:
                    return default
                return round(max(lo, min(hi, v)), 1)
            except (TypeError, ValueError):
                return default

        manual_t = _clamp(cfg.get("manual_temp_c"), 18.0, -40.0, 60.0)
        winter_w = _clamp(cfg.get("winter_warm_c"), 15.0, -20.0, 35.0)
        summer_c = _clamp(cfg.get("summer_cool_c"), 22.0, 0.0, 40.0)
        s_en = bool(cfg.get("safety_enabled", False))
        s_min = _clamp(cfg.get("safety_min_temp_c"), -15.0, -40.0, 20.0)
        s_max = _clamp(cfg.get("safety_max_temp_c"), 43.0, 20.0, 60.0)
        if s_min >= s_max:
            s_min, s_max = -15.0, 43.0
        s_hyst = _clamp(cfg.get("safety_hyst_c"), 2.0, 0.5, 10.0)
        self.set_setting("weather_source", src)
        if src in ("sensor", "weather", "manual"):
            self.set_setting("weather_last_source", src)
        self.set_setting("weather_entity_id", eid)
        self.set_setting("weather_manual_temp_c", str(manual_t))
        self.set_setting("weather_winter_warm_c", str(winter_w))
        self.set_setting("weather_summer_cool_c", str(summer_c))
        self.set_setting("weather_safety_enabled", "1" if s_en else "0")
        self.set_setting("weather_safety_min_temp_c", str(s_min))
        self.set_setting("weather_safety_max_temp_c", str(s_max))
        self.set_setting("weather_safety_hyst_c", str(s_hyst))
        if not s_en or src == "none":
            self.set_weather_safety_blocked(False)
        return self.get_weather_config()

    def get_season_config(self) -> dict[str, int | None]:
        return {
            "winter_start": _norm_month(self.get_setting("season_winter_start", "")),
            "winter_end": _norm_month(self.get_setting("season_winter_end", "")),
            "summer_start": _norm_month(self.get_setting("season_summer_start", "")),
            "summer_end": _norm_month(self.get_setting("season_summer_end", "")),
        }

    def set_season_config(self, cfg: dict[str, Any]) -> dict[str, int | None]:
        for k, s_key in (
            ("winter_start", "season_winter_start"),
            ("winter_end", "season_winter_end"),
            ("summer_start", "season_summer_start"),
            ("summer_end", "season_summer_end"),
        ):
            m = _norm_month(cfg.get(k))
            self.set_setting(s_key, str(m) if m is not None else "")
        return self.get_season_config()

    def list_trusted_controllers(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT kid, pubkey_b64, allowed_cidrs_json, label, controller_ip, expires_at, created_at FROM trusted_controllers ORDER BY created_at DESC, kid"
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            try:
                raw_cidrs = json.loads(str(r["allowed_cidrs_json"] or "[]"))
            except (json.JSONDecodeError, TypeError, ValueError):
                raw_cidrs = []
            cidrs = normalize_cidr_entries(raw_cidrs)
            out.append(
                {
                    "kid": str(r["kid"]),
                    "pubkey_b64": str(r["pubkey_b64"]),
                    "allowed_cidrs": cidrs,
                    "label": str(r["label"] or ""),
                    "controller_ip": str(r["controller_ip"] or ""),
                    "expires_at": r["expires_at"],
                    "created_at": str(r["created_at"] or ""),
                }
            )
        return out

    def get_trusted_controller(self, kid: str) -> dict[str, Any] | None:
        clean_kid = str(kid or "").strip()
        if not clean_kid:
            return None
        with self._lock:
            r = self._conn.execute(
                "SELECT kid, pubkey_b64, allowed_cidrs_json, label, controller_ip, expires_at, created_at FROM trusted_controllers WHERE kid = ?",
                (clean_kid,),
            ).fetchone()
        if not r:
            return None
        try:
            raw_cidrs = json.loads(str(r["allowed_cidrs_json"] or "[]"))
        except (json.JSONDecodeError, TypeError, ValueError):
            raw_cidrs = []
        return {
            "kid": str(r["kid"]),
            "pubkey_b64": str(r["pubkey_b64"]),
            "allowed_cidrs": normalize_cidr_entries(raw_cidrs),
            "label": str(r["label"] or ""),
            "controller_ip": str(r["controller_ip"] or ""),
            "expires_at": r["expires_at"],
            "created_at": str(r["created_at"] or ""),
        }

    def upsert_trusted_controller(
        self,
        *,
        kid: str,
        pubkey_b64: str,
        allowed_cidrs: Any = None,
        label: str = "",
        controller_ip: str = "",
        expires_at: str | None = None,
    ) -> dict[str, Any]:
        clean_kid = str(kid or "").strip()
        clean_pub = str(pubkey_b64 or "").strip()
        if not clean_kid or not clean_pub:
            raise ValueError("kid and pubkey_b64 are required")
        cidrs = normalize_cidr_entries(allowed_cidrs)
        ip_s = str(controller_ip or "").strip()
        if ip_s.startswith("::ffff:"):
            ip_s = ip_s[7:]
        if ip_s:
            try:
                ip_obj = ipaddress.ip_address(ip_s)
                covered = False
                for entry in cidrs:
                    if not entry.get("enabled", False):
                        continue
                    try:
                        if ip_obj in ipaddress.ip_network(str(entry.get("cidr") or ""), strict=False):
                            covered = True
                            break
                    except ValueError:
                        continue
                if not covered:
                    host_cidr = f"{ip_obj}/32" if ip_obj.version == 4 else f"{ip_obj}/128"
                    existing = next((x for x in cidrs if x.get("cidr") == host_cidr), None)
                    if existing is not None:
                        existing["enabled"] = True
                        existing["auto_kid"] = clean_kid
                    else:
                        cidrs.append({"cidr": host_cidr, "enabled": True, "auto_kid": clean_kid})
            except ValueError as exc:
                self._append_log("controller_cidr_parse_error", {"kid": clean_kid, "ip": ip_s, "error": str(exc)}, level="debug")
        if not cidrs:
            cidrs = [{"cidr": "192.168.1.0/24", "enabled": False}]
        now_s = _utc_iso()
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO trusted_controllers (kid, pubkey_b64, allowed_cidrs_json, label, controller_ip, expires_at, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(kid) DO UPDATE SET
                    pubkey_b64 = excluded.pubkey_b64,
                    allowed_cidrs_json = excluded.allowed_cidrs_json,
                    label = excluded.label,
                    controller_ip = CASE WHEN excluded.controller_ip != '' THEN excluded.controller_ip ELSE trusted_controllers.controller_ip END,
                    expires_at = excluded.expires_at
                """,
                (clean_kid, clean_pub, json.dumps(cidrs, ensure_ascii=False), str(label or "").strip(), str(controller_ip or "").strip(), expires_at, now_s),
            )
        return self.get_trusted_controller(clean_kid) or {}

    def update_controller_cidrs(self, kid: str, allowed_cidrs: Any) -> dict[str, Any] | None:
        clean_kid = str(kid or "").strip()
        if not clean_kid:
            return None
        cidrs = normalize_cidr_entries(allowed_cidrs)
        with self._lock, self._conn:
            cur = self._conn.execute(
                "UPDATE trusted_controllers SET allowed_cidrs_json = ? WHERE kid = ?",
                (json.dumps(cidrs, ensure_ascii=False), clean_kid),
            )
            if cur.rowcount == 0:
                return None
        return self.get_trusted_controller(clean_kid)

    def delete_trusted_controller(self, kid: str) -> bool:
        clean_kid = str(kid or "").strip()
        if not clean_kid:
            return False
        with self._lock, self._conn:
            cur = self._conn.execute("DELETE FROM trusted_controllers WHERE kid = ?", (clean_kid,))
            return cur.rowcount > 0

    def consume_jti(self, jti: str, exp_ts: int) -> bool:
        clean_jti = str(jti or "").strip()
        if not clean_jti:
            return False
        now_ts = int(time.time())
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM auth_jti_replay WHERE expires_at < ?", (now_ts,))
            try:
                self._conn.execute(
                    "INSERT INTO auth_jti_replay (jti, expires_at) VALUES (?, ?)",
                    (clean_jti, int(exp_ts)),
                )
                return True
            except sqlite3.IntegrityError:
                return False

    def create_handoff_ticket(self, kid: str, ttl_sec: int = 30) -> str:
        raw_ticket = secrets.token_urlsafe(32)
        t_hash = hashlib.sha256(raw_ticket.encode("utf-8")).hexdigest()
        now_ts = int(time.time())
        exp_ts = now_ts + max(5, min(120, int(ttl_sec)))
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM auth_handoff_tickets WHERE expires_at < ?", (now_ts,))
            self._conn.execute(
                "INSERT INTO auth_handoff_tickets (ticket_hash, kid, expires_at, created_at) VALUES (?, ?, ?, ?)",
                (t_hash, str(kid or "").strip(), exp_ts, _utc_iso()),
            )
        return raw_ticket

    def consume_handoff_ticket(self, raw_ticket: str) -> dict[str, Any] | None:
        tok = str(raw_ticket or "").strip()
        if not tok:
            return None
        t_hash = hashlib.sha256(tok.encode("utf-8")).hexdigest()
        now_ts = int(time.time())
        with self._lock, self._conn:
            row = self._conn.execute(
                "SELECT ticket_hash, kid, expires_at FROM auth_handoff_tickets WHERE ticket_hash = ?",
                (t_hash,),
            ).fetchone()
            self._conn.execute("DELETE FROM auth_handoff_tickets WHERE ticket_hash = ? OR expires_at < ?", (t_hash, now_ts))
        if not row or int(row["expires_at"]) < now_ts:
            return None
        return {"kid": str(row["kid"] or "")}

    def create_pair_code(self, ttl_sec: int = 120) -> tuple[str, int]:
        raw_code = f"{secrets.randbelow(900000) + 100000}"
        c_hash = hashlib.sha256(raw_code.encode("utf-8")).hexdigest()
        now_ts = int(time.time())
        exp_ts = now_ts + max(30, min(600, int(ttl_sec)))
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM auth_pair_codes")
            self._conn.execute(
                "INSERT INTO auth_pair_codes (code_hash, attempts, max_attempts, expires_at, created_at) VALUES (?, 0, 3, ?, ?)",
                (c_hash, exp_ts, _utc_iso()),
            )
        return raw_code, exp_ts

    def verify_and_consume_pair_code(self, code: str) -> tuple[bool, str]:
        clean = str(code or "").strip()
        if not clean:
            return False, "missing_code"
        c_hash = hashlib.sha256(clean.encode("utf-8")).hexdigest()
        now_ts = int(time.time())
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM auth_pair_codes WHERE expires_at < ?", (now_ts,))
            row = self._conn.execute(
                "SELECT code_hash, attempts, max_attempts, expires_at FROM auth_pair_codes ORDER BY created_at DESC LIMIT 1"
            ).fetchone()
            if not row:
                return False, "no_active_code"
            if str(row["code_hash"]) == c_hash:
                self._conn.execute("DELETE FROM auth_pair_codes WHERE code_hash = ?", (c_hash,))
                return True, "ok"
            new_att = int(row["attempts"]) + 1
            if new_att >= int(row["max_attempts"]):
                self._conn.execute("DELETE FROM auth_pair_codes WHERE code_hash = ?", (str(row["code_hash"]),))
                return False, "code_burned"
            self._conn.execute(
                "UPDATE auth_pair_codes SET attempts = ? WHERE code_hash = ?",
                (new_att, str(row["code_hash"])),
            )
            return False, "invalid_code"


_MEM_INSTANCE_UUID = str(uuid.uuid4())
_MEM_HOST_UUID = str(uuid.uuid4())


def normalize_cidr_entries(raw: Any) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    if isinstance(raw, str):
        raw_list = [p.strip() for p in raw.replace(";", ",").replace("\n", ",").split(",") if p.strip()]
    elif isinstance(raw, (list, tuple)):
        raw_list = list(raw)
    else:
        raw_list = []
    for item in raw_list:
        auto_kid = ""
        if isinstance(item, dict):
            cidr_raw = str(item.get("cidr") or "").strip()
            enabled = bool(item.get("enabled", True))
            auto_kid = str(item.get("auto_kid") or "").strip()
        else:
            cidr_raw = str(item or "").strip()
            enabled = True
        if not cidr_raw:
            continue
        try:
            net = ipaddress.ip_network(cidr_raw, strict=False)
            norm = str(net)
        except ValueError:
            continue
        if norm in seen:
            continue
        seen.add(norm)
        entry_out: dict[str, Any] = {"cidr": norm, "enabled": enabled}
        if auto_kid:
            entry_out["auto_kid"] = auto_kid
        items.append(entry_out)
    return items


def _read_or_create_uuid_file(base_dir: Path, filename: str, fallback: str) -> str:
    try:
        base_dir.mkdir(parents=True, exist_ok=True)
        fp = base_dir / filename
        if fp.is_file():
            val = fp.read_text(encoding="utf-8").strip()
            if val:
                return val
        new_val = str(uuid.uuid4())
        fp.write_text(new_val, encoding="utf-8")
        return new_val
    except OSError:
        return fallback


def resolve_instance_uuid(db_path: str = LOCAL_DB_PATH) -> str:
    if db_path == ":memory:":
        return _MEM_INSTANCE_UUID
    return _read_or_create_uuid_file(Path(db_path).parent, "instance_uuid", _MEM_INSTANCE_UUID)


def resolve_host_id(db_path: str = LOCAL_DB_PATH) -> str:
    env_hid = os.environ.get("HOST_ID", "").strip()
    if env_hid:
        return env_hid
    opts_path = Path("/data/options.json")
    if opts_path.is_file():
        try:
            opts = json.loads(opts_path.read_text(encoding="utf-8"))
            if isinstance(opts, dict) and str(opts.get("host_id") or "").strip():
                return str(opts["host_id"]).strip()
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            sys.stderr.write(f"[host_uuid] failed to read options.json: {exc}\n")
    mid_path = Path("/etc/machine-id")
    if mid_path.is_file():
        try:
            mid = mid_path.read_text(encoding="utf-8").strip()
            if mid:
                return f"machine-{mid[:16]}"
        except OSError as exc:
            sys.stderr.write(f"[host_uuid] failed to read machine-id: {exc}\n")
    if db_path == ":memory:":
        return _MEM_HOST_UUID
    return _read_or_create_uuid_file(Path(db_path).parent, "host_uuid", _MEM_HOST_UUID)


def resolve_runtime_mode() -> str:
    if os.environ.get("SUPERVISOR_TOKEN", "").strip():
        return "ha_addon"
    ha_url = os.environ.get("HA_URL", "").strip().lower()
    if "supervisor" in ha_url:
        return "ha_addon"
    return "standalone"


def resolve_instance_info(store: StateStore, gateway: Any = None, *, fetch_ha: bool = True) -> dict[str, str]:
    override_name = store.get_setting("instance_name", "").strip()
    env_name = str(INSTANCE_NAME or "").strip()
    ha_loc = ""
    if fetch_ha and gateway is not None:
        try:
            ha_loc = str(gateway.get_location_name() or "").strip()
        except Exception:
            ha_loc = ""
    host_fallback = socket.gethostname().strip() or "Smart-IC Local"
    default_name = env_name or ha_loc or host_fallback
    effective = override_name or default_name
    return {
        "instance_name": effective,
        "override_name": override_name,
        "env_name": env_name,
        "ha_location_name": ha_loc,
        "default_name": default_name,
    }
# BUILD_END: bld-20270101T1130Z-8c3e1a4f | smart_ic_local_bridge/src/local_storage.py | isolate device/room log health from global scope
