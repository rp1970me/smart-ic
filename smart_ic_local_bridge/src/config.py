# FILE_BUILD: bld-20261231T1210Z-7b2e4d9a | smart_ic_local_bridge/src/config.py
import hashlib
import json
import contextlib
import os
import sys
import re
import secrets
from pathlib import Path
from datetime import timedelta, timezone, tzinfo
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

LOCAL_DB_PATH = os.environ.get("LOCAL_DB_PATH", "/data/smart_ic_local.db").strip() or "/data/smart_ic_local.db"


def resolve_or_create_secret_key(db_path: str = LOCAL_DB_PATH) -> str:
    env_key = os.environ.get("SECRET_KEY", "").strip()
    if env_key:
        return env_key
    base_dir = Path("/data") if db_path == ":memory:" else Path(db_path).parent
    if not str(base_dir).strip() or str(base_dir) == ".":
        return ""
    key_file = base_dir / "secret.key"
    try:
        if key_file.is_file():
            existing = key_file.read_text(encoding="utf-8").strip()
            if len(existing) >= 32:
                return existing
        base_dir.mkdir(parents=True, exist_ok=True)
        generated = secrets.token_hex(32)
        key_file.write_text(generated, encoding="utf-8")
        with contextlib.suppress(OSError):
            os.chmod(key_file, 0o600)
        return generated
    except OSError:
        return ""


SECRET_KEY = resolve_or_create_secret_key()
DEBUG_MODE = os.environ.get("DEBUG", "false").lower() in ("true", "1", "yes", "on")
SANDBOX_MODE = os.environ.get("SANDBOX_MODE", "false").strip().lower() in ("true", "1", "yes", "on")
SANDBOX_REQUIRE_AUTH = os.environ.get("SANDBOX_REQUIRE_AUTH", "false").strip().lower() in ("true", "1", "yes", "on")

LOCAL_LOG_DIR = os.environ.get("LOCAL_LOG_DIR", "/data/logs").strip() or "/data/logs"
LOCAL_HTTP_HOST = os.environ.get("LOCAL_HTTP_HOST", "0.0.0.0").strip() or "0.0.0.0"
LOCAL_HTTP_PORT = int(os.environ.get("LOCAL_HTTP_PORT", "8098"))
CRON_INTERVAL_SEC = max(30, int(os.environ.get("CRON_INTERVAL_SEC", "300")))


def _read_ha_public_url() -> str:
    env_val = os.environ.get("HA_PUBLIC_URL", "").strip().rstrip("/")
    if env_val:
        return env_val
    opts_path = Path("/data/options.json")
    if opts_path.is_file():
        try:
            opts = json.loads(opts_path.read_text(encoding="utf-8"))
            if isinstance(opts, dict) and opts.get("ha_public_url"):
                return str(opts["ha_public_url"]).strip().rstrip("/")
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            sys.stderr.write(f"[config] failed to read ha_public_url from options.json: {exc}\n")
    return ""


HA_PUBLIC_URL = _read_ha_public_url()


def _read_instance_name() -> str:
    env_val = os.environ.get("INSTANCE_NAME", "").strip()
    if env_val:
        return env_val
    opts_path = Path("/data/options.json")
    if opts_path.is_file():
        try:
            opts = json.loads(opts_path.read_text(encoding="utf-8"))
            if isinstance(opts, dict) and opts.get("instance_name"):
                return str(opts["instance_name"]).strip()
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            sys.stderr.write(f"[config] failed to read instance_name from options.json: {exc}\n")
    return ""


INSTANCE_NAME = _read_instance_name()

TELEMETRY_TTL_DAYS = int(os.environ.get("TELEMETRY_TTL_DAYS", "7"))
TELEMETRY_MIN_WRITE_SEC = int(os.environ.get("TELEMETRY_MIN_WRITE_SEC", "120"))
TELEMETRY_HEARTBEAT_SEC = int(os.environ.get("TELEMETRY_HEARTBEAT_SEC", "300"))
TELEMETRY_TEMP_DEADBAND_C = float(os.environ.get("TELEMETRY_TEMP_DEADBAND_C", "0.2"))
TELEMETRY_HUM_DEADBAND_PCT = float(os.environ.get("TELEMETRY_HUM_DEADBAND_PCT", "3.0"))

TZ_NAME = os.environ.get("TZ_NAME", "Europe/Podgorica").strip() or "Europe/Podgorica"
SUPPORTED_TIMEZONES = (
    "Europe/Podgorica",
    "Europe/Belgrade",
    "Europe/Moscow",
    "Europe/Berlin",
    "Europe/London",
    "UTC",
)


def resolve_timezone(tz_name: str = "") -> tzinfo:
    name = str(tz_name or TZ_NAME).strip() or "Europe/Podgorica"
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, KeyError, ValueError):
        return timezone(timedelta(hours=int(os.environ.get("TZ_OFFSET_HOURS", "1"))))


TZ = resolve_timezone(TZ_NAME)

TEMP_MIN_C = 16.0
TEMP_MAX_C = 30.0
TEMP_STEP_C = 0.5
DEFAULT_TARGET_TEMP_C = 24.0
TEMP_OFFSET_MIN_C = -10.0
TEMP_OFFSET_MAX_C = 10.0
HYSTERESIS_MIN_C = 0.1
HYSTERESIS_MAX_C = 5.0


def _assets_fingerprint() -> str:
    assets_dir = Path(__file__).resolve().parent / "assets"
    h = hashlib.sha256()
    any_file = False
    for name in ("app.js", "app.css"):
        fp = assets_dir / name
        if fp.is_file():
            try:
                h.update(fp.read_bytes())
                any_file = True
            except OSError as exc:
                sys.stderr.write(f"[config] failed to hash asset {fp}: {exc}\n")
    return f"h-{h.hexdigest()[:8]}" if any_file else "h-0"


def _read_addon_version() -> str:
    env_ver = os.environ.get("ADDON_VERSION", "").strip()
    if env_ver:
        return env_ver
    candidates = (
        Path(__file__).resolve().parent.parent / "config.yaml",
        Path("/app/config.yaml"),
        Path(__file__).resolve().parent / "config.yaml",
    )
    for cfg_path in candidates:
        try:
            txt = cfg_path.read_text(encoding="utf-8")
            m = re.search(r'(?m)^version:\s*["\']?([^"\'\s]+)["\']?', txt)
            if m:
                return m.group(1).strip()
        except OSError:
            continue
    return _assets_fingerprint()


ADDON_VERSION = _read_addon_version()

SETTINGS_COOKIE_NAME = "smart_ic_local_auth"
SETTINGS_TOKEN_TTL_SEC = 31536000
# BUILD_END: bld-20261231T1210Z-7b2e4d9a | smart_ic_local_bridge/src/config.py | replace silent except pass with stderr logging and contextlib.suppress
