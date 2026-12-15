# FILE_BUILD: bld-20261215T0715Z-9e4a1b23 | src/config.py
import os
from datetime import timedelta, timezone, tzinfo
from pathlib import Path
from zoneinfo import ZoneInfo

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
    except Exception:
        return timezone(timedelta(hours=int(os.environ.get("TZ_OFFSET_HOURS", "1"))))


TZ = resolve_timezone(TZ_NAME)
# BUILD_END: bld-20261215T0715Z-9e4a1b23 | src/config.py | remove predictable SECRET_KEY fallback and extract TUYA_IR_HUB_CATEGORY, SECRET_SCOPE
