# FILE_BUILD: bld-20261208T1148Z-5e2b9d41 | src/storage.py
import hashlib
import json
import math
import threading
import time
from datetime import datetime, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Any

from config import (
    DEBUG_MODE,
    LOGS_DIR,
    OAUTH_LOGIN,
    OAUTH_PASSWORD,
    SECRET_KEY,
    TELEMETRY_TTL_DAYS,
    TUYA_API_BASE,
    TUYA_CLIENT_ID,
    TUYA_SECRET,
    TZ_NAME,
    YDB_DATABASE,
    YDB_ENDPOINT,
    resolve_timezone,
)

_YDB_DRIVER = None
_YDB_POOL = None
_YDB_LOCK = threading.Lock()

_SECRETS_LOCK = threading.Lock()
_SECRETS_CACHE: dict[tuple[str, str], str] = {}
_SECRETS_CACHE_TS = 0.0
_SECRETS_INIT_DONE = False
_SECRETS_TTL_SEC = 300.0

_TELEMETRY_LAST_LOCK = threading.Lock()
_TELEMETRY_LAST_CACHE: dict[tuple[str, str], dict[str, Any]] = {}

_SENSITIVE_KEYS = {
    "authorization",
    "access_token",
    "refresh_token",
    "token",
    "password",
    "secret",
    "client_secret",
    "tuya_secret",
    "token_secret_key",
    "oauth_password_hash",
}

try:
    import ydb
except ImportError:
    ydb = None


def get_active_tz_name() -> str:
    if _SECRETS_INIT_DONE:
        cached = _SECRETS_CACHE.get(("smart-ic", "tz_name"))
        if cached:
            return str(cached).strip()
    return TZ_NAME


def get_active_tz() -> tzinfo:
    return resolve_timezone(get_active_tz_name())


def _now_dt() -> datetime:
    return datetime.now(get_active_tz())


def _now_iso() -> str:
    return _now_dt().isoformat(timespec="seconds")


def _to_utc_iso(val: Any = None) -> str:
    if isinstance(val, datetime):
        dt = val.astimezone(timezone.utc) if val.tzinfo else val.replace(tzinfo=timezone.utc)
        return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    if isinstance(val, str) and val.strip():
        s = val.strip()
        try:
            if s.endswith("Z"):
                s = s[:-1] + "+00:00"
            dt = datetime.fromisoformat(s)
            dt = dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
            return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        except Exception:
            pass
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _ensure_parent(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)


def sanitize_for_log(obj: Any) -> Any:
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            ks = str(k)
            if ks.lower() in _SENSITIVE_KEYS:
                out[ks] = "***"
            else:
                out[ks] = sanitize_for_log(v)
        return out
    if isinstance(obj, list):
        return [sanitize_for_log(x) for x in obj]
    return obj


def append_log(
    user_id: str,
    event_type: str,
    details: dict[str, Any] | None = None,
    level: str = "info",
) -> None:
    lvl = str(level or "info").lower()
    if lvl == "debug" and not DEBUG_MODE:
        return
    now_dt = _now_dt()
    day_str = now_dt.strftime("%Y-%m-%d")
    log_path = Path(LOGS_DIR) / f"{day_str}.log"
    entry = {
        "ts": _now_iso(),
        "level": lvl,
        "user_id": str(user_id or ""),
        "event": str(event_type or ""),
        "details": sanitize_for_log(details or {}),
    }
    line = json.dumps(entry, ensure_ascii=False)
    try:
        _ensure_parent(log_path)
        with log_path.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass
    if DEBUG_MODE or lvl in ("warn", "error"):
        print(line, flush=True)


def _normalize_ydb_endpoint(raw: str) -> str:
    ep = str(raw or "").strip()
    if not ep:
        return ""
    if "?" in ep:
        ep = ep.split("?", 1)[0].strip()
    if ep.startswith("rpcs://"):
        ep = "grpcs://" + ep[len("rpcs://"):]
    elif ep.startswith("rpc://"):
        ep = "grpc://" + ep[len("rpc://"):]
    return ep


def _get_ydb_pool(wait_timeout: float = 1.5):
    global _YDB_DRIVER, _YDB_POOL
    if _YDB_POOL is not None:
        return _YDB_POOL
    endpoint = _normalize_ydb_endpoint(YDB_ENDPOINT)
    if ydb is None or not endpoint or not YDB_DATABASE:
        return None
    with _YDB_LOCK:
        if _YDB_POOL is not None:
            return _YDB_POOL
        try:
            creds = ydb.credentials_from_env_variables()
            cfg = ydb.DriverConfig(
                endpoint=endpoint,
                database=YDB_DATABASE,
                credentials=creds,
            )
            driver = ydb.Driver(cfg)
            driver.wait(timeout=wait_timeout, fail_fast=False)
            _YDB_DRIVER = driver
            _YDB_POOL = ydb.SessionPool(driver)
            return _YDB_POOL
        except Exception as exc:
            if DEBUG_MODE:
                print(
                    json.dumps(
                        {"ts": _now_iso(), "level": "debug", "event": "ydb_init_failed", "error": str(exc)},
                        ensure_ascii=False,
                    ),
                    flush=True,
                )
            return None


def _ydb_exec(query: str, params: dict[str, Any] | None = None, wait_timeout: float = 1.5):
    pool = _get_ydb_pool(wait_timeout=wait_timeout)
    if pool is None:
        return None

    def _op(session):
        tx = session.transaction(ydb.SerializableReadWrite())
        return tx.execute(query, params or {}, commit_tx=True)

    return pool.retry_operation_sync(_op)


def _yql_str(val: Any) -> str:
    if val is None:
        return "NULL"
    s = str(val).replace("\\", "\\\\").replace('"', '\\"')
    return f'"{s}"'


def _yql_bool(val: Any) -> str:
    if val is None:
        return "NULL"
    if isinstance(val, str):
        return "true" if val.strip().lower() in ("true", "1", "yes", "on") else "false"
    return "true" if bool(val) else "false"


def _yql_double(val: Any) -> str:
    if val is None or isinstance(val, bool):
        return "NULL"
    try:
        num = float(val)
    except (TypeError, ValueError):
        return "NULL"
    if not math.isfinite(num):
        return "NULL"
    return repr(num)


def _yql_int(val: Any) -> str:
    if val is None or isinstance(val, bool):
        return "NULL"
    try:
        return str(int(val))
    except (TypeError, ValueError):
        return "NULL"


def normalize_hhmm(raw: Any) -> str:
    s = str(raw or "").strip()
    if not s or ":" not in s:
        return ""
    parts = s.split(":")
    if len(parts) < 2:
        return ""
    try:
        hh = int(parts[0])
        mm = int(parts[1])
    except (TypeError, ValueError):
        return ""
    if 0 <= hh <= 23 and 0 <= mm <= 59:
        return f"{hh:02d}:{mm:02d}"
    return ""


def hash_password(password: str) -> str:
    return hashlib.sha256(str(password or "").encode("utf-8")).hexdigest()


def _seed_defaults_map() -> dict[tuple[str, str], str]:
    seeds: dict[tuple[str, str], str] = {}
    if SECRET_KEY:
        seeds[("smart-ic", "token_secret_key")] = SECRET_KEY
    if OAUTH_LOGIN:
        seeds[("smart-ic", "oauth_login")] = OAUTH_LOGIN
    if OAUTH_PASSWORD:
        seeds[("smart-ic", "oauth_password_hash")] = hash_password(OAUTH_PASSWORD)
    if TZ_NAME:
        seeds[("smart-ic", "tz_name")] = TZ_NAME
    if TUYA_API_BASE:
        seeds[("tuya", "api_base")] = TUYA_API_BASE
    if TUYA_CLIENT_ID:
        seeds[("tuya", "client_id")] = TUYA_CLIENT_ID
    if TUYA_SECRET:
        seeds[("tuya", "client_secret")] = TUYA_SECRET
    return seeds


def ensure_base_secrets(force_refresh: bool = False, wait_timeout: float = 1.5) -> dict[tuple[str, str], str]:
    global _SECRETS_CACHE, _SECRETS_CACHE_TS, _SECRETS_INIT_DONE
    now = time.monotonic()
    if (
        not force_refresh
        and _SECRETS_INIT_DONE
        and _SECRETS_CACHE
        and (now - _SECRETS_CACHE_TS) < _SECRETS_TTL_SEC
    ):
        return dict(_SECRETS_CACHE)

    with _SECRETS_LOCK:
        now = time.monotonic()
        if (
            not force_refresh
            and _SECRETS_INIT_DONE
            and _SECRETS_CACHE
            and (now - _SECRETS_CACHE_TS) < _SECRETS_TTL_SEC
        ):
            return dict(_SECRETS_CACHE)

        loaded: dict[tuple[str, str], str] = {}
        try:
            res = _ydb_exec(
                "SELECT scope, secret_key, secret_value FROM base_secrets;",
                wait_timeout=wait_timeout,
            )
            if res and res[0].rows:
                for r in res[0].rows:
                    sc = str(r.get("scope") or "").strip()
                    sk = str(r.get("secret_key") or "").strip()
                    sv = r.get("secret_value")
                    if sc and sk and sv is not None:
                        loaded[(sc, sk)] = str(sv)

            seeds = _seed_defaults_map()
            missing = {k: v for k, v in seeds.items() if k not in loaded and v}
            if missing:
                now_utc = _to_utc_iso()
                values_sql = ",\n".join(
                    f"({_yql_str(sc)}, {_yql_str(sk)}, {_yql_str(sv)}, Timestamp(\"{now_utc}\"))"
                    for (sc, sk), sv in missing.items()
                )
                upsert_q = f"""
                UPSERT INTO base_secrets (scope, secret_key, secret_value, updated_at)
                VALUES
                {values_sql};
                """
                _ydb_exec(upsert_q, wait_timeout=wait_timeout)
                loaded.update(missing)
                append_log(
                    "system",
                    "base_secrets_initialized",
                    {"added_keys": [f"{sc}:{sk}" for sc, sk in missing.keys()]},
                    level="info",
                )
        except Exception as exc:
            append_log("system", "base_secrets_error", {"error": str(exc)}, level="warn")

        if not loaded:
            loaded = _seed_defaults_map()

        _SECRETS_CACHE = dict(loaded)
        _SECRETS_CACHE_TS = time.monotonic()
        _SECRETS_INIT_DONE = True
        return dict(_SECRETS_CACHE)


def get_secret(scope: str, key: str, default: str = "") -> str:
    secrets = ensure_base_secrets()
    val = secrets.get((str(scope), str(key)))
    return val if val is not None else default


def set_secret(scope: str, key: str, value: str, wait_timeout: float = 1.5) -> bool:
    sc = str(scope or "").strip()
    sk = str(key or "").strip()
    sv = str(value or "").strip()
    if not sc or not sk:
        return False
    now_utc = _to_utc_iso()
    try:
        q = f"""
        UPSERT INTO base_secrets (scope, secret_key, secret_value, updated_at)
        VALUES ({_yql_str(sc)}, {_yql_str(sk)}, {_yql_str(sv)}, Timestamp("{now_utc}"));
        """
        _ydb_exec(q, wait_timeout=wait_timeout)
        with _SECRETS_LOCK:
            _SECRETS_CACHE[(sc, sk)] = sv
            _SECRETS_CACHE_TS = time.monotonic()
        return True
    except Exception as exc:
        append_log("system", "base_secrets_write_error", {"scope": sc, "key": sk, "error": str(exc)}, level="warn")
        return False


def _row_to_ic_device(r: dict[str, Any], default_uid: str = "") -> dict[str, Any]:
    return {
        "user_id": str(r.get("user_id") or default_uid),
        "device_id": str(r.get("device_id") or ""),
        "device_name": str(r.get("device_name") or ""),
        "ir_hub_id": str(r.get("ir_hub_id") or ""),
        "sensor_id": str(r.get("sensor_id") or ""),
        "assumed_is_on": bool(r.get("assumed_is_on", False)),
        "season_mode": str(r.get("season_mode") or "winter"),
        "target_temp_c": r.get("target_temp_c"),
        "vacation_mode": bool(r.get("vacation_mode", False)),
        "temperature_c": r.get("temperature_c"),
        "humidity_pct": r.get("humidity_pct"),
    }


def _row_to_ic_regulation_rule(r: dict[str, Any], default_uid: str = "") -> dict[str, Any]:
    return {
        "user_id": str(r.get("user_id") or default_uid),
        "device_id": str(r.get("device_id") or ""),
        "device_name": str(r.get("device_name") or ""),
        "auto_enabled": bool(r.get("auto_enabled", True)),
        "predictive_enabled": bool(r.get("predictive_enabled", True)),
        "hysteresis_c": r.get("hysteresis_c") if r.get("hysteresis_c") is not None else 0.5,
        "overshoot_margin_c": r.get("overshoot_margin_c") if r.get("overshoot_margin_c") is not None else 0.5,
        "temp_offset_c": r.get("temp_offset_c") if r.get("temp_offset_c") is not None else 0.0,
        "window_start": normalize_hhmm(r.get("window_start")),
        "window_end": normalize_hhmm(r.get("window_end")),
        "min_hold_minutes": r.get("min_hold_minutes") if r.get("min_hold_minutes") is not None else 15,
        "ols_window_minutes": r.get("ols_window_minutes") if r.get("ols_window_minutes") is not None else 30,
        "look_ahead_minutes": r.get("look_ahead_minutes") if r.get("look_ahead_minutes") is not None else 15,
        "min_r2": r.get("min_r2") if r.get("min_r2") is not None else 0.6,
        "min_slope_c_h": r.get("min_slope_c_h") if r.get("min_slope_c_h") is not None else 0.2,
        "min_points": r.get("min_points") if r.get("min_points") is not None else 5,
        "smooth_points": r.get("smooth_points") if r.get("smooth_points") is not None else 3,
        "gradient_check_min_delta_c": (
            r.get("gradient_check_min_delta_c") if r.get("gradient_check_min_delta_c") is not None else 0.1
        ),
        "max_retry_count": r.get("max_retry_count") if r.get("max_retry_count") is not None else 3,
    }


def load_ic_devices(user_id: str, wait_timeout: float = 1.5) -> list[dict[str, Any]]:
    uid = str(user_id or "").strip()
    if not uid:
        return []
    try:
        q = f"""
        SELECT user_id, device_id, device_name, ir_hub_id, sensor_id,
               assumed_is_on, season_mode, target_temp_c, vacation_mode,
               temperature_c, humidity_pct, last_command_at, updated_at
        FROM ic_devices
        WHERE user_id = {_yql_str(uid)};
        """
        res = _ydb_exec(q, wait_timeout=wait_timeout)
        if not res or not res[0].rows:
            return []
        return [_row_to_ic_device(r, default_uid=uid) for r in res[0].rows]
    except Exception as exc:
        append_log(uid, "ydb_load_ic_devices_error", {"error": str(exc)}, level="warn")
        return []


def load_all_ic_devices(wait_timeout: float = 1.5) -> list[dict[str, Any]]:
    try:
        q = """
        SELECT user_id, device_id, device_name, ir_hub_id, sensor_id,
               assumed_is_on, season_mode, target_temp_c, vacation_mode,
               temperature_c, humidity_pct, last_command_at, updated_at
        FROM ic_devices;
        """
        res = _ydb_exec(q, wait_timeout=wait_timeout)
        if not res or not res[0].rows:
            return []
        return [_row_to_ic_device(r) for r in res[0].rows]
    except Exception as exc:
        append_log("system", "ydb_load_all_ic_devices_error", {"error": str(exc)}, level="warn")
        return []


def load_ic_regulation_rules(user_id: str, wait_timeout: float = 1.5) -> dict[str, dict[str, Any]]:
    uid = str(user_id or "").strip()
    if not uid:
        return {}
    try:
        q = f"""
        SELECT user_id, device_id, device_name, auto_enabled, predictive_enabled,
               hysteresis_c, overshoot_margin_c, temp_offset_c,
               window_start, window_end, min_hold_minutes, ols_window_minutes,
               look_ahead_minutes, min_r2, min_slope_c_h, min_points, smooth_points,
               gradient_check_min_delta_c, max_retry_count
        FROM ic_regulation_rules
        WHERE user_id = {_yql_str(uid)};
        """
        res = _ydb_exec(q, wait_timeout=wait_timeout)
        if not res or not res[0].rows:
            return {}
        out: dict[str, dict[str, Any]] = {}
        for r in res[0].rows:
            rule = _row_to_ic_regulation_rule(r, default_uid=uid)
            if rule["device_id"]:
                out[rule["device_id"]] = rule
        return out
    except Exception as exc:
        append_log(uid, "ydb_load_ic_rules_error", {"error": str(exc)}, level="warn")
        return {}


def load_all_ic_regulation_rules(wait_timeout: float = 1.5) -> dict[tuple[str, str], dict[str, Any]]:
    try:
        q = """
        SELECT user_id, device_id, device_name, auto_enabled, predictive_enabled,
               hysteresis_c, overshoot_margin_c, temp_offset_c,
               window_start, window_end, min_hold_minutes, ols_window_minutes,
               look_ahead_minutes, min_r2, min_slope_c_h, min_points, smooth_points,
               gradient_check_min_delta_c, max_retry_count
        FROM ic_regulation_rules;
        """
        res = _ydb_exec(q, wait_timeout=wait_timeout)
        if not res or not res[0].rows:
            return {}
        out: dict[tuple[str, str], dict[str, Any]] = {}
        for r in res[0].rows:
            rule = _row_to_ic_regulation_rule(r)
            if rule["user_id"] and rule["device_id"]:
                out[(rule["user_id"], rule["device_id"])] = rule
        return out
    except Exception as exc:
        append_log("system", "ydb_load_all_ic_rules_error", {"error": str(exc)}, level="warn")
        return {}


def upsert_ic_regulation_rule(
    user_id: str,
    device_id: str,
    rule: dict[str, Any],
    wait_timeout: float = 1.5,
) -> bool:
    uid = str(user_id or "").strip()
    dev_id = str(device_id or "").strip()
    if not uid or not dev_id:
        return False
    now_utc = _to_utc_iso()
    win_start = normalize_hhmm(rule.get("window_start"))
    win_end = normalize_hhmm(rule.get("window_end"))
    try:
        q = f"""
        UPSERT INTO ic_regulation_rules (
            user_id, device_id, device_name, auto_enabled, predictive_enabled,
            hysteresis_c, overshoot_margin_c, temp_offset_c,
            window_start, window_end, min_hold_minutes, ols_window_minutes,
            look_ahead_minutes, min_r2, min_slope_c_h, min_points, smooth_points,
            gradient_check_min_delta_c, max_retry_count, updated_at
        ) VALUES (
            {_yql_str(uid)},
            {_yql_str(dev_id)},
            {_yql_str(rule.get("device_name") or dev_id)},
            {_yql_bool(rule.get("auto_enabled", True))},
            {_yql_bool(rule.get("predictive_enabled", True))},
            {_yql_double(rule.get("hysteresis_c", 0.5))},
            {_yql_double(rule.get("overshoot_margin_c", 0.5))},
            {_yql_double(rule.get("temp_offset_c", 0.0))},
            {_yql_str(win_start)},
            {_yql_str(win_end)},
            {_yql_int(rule.get("min_hold_minutes", 15))},
            {_yql_int(rule.get("ols_window_minutes", 30))},
            {_yql_int(rule.get("look_ahead_minutes", 15))},
            {_yql_double(rule.get("min_r2", 0.6))},
            {_yql_double(rule.get("min_slope_c_h", 0.2))},
            {_yql_int(rule.get("min_points", 5))},
            {_yql_int(rule.get("smooth_points", 3))},
            {_yql_double(rule.get("gradient_check_min_delta_c", 0.1))},
            {_yql_int(rule.get("max_retry_count", 3))},
            Timestamp("{now_utc}")
        );
        """
        _ydb_exec(q, wait_timeout=wait_timeout)
        return True
    except Exception as exc:
        append_log(uid, "ydb_upsert_ic_rule_error", {"device_id": dev_id, "error": str(exc)}, level="warn")
        return False


def delete_ic_regulation_rule(user_id: str, device_id: str, wait_timeout: float = 1.5) -> bool:
    uid = str(user_id or "").strip()
    dev_id = str(device_id or "").strip()
    if not uid or not dev_id:
        return False
    try:
        q = f"""
        DELETE FROM ic_regulation_rules
        WHERE user_id = {_yql_str(uid)} AND device_id = {_yql_str(dev_id)};
        """
        _ydb_exec(q, wait_timeout=wait_timeout)
        return True
    except Exception as exc:
        append_log(uid, "ydb_delete_ic_rule_error", {"device_id": dev_id, "error": str(exc)}, level="warn")
        return False


def sync_ic_regulation_windows(
    user_id: str,
    selected_devices: list[dict[str, Any]],
    wait_timeout: float = 2.0,
) -> int:
    uid = str(user_id or "").strip()
    if not uid:
        return 0
    existing_rules = load_ic_regulation_rules(uid, wait_timeout=wait_timeout)
    saved = 0
    for item in selected_devices:
        if not isinstance(item, dict):
            continue
        dev_id = str(item.get("device_id") or item.get("id") or "").strip()
        if not dev_id:
            continue
        if "window_start" not in item and "window_end" not in item:
            continue
        prev = dict(existing_rules.get(dev_id) or {})
        prev["device_name"] = str(item.get("device_name") or prev.get("device_name") or dev_id).strip()
        prev["window_start"] = normalize_hhmm(item.get("window_start"))
        prev["window_end"] = normalize_hhmm(item.get("window_end"))
        if upsert_ic_regulation_rule(uid, dev_id, prev, wait_timeout=wait_timeout):
            saved += 1
    return saved


def update_ic_device_telemetry(
    user_id: str,
    device_id: str,
    temperature_c: float | None,
    humidity_pct: float | None,
    wait_timeout: float = 1.5,
) -> bool:
    uid = str(user_id or "").strip()
    dev_id = str(device_id or "").strip()
    if not uid or not dev_id:
        return False
    assignments: list[str] = []
    if temperature_c is not None and math.isfinite(float(temperature_c)):
        assignments.append(f"temperature_c = {_yql_double(temperature_c)}")
    if humidity_pct is not None and math.isfinite(float(humidity_pct)):
        assignments.append(f"humidity_pct = {_yql_double(humidity_pct)}")
    if not assignments:
        return False
    now_utc = _to_utc_iso()
    assignments.append(f'updated_at = Timestamp("{now_utc}")')
    try:
        q = f"""
        UPDATE ic_devices
        SET {", ".join(assignments)}
        WHERE user_id = {_yql_str(uid)} AND device_id = {_yql_str(dev_id)};
        """
        _ydb_exec(q, wait_timeout=wait_timeout)
        return True
    except Exception as exc:
        append_log(uid, "ydb_update_telemetry_error", {"device_id": dev_id, "error": str(exc)}, level="warn")
        return False


def load_last_ic_telemetry_point(
    user_id: str,
    device_id: str,
    wait_timeout: float = 1.5,
) -> dict[str, Any] | None:
    uid = str(user_id or "").strip()
    dev_id = str(device_id or "").strip()
    if not uid or not dev_id:
        return None
    key = (uid, dev_id)
    with _TELEMETRY_LAST_LOCK:
        cached = _TELEMETRY_LAST_CACHE.get(key)
    if cached is not None:
        return dict(cached) if cached else None
    try:
        q = f"""
        SELECT ts, raw_temp_c, temperature_c, humidity_pct, assumed_is_on, season_mode
        FROM ic_telemetry_points
        WHERE user_id = {_yql_str(uid)} AND device_id = {_yql_str(dev_id)}
        ORDER BY ts DESC
        LIMIT 1;
        """
        res = _ydb_exec(q, wait_timeout=wait_timeout)
        if res and res[0].rows:
            r = res[0].rows[0]
            point = {
                "ts": _to_utc_iso(r.get("ts")),
                "raw_temp_c": r.get("raw_temp_c"),
                "temperature_c": r.get("temperature_c"),
                "humidity_pct": r.get("humidity_pct"),
                "assumed_is_on": bool(r.get("assumed_is_on", False)),
                "season_mode": str(r.get("season_mode") or "winter"),
            }
            with _TELEMETRY_LAST_LOCK:
                _TELEMETRY_LAST_CACHE[key] = dict(point)
            return point
        with _TELEMETRY_LAST_LOCK:
            _TELEMETRY_LAST_CACHE[key] = {}
        return None
    except Exception as exc:
        append_log(uid, "ydb_load_last_ic_telemetry_error", {"device_id": dev_id, "error": str(exc)}, level="warn")
        return None


def append_ic_telemetry_point(
    user_id: str,
    row: dict[str, Any],
    wait_timeout: float = 1.5,
) -> bool:
    uid = str(user_id or "").strip()
    dev_id = str(row.get("device_id") or "").strip()
    if not uid or not dev_id:
        return False
    ts_utc = _to_utc_iso(row.get("ts"))
    dt_utc = datetime.fromisoformat(ts_utc.replace("Z", "+00:00"))
    exp_utc = (dt_utc + timedelta(days=max(1, TELEMETRY_TTL_DAYS))).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        q = f"""
        UPSERT INTO ic_telemetry_points (
            user_id, device_id, ts, device_name, raw_temp_c, temperature_c,
            humidity_pct, assumed_is_on, fsm_state, season_mode, slope_c_h, status, expires_at
        ) VALUES (
            {_yql_str(uid)},
            {_yql_str(dev_id)},
            Timestamp("{ts_utc}"),
            {_yql_str(row.get("device_name") or dev_id)},
            {_yql_double(row.get("raw_temp_c"))},
            {_yql_double(row.get("temperature_c"))},
            {_yql_double(row.get("humidity_pct"))},
            {_yql_bool(row.get("assumed_is_on", False))},
            {_yql_str(row.get("fsm_state") or "POLL")},
            {_yql_str(row.get("season_mode") or "winter")},
            {_yql_double(row.get("slope_c_h"))},
            {_yql_str(row.get("status") or "ok")},
            Timestamp("{exp_utc}")
        );
        """
        _ydb_exec(q, wait_timeout=wait_timeout)
        with _TELEMETRY_LAST_LOCK:
            _TELEMETRY_LAST_CACHE[(uid, dev_id)] = {
                "ts": ts_utc,
                "raw_temp_c": row.get("raw_temp_c"),
                "temperature_c": row.get("temperature_c"),
                "humidity_pct": row.get("humidity_pct"),
                "assumed_is_on": bool(row.get("assumed_is_on", False)),
                "season_mode": str(row.get("season_mode") or "winter"),
            }
        return True
    except Exception as exc:
        append_log(uid, "ydb_append_ic_telemetry_error", {"device_id": dev_id, "error": str(exc)}, level="warn")
        return False


def upsert_ic_device(user_id: str, dev: dict[str, Any], wait_timeout: float = 1.5) -> bool:
    uid = str(user_id or "").strip()
    dev_id = str(dev.get("device_id") or dev.get("id") or "").strip()
    if not uid or not dev_id:
        return False
    now_utc = _to_utc_iso()
    try:
        q = f"""
        UPSERT INTO ic_devices (
            user_id, device_id, device_name, ir_hub_id, sensor_id,
            assumed_is_on, season_mode, target_temp_c, vacation_mode,
            temperature_c, humidity_pct, last_command_at, updated_at
        ) VALUES (
            {_yql_str(uid)},
            {_yql_str(dev_id)},
            {_yql_str(dev.get("device_name") or dev_id)},
            {_yql_str(dev.get("ir_hub_id") or "")},
            {_yql_str(dev.get("sensor_id") or "")},
            {_yql_bool(dev.get("assumed_is_on", False))},
            {_yql_str(dev.get("season_mode") or "winter")},
            {_yql_double(dev.get("target_temp_c"))},
            {_yql_bool(dev.get("vacation_mode", False))},
            {_yql_double(dev.get("temperature_c"))},
            {_yql_double(dev.get("humidity_pct"))},
            Timestamp("{now_utc}"),
            Timestamp("{now_utc}")
        );
        """
        _ydb_exec(q, wait_timeout=wait_timeout)
        return True
    except Exception as exc:
        append_log(uid, "ydb_upsert_ic_device_error", {"device_id": dev_id, "error": str(exc)}, level="warn")
        return False


def delete_ic_device(user_id: str, device_id: str, wait_timeout: float = 1.5) -> bool:
    uid = str(user_id or "").strip()
    dev_id = str(device_id or "").strip()
    if not uid or not dev_id:
        return False
    try:
        q = f"""
        DELETE FROM ic_devices
        WHERE user_id = {_yql_str(uid)} AND device_id = {_yql_str(dev_id)};
        """
        _ydb_exec(q, wait_timeout=wait_timeout)
        return True
    except Exception as exc:
        append_log(uid, "ydb_delete_ic_device_error", {"device_id": dev_id, "error": str(exc)}, level="warn")
        return False


def sync_ic_devices(
    user_id: str,
    selected_devices: list[dict[str, Any]],
    wait_timeout: float = 2.0,
) -> tuple[int, int]:
    uid = str(user_id or "").strip()
    if not uid:
        return 0, 0
    existing = load_ic_devices(uid, wait_timeout=wait_timeout)
    existing_by_id = {str(d.get("device_id") or ""): d for d in existing if d.get("device_id")}

    selected_ids: set[str] = set()
    saved_count = 0
    for item in selected_devices:
        if not isinstance(item, dict):
            continue
        dev_id = str(item.get("device_id") or item.get("id") or "").strip()
        if not dev_id:
            continue
        selected_ids.add(dev_id)
        prev = existing_by_id.get(dev_id) or {}
        merged = {
            "device_id": dev_id,
            "device_name": str(item.get("device_name") or prev.get("device_name") or dev_id).strip(),
            "ir_hub_id": str(item.get("ir_hub_id") or prev.get("ir_hub_id") or "").strip(),
            "sensor_id": str(item.get("sensor_id") or prev.get("sensor_id") or item.get("ir_hub_id") or "").strip(),
            "assumed_is_on": bool(prev.get("assumed_is_on", False)),
            "season_mode": str(item.get("season_mode") or prev.get("season_mode") or "winter"),
            "target_temp_c": item.get("target_temp_c") if item.get("target_temp_c") is not None else prev.get("target_temp_c", 24.0),
            "vacation_mode": bool(prev.get("vacation_mode", False)),
            "temperature_c": prev.get("temperature_c"),
            "humidity_pct": prev.get("humidity_pct"),
        }
        if upsert_ic_device(uid, merged, wait_timeout=wait_timeout):
            saved_count += 1

    deleted_count = 0
    for old_id in existing_by_id:
        if old_id not in selected_ids:
            if delete_ic_device(uid, old_id, wait_timeout=wait_timeout):
                delete_ic_regulation_rule(uid, old_id, wait_timeout=wait_timeout)
                deleted_count += 1

    return saved_count, deleted_count
# BUILD_END: bld-20261208T1148Z-5e2b9d41 | src/storage.py | add ic_regulation_rules CRUD and window sync helpers
