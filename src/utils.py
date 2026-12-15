# FILE_BUILD: bld-20261215T1035Z-b5d3f201 | src/utils.py
import math
from datetime import datetime, timezone
from typing import Any

from config import (
    DEFAULT_TARGET_TEMP_C,
    TEMP_MAX_C,
    TEMP_MIN_C,
    TEMP_OFFSET_MAX_C,
    TEMP_OFFSET_MIN_C,
    TEMP_STEP_C,
)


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


def parse_hhmm_tuple(hhmm: Any) -> tuple[int, int] | None:
    s = str(hhmm or "").strip()
    if ":" not in s:
        return None
    parts = s.split(":", 1)
    if len(parts) != 2 or not parts[0].isdigit() or not parts[1].isdigit():
        return None
    hh, mm = int(parts[0]), int(parts[1])
    if 0 <= hh <= 23 and 0 <= mm <= 59:
        return hh, mm
    return None


def normalize_target_temp(val: Any, fallback: float = DEFAULT_TARGET_TEMP_C) -> float:
    num = safe_float(val, float("nan"))
    if not math.isfinite(num):
        return fallback
    clamped = max(TEMP_MIN_C, min(TEMP_MAX_C, num))
    return round(round(clamped / TEMP_STEP_C) * TEMP_STEP_C, 1)


def parse_temp_offset(val: Any, fallback: float = 0.0) -> float:
    num = safe_float(val, float("nan"))
    if not math.isfinite(num):
        return fallback
    return max(TEMP_OFFSET_MIN_C, min(TEMP_OFFSET_MAX_C, round(num, 1)))
# BUILD_END: bld-20261215T1035Z-b5d3f201 | src/utils.py | add shared parse_hhmm_tuple, normalize_target_temp, parse_temp_offset helpers
