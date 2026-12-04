"""Daily schedule form translation and presentation, without scheduling work.

The scheduler still receives the original five-field cron and jitter seconds.
Times in this module are wall-clock values in the account's site timezone.
"""
from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

_DAILY_TIME = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]\Z")
_UNSIGNED_INT = re.compile(r"[0-9]+\Z")


def _bounded_integer(value: Any, maximum: int) -> int:
    """Accept HTML decimal integers, never bools, floats or numeric expressions."""
    if isinstance(value, bool):
        raise ValueError("Invalid schedule delay")
    if isinstance(value, int):
        result = value
    elif isinstance(value, str) and len(value) <= 5 and _UNSIGNED_INT.fullmatch(value):
        result = int(value)
    else:
        raise ValueError("Invalid schedule delay")
    if not 0 <= result <= maximum:
        raise ValueError("Invalid schedule delay")
    return result


class ScheduleInput(BaseModel):
    """Translate the chosen UI mode before ordinary cron/seconds validation.

    UI-only fields never belong to a service payload. The unselected mode is
    discarded before validation, so disabled/blank controls cannot block saving.
    None is the legacy contract: create defaults and required edit fields remain
    owned by their existing models.
    """

    model_config = ConfigDict(hide_input_in_errors=True)
    schedule_mode: Literal["daily", "custom"] | None = Field(default=None, exclude=True)
    daily_time: str = Field(default="", exclude=True)
    jitter_minutes: int | None = Field(default=None, exclude=True)
    jitter_extra_seconds: int | None = Field(default=None, exclude=True)

    @model_validator(mode="before")
    @classmethod
    def translate_schedule(cls, value: Any) -> Any:
        if not isinstance(value, Mapping):
            return value
        data = dict(value)
        if data.get("schedule_mode") == "daily":
            daily_time = data.get("daily_time")
            if not isinstance(daily_time, str) or not _DAILY_TIME.fullmatch(daily_time):
                raise ValueError("Invalid daily schedule time")
            minutes = _bounded_integer(data.get("jitter_minutes"), 1440)
            seconds = _bounded_integer(data.get("jitter_extra_seconds", 0), 59)
            total = minutes * 60 + seconds
            if total > 86400:
                raise ValueError("Invalid schedule delay")
            hour, minute = map(int, daily_time.split(":"))
            data.update(cron_expr=f"{minute} {hour} * * *", jitter_seconds=total,
                        jitter_minutes=minutes, jitter_extra_seconds=seconds)
        else:
            for key in ("daily_time", "jitter_minutes", "jitter_extra_seconds"):
                data.pop(key, None)
        return data


def schedule_view(account: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Describe a saved schedule without altering custom expressions or seconds.

    The optional daily window is a wall-clock reference for jitter only, not an
    execution guarantee: peak avoidance, DST and queued work remain scheduler
    concerns. The UI should show the site's timezone next to these labels.
    """
    account = account or {}
    expression = account.get("cron_expr", "0 1 * * *")
    delay = account.get("jitter_seconds", 1800)
    if not isinstance(expression, str):
        expression = ""
    if type(delay) is not int or not 0 <= delay <= 86400:
        delay = 0
    minutes, seconds = divmod(delay, 60)
    fields = expression.split()
    daily = (len(fields) == 5 and fields[2:] == ["*", "*", "*"]
             and all(_UNSIGNED_INT.fullmatch(field) for field in fields[:2])
             and all(len(field) <= 2 for field in fields[:2])
             and int(fields[0]) < 60 and int(fields[1]) < 24)
    daily_time = f"{int(fields[1]):02}:{int(fields[0]):02}" if daily else "01:00"
    if delay == 0:
        delay_label = "无随机延迟"
    elif seconds == 0:
        delay_label = f"随机延迟 0–{minutes} 分钟"
    elif minutes == 0:
        delay_label = f"随机延迟 0–{seconds} 秒"
    else:
        delay_label = f"随机延迟 0–{minutes} 分钟 {seconds} 秒"
    window = None
    if daily:
        if delay == 0:
            window = f"每天 {daily_time}"
        else:
            start = int(fields[1]) * 3600 + int(fields[0]) * 60
            days, end = divmod(start + delay, 86400)
            end_hour, remainder = divmod(end, 3600)
            end_minute, end_second = divmod(remainder, 60)
            end_time = f"{end_hour:02}:{end_minute:02}" + (f":{end_second:02}" if end_second else "")
            window = f"每天 {daily_time}–{'次日 ' if days else ''}{end_time}（随机窗口参考）"
    return {"mode": "daily" if daily else "custom", "daily_time": daily_time,
            "cron_expr": expression, "jitter_seconds": delay, "jitter_minutes": minutes,
            "jitter_extra_seconds": seconds, "label": f"每天 {daily_time}" if daily else "自定义计划",
            "delay_label": delay_label, "window_label": window}
