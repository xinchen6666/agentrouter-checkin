"""Account-day statistics and presentation-only IANA timezone regressions."""
from datetime import UTC, datetime, timedelta

import pytest
from sqlmodel import Session, select

from checkin_app.core.services import AccountService, CheckinService, SiteService
from checkin_app.infra.db import create_db_engine, init_db
from checkin_app.infra.models import RunLogModel, SiteModel
from checkin_app.infra.secrets import SecretBox
from checkin_app.web.timefmt import display_time


@pytest.mark.parametrize("timestamp,zone,expected", [
    (datetime(2026, 12, 1, 17), "Asia/Shanghai", "2026-12-02 01:00:00 (Asia/Shanghai, UTC+08:00)"),
    ("2026-12-01T17:00:00Z", "Asia/Tokyo", "2026-12-02 02:00:00 (Asia/Tokyo, UTC+09:00)"),
    (datetime(2026, 7, 1, 12, tzinfo=UTC), "America/New_York", "2026-07-01 08:00:00 (America/New_York, UTC-04:00)"),
    (datetime(2026, 12, 1, 12, tzinfo=UTC), "America/New_York", "2026-12-01 07:00:00 (America/New_York, UTC-05:00)"),
    ("2026-01-01T00:00:00+08:00", "UTC", "2025-12-31 16:00:00 (UTC, UTC+00:00)"),
])
def test_utc_storage_is_localized_with_clear_zone(timestamp, zone, expected):
    assert display_time(timestamp, zone) == expected


def test_unknown_and_invalid_timestamps_are_not_fake_local_times():
    assert display_time(None, "UTC") == "未计划"
    assert display_time("nonsense", "UTC").startswith("时间未知")
    assert display_time(datetime.now(UTC), "bad/zone").startswith("时间未知")


def test_stats_snapshot_invalidates_on_writes_midnight_and_expiry(tmp_path, monkeypatch):
    import sqlite3
    from unittest.mock import Mock
    from checkin_app.core import queries

    path = tmp_path / "snapshot.db"
    engine = init_db(create_db_engine(path))
    factory = lambda: Session(engine, expire_on_commit=False)
    now = datetime(2026, 12, 1, 15, 59, 59, tzinfo=UTC)
    accounts = AccountService(factory, SecretBox(tmp_path / "snapshot.key"), clock=lambda: now)
    service = CheckinService(factory, object(), clock=lambda: now)
    aggregate = Mock(wraps=queries.aggregate_stats)
    monkeypatch.setattr(queries, "aggregate_stats", aggregate)
    elapsed = 0
    monkeypatch.setattr(queries, "monotonic", lambda: elapsed)
    try:
        first = service.get_stats()
        first["sites"]["agentrouter"]["run_counts"]["success"] = 999
        assert service.get_stats()["sites"]["agentrouter"]["run_counts"]["success"] == 0
        assert aggregate.call_count == 1
        identifier = accounts.create_account(name="one", site_key="agentrouter", credentials={"auth_type": "session"})["id"]
        assert service.get_stats()["total_accounts"] == 1
        with factory() as session:
            session.add(RunLogModel(account_id=identifier, site_key="agentrouter", status="success",
                                    reward=5, business_date="2026-12-01", started_at=now))
            session.commit()
        assert service.get_stats()["reward"] == 5
        # A separate maintenance process corrects a row without changing its id.
        external = sqlite3.connect(path)
        try:
            external.execute("UPDATE run_logs SET reward=12")
            external.commit()
        finally:
            external.close()
        assert service.get_stats()["reward"] == 12
        now += timedelta(seconds=2)
        midnight = service.get_stats()
        assert midnight["reward"] == 0 and midnight["total_reward"] == 12
        assert [p["reward"] for p in midnight["reward_trend"][-2:]] == [12, 0]
        assert midnight["reward_trend"][-1]["date"] == "2026-12-02"
        assert midnight["sites"]["agentrouter"]["date"] == "2026-12-02"
        assert aggregate.call_count == 5
        elapsed += queries._STATS_TTL_SECONDS
        assert service.get_stats() == midnight and aggregate.call_count == 6
        accounts.delete_account(identifier)
        assert service.get_stats()["total_reward"] == 0
    finally:
        engine.dispose()


def test_account_latest_today_status_distinct_from_attempt_counts_and_money(tmp_path):
    engine = init_db(create_db_engine(tmp_path / "stats.db"))
    factory = lambda: Session(engine, expire_on_commit=False)
    box = SecretBox(tmp_path / "stats.key")
    now = datetime(2026, 12, 1, 17, 30, tzinfo=UTC)  # Shanghai Dec 2, UTC Dec 1
    accounts = AccountService(factory, box, clock=lambda: now)
    checkins = CheckinService(factory, object(), clock=lambda: now)
    try:
        first = accounts.create_account(name="one", site_key="agentrouter", credentials={"auth_type":"session"})["id"]
        second = accounts.create_account(name="two", site_key="agentrouter", credentials={"auth_type":"session"})["id"]
        third = accounts.create_account(name="not run", site_key="agentrouter", credentials={"auth_type":"session"})["id"]
        other = accounts.create_account(name="UTC", site_key="anyrouter", credentials={"auth_type":"session"})["id"]
        with factory() as session:
            utc_site = session.exec(select(SiteModel).where(SiteModel.key == "anyrouter")).one()
            utc_site.timezone = "UTC"
            session.add(utc_site)
            session.commit()
        with factory() as session:
            rows = [
                RunLogModel(account_id=first, site_key="agentrouter", status="failed", message="precheck failed", business_date="2026-12-02", started_at=now, finished_at=now),
                RunLogModel(account_id=first, site_key="agentrouter", status="success", message="confirmed", reward=25, business_date="2026-12-02", started_at=now+timedelta(seconds=1), finished_at=now+timedelta(seconds=1)),
                RunLogModel(account_id=first, site_key="agentrouter", status="already", message="same-day repeat", reward=0, business_date="2026-12-02", started_at=now+timedelta(seconds=2), finished_at=now+timedelta(seconds=2)),
                RunLogModel(account_id=second, site_key="agentrouter", status="success", message="reward then uncertainty", reward=10, business_date="2026-12-02", started_at=now+timedelta(seconds=1)),
                RunLogModel(account_id=second, site_key="agentrouter", status="unverified", message="latest uncertainty", business_date="2026-12-02", started_at=now+timedelta(seconds=3)),
                # Persisted after midnight but explicitly belongs to yesterday.
                RunLogModel(account_id=third, site_key="agentrouter", status="success", message="yesterday", reward=7, business_date="2026-12-01", started_at=now, finished_at=now),
                RunLogModel(account_id=other, site_key="anyrouter", status="failed", message="UTC current day", business_date="2026-12-01", started_at=now),
            ]
            session.add_all(rows)
            session.commit()
        stats = checkins.get_stats()
        assert stats["status_basis"] == "latest_account_state"
        assert stats["success"] == 1 and stats["failed"] == 1 and stats["unverified"] == 1
        assert stats["not_run"] == 1 and stats["total_accounts"] == 4
        assert stats["run_count"] == 6 and stats["run_counts"]["success"] == 2
        assert stats["reward"] == 35 and stats["total_reward"] == 42
        assert (stats["reward_known"], stats["reward_unknown"]) == (2, 1)
        assert (stats["total_reward_known"], stats["total_reward_unknown"]) == (3, 1)
        assert (stats["sites"]["agentrouter"]["reward_known"], stats["sites"]["agentrouter"]["reward_unknown"]) == (2, 0)
        assert stats["sites"]["agentrouter"]["date"] == "2026-12-02"
        assert stats["sites"]["anyrouter"]["date"] == "2026-12-01"
        today, yesterday = stats["reward_trend"][-1], stats["reward_trend"][-2]
        assert today == {"days_ago": 0, "date": None, "reward": 35, "reward_known": 2, "reward_unknown": 1}
        assert yesterday["reward"] == 7 and yesterday["days_ago"] == 1
        for status, identifier in (("success", first), ("unverified", second), ("not_run", third), ("failed", other)):
            assert [a["id"] for a in accounts.list_accounts(today=status)] == [identifier]
        assert not accounts.list_accounts(site_key="agentrouter", today="failed")
    finally:
        engine.dispose()


def test_legacy_unknown_business_day_uses_provider_not_queue_start_and_history_zone(tmp_path):
    engine = init_db(create_db_engine(tmp_path / "history.db"))
    factory = lambda: Session(engine, expire_on_commit=False)
    box = SecretBox(tmp_path / "key")
    now = datetime(2026, 12, 1, 16, 1, tzinfo=UTC)
    accounts = AccountService(factory, box, clock=lambda: now)
    checkins = CheckinService(factory, object(), clock=lambda: now)
    try:
        identifier = accounts.create_account(name="account", site_key="agentrouter", credentials={"auth_type":"session"})["id"]
        with factory() as session:
            session.add(RunLogModel(account_id=identifier, site_key="agentrouter", status="unverified", message="unknown", business_date=None,
                                    started_at=now-timedelta(minutes=2), provider_started_at=now, finished_at=now))
            session.commit()
        assert checkins.get_stats()["unverified"] == 1
        assert checkins.get_stats()["reward_unknown"] == 1
        assert [a["id"] for a in accounts.list_accounts(today="unverified")] == [identifier]
        history = checkins.get_run_history(identifier)
        assert history[0]["timezone"] == "Asia/Shanghai"
        assert history[0]["reward_known"] is False
        accounts.update_account(identifier, site_key="anyrouter", credentials={"auth_type":"session"})
        with factory() as session:
            site = session.exec(select(SiteModel).where(SiteModel.key == "anyrouter")).one()
            site.timezone = "UTC"
            session.add(site)
            session.commit()
        assert accounts.get_account(identifier)["timezone"] == "UTC"
        assert not accounts.list_accounts(today="unverified")
        assert [a["id"] for a in accounts.list_accounts(today="not_run")] == [identifier]
        assert accounts.get_account(identifier)["latest_run"]["timezone"] == "Asia/Shanghai"
        assert checkins.get_run_history(identifier)[0]["timezone"] == "Asia/Shanghai"
    finally:
        engine.dispose()


@pytest.mark.parametrize("zone,now,queue,provider,day", [
    ("Asia/Shanghai", datetime(2026, 12, 1, 16, 5), datetime(2026, 12, 1, 15, 55), datetime(2026, 12, 1, 16, 1), "2026-12-02"),
    ("America/New_York", datetime(2026, 7, 2, 4, 5), datetime(2026, 7, 2, 3, 55), datetime(2026, 7, 2, 4, 1), "2026-07-02"),
    ("America/New_York", datetime(2026, 12, 2, 5, 5), datetime(2026, 12, 2, 4, 55), datetime(2026, 12, 2, 5, 1), "2026-12-02"),
])
def test_reward_day_fallback_uses_provider_then_start_with_site_timezone(tmp_path, zone, now, queue, provider, day):
    now, queue, provider = (value.replace(tzinfo=UTC) for value in (now, queue, provider))
    engine = init_db(create_db_engine(tmp_path / "reward-days.db"))
    factory = lambda: Session(engine, expire_on_commit=False)
    box = SecretBox(tmp_path / "reward-days.key")
    accounts = AccountService(factory, box, clock=lambda: now)
    checkins = CheckinService(factory, object(), clock=lambda: now)
    try:
        identifier = accounts.create_account(name="local day", site_key="agentrouter", credentials={"auth_type": "session"})["id"]
        with factory() as session:
            site = session.exec(select(SiteModel).where(SiteModel.key == "agentrouter")).one()
            site.timezone = zone
            session.add(site)
            session.add_all([
                # No provider start: the queue start belongs to the previous day.
                RunLogModel(account_id=identifier, site_key="agentrouter", status="already", reward=0,
                            evidence={"reward_confirmed": None}, started_at=queue),
                # Queued on the previous day, but provider starts on today's date.
                RunLogModel(account_id=identifier, site_key="agentrouter", status="already", reward=0,
                            evidence={"reward_confirmed": None}, started_at=queue, provider_started_at=provider),
                # No provider timestamp: start alone can resolve the same local day.
                RunLogModel(account_id=identifier, site_key="agentrouter", status="already", reward=8,
                            evidence={"reward_confirmed": 8}, started_at=provider + timedelta(seconds=1)),
                # An explicit business date takes priority even when execution is today.
                RunLogModel(account_id=identifier, site_key="agentrouter", status="already", reward=2,
                            evidence={"reward_confirmed": 2}, business_date="2026-01-01", started_at=provider),
            ])
            session.commit()
        stats = checkins.get_stats()
        item = stats["sites"]["agentrouter"]
        assert item["date"] == day and item["run_count"] == 2
        assert (item["reward"], item["reward_known"], item["reward_unknown"]) == (8, 1, 0)
        assert (item["total_reward"], item["total_reward_known"], item["total_reward_unknown"]) == (10, 2, 1)
        assert (stats["reward"], stats["reward_known"], stats["reward_unknown"]) == (8, 1, 0)
        assert (stats["total_reward"], stats["total_reward_known"], stats["total_reward_unknown"]) == (10, 2, 1)
    finally:
        engine.dispose()
