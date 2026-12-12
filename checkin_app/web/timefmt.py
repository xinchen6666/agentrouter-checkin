"""Presentation-only timezone conversion; database timestamps remain UTC."""
from __future__ import annotations

from datetime import UTC, datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


def display_time(value, timezone: str = "UTC") -> str:
    if value is None or value == "":
        return "未计划"
    try:
        if isinstance(value, str):
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if not isinstance(value, datetime):
            return "时间未知"
        # SQLite drops tzinfo; the persistence contract says naive means UTC,
        # never the browser/server's ambient timezone.
        if value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        local = value.astimezone(ZoneInfo(timezone))
    except (ValueError, TypeError, OverflowError, ZoneInfoNotFoundError):
        return "时间未知（时区配置无效）"
    offset = local.strftime("%z")
    offset = offset[:3] + ":" + offset[3:]
    return f"{local:%Y-%m-%d %H:%M:%S} ({timezone}, UTC{offset})"


def display_schedule_time(value, timezone: str = "UTC") -> str:
    """Compact clock for a schedule cell that labels its timezone separately."""
    return display_time(value, timezone).split(" (", 1)[0]
