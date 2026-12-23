# FILE_BUILD: bld-20261223T1450Z-3c7e9a1b | smart_ic_local_bridge/src/local_storage.py
import json
import sqlite3
import threading
from datetime import tzinfo
from pathlib import Path
from typing import Any

from config import DEBUG_MODE, LOCAL_DB_PATH, LOCAL_LOG_DIR, TZ_NAME, resolve_timezone
from storage_devices import _DevicesMixin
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
    "diff_rule_from_profile",
    "is_rule_matching_profile",
    "load_builtin_ir_presets",
    "read_raw_log_text",
    "read_recent_logs",
    "resolve_effective_window",
    "resolve_seasonal_temp_offset",
]

_LOG_LOCK = threading.Lock()
_DEFAULT_LOG_MAX_BYTES = 10 * 1024 * 1024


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


class StateStore(_SchemaMixin, _DevicesMixin, _ProfilesRulesMixin, _TelemetryMixin):
    @staticmethod
    def _append_log(event: str, data: dict[str, Any] | None = None, level: str = "info") -> None:
        append_log(event, data, level=level)

    def __init__(self, db_path: str = LOCAL_DB_PATH) -> None:
        self.db_path = str(db_path or LOCAL_DB_PATH)
        self._lock = threading.RLock()
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False, timeout=15.0)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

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

    def is_onboarding_dismissed(self) -> bool:
        return self.get_setting("onboarding_dismissed", "0") == "1"

    def set_onboarding_dismissed(self, dismissed: bool = True) -> None:
        self.set_setting("onboarding_dismissed", "1" if dismissed else "0")

    def get_weather_config(self) -> dict[str, Any]:
        src = str(self.get_setting("weather_source", "none") or "none").strip().lower()
        if src not in ("none", "sensor", "weather", "manual"):
            src = "none"
        eid = str(self.get_setting("weather_entity_id", "") or "").strip()
        def _f(key: str, default: float) -> float:
            raw = self.get_setting(key, "")
            if not raw:
                return default
            try:
                v = float(raw)
                import math as _m
                return v if _m.isfinite(v) else default
            except (TypeError, ValueError):
                return default
        last_src = str(self.get_setting("weather_last_source", "weather") or "weather").strip().lower()
        if last_src not in ("sensor", "weather", "manual"):
            last_src = "weather"
        if src != "none":
            last_src = src
        return {
            "source": src,
            "last_source": last_src,
            "entity_id": eid,
            "manual_temp_c": round(_f("weather_manual_temp_c", 18.0), 1),
            "winter_warm_c": round(_f("weather_winter_warm_c", 15.0), 1),
            "summer_cool_c": round(_f("weather_summer_cool_c", 22.0), 1),
            "safety_enabled": self.get_setting("weather_safety_enabled", "0") == "1",
            "safety_min_temp_c": round(_f("weather_safety_min_temp_c", -15.0), 1),
            "safety_max_temp_c": round(_f("weather_safety_max_temp_c", 43.0), 1),
            "safety_hyst_c": round(_f("weather_safety_hyst_c", 2.0), 1),
            "safety_blocked": self.get_setting("weather_safety_blocked", "0") == "1",
        }

    def set_weather_safety_blocked(self, blocked: bool) -> None:
        val = "1" if blocked else "0"
        if self.get_setting("weather_safety_blocked", "0") != val:
            self.set_setting("weather_safety_blocked", val)

    def set_weather_config(self, cfg: dict[str, Any]) -> dict[str, Any]:
        import math as _m
        src = str(cfg.get("source") or "none").strip().lower()
        if src not in ("none", "sensor", "weather", "manual"):
            src = "none"
        eid = str(cfg.get("entity_id") or "").strip()
        def _clamp(val: Any, default: float, lo: float, hi: float) -> float:
            try:
                v = float(val)
                if not _m.isfinite(v):
                    return default
                return round(max(lo, min(hi, v)), 1)
            except (TypeError, ValueError):
                return default
        manual_t = _clamp(cfg.get("manual_temp_c"), 18.0, -40.0, 55.0)
        winter_w = _clamp(cfg.get("winter_warm_c"), 15.0, -20.0, 35.0)
        summer_c = _clamp(cfg.get("summer_cool_c"), 22.0, 0.0, 40.0)
        s_en = bool(cfg.get("safety_enabled", False))
        s_min = _clamp(cfg.get("safety_min_temp_c"), -15.0, -40.0, 20.0)
        s_max = _clamp(cfg.get("safety_max_temp_c"), 43.0, 20.0, 60.0)
        if s_max <= s_min:
            s_max = round(min(60.0, s_min + 5.0), 1)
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

    def get_season_config(self) -> dict[str, str]:
        return {
            "winter_start": _norm_mmdd(self.get_setting("season_winter_start", "")),
            "winter_end": _norm_mmdd(self.get_setting("season_winter_end", "")),
            "summer_start": _norm_mmdd(self.get_setting("season_summer_start", "")),
            "summer_end": _norm_mmdd(self.get_setting("season_summer_end", "")),
        }

    def set_season_config(self, cfg: dict[str, Any]) -> dict[str, str]:
        self.set_setting("season_winter_start", _norm_mmdd(cfg.get("winter_start")))
        self.set_setting("season_winter_end", _norm_mmdd(cfg.get("winter_end")))
        self.set_setting("season_summer_start", _norm_mmdd(cfg.get("summer_start")))
        self.set_setting("season_summer_end", _norm_mmdd(cfg.get("summer_end")))
        return self.get_season_config()

def _norm_mmdd(raw: Any) -> str:
    import re as _re
    s = str(raw or "").strip()
    m = _re.match(r"^(\d{1,2})[-./](\d{1,2})$", s)
    if not m:
        return ""
    mm, dd = int(m.group(1)), int(m.group(2))
    if not (1 <= mm <= 12 and 1 <= dd <= 31):
        return ""
    return f"{mm:02d}-{dd:02d}"


def _mmdd_in_range(cur: str, start: str, end: str) -> bool:
    if not (cur and start and end):
        return False
    if start <= end:
        return start <= cur <= end
    return cur >= start or cur <= end


def resolve_calendar_season(now_local: Any, season_cfg: dict[str, str]) -> str | None:
    cur = now_local.strftime("%m-%d")
    ws = str(season_cfg.get("winter_start") or "").strip()
    we = str(season_cfg.get("winter_end") or "").strip()
    ss = str(season_cfg.get("summer_start") or "").strip()
    se = str(season_cfg.get("summer_end") or "").strip()
    if ws and we and _mmdd_in_range(cur, ws, we):
        return "winter"
    if ss and se and _mmdd_in_range(cur, ss, se):
        return "summer"
    return None


# BUILD_END: bld-20261223T1450Z-3c7e9a1b | smart_ic_local_bridge/src/local_storage.py | add season date ranges config and resolve_calendar_season
