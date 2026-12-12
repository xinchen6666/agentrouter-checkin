"""Opt-in daily notification snapshots. No runner, secrets or HTTP calls."""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert

from checkin_app.core.errors import SafeUserError
from checkin_app.core.queries import daily_snapshot
from checkin_app.infra.db import begin_immediate
from checkin_app.infra.models import DailyDigestModel, NotifyChannelModel

REPORT_ZONE = ZoneInfo("Asia/Shanghai")
DEFAULT_TIME = "21:00"
_TIME = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]")


def digest_config(previous: dict, values: dict, now: datetime, *, reactivate: bool) -> dict:
    """Omitted fields preserve older clients' choices. A blank channel is off."""
    mode = values.get("daily_mode", previous.get("daily_mode", "off"))
    at = values.get("daily_time", previous.get("daily_time", DEFAULT_TIME))
    if mode not in ("off", "extra", "only") or not isinstance(at, str) or not _TIME.fullmatch(at):
        raise SafeUserError("invalid_daily_digest", "Invalid daily report mode or time")
    if mode == "off":
        return {}
    local = now.astimezone(REPORT_ZONE)
    first = previous.get("daily_from")
    if reactivate or not first or at != previous.get("daily_time"):
        # Enabling after the selected minute is not an implicit 'send now'.
        first = (local.date() + timedelta(days=int(local.strftime("%H:%M") > at))).isoformat()
    # An opaque version detects even a secret-only edit or SQLite ID reuse
    # during a snapshot, without loading any credential into the report job.
    return {"daily_mode": mode, "daily_time": at, "daily_from": first, "daily_revision": uuid4().hex}


def enabled(config: dict) -> bool:
    if config.get("daily_mode") not in ("extra", "only"):
        return False
    at, first = config.get("daily_time"), config.get("daily_from")
    try:
        return (isinstance(at, str) and bool(_TIME.fullmatch(at)) and isinstance(first, str)
                and date.fromisoformat(first).isoformat() == first and bool(config.get("daily_revision")))
    except ValueError:
        return False


def due(config: dict, local: datetime) -> bool:
    return (enabled(config) and config["daily_from"] <= local.date().isoformat()
            and config["daily_time"] <= local.strftime("%H:%M"))


def missing_targets(session, configs: dict[int, dict], now: datetime) -> dict[int, str]:
    """Skip all reads of the report ledger until a configured time arrives."""
    local = now.astimezone(REPORT_ZONE)
    wanted = {cid: config["daily_revision"] for cid, config in configs.items() if due(config, local)}
    if wanted:
        reserved = select(DailyDigestModel.channel_id).where(DailyDigestModel.report_day == local.date().isoformat())
        for cid in session.scalars(reserved):
            wanted.pop(cid, None)
    return wanted


def enqueue(factory, now: datetime, targets: dict[int, str]) -> None:
    """Compute once outside the write lock. Recheck consent before reserving.

    An interrupted read leaves nothing behind; once committed, retries always
    use the same snapshot. The unique key is authoritative across restarts.
    """
    local = now.astimezone(REPORT_ZONE)
    day = local.date().isoformat()
    with factory() as session:
        session.connection().exec_driver_sql("BEGIN")
        payload = {"trigger": "digest", "as_of": now.isoformat(), **daily_snapshot(session, now)}
    with factory() as session:
        begin_immediate(session)
        current = select(NotifyChannelModel.id, NotifyChannelModel.config).where(NotifyChannelModel.enabled.is_(True))
        rows = [{"channel_id": cid, "report_day": day, "payload": payload, "created_at": now}
                for cid, config in session.execute(current)
                if due(config, local) and targets.get(cid) == config["daily_revision"]]
        if rows:
            stmt = insert(DailyDigestModel.__table__).on_conflict_do_nothing(index_elements=["report_day", "channel_id"])
            session.execute(stmt, rows)
        session.commit()
