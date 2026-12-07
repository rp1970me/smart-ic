# FILE_BUILD: bld-20261207T1248Z-5e2a7c91 | src/config.py
import os
from datetime import timedelta, timezone
from pathlib import Path

SECRET_KEY = os.environ.get(
    "SECRET_KEY",
    "SmartIcSecretKey_DefaultFallbackKey_ChangeInProduction",
)
DEBUG_MODE = os.environ.get("DEBUG", "false").lower() in ("true", "1", "yes", "on")

OAUTH_LOGIN = os.environ.get("OAUTH_LOGIN", "").strip()
OAUTH_PASSWORD = os.environ.get("OAUTH_PASSWORD", "")
DEFAULT_USER_ID = os.environ.get("DEFAULT_USER_ID", "").strip()

TUYA_API_BASE = os.environ.get("TUYA_API_BASE", "https://openapi.tuyaeu.com").rstrip("/")
TUYA_CLIENT_ID = os.environ.get("TUYA_CLIENT_ID", "").strip()
TUYA_SECRET = os.environ.get("TUYA_SECRET", "")

S3_MOUNT_DIR = Path(os.environ.get("S3_MOUNT_DIR", "/function/storage/s3"))
LOGS_DIR = S3_MOUNT_DIR / "logs" / "smart-ic"

YDB_ENDPOINT = os.environ.get("YDB_ENDPOINT", "").strip()
YDB_DATABASE = os.environ.get("YDB_DATABASE", "").strip()
TELEMETRY_TTL_DAYS = int(os.environ.get("TELEMETRY_TTL_DAYS", "30"))

TZ = timezone(timedelta(hours=int(os.environ.get("TZ_OFFSET_HOURS", "3"))))
# BUILD_END: bld-20261207T1248Z-5e2a7c91 | src/config.py | initial smart-ic config with base_secrets env defaults
