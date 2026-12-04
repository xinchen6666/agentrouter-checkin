"""Small deterministic SQLite helpers for legacy dates and reward evidence.

These operate on narrow columns inside queries, never credentials/HTTP traces.
SQLite's built-in date modifiers cannot express historical IANA/DST offsets.
"""
from __future__ import annotations

import json
import math
from datetime import UTC, datetime
from functools import lru_cache
from zoneinfo import ZoneInfo


_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_INT64_MIN = -(1 << 63)
_INT64_MAX = (1 << 63) - 1


@lru_cache(maxsize=128)
def _zone(name: str) -> ZoneInfo:
    return ZoneInfo(name)


def _parse_utc(timestamp: object) -> datetime | None:
    if not isinstance(timestamp, str):
        return None
    text = timestamp.strip()
    if not text or len(text) > 128:
        return None
    value = datetime.fromisoformat(text.replace("Z", "+00:00").replace("z", "+00:00"))
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def local_business_day(timestamp: object, timezone: object) -> str | None:
    try:
        value = _parse_utc(timestamp)
        if value is None:
            return None
        if timezone is None or timezone == "":
            zone = _zone("UTC")
        elif isinstance(timezone, str) and len(timezone) <= 128:
            zone = _zone(timezone)
        else:
            return None
        return value.astimezone(zone).date().isoformat()
    except (TypeError, ValueError, KeyError, OverflowError, OSError, AttributeError):
        return None


def utc_microseconds(timestamp: object) -> int | None:
    """Normalize mixed ISO/space/offset timestamp strings to exact UTC integer microseconds."""
    try:
        value = _parse_utc(timestamp)
        if value is None:
            return None
        delta = value - _EPOCH
        micros = (delta.days * 86_400 + delta.seconds) * 1_000_000 + delta.microseconds
        if not _INT64_MIN <= micros <= _INT64_MAX:
            return None
        return micros
    except (TypeError, ValueError, OverflowError, OSError, AttributeError):
        return None


def reward_is_known(evidence, reward, status) -> int:
    """Match the public run summary, including explicit zero and legacy money."""
    if evidence is None:
        value: dict = {}
    else:
        try:
            parsed = json.loads(evidence) if isinstance(evidence, (str, bytes)) else evidence
        except (TypeError, ValueError, RecursionError):
            # A corrupt or deeply nested JSON row cannot supply proof, even with a positive reward.
            return 0
        if not isinstance(parsed, dict):
            return 0
        value = parsed
    confirmed = value.get("reward_confirmed")
    try:
        known = type(confirmed) in (int, float) and math.isfinite(confirmed) and confirmed >= 0
        legacy = ("reward_confirmed" not in value and type(reward) in (int, float)
                  and math.isfinite(reward) and reward > 0)
    except (TypeError, ValueError, OverflowError):
        known = legacy = False
    return int(status in {"success", "already"} and (known or legacy))


def register_query_functions(connection) -> None:
    raw = connection
    while not hasattr(raw, "create_function"):
        nxt = (getattr(raw, "driver_connection", None)
               or getattr(raw, "connection", None)
               or getattr(raw, "dbapi_connection", None))
        if nxt is None or nxt is raw:
            raise TypeError("SQLite connection with create_function is required")
        raw = nxt
    raw.create_function("checkin_business_day", 2, local_business_day, deterministic=True)
    raw.create_function("checkin_reward_known", 3, reward_is_known, deterministic=True)
    raw.create_function("checkin_utc_epoch", 1, utc_microseconds, deterministic=True)
