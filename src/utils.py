# FILE_BUILD: bld-20261215T0715Z-9e4a1b23 | src/utils.py
import math
from datetime import datetime, timezone
from typing import Any


def safe_float(val: Any, fallback: float) -> float:
    if val is None or isinstance(val, bool):
        return fallback
    try:
        num = float(val)
        return num if math.isfinite(num) else fallback
    except (TypeError, ValueError):
        return fallback


def safe_int(val: Any, fallback: int) -> int:
    if val is None or isinstance(val, bool):
        return fallback
    try:
        return int(val)
    except (TypeError, ValueError):
        return fallback


def parse_utc_dt(raw: Any) -> datetime | None:
    if isinstance(raw, datetime):
        return raw.astimezone(timezone.utc) if raw.tzinfo else raw.replace(tzinfo=timezone.utc)
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        s = raw.strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except (ValueError, TypeError):
        return None
# BUILD_END: bld-20261215T0715Z-9e4a1b23 | src/utils.py | extract shared safe_float, safe_int, parse_utc_dt helpers
