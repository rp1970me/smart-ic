# FILE_BUILD: bld-20261215T1135Z-8b5f2d01 | src/config.py
import os
from datetime import timedelta, timezone, tzinfo
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

SECRET_KEY = os.environ.get("SECRET_KEY", "").strip()
DEBUG_MODE = os.environ.get("DEBUG", "false").lower() in ("true", "1", "yes", "on")

OAUTH_LOGIN = os.environ.get("OAUTH_LOGIN", "").strip()
OAUTH_PASSWORD = os.environ.get("OAUTH_PASSWORD", "")
DEFAULT_USER_ID = os.environ.get("DEFAULT_USER_ID", "").strip()

TUYA_API_BASE = os.environ.get("TUYA_API_BASE", "https://openapi.tuyaeu.com").rstrip("/")
TUYA_CLIENT_ID = os.environ.get("TUYA_CLIENT_ID", "").strip()
TUYA_SECRET = os.environ.get("TUYA_SECRET", "")
TUYA_IR_HUB_CATEGORY = os.environ.get("TUYA_IR_HUB_CATEGORY", "wnykq").strip() or "wnykq"
SECRET_SCOPE = "smart-ic"

S3_MOUNT_DIR = Path(os.environ.get("S3_MOUNT_DIR", "/function/storage/s3"))
LOGS_DIR = S3_MOUNT_DIR / "logs" / "smart-ic"

YDB_ENDPOINT = os.environ.get("YDB_ENDPOINT", "").strip()
YDB_DATABASE = os.environ.get("YDB_DATABASE", "").strip()
TELEMETRY_TTL_DAYS = int(os.environ.get("TELEMETRY_TTL_DAYS", "7"))
TELEMETRY_MIN_WRITE_SEC = int(os.environ.get("TELEMETRY_MIN_WRITE_SEC", "120"))
TELEMETRY_HEARTBEAT_SEC = int(os.environ.get("TELEMETRY_HEARTBEAT_SEC", "300"))
TELEMETRY_TEMP_DEADBAND_C = float(os.environ.get("TELEMETRY_TEMP_DEADBAND_C", "0.2"))
TELEMETRY_HUM_DEADBAND_PCT = float(os.environ.get("TELEMETRY_HUM_DEADBAND_PCT", "3.0"))
SENSOR_MAX_AGE_SEC = int(os.environ.get("SENSOR_MAX_AGE_SEC", "1200"))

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

SETTINGS_COOKIE_NAME = "smart_ic_settings_auth"
SETTINGS_TOKEN_TTL_SEC = 31536000


def _parse_csv_tuple(env_name: str, default: tuple[str, ...]) -> tuple[str, ...]:
    raw = os.environ.get(env_name, "").strip()
    if not raw:
        return default
    items = tuple(p.strip().lower() for p in raw.split(",") if p.strip())
    return items or default


TUYA_AC_REMOTE_CATEGORIES = _parse_csv_tuple("TUYA_AC_REMOTE_CATEGORIES", ("infrared_ac",))
TUYA_AC_REMOTE_CATEGORY_IDS = _parse_csv_tuple("TUYA_AC_REMOTE_CATEGORY_IDS", ("5",))
TUYA_AC_REMOTE_KEYWORDS = _parse_csv_tuple("TUYA_AC_REMOTE_KEYWORDS", ("air", "ac", "кондиц"))
# BUILD_END: bld-20261215T1135Z-8b5f2d01 | src/config.py | narrow ZoneInfo exceptions in resolve_timezone
