# FILE_BUILD: bld-20261213T1050Z-7b2f4e81 | src/storage.py
import hashlib
import json
import math
import threading
import time
import uuid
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

_REGULATION_COLUMNS_LOCK = threading.Lock()
_REGULATION_COLUMNS_READY = False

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
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        num = float(val)
        if math.isfinite(num):
            if abs(num) > 1e14:
                num /= 1_000_000.0
            elif abs(num) > 1e11:
                num /= 1_000.0
            try:
                dt = datetime.fromtimestamp(num, tz=timezone.utc)
                return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
            except Exception:
                pass
    if isinstance(val, str) and val.strip():
        s = val.strip()
        try:
            if s.endswith("Z"):
                s = s[:-1] + "+00:00"
            dt = datetime.fromisoformat(s)
            dt = dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
            return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        except Exception:
            try:
                return _to_utc_iso(float(s))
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


def _ydb_exec(
    query: str,
    params: dict[str, Any] | None = None,
    wait_timeout: float = 1.5,
    read_only: bool = False,
):
    pool = _get_ydb_pool(wait_timeout=wait_timeout)
    if pool is None:
        return None

    def _op(session):
        tx_mode = ydb.OnlineReadOnly() if read_only else ydb.SerializableReadWrite()
        tx = session.transaction(tx_mode)
        if params:
            prepared = session.prepare(query)
            return tx.execute(prepared, params, commit_tx=True)
        return tx.execute(query, {}, commit_tx=True)

    return pool.retry_operation_sync(_op)


def _ydb_scheme_exec(ddl: str, wait_timeout: float = 2.0) -> bool:
    pool = _get_ydb_pool(wait_timeout=wait_timeout)
    if pool is None:
        return False

    def _op(session):
        return session.execute_scheme(ddl)

    pool.retry_operation_sync(_op)
    return True


def ensure_ic_regulation_columns(wait_timeout: float = 2.0) -> bool:
    global _REGULATION_COLUMNS_READY
    if _REGULATION_COLUMNS_READY:
        return True
    with _REGULATION_COLUMNS_LOCK:
        if _REGULATION_COLUMNS_READY:
            return True
        if _get_ydb_pool(wait_timeout=wait_timeout) is None:
            return False
        rule_cols = (
            ("temp_offset_winter_c", "Double"),
            ("temp_offset_summer_c", "Double"),
            ("startup_delay_minutes", "Int32"),
            ("max_on_minutes", "Int32"),
            ("max_off_minutes", "Int32"),
            ("plateau_check_minutes", "Int32"),
            ("plateau_slope_c_h", "Double"),
            ("plateau_rest_minutes", "Int32"),
        )
        for col, col_type in rule_cols:
            try:
                _ydb_scheme_exec(
                    f"ALTER TABLE ic_regulation_rules ADD COLUMN {col} {col_type};",
                    wait_timeout=wait_timeout,
                )
            except Exception as exc:
                msg = str(exc).lower()
                if "already exists" not in msg and "duplicate" not in msg:
                    append_log(
                        "system",
                        "ydb_alter_ic_rules_warn",
                        {"column": col, "error": str(exc)},
                        level="warn",
                    )
        ctrl_cols = (
            ("window_override_mode", "Utf8"),
            ("window_override_until", "Timestamp"),
        )
        for col, col_type in ctrl_cols:
            try:
                _ydb_scheme_exec(
                    f"ALTER TABLE ic_control_state ADD COLUMN {col} {col_type};",
                    wait_timeout=wait_timeout,
                )
            except Exception as exc:
                msg = str(exc).lower()
                if "already exists" not in msg and "duplicate" not in msg:
                    append_log(
                        "system",
                        "ydb_alter_ic_ctrl_warn",
                        {"column": col, "error": str(exc)},
                        level="warn",
                    )
        _REGULATION_COLUMNS_READY = True
        return True


def _yql_str(val: Any) -> str:
    if val is None:
        return "NULL"
    s = str(val).replace("\\", "\\\\").replace('"', '\\"')
    return f'"{s}"'


def _opt_double(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _param_bool(val: Any, default: bool = False) -> bool:
    if val is None:
        return default
    if isinstance(val, str):
        return val.strip().lower() in ("true", "1", "yes", "on")
    return bool(val)


def _param_int(val: Any, default: int = 0) -> int:
    if val is None or isinstance(val, bool):
        return default
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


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


def _parse_hhmm_minutes(hhmm: str) -> tuple[int, int] | None:
    norm = normalize_hhmm(hhmm)
    if not norm:
        return None
    hh, mm = norm.split(":", 1)
    return int(hh), int(mm)


def evaluate_regulation_window(
    now_local: datetime,
    window_start: str,
    window_end: str,
) -> tuple[bool, datetime | None]:
    start_hm = _parse_hhmm_minutes(window_start)
    end_hm = _parse_hhmm_minutes(window_end)
    if start_hm is None or end_hm is None:
        return True, None

    start_min = start_hm[0] * 60 + start_hm[1]
    end_min = end_hm[0] * 60 + end_hm[1]
    if start_min == end_min:
        return True, None

    now_min = now_local.hour * 60 + now_local.minute
    if start_min < end_min:
        if not (start_min <= now_min < end_min):
            return False, None
        start_local = now_local.replace(hour=start_hm[0], minute=start_hm[1], second=0, microsecond=0)
        return True, start_local.astimezone(timezone.utc)

    if now_min >= start_min:
        start_local = now_local.replace(hour=start_hm[0], minute=start_hm[1], second=0, microsecond=0)
        return True, start_local.astimezone(timezone.utc)
    if now_min < end_min:
        start_local = (now_local - timedelta(days=1)).replace(
            hour=start_hm[0],
            minute=start_hm[1],
            second=0,
            microsecond=0,
        )
        return True, start_local.astimezone(timezone.utc)
    return False, None


def compute_next_window_boundary_utc(
    now_local: datetime,
    window_start: str,
    window_end: str,
    target_boundary: str,
) -> datetime | None:
    start_hm = _parse_hhmm_minutes(window_start)
    end_hm = _parse_hhmm_minutes(window_end)
    if start_hm is None or end_hm is None:
        return None
    if start_hm == end_hm:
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
    base_in, base_start_utc = evaluate_regulation_window(now_local, window_start, window_end)
    start_hm = _parse_hhmm_minutes(window_start)
    end_hm = _parse_hhmm_minutes(window_end)
    has_window = start_hm is not None and end_hm is not None and start_hm != end_hm

    st = ctrl_state if isinstance(ctrl_state, dict) else {}
    mode = str(st.get("window_override_mode") or "").strip().lower()
    until_raw = st.get("window_override_until")
    until_dt = None
    if until_raw:
        try:
            until_dt = datetime.fromisoformat(str(until_raw).replace("Z", "+00:00"))
            if until_dt.tzinfo is None:
                until_dt = until_dt.replace(tzinfo=timezone.utc)
        except Exception:
            until_dt = None
    cur_utc = now_utc if now_utc is not None else now_local.astimezone(timezone.utc)

    override_active = False
    override_expired = False
    eff_in = base_in
    if has_window and mode in ("force_in", "force_out") and until_dt is not None:
        if cur_utc < until_dt:
            override_active = True
            eff_in = (mode == "force_in")
        else:
            override_expired = True
    elif (not has_window) and (mode or until_raw):
        override_expired = True

    return {
        "in_window": eff_in,
        "base_in_window": base_in,
        "window_start_utc": base_start_utc,
        "has_window": has_window,
        "override_mode": mode if override_active else "",
        "override_until": _to_utc_iso(until_dt) if (override_active and until_dt is not None) else None,
        "override_active": override_active,
        "override_expired": override_expired,
    }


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
                read_only=True,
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
        q = """
        DECLARE $sc AS Utf8;
        DECLARE $sk AS Utf8;
        DECLARE $sv AS Utf8;
        DECLARE $now_ts AS Utf8;
        UPSERT INTO base_secrets (scope, secret_key, secret_value, updated_at)
        VALUES ($sc, $sk, $sv, CAST($now_ts AS Timestamp));
        """
        _ydb_exec(q, params={"$sc": sc, "$sk": sk, "$sv": sv, "$now_ts": now_utc}, wait_timeout=wait_timeout)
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


def resolve_seasonal_temp_offset(rule: dict[str, Any] | None, season_mode: str) -> float:
    src = rule if isinstance(rule, dict) else {}
    season = str(season_mode or "winter").strip().lower()
    key = "temp_offset_summer_c" if season in ("summer", "cool") else "temp_offset_winter_c"
    for candidate in (src.get(key), src.get("temp_offset_c")):
        val = _opt_double(candidate)
        if val is not None:
            return val
    return 0.0


def default_ic_regulation_rule(user_id: str, device_id: str, device_name: str = "") -> dict[str, Any]:
    return {
        "user_id": str(user_id or "").strip(),
        "device_id": str(device_id or "").strip(),
        "device_name": str(device_name or device_id or "").strip(),
        "profile_id": "",
        "auto_enabled": True,
        "predictive_enabled": True,
        "hysteresis_c": 1.0,
        "overshoot_margin_c": 2.0,
        "temp_offset_c": 0.0,
        "temp_offset_winter_c": 0.0,
        "temp_offset_summer_c": 0.0,
        "window_start": "",
        "window_end": "",
        "min_hold_minutes": 15,
        "startup_delay_minutes": 5,
        "max_on_minutes": 0,
        "max_off_minutes": 0,
        "plateau_check_minutes": 0,
        "plateau_slope_c_h": 0.08,
        "plateau_rest_minutes": 35,
        "ols_window_minutes": 30,
        "look_ahead_minutes": 15,
        "min_r2": 0.6,
        "min_slope_c_h": 0.2,
        "min_points": 5,
        "smooth_points": 3,
        "gradient_check_min_delta_c": 0.1,
        "max_retry_count": 3,
    }


def _row_to_ic_regulation_rule(r: dict[str, Any], default_uid: str = "") -> dict[str, Any]:
    base_offset = _opt_double(r.get("temp_offset_c"))
    if base_offset is None:
        base_offset = 0.0
    winter_offset = _opt_double(r.get("temp_offset_winter_c"))
    summer_offset = _opt_double(r.get("temp_offset_summer_c"))
    return {
        "user_id": str(r.get("user_id") or default_uid),
        "device_id": str(r.get("device_id") or ""),
        "device_name": str(r.get("device_name") or ""),
        "profile_id": str(r.get("profile_id") or "").strip(),
        "auto_enabled": bool(r.get("auto_enabled", True)),
        "predictive_enabled": bool(r.get("predictive_enabled", True)),
        "hysteresis_c": r.get("hysteresis_c") if r.get("hysteresis_c") is not None else 1.0,
        "overshoot_margin_c": r.get("overshoot_margin_c") if r.get("overshoot_margin_c") is not None else 2.0,
        "temp_offset_c": base_offset,
        "temp_offset_winter_c": winter_offset if winter_offset is not None else base_offset,
        "temp_offset_summer_c": summer_offset if summer_offset is not None else base_offset,
        "window_start": normalize_hhmm(r.get("window_start")),
        "window_end": normalize_hhmm(r.get("window_end")),
        "min_hold_minutes": r.get("min_hold_minutes") if r.get("min_hold_minutes") is not None else 15,
        "startup_delay_minutes": r.get("startup_delay_minutes") if r.get("startup_delay_minutes") is not None else 5,
        "max_on_minutes": r.get("max_on_minutes") if r.get("max_on_minutes") is not None else 0,
        "max_off_minutes": r.get("max_off_minutes") if r.get("max_off_minutes") is not None else 0,
        "plateau_check_minutes": r.get("plateau_check_minutes") if r.get("plateau_check_minutes") is not None else 0,
        "plateau_slope_c_h": r.get("plateau_slope_c_h") if r.get("plateau_slope_c_h") is not None else 0.08,
        "plateau_rest_minutes": r.get("plateau_rest_minutes") if r.get("plateau_rest_minutes") is not None else 35,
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
        q = """
        DECLARE $uid AS Utf8;
        SELECT user_id, device_id, device_name, ir_hub_id, sensor_id,
               assumed_is_on, season_mode, target_temp_c, vacation_mode,
               temperature_c, humidity_pct, last_command_at, updated_at
        FROM ic_devices
        WHERE user_id = $uid;
        """
        res = _ydb_exec(q, params={"$uid": uid}, wait_timeout=wait_timeout, read_only=True)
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
        res = _ydb_exec(q, wait_timeout=wait_timeout, read_only=True)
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
    ensure_ic_regulation_columns(wait_timeout=wait_timeout)
    try:
        q = """
        DECLARE $uid AS Utf8;
        SELECT user_id, device_id, device_name, profile_id, auto_enabled, predictive_enabled,
               hysteresis_c, overshoot_margin_c, temp_offset_c,
               temp_offset_winter_c, temp_offset_summer_c,
               window_start, window_end, min_hold_minutes,
               startup_delay_minutes, max_on_minutes, max_off_minutes,
               plateau_check_minutes, plateau_slope_c_h, plateau_rest_minutes,
               ols_window_minutes,
               look_ahead_minutes, min_r2, min_slope_c_h, min_points, smooth_points,
               gradient_check_min_delta_c, max_retry_count
        FROM ic_regulation_rules
        WHERE user_id = $uid;
        """
        res = _ydb_exec(q, params={"$uid": uid}, wait_timeout=wait_timeout, read_only=True)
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
    ensure_ic_regulation_columns(wait_timeout=wait_timeout)
    try:
        q = """
        SELECT user_id, device_id, device_name, profile_id, auto_enabled, predictive_enabled,
               hysteresis_c, overshoot_margin_c, temp_offset_c,
               temp_offset_winter_c, temp_offset_summer_c,
               window_start, window_end, min_hold_minutes,
               startup_delay_minutes, max_on_minutes, max_off_minutes,
               plateau_check_minutes, plateau_slope_c_h, plateau_rest_minutes,
               ols_window_minutes,
               look_ahead_minutes, min_r2, min_slope_c_h, min_points, smooth_points,
               gradient_check_min_delta_c, max_retry_count
        FROM ic_regulation_rules;
        """
        res = _ydb_exec(q, wait_timeout=wait_timeout, read_only=True)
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
    ensure_ic_regulation_columns(wait_timeout=wait_timeout)
    now_utc = _to_utc_iso()
    win_start = normalize_hhmm(rule.get("window_start"))
    win_end = normalize_hhmm(rule.get("window_end"))
    try:
        q = """
        DECLARE $uid AS Utf8;
        DECLARE $dev_id AS Utf8;
        DECLARE $dev_name AS Utf8;
        DECLARE $profile_id AS Utf8;
        DECLARE $auto_enabled AS Bool;
        DECLARE $predictive_enabled AS Bool;
        DECLARE $hysteresis_c AS Double?;
        DECLARE $overshoot_margin_c AS Double?;
        DECLARE $temp_offset_c AS Double?;
        DECLARE $temp_offset_winter_c AS Double?;
        DECLARE $temp_offset_summer_c AS Double?;
        DECLARE $window_start AS Utf8;
        DECLARE $window_end AS Utf8;
        DECLARE $min_hold_minutes AS Int32;
        DECLARE $startup_delay_minutes AS Int32;
        DECLARE $max_on_minutes AS Int32;
        DECLARE $max_off_minutes AS Int32;
        DECLARE $plateau_check_minutes AS Int32;
        DECLARE $plateau_slope_c_h AS Double?;
        DECLARE $plateau_rest_minutes AS Int32;
        DECLARE $ols_window_minutes AS Int32;
        DECLARE $look_ahead_minutes AS Int32;
        DECLARE $min_r2 AS Double?;
        DECLARE $min_slope_c_h AS Double?;
        DECLARE $min_points AS Int32;
        DECLARE $smooth_points AS Int32;
        DECLARE $gradient_check_min_delta_c AS Double?;
        DECLARE $max_retry_count AS Int32;
        DECLARE $now_ts AS Utf8;
        UPSERT INTO ic_regulation_rules (
            user_id, device_id, device_name, profile_id, auto_enabled, predictive_enabled,
            hysteresis_c, overshoot_margin_c, temp_offset_c,
            temp_offset_winter_c, temp_offset_summer_c,
            window_start, window_end, min_hold_minutes,
            startup_delay_minutes, max_on_minutes, max_off_minutes,
            plateau_check_minutes, plateau_slope_c_h, plateau_rest_minutes,
            ols_window_minutes,
            look_ahead_minutes, min_r2, min_slope_c_h, min_points, smooth_points,
            gradient_check_min_delta_c, max_retry_count, updated_at
        ) VALUES (
            $uid, $dev_id, $dev_name, $profile_id, $auto_enabled, $predictive_enabled,
            $hysteresis_c, $overshoot_margin_c, $temp_offset_c,
            $temp_offset_winter_c, $temp_offset_summer_c,
            $window_start, $window_end, $min_hold_minutes,
            $startup_delay_minutes, $max_on_minutes, $max_off_minutes,
            $plateau_check_minutes, $plateau_slope_c_h, $plateau_rest_minutes,
            $ols_window_minutes,
            $look_ahead_minutes, $min_r2, $min_slope_c_h, $min_points, $smooth_points,
            $gradient_check_min_delta_c, $max_retry_count, CAST($now_ts AS Timestamp)
        );
        """
        params = {
            "$uid": uid,
            "$dev_id": dev_id,
            "$dev_name": str(rule.get("device_name") or dev_id),
            "$profile_id": str(rule.get("profile_id") or "").strip(),
            "$auto_enabled": _param_bool(rule.get("auto_enabled"), True),
            "$predictive_enabled": _param_bool(rule.get("predictive_enabled"), True),
            "$hysteresis_c": _opt_double(rule.get("hysteresis_c", 1.0)),
            "$overshoot_margin_c": _opt_double(rule.get("overshoot_margin_c", 2.0)),
            "$temp_offset_c": _opt_double(rule.get("temp_offset_c", 0.0)),
            "$temp_offset_winter_c": _opt_double(rule.get("temp_offset_winter_c", rule.get("temp_offset_c", 0.0))),
            "$temp_offset_summer_c": _opt_double(rule.get("temp_offset_summer_c", rule.get("temp_offset_c", 0.0))),
            "$window_start": win_start,
            "$window_end": win_end,
            "$min_hold_minutes": _param_int(rule.get("min_hold_minutes"), 15),
            "$startup_delay_minutes": _param_int(rule.get("startup_delay_minutes"), 5),
            "$max_on_minutes": _param_int(rule.get("max_on_minutes"), 0),
            "$max_off_minutes": _param_int(rule.get("max_off_minutes"), 0),
            "$plateau_check_minutes": _param_int(rule.get("plateau_check_minutes"), 0),
            "$plateau_slope_c_h": _opt_double(rule.get("plateau_slope_c_h", 0.08)),
            "$plateau_rest_minutes": _param_int(rule.get("plateau_rest_minutes"), 35),
            "$ols_window_minutes": _param_int(rule.get("ols_window_minutes"), 30),
            "$look_ahead_minutes": _param_int(rule.get("look_ahead_minutes"), 15),
            "$min_r2": _opt_double(rule.get("min_r2", 0.6)),
            "$min_slope_c_h": _opt_double(rule.get("min_slope_c_h", 0.2)),
            "$min_points": _param_int(rule.get("min_points"), 5),
            "$smooth_points": _param_int(rule.get("smooth_points"), 3),
            "$gradient_check_min_delta_c": _opt_double(rule.get("gradient_check_min_delta_c", 0.1)),
            "$max_retry_count": _param_int(rule.get("max_retry_count"), 3),
            "$now_ts": now_utc,
        }
        _ydb_exec(q, params=params, wait_timeout=wait_timeout)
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
        q = """
        DECLARE $uid AS Utf8;
        DECLARE $dev_id AS Utf8;
        DELETE FROM ic_regulation_rules
        WHERE user_id = $uid AND device_id = $dev_id;
        """
        _ydb_exec(q, params={"$uid": uid, "$dev_id": dev_id}, wait_timeout=wait_timeout)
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
        has_win = "window_start" in item or "window_end" in item
        has_off_w = "temp_offset_winter_c" in item
        has_off_s = "temp_offset_summer_c" in item
        if not (has_win or has_off_w or has_off_s):
            continue
        prev = dict(existing_rules.get(dev_id) or {})
        prev["device_name"] = str(item.get("device_name") or prev.get("device_name") or dev_id).strip()
        if has_win:
            prev["window_start"] = normalize_hhmm(item.get("window_start"))
            prev["window_end"] = normalize_hhmm(item.get("window_end"))
        if has_off_w:
            off_w = _opt_double(item.get("temp_offset_winter_c"))
            if off_w is not None:
                prev["temp_offset_winter_c"] = off_w
        if has_off_s:
            off_s = _opt_double(item.get("temp_offset_summer_c"))
            if off_s is not None:
                prev["temp_offset_summer_c"] = off_s
        if upsert_ic_regulation_rule(uid, dev_id, prev, wait_timeout=wait_timeout):
            saved += 1
    return saved


def _row_to_ic_control_state(r: dict[str, Any], default_uid: str = "") -> dict[str, Any]:
    hold_until_raw = r.get("hold_until")
    hold_started_raw = r.get("hold_started_at")
    window_reset_raw = r.get("window_reset_at")
    override_until_raw = r.get("window_override_until")
    updated_raw = r.get("updated_at")
    return {
        "user_id": str(r.get("user_id") or default_uid),
        "device_id": str(r.get("device_id") or ""),
        "fsm_state": str(r.get("fsm_state") or "IDLE_OFF"),
        "hold_until": _to_utc_iso(hold_until_raw) if hold_until_raw is not None else None,
        "hold_started_at": _to_utc_iso(hold_started_raw) if hold_started_raw is not None else None,
        "hold_start_temp_c": r.get("hold_start_temp_c"),
        "retry_count": _param_int(r.get("retry_count"), 0),
        "command_mismatch": bool(r.get("command_mismatch", False)),
        "window_reset_at": _to_utc_iso(window_reset_raw) if window_reset_raw is not None else None,
        "window_override_mode": str(r.get("window_override_mode") or "") or None,
        "window_override_until": _to_utc_iso(override_until_raw) if override_until_raw is not None else None,
        "last_slope_c_h": r.get("last_slope_c_h"),
        "last_r2": r.get("last_r2"),
        "last_predicted_temp_c": r.get("last_predicted_temp_c"),
        "last_reason": str(r.get("last_reason") or ""),
        "updated_at": _to_utc_iso(updated_raw) if updated_raw is not None else None,
    }


def load_ic_control_state(
    user_id: str,
    device_id: str,
    wait_timeout: float = 1.5,
) -> dict[str, Any]:
    uid = str(user_id or "").strip()
    dev_id = str(device_id or "").strip()
    if not uid or not dev_id:
        return {}
    ensure_ic_regulation_columns(wait_timeout=wait_timeout)
    try:
        q = """
        DECLARE $uid AS Utf8;
        DECLARE $dev_id AS Utf8;
        SELECT user_id, device_id, fsm_state, hold_until, hold_started_at,
               hold_start_temp_c, retry_count, command_mismatch, window_reset_at,
               window_override_mode, window_override_until,
               last_slope_c_h, last_r2, last_predicted_temp_c, last_reason, updated_at
        FROM ic_control_state
        WHERE user_id = $uid AND device_id = $dev_id;
        """
        res = _ydb_exec(q, params={"$uid": uid, "$dev_id": dev_id}, wait_timeout=wait_timeout, read_only=True)
        if res and res[0].rows:
            return _row_to_ic_control_state(res[0].rows[0], default_uid=uid)
    except Exception as exc:
        append_log(uid, "ydb_load_ic_control_state_error", {"device_id": dev_id, "error": str(exc)}, level="warn")
    return {}


def load_all_ic_control_states(wait_timeout: float = 1.5) -> dict[tuple[str, str], dict[str, Any]]:
    ensure_ic_regulation_columns(wait_timeout=wait_timeout)
    try:
        q = """
        SELECT user_id, device_id, fsm_state, hold_until, hold_started_at,
               hold_start_temp_c, retry_count, command_mismatch, window_reset_at,
               window_override_mode, window_override_until,
               last_slope_c_h, last_r2, last_predicted_temp_c, last_reason, updated_at
        FROM ic_control_state;
        """
        res = _ydb_exec(q, wait_timeout=wait_timeout, read_only=True)
        if not res or not res[0].rows:
            return {}
        out: dict[tuple[str, str], dict[str, Any]] = {}
        for r in res[0].rows:
            st = _row_to_ic_control_state(r)
            if st["user_id"] and st["device_id"]:
                out[(st["user_id"], st["device_id"])] = st
        return out
    except Exception as exc:
        append_log("system", "ydb_load_all_ic_control_states_error", {"error": str(exc)}, level="warn")
        return {}


def upsert_ic_control_state(
    user_id: str,
    device_id: str,
    state: dict[str, Any],
    wait_timeout: float = 1.5,
) -> bool:
    uid = str(user_id or "").strip()
    dev_id = str(device_id or "").strip()
    if not uid or not dev_id:
        return False
    now_utc = _to_utc_iso()
    ensure_ic_regulation_columns(wait_timeout=wait_timeout)
    try:
        q = """
        DECLARE $uid AS Utf8;
        DECLARE $dev_id AS Utf8;
        DECLARE $fsm_state AS Utf8;
        DECLARE $hold_until AS Utf8?;
        DECLARE $hold_started_at AS Utf8?;
        DECLARE $hold_start_temp_c AS Double?;
        DECLARE $retry_count AS Int32;
        DECLARE $command_mismatch AS Bool;
        DECLARE $window_reset_at AS Utf8?;
        DECLARE $window_override_mode AS Utf8?;
        DECLARE $window_override_until AS Utf8?;
        DECLARE $last_slope_c_h AS Double?;
        DECLARE $last_r2 AS Double?;
        DECLARE $last_predicted_temp_c AS Double?;
        DECLARE $last_reason AS Utf8;
        DECLARE $now_ts AS Utf8;
        UPSERT INTO ic_control_state (
            user_id, device_id, fsm_state, hold_until, hold_started_at,
            hold_start_temp_c, retry_count, command_mismatch, window_reset_at,
            window_override_mode, window_override_until,
            last_slope_c_h, last_r2, last_predicted_temp_c, last_reason, updated_at
        ) VALUES (
            $uid,
            $dev_id,
            $fsm_state,
            CAST($hold_until AS Timestamp),
            CAST($hold_started_at AS Timestamp),
            $hold_start_temp_c,
            $retry_count,
            $command_mismatch,
            CAST($window_reset_at AS Timestamp),
            $window_override_mode,
            CAST($window_override_until AS Timestamp),
            $last_slope_c_h,
            $last_r2,
            $last_predicted_temp_c,
            $last_reason,
            CAST($now_ts AS Timestamp)
        );
        """
        ov_mode = str(state.get("window_override_mode") or "").strip().lower() or None
        ov_until = _to_utc_iso(state.get("window_override_until")) if state.get("window_override_until") else None
        params = {
            "$uid": uid,
            "$dev_id": dev_id,
            "$fsm_state": str(state.get("fsm_state") or "IDLE_OFF"),
            "$hold_until": _to_utc_iso(state.get("hold_until")) if state.get("hold_until") else None,
            "$hold_started_at": _to_utc_iso(state.get("hold_started_at")) if state.get("hold_started_at") else None,
            "$hold_start_temp_c": _opt_double(state.get("hold_start_temp_c")),
            "$retry_count": _param_int(state.get("retry_count"), 0),
            "$command_mismatch": _param_bool(state.get("command_mismatch"), False),
            "$window_reset_at": _to_utc_iso(state.get("window_reset_at")) if state.get("window_reset_at") else None,
            "$window_override_mode": ov_mode,
            "$window_override_until": ov_until,
            "$last_slope_c_h": _opt_double(state.get("last_slope_c_h")),
            "$last_r2": _opt_double(state.get("last_r2")),
            "$last_predicted_temp_c": _opt_double(state.get("last_predicted_temp_c")),
            "$last_reason": str(state.get("last_reason") or ""),
            "$now_ts": now_utc,
        }
        _ydb_exec(q, params=params, wait_timeout=wait_timeout)
        return True
    except Exception as exc:
        append_log(uid, "ydb_upsert_ic_control_state_error", {"device_id": dev_id, "error": str(exc)}, level="warn")
        return False


def update_ic_device_power(
    user_id: str,
    device_id: str,
    assumed_is_on: bool,
    mark_command: bool = True,
    wait_timeout: float = 1.5,
) -> bool:
    uid = str(user_id or "").strip()
    dev_id = str(device_id or "").strip()
    if not uid or not dev_id:
        return False
    now_utc = _to_utc_iso()
    try:
        if mark_command:
            q = """
            DECLARE $uid AS Utf8;
            DECLARE $dev_id AS Utf8;
            DECLARE $is_on AS Bool;
            DECLARE $now_ts AS Utf8;
            UPDATE ic_devices
            SET assumed_is_on = $is_on,
                last_command_at = CAST($now_ts AS Timestamp),
                updated_at = CAST($now_ts AS Timestamp)
            WHERE user_id = $uid AND device_id = $dev_id;
            """
        else:
            q = """
            DECLARE $uid AS Utf8;
            DECLARE $dev_id AS Utf8;
            DECLARE $is_on AS Bool;
            DECLARE $now_ts AS Utf8;
            UPDATE ic_devices
            SET assumed_is_on = $is_on,
                updated_at = CAST($now_ts AS Timestamp)
            WHERE user_id = $uid AND device_id = $dev_id;
            """
        _ydb_exec(
            q,
            params={
                "$uid": uid,
                "$dev_id": dev_id,
                "$is_on": bool(assumed_is_on),
                "$now_ts": now_utc,
            },
            wait_timeout=wait_timeout,
        )
        return True
    except Exception as exc:
        append_log(uid, "ydb_update_power_error", {"device_id": dev_id, "error": str(exc)}, level="warn")
        return False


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
    t_val = _opt_double(temperature_c)
    h_val = _opt_double(humidity_pct)
    if t_val is None and h_val is None:
        return False
    now_utc = _to_utc_iso()
    try:
        if t_val is not None and h_val is not None:
            q = """
            DECLARE $uid AS Utf8;
            DECLARE $dev_id AS Utf8;
            DECLARE $temp_c AS Double;
            DECLARE $hum_pct AS Double;
            DECLARE $now_ts AS Utf8;
            UPDATE ic_devices
            SET temperature_c = $temp_c, humidity_pct = $hum_pct, updated_at = CAST($now_ts AS Timestamp)
            WHERE user_id = $uid AND device_id = $dev_id;
            """
            params: dict[str, Any] = {
                "$uid": uid,
                "$dev_id": dev_id,
                "$temp_c": t_val,
                "$hum_pct": h_val,
                "$now_ts": now_utc,
            }
        elif t_val is not None:
            q = """
            DECLARE $uid AS Utf8;
            DECLARE $dev_id AS Utf8;
            DECLARE $temp_c AS Double;
            DECLARE $now_ts AS Utf8;
            UPDATE ic_devices
            SET temperature_c = $temp_c, updated_at = CAST($now_ts AS Timestamp)
            WHERE user_id = $uid AND device_id = $dev_id;
            """
            params = {"$uid": uid, "$dev_id": dev_id, "$temp_c": t_val, "$now_ts": now_utc}
        else:
            q = """
            DECLARE $uid AS Utf8;
            DECLARE $dev_id AS Utf8;
            DECLARE $hum_pct AS Double;
            DECLARE $now_ts AS Utf8;
            UPDATE ic_devices
            SET humidity_pct = $hum_pct, updated_at = CAST($now_ts AS Timestamp)
            WHERE user_id = $uid AND device_id = $dev_id;
            """
            params = {"$uid": uid, "$dev_id": dev_id, "$hum_pct": h_val, "$now_ts": now_utc}
        _ydb_exec(q, params=params, wait_timeout=wait_timeout)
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
        q = """
        DECLARE $uid AS Utf8;
        DECLARE $dev_id AS Utf8;
        SELECT ts, raw_temp_c, temperature_c, humidity_pct, assumed_is_on, season_mode
        FROM ic_telemetry_points
        WHERE user_id = $uid AND device_id = $dev_id
        ORDER BY ts DESC
        LIMIT 1;
        """
        res = _ydb_exec(q, params={"$uid": uid, "$dev_id": dev_id}, wait_timeout=wait_timeout, read_only=True)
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
        q = """
        DECLARE $uid AS Utf8;
        DECLARE $dev_id AS Utf8;
        DECLARE $ts_str AS Utf8;
        DECLARE $dev_name AS Utf8;
        DECLARE $raw_temp_c AS Double?;
        DECLARE $temp_c AS Double?;
        DECLARE $hum_pct AS Double?;
        DECLARE $assumed_is_on AS Bool;
        DECLARE $fsm_state AS Utf8;
        DECLARE $season_mode AS Utf8;
        DECLARE $slope_c_h AS Double?;
        DECLARE $status AS Utf8;
        DECLARE $exp_str AS Utf8;
        UPSERT INTO ic_telemetry_points (
            user_id, device_id, ts, device_name, raw_temp_c, temperature_c,
            humidity_pct, assumed_is_on, fsm_state, season_mode, slope_c_h, status, expires_at
        ) VALUES (
            $uid, $dev_id, COALESCE(CAST($ts_str AS Timestamp), CurrentUtcTimestamp()), $dev_name, $raw_temp_c, $temp_c,
            $hum_pct, $assumed_is_on, $fsm_state, $season_mode, $slope_c_h, $status, CAST($exp_str AS Timestamp)
        );
        """
        params = {
            "$uid": uid,
            "$dev_id": dev_id,
            "$ts_str": ts_utc,
            "$dev_name": str(row.get("device_name") or dev_id),
            "$raw_temp_c": _opt_double(row.get("raw_temp_c")),
            "$temp_c": _opt_double(row.get("temperature_c")),
            "$hum_pct": _opt_double(row.get("humidity_pct")),
            "$assumed_is_on": _param_bool(row.get("assumed_is_on"), False),
            "$fsm_state": str(row.get("fsm_state") or "POLL"),
            "$season_mode": str(row.get("season_mode") or "winter"),
            "$slope_c_h": _opt_double(row.get("slope_c_h")),
            "$status": str(row.get("status") or "ok"),
            "$exp_str": exp_utc,
        }
        _ydb_exec(q, params=params, wait_timeout=wait_timeout)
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
        q = """
        DECLARE $uid AS Utf8;
        DECLARE $dev_id AS Utf8;
        DECLARE $dev_name AS Utf8;
        DECLARE $ir_hub_id AS Utf8;
        DECLARE $sensor_id AS Utf8;
        DECLARE $assumed_is_on AS Bool;
        DECLARE $season_mode AS Utf8;
        DECLARE $target_temp_c AS Double?;
        DECLARE $vacation_mode AS Bool;
        DECLARE $temp_c AS Double?;
        DECLARE $hum_pct AS Double?;
        DECLARE $now_ts AS Utf8;
        UPSERT INTO ic_devices (
            user_id, device_id, device_name, ir_hub_id, sensor_id,
            assumed_is_on, season_mode, target_temp_c, vacation_mode,
            temperature_c, humidity_pct, last_command_at, updated_at
        ) VALUES (
            $uid, $dev_id, $dev_name, $ir_hub_id, $sensor_id,
            $assumed_is_on, $season_mode, $target_temp_c, $vacation_mode,
            $temp_c, $hum_pct, CAST($now_ts AS Timestamp), CAST($now_ts AS Timestamp)
        );
        """
        params = {
            "$uid": uid,
            "$dev_id": dev_id,
            "$dev_name": str(dev.get("device_name") or dev_id),
            "$ir_hub_id": str(dev.get("ir_hub_id") or ""),
            "$sensor_id": str(dev.get("sensor_id") or ""),
            "$assumed_is_on": _param_bool(dev.get("assumed_is_on"), False),
            "$season_mode": str(dev.get("season_mode") or "winter"),
            "$target_temp_c": _opt_double(dev.get("target_temp_c")),
            "$vacation_mode": _param_bool(dev.get("vacation_mode"), False),
            "$temp_c": _opt_double(dev.get("temperature_c")),
            "$hum_pct": _opt_double(dev.get("humidity_pct")),
            "$now_ts": now_utc,
        }
        _ydb_exec(q, params=params, wait_timeout=wait_timeout)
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
        q = """
        DECLARE $uid AS Utf8;
        DECLARE $dev_id AS Utf8;
        DELETE FROM ic_devices
        WHERE user_id = $uid AND device_id = $dev_id;
        """
        _ydb_exec(q, params={"$uid": uid, "$dev_id": dev_id}, wait_timeout=wait_timeout)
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


def load_recent_ic_temp_points(
    user_id: str,
    device_id: str,
    window_minutes: int,
    min_ts: Any = None,
    now_utc: datetime | None = None,
    wait_timeout: float = 1.5,
) -> list[tuple[datetime, float]]:
    uid = str(user_id or "").strip()
    dev_id = str(device_id or "").strip()
    if not uid or not dev_id or int(window_minutes) <= 0:
        return []
    ref_now = now_utc.astimezone(timezone.utc) if now_utc is not None else datetime.now(timezone.utc)
    since_dt = ref_now - timedelta(minutes=int(window_minutes))
    if min_ts is not None and min_ts != "":
        try:
            min_iso = _to_utc_iso(min_ts)
            min_dt = datetime.fromisoformat(min_iso.replace("Z", "+00:00"))
            if min_dt > since_dt:
                since_dt = min_dt
        except Exception:
            pass
    since_utc = since_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    points: list[tuple[datetime, float]] = []
    try:
        q = """
        DECLARE $uid AS Utf8;
        DECLARE $dev_id AS Utf8;
        DECLARE $since_ts AS Utf8;
        SELECT ts, temperature_c
        FROM ic_telemetry_points
        WHERE user_id = $uid
          AND device_id = $dev_id
          AND ts >= CAST($since_ts AS Timestamp)
        ORDER BY ts ASC;
        """
        res = _ydb_exec(
            q,
            params={"$uid": uid, "$dev_id": dev_id, "$since_ts": since_utc},
            wait_timeout=wait_timeout,
            read_only=True,
        )
        if res and res[0].rows:
            for r in res[0].rows:
                raw_temp = r.get("temperature_c")
                if raw_temp is None or isinstance(raw_temp, bool):
                    continue
                try:
                    t_val = float(raw_temp)
                except (TypeError, ValueError):
                    continue
                if not math.isfinite(t_val):
                    continue
                raw_ts = r.get("ts")
                if raw_ts is None:
                    continue
                ts_iso = _to_utc_iso(raw_ts)
                dt = datetime.fromisoformat(ts_iso.replace("Z", "+00:00"))
                points.append((dt, t_val))
    except Exception as exc:
        append_log(uid, "ydb_recent_ic_temp_read_error", {"device_id": dev_id, "error": str(exc)}, level="warn")
    return points
def load_ic_telemetry_bounds(
    user_id: str,
    device_id: str,
    wait_timeout: float = 1.5,
) -> tuple[datetime | None, datetime | None]:
    uid = str(user_id or "").strip()
    dev_id = str(device_id or "").strip()
    if not uid or not dev_id:
        return None, None
    try:
        q = """
        DECLARE $uid AS Utf8;
        DECLARE $dev_id AS Utf8;
        SELECT MIN(ts) AS min_ts, MAX(ts) AS max_ts
        FROM ic_telemetry_points
        WHERE user_id = $uid
          AND device_id = $dev_id;
        """
        res = _ydb_exec(
            q,
            params={"$uid": uid, "$dev_id": dev_id},
            wait_timeout=wait_timeout,
            read_only=True,
        )
        if res and res[0].rows:
            row = res[0].rows[0]
            min_raw = row.get("min_ts")
            max_raw = row.get("max_ts")
            min_dt = (
                datetime.fromisoformat(_to_utc_iso(min_raw).replace("Z", "+00:00"))
                if min_raw is not None
                else None
            )
            max_dt = (
                datetime.fromisoformat(_to_utc_iso(max_raw).replace("Z", "+00:00"))
                if max_raw is not None
                else None
            )
            return min_dt, max_dt
    except Exception as exc:
        append_log(uid, "ydb_ic_telemetry_bounds_error", {"device_id": dev_id, "error": str(exc)}, level="warn")
    return None, None


def load_ic_telemetry_range(
    user_id: str,
    device_id: str,
    start_utc: datetime,
    end_utc: datetime,
    wait_timeout: float = 2.0,
) -> list[dict[str, Any]]:
    uid = str(user_id or "").strip()
    dev_id = str(device_id or "").strip()
    if not uid or not dev_id:
        return []
    start_iso = start_utc.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    end_iso = end_utc.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    out: list[dict[str, Any]] = []
    try:
        q = """
        DECLARE $uid AS Utf8;
        DECLARE $dev_id AS Utf8;
        DECLARE $start_ts AS Utf8;
        DECLARE $end_ts AS Utf8;
        SELECT ts, raw_temp_c, temperature_c, humidity_pct, assumed_is_on, fsm_state, season_mode, status
        FROM ic_telemetry_points
        WHERE user_id = $uid
          AND device_id = $dev_id
          AND ts >= CAST($start_ts AS Timestamp)
          AND ts <= CAST($end_ts AS Timestamp)
        ORDER BY ts ASC;
        """
        res = _ydb_exec(
            q,
            params={"$uid": uid, "$dev_id": dev_id, "$start_ts": start_iso, "$end_ts": end_iso},
            wait_timeout=wait_timeout,
            read_only=True,
        )
        if res and res[0].rows:
            for r in res[0].rows:
                raw_ts = r.get("ts")
                if raw_ts is None:
                    continue
                t_val: float | None = None
                cand_t = r.get("temperature_c")
                if cand_t is not None and not isinstance(cand_t, bool):
                    try:
                        tf = float(cand_t)
                        if math.isfinite(tf):
                            t_val = tf
                    except (TypeError, ValueError):
                        pass
                raw_t_val: float | None = None
                cand_raw = r.get("raw_temp_c")
                if cand_raw is not None and not isinstance(cand_raw, bool):
                    try:
                        rf = float(cand_raw)
                        if math.isfinite(rf):
                            raw_t_val = rf
                    except (TypeError, ValueError):
                        pass
                if t_val is None and raw_t_val is None:
                    continue
                dt = datetime.fromisoformat(_to_utc_iso(raw_ts).replace("Z", "+00:00"))
                hum_val: float | None = None
                raw_hum = r.get("humidity_pct")
                if raw_hum is not None and not isinstance(raw_hum, bool):
                    try:
                        h_f = float(raw_hum)
                        if math.isfinite(h_f):
                            hum_val = h_f
                    except (TypeError, ValueError):
                        pass
                out.append(
                    {
                        "ts": dt,
                        "raw_temp_c": raw_t_val,
                        "temperature_c": t_val,
                        "humidity_pct": hum_val,
                        "assumed_is_on": bool(r.get("assumed_is_on", False)),
                        "fsm_state": str(r.get("fsm_state") or ""),
                        "season_mode": str(r.get("season_mode") or "winter"),
                        "status": str(r.get("status") or ""),
                    }
                )
    except Exception as exc:
        append_log(uid, "ydb_ic_telemetry_range_error", {"device_id": dev_id, "error": str(exc)}, level="warn")
    return out
def _row_to_ic_room_profile(r: dict[str, Any], default_uid: str = "") -> dict[str, Any]:
    return {
        "user_id": str(r.get("user_id") or default_uid),
        "profile_id": str(r.get("profile_id") or ""),
        "profile_name": str(r.get("profile_name") or r.get("profile_id") or ""),
        "description": str(r.get("description") or ""),
        "target_temp_c": _opt_double(r.get("target_temp_c")),
        "season_mode": (
            "summer"
            if str(r.get("season_mode") or "winter").strip().lower() in ("summer", "cool")
            else "winter"
        ),
        "auto_enabled": bool(r.get("auto_enabled", True)),
        "predictive_enabled": bool(r.get("predictive_enabled", True)),
        "hysteresis_c": _opt_double(r.get("hysteresis_c")),
        "overshoot_margin_c": _opt_double(r.get("overshoot_margin_c")),
        "temp_offset_c": _opt_double(r.get("temp_offset_c")),
        "temp_offset_winter_c": _opt_double(r.get("temp_offset_winter_c")),
        "temp_offset_summer_c": _opt_double(r.get("temp_offset_summer_c")),
        "window_start": normalize_hhmm(r.get("window_start")),
        "window_end": normalize_hhmm(r.get("window_end")),
        "min_hold_minutes": r.get("min_hold_minutes"),
        "startup_delay_minutes": r.get("startup_delay_minutes"),
        "max_on_minutes": r.get("max_on_minutes"),
        "max_off_minutes": r.get("max_off_minutes"),
        "plateau_check_minutes": r.get("plateau_check_minutes"),
        "plateau_slope_c_h": _opt_double(r.get("plateau_slope_c_h")),
        "plateau_rest_minutes": r.get("plateau_rest_minutes"),
        "ols_window_minutes": r.get("ols_window_minutes"),
        "look_ahead_minutes": r.get("look_ahead_minutes"),
        "min_r2": _opt_double(r.get("min_r2")),
        "min_slope_c_h": _opt_double(r.get("min_slope_c_h")),
        "min_points": r.get("min_points"),
        "smooth_points": r.get("smooth_points"),
        "gradient_check_min_delta_c": _opt_double(r.get("gradient_check_min_delta_c")),
        "max_retry_count": r.get("max_retry_count"),
        "created_at": (
            _to_utc_iso(r.get("created_at"))
            if r.get("created_at") is not None
            else (_to_utc_iso(r.get("updated_at")) if r.get("updated_at") is not None else None)
        ),
        "updated_at": _to_utc_iso(r.get("updated_at")) if r.get("updated_at") is not None else None,
    }


def load_ic_room_profiles(user_id: str, wait_timeout: float = 1.5) -> list[dict[str, Any]]:
    uid = str(user_id or "").strip()
    if not uid:
        return []
    try:
        q = """
        DECLARE $uid AS Utf8;
        SELECT user_id, profile_id, profile_name, description, target_temp_c, season_mode,
               auto_enabled, predictive_enabled, hysteresis_c, overshoot_margin_c,
               temp_offset_c, temp_offset_winter_c, temp_offset_summer_c,
               window_start, window_end, min_hold_minutes, startup_delay_minutes,
               max_on_minutes, max_off_minutes, plateau_check_minutes,
               plateau_slope_c_h, plateau_rest_minutes, ols_window_minutes,
               look_ahead_minutes, min_r2, min_slope_c_h, min_points, smooth_points,
               gradient_check_min_delta_c, max_retry_count, created_at, updated_at
        FROM ic_room_profiles
        WHERE user_id = $uid
        ORDER BY profile_name;
        """
        res = _ydb_exec(q, params={"$uid": uid}, wait_timeout=wait_timeout, read_only=True)
        if not res or not res[0].rows:
            return []
        return [_row_to_ic_room_profile(r, default_uid=uid) for r in res[0].rows]
    except Exception as exc:
        append_log(uid, "ydb_load_ic_room_profiles_error", {"error": str(exc)}, level="warn")
        return []


def apply_ic_room_profile(
    user_id: str,
    device_id: str,
    profile_id: str,
    wait_timeout: float = 1.5,
) -> tuple[bool, str]:
    uid = str(user_id or "").strip()
    dev_id = str(device_id or "").strip()
    pid = str(profile_id or "").strip()
    if not uid or not dev_id or not pid:
        return False, "invalid_params"
    profiles = load_ic_room_profiles(uid, wait_timeout=wait_timeout)
    prof = next((p for p in profiles if p.get("profile_id") == pid), None)
    if not prof:
        return False, "profile_not_found"
    devs = load_ic_devices(uid, wait_timeout=wait_timeout)
    dev = next((d for d in devs if d.get("device_id") == dev_id), None)
    if not dev:
        return False, "device_not_found"
    rules = load_ic_regulation_rules(uid, wait_timeout=wait_timeout)
    rule = dict(rules.get(dev_id) or default_ic_regulation_rule(uid, dev_id, str(dev.get("device_name") or dev_id)))

    copy_fields = (
        "auto_enabled", "predictive_enabled", "hysteresis_c", "overshoot_margin_c",
        "temp_offset_c", "temp_offset_winter_c", "temp_offset_summer_c",
        "window_start", "window_end", "min_hold_minutes", "startup_delay_minutes",
        "max_on_minutes", "max_off_minutes", "plateau_check_minutes",
        "plateau_slope_c_h", "plateau_rest_minutes", "ols_window_minutes",
        "look_ahead_minutes", "min_r2", "min_slope_c_h", "min_points",
        "smooth_points", "gradient_check_min_delta_c", "max_retry_count",
    )
    for k in copy_fields:
        if prof.get(k) is not None:
            rule[k] = prof[k]
    rule["profile_id"] = pid
    rule_ok = upsert_ic_regulation_rule(uid, dev_id, rule, wait_timeout=wait_timeout)
    dev_ok = True
    dev_copy = dict(dev)
    dev_changed = False
    if prof.get("target_temp_c") is not None:
        dev_copy["target_temp_c"] = float(prof["target_temp_c"])
        dev_changed = True
    prof_season = str(prof.get("season_mode") or "").strip().lower()
    if prof_season in ("winter", "summer"):
        dev_copy["season_mode"] = prof_season
        dev_changed = True
    if dev_changed:
        dev_ok = upsert_ic_device(uid, dev_copy, wait_timeout=wait_timeout)
    ok = bool(rule_ok and dev_ok)
    append_log(
        uid,
        "ic_room_profile_applied",
        {
            "device_id": dev_id,
            "profile_id": pid,
            "profile_name": prof.get("profile_name"),
            "target_temp_c": prof.get("target_temp_c"),
            "season_mode": prof_season or None,
            "ok": ok,
        },
        level="info" if ok else "warn",
    )
    return ok, str(prof.get("profile_name") or pid)


def save_ic_room_profile(
    user_id: str,
    device_id: str,
    profile_name: str,
    description: str = "",
    wait_timeout: float = 1.5,
) -> tuple[bool, str, str]:
    uid = str(user_id or "").strip()
    dev_id = str(device_id or "").strip()
    name = str(profile_name or "").strip()
    if not uid or not dev_id:
        return False, "invalid_params", ""
    if not name:
        return False, "empty_profile_name", ""
    devs = load_ic_devices(uid, wait_timeout=wait_timeout)
    dev = next((d for d in devs if d.get("device_id") == dev_id), None)
    if not dev:
        return False, "device_not_found", ""
    rules = load_ic_regulation_rules(uid, wait_timeout=wait_timeout)
    rule = dict(rules.get(dev_id) or default_ic_regulation_rule(uid, dev_id, str(dev.get("device_name") or dev_id)))

    season_raw = str(dev.get("season_mode") or "winter").strip().lower()
    season_mode = "summer" if season_raw in ("summer", "cool") else "winter"
    target_temp = _opt_double(dev.get("target_temp_c"))
    if target_temp is None:
        target_temp = 24.0
    win_s = normalize_hhmm(rule.get("window_start"))
    win_e = normalize_hhmm(rule.get("window_end"))
    win_label = f"{win_s}–{win_e}" if (win_s and win_e) else "24/7"
    hyst_val = _opt_double(rule.get("hysteresis_c"))
    if hyst_val is None:
        hyst_val = 1.0
    desc = str(description or "").strip()
    if not desc:
        season_ru = "лето" if season_mode == "summer" else "зима"
        desc = f"Таргет: {target_temp:.1f}°C | Режим: {season_ru} | Окно: {win_label} | Гистерезис: {hyst_val:.1f}°C"

    pid = str(uuid.uuid4())
    now_utc = _to_utc_iso()
    try:
        q = """
        DECLARE $uid AS Utf8;
        DECLARE $pid AS Utf8;
        DECLARE $pname AS Utf8;
        DECLARE $desc AS Utf8;
        DECLARE $target_temp_c AS Double;
        DECLARE $season_mode AS Utf8;
        DECLARE $auto_enabled AS Bool;
        DECLARE $predictive_enabled AS Bool;
        DECLARE $hysteresis_c AS Double;
        DECLARE $overshoot_margin_c AS Double;
        DECLARE $temp_offset_c AS Double;
        DECLARE $temp_offset_winter_c AS Double;
        DECLARE $temp_offset_summer_c AS Double;
        DECLARE $window_start AS Utf8;
        DECLARE $window_end AS Utf8;
        DECLARE $min_hold_minutes AS Int32;
        DECLARE $startup_delay_minutes AS Int32;
        DECLARE $max_on_minutes AS Int32;
        DECLARE $max_off_minutes AS Int32;
        DECLARE $plateau_check_minutes AS Int32;
        DECLARE $plateau_slope_c_h AS Double;
        DECLARE $plateau_rest_minutes AS Int32;
        DECLARE $ols_window_minutes AS Int32;
        DECLARE $look_ahead_minutes AS Int32;
        DECLARE $min_r2 AS Double;
        DECLARE $min_slope_c_h AS Double;
        DECLARE $min_points AS Int32;
        DECLARE $smooth_points AS Int32;
        DECLARE $gradient_check_min_delta_c AS Double;
        DECLARE $max_retry_count AS Int32;
        DECLARE $created_at AS Utf8;
        DECLARE $updated_at AS Utf8;
        UPSERT INTO ic_room_profiles (
            user_id, profile_id, profile_name, description, target_temp_c, season_mode,
            auto_enabled, predictive_enabled, hysteresis_c, overshoot_margin_c,
            temp_offset_c, temp_offset_winter_c, temp_offset_summer_c,
            window_start, window_end, min_hold_minutes, startup_delay_minutes,
            max_on_minutes, max_off_minutes, plateau_check_minutes,
            plateau_slope_c_h, plateau_rest_minutes, ols_window_minutes,
            look_ahead_minutes, min_r2, min_slope_c_h, min_points, smooth_points,
            gradient_check_min_delta_c, max_retry_count, created_at, updated_at
        ) VALUES (
            $uid, $pid, $pname, $desc, $target_temp_c, $season_mode,
            $auto_enabled, $predictive_enabled, $hysteresis_c, $overshoot_margin_c,
            $temp_offset_c, $temp_offset_winter_c, $temp_offset_summer_c,
            $window_start, $window_end, $min_hold_minutes, $startup_delay_minutes,
            $max_on_minutes, $max_off_minutes, $plateau_check_minutes,
            $plateau_slope_c_h, $plateau_rest_minutes, $ols_window_minutes,
            $look_ahead_minutes, $min_r2, $min_slope_c_h, $min_points, $smooth_points,
            $gradient_check_min_delta_c, $max_retry_count,
            CAST($created_at AS Timestamp), CAST($updated_at AS Timestamp)
        );
        """
        params = {
            "$uid": uid,
            "$pid": pid,
            "$pname": name,
            "$desc": desc,
            "$target_temp_c": float(target_temp),
            "$season_mode": season_mode,
            "$auto_enabled": _param_bool(rule.get("auto_enabled"), True),
            "$predictive_enabled": _param_bool(rule.get("predictive_enabled"), True),
            "$hysteresis_c": float(hyst_val),
            "$overshoot_margin_c": float(_opt_double(rule.get("overshoot_margin_c")) or 2.0),
            "$temp_offset_c": float(_opt_double(rule.get("temp_offset_c")) or 0.0),
            "$temp_offset_winter_c": float(_opt_double(rule.get("temp_offset_winter_c")) or 0.0),
            "$temp_offset_summer_c": float(_opt_double(rule.get("temp_offset_summer_c")) or 0.0),
            "$window_start": win_s,
            "$window_end": win_e,
            "$min_hold_minutes": _param_int(rule.get("min_hold_minutes"), 15),
            "$startup_delay_minutes": _param_int(rule.get("startup_delay_minutes"), 5),
            "$max_on_minutes": _param_int(rule.get("max_on_minutes"), 0),
            "$max_off_minutes": _param_int(rule.get("max_off_minutes"), 0),
            "$plateau_check_minutes": _param_int(rule.get("plateau_check_minutes"), 0),
            "$plateau_slope_c_h": float(_opt_double(rule.get("plateau_slope_c_h")) or 0.08),
            "$plateau_rest_minutes": _param_int(rule.get("plateau_rest_minutes"), 35),
            "$ols_window_minutes": _param_int(rule.get("ols_window_minutes"), 30),
            "$look_ahead_minutes": _param_int(rule.get("look_ahead_minutes"), 15),
            "$min_r2": float(_opt_double(rule.get("min_r2")) or 0.6),
            "$min_slope_c_h": float(_opt_double(rule.get("min_slope_c_h")) or 0.2),
            "$min_points": _param_int(rule.get("min_points"), 5),
            "$smooth_points": _param_int(rule.get("smooth_points"), 3),
            "$gradient_check_min_delta_c": float(_opt_double(rule.get("gradient_check_min_delta_c")) or 0.1),
            "$max_retry_count": _param_int(rule.get("max_retry_count"), 3),
            "$created_at": now_utc,
            "$updated_at": now_utc,
        }
        _ydb_exec(q, params=params, wait_timeout=wait_timeout)
        rule["profile_id"] = pid
        upsert_ic_regulation_rule(uid, dev_id, rule, wait_timeout=wait_timeout)
        append_log(
            uid,
            "ic_room_profile_saved",
            {
                "device_id": dev_id,
                "profile_id": pid,
                "profile_name": name,
                "target_temp_c": target_temp,
                "season_mode": season_mode,
            },
            level="info",
        )
        return True, name, pid
    except Exception as exc:
        append_log(uid, "ydb_save_ic_room_profile_error", {"device_id": dev_id, "error": str(exc)}, level="warn")
        return False, str(exc), ""


def is_rule_matching_profile(
    dev: dict[str, Any] | None,
    rule: dict[str, Any] | None,
    prof: dict[str, Any] | None,
) -> bool:
    if not isinstance(prof, dict) or not prof:
        return False
    d = dev if isinstance(dev, dict) else {}
    r = rule if isinstance(rule, dict) else {}

    p_target = _opt_double(prof.get("target_temp_c"))
    if p_target is not None:
        d_target = _opt_double(d.get("target_temp_c"))
        if d_target is None or abs(d_target - p_target) > 1e-3:
            return False

    p_season = str(prof.get("season_mode") or "").strip().lower()
    if p_season in ("winter", "summer"):
        d_season_raw = str(d.get("season_mode") or "winter").strip().lower()
        d_season = "summer" if d_season_raw in ("summer", "cool") else "winter"
        if d_season != p_season:
            return False

    bool_fields = ("auto_enabled", "predictive_enabled")
    for k in bool_fields:
        if prof.get(k) is not None and bool(r.get(k, True)) != bool(prof[k]):
            return False

    str_fields = ("window_start", "window_end")
    for k in str_fields:
        if prof.get(k) is not None and normalize_hhmm(r.get(k)) != normalize_hhmm(prof.get(k)):
            return False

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
                return False

    int_fields = (
        "min_hold_minutes", "startup_delay_minutes", "max_on_minutes", "max_off_minutes",
        "plateau_check_minutes", "plateau_rest_minutes", "ols_window_minutes",
        "look_ahead_minutes", "min_points", "smooth_points", "max_retry_count",
    )
    for k in int_fields:
        if prof.get(k) is not None:
            try:
                if int(r.get(k) if r.get(k) is not None else -999999) != int(prof[k]):
                    return False
            except (TypeError, ValueError):
                return False

    return True

# BUILD_END: bld-20261213T1050Z-7b2f4e81 | src/storage.py | link ic_regulation_rules.profile_id to ic_room_profiles and add is_rule_matching_profile
