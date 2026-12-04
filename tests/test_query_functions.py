"""Offline regressions for SQLite query UDFs and raw/pooled engine registration."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime

import pytest
from sqlalchemy import event, text
from sqlalchemy.pool import QueuePool, StaticPool
from sqlmodel import Session, create_engine

from checkin_app.core.queries import aggregate_stats
from checkin_app.core.services import AccountService
from checkin_app.infra.db import (
    _on_checkout_register_udfs,
    _on_connect_register_udfs,
    ensure_query_functions,
    init_db,
)
from checkin_app.infra.query_functions import (
    local_business_day,
    register_query_functions,
    reward_is_known,
    utc_microseconds,
)
from checkin_app.infra.secrets import SecretBox


def test_raw_sqlmodel_engine_after_init_db_registers_udfs_for_existing_and_new_pooled_connections(tmp_path):
    db_path = tmp_path / "raw-pooled.db"
    raw_engine = create_engine(
        f"sqlite:///{db_path}",
        connect_args={"check_same_thread": False},
        poolclass=QueuePool,
        pool_size=3,
        max_overflow=0,
    )
    try:
        # Pre-warm two connections in the pool BEFORE init_db is called.
        c1 = raw_engine.connect()
        c2 = raw_engine.connect()
        c1.execute(text("SELECT 1"))
        c2.execute(text("SELECT 1"))
        c1.close()
        c2.close()

        # Idempotent registration across repeated init_db calls.
        init_db(raw_engine)
        init_db(raw_engine)
        assert event.contains(raw_engine, "connect", _on_connect_register_udfs)
        assert event.contains(raw_engine, "checkout", _on_checkout_register_udfs)

        # Check out all 3 slots simultaneously: 2 pre-existing pooled + 1 brand-new connection.
        held = [raw_engine.connect() for _ in range(3)]
        try:
            for conn in held:
                row = conn.execute(
                    text(
                        "SELECT checkin_business_day('2026-11-29 00:30:00', 'Asia/Shanghai'), "
                        "checkin_reward_known('{\"reward_confirmed\": 0}', 0, 'success'), "
                        "checkin_utc_epoch('1970-01-01T00:00:00Z')"
                    )
                ).one()
                assert row == ("2026-11-29", 1, 0)
        finally:
            for conn in held:
                conn.close()

        # Higher-level query and service entry points work on the raw engine.
        box = SecretBox(tmp_path / "secret.key")
        accounts = AccountService(lambda: Session(raw_engine, expire_on_commit=False), box)
        accounts.create_account(
            name="raw-test",
            site_key="agentrouter",
            credentials={"auth_type": "session", "cookies": {"session": "s"}},
        )
        assert len(accounts.list_accounts()) == 1
        with Session(raw_engine) as session:
            stats = aggregate_stats(session, datetime(2026, 11, 29, 4, 0, tzinfo=UTC))
            assert stats["total_accounts"] == 1
    finally:
        raw_engine.dispose()


def test_raw_static_pool_memory_engine_prewarmed_before_init_db():
    raw_engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    try:
        # Open and return the single static connection before init_db.
        with raw_engine.connect() as conn:
            conn.execute(text("SELECT 1"))

        init_db(raw_engine)
        with Session(raw_engine) as session:
            value = session.execute(text("SELECT checkin_utc_epoch('1970-01-01 00:00:01')")).scalar_one()
            assert value == 1_000_000
            stats = aggregate_stats(session, datetime(2026, 11, 29, 4, 0, tzinfo=UTC))
            assert stats["status_basis"] == "latest_account_state"
    finally:
        raw_engine.dispose()


def test_local_business_day_formats_dst_and_bad_inputs():
    # America/New_York spring-forward (2026-03-08) and fall-back (2026-11-01)
    assert local_business_day("2026-03-08 04:30:00", "America/New_York") == "2026-03-07"
    assert local_business_day("2026-03-08 05:30:00", "America/New_York") == "2026-03-08"
    assert local_business_day("2026-11-01 03:30:00", "America/New_York") == "2026-10-31"
    assert local_business_day("2026-11-01 04:30:00", "America/New_York") == "2026-11-01"
    # Mixed ISO / lowercase z / offset / empty timezone fallback to UTC
    assert local_business_day("2026-11-28T16:30:00z", "Asia/Shanghai") == "2026-11-29"
    assert local_business_day("2026-11-29T00:30:00+08:00", None) == "2026-11-28"
    assert local_business_day("2026-11-29T00:30:00+08:00", "") == "2026-11-28"

    # Bad timestamps or timezones always return None without raising
    for bad_ts in (None, "", "   ", 1764388800, 12.34, True, b"2026-11-29", "not-a-date", "2026-13-99", "x" * 300):
        assert local_business_day(bad_ts, "Asia/Shanghai") is None
    for bad_tz in (123, True, "Invalid/Timezone", "A" * 500):
        assert local_business_day("2026-11-29 04:00:00", bad_tz) is None


def test_utc_microseconds_precision_equivalence_and_sqlite_sorting():
    equivalent = (
        "2026-11-29 10:00:00",
        "2026-11-29 10:00:00.000000",
        "2026-11-29T10:00:00+00:00",
        "2026-11-29T10:00:00Z",
        "2026-11-29T10:00:00z",
        "2026-11-29T18:00:00+08:00",
        "2026-11-29T05:00:00-05:00",
    )
    values = {utc_microseconds(item) for item in equivalent}
    assert len(values) == 1
    assert isinstance(next(iter(values)), int)

    # Exact 1-microsecond integer precision (no float rounding drift)
    t1 = utc_microseconds("2026-11-29 10:00:00.123456")
    t2 = utc_microseconds("2026-11-29 10:00:00.123457")
    assert t2 - t1 == 1

    # Pre-epoch and epoch boundaries
    assert utc_microseconds("1970-01-01 00:00:00") == 0
    assert utc_microseconds("1969-12-31 23:59:59.999999") == -1

    # Bad inputs return None
    for bad in (None, "", "  ", 1764388800, 1.5, True, b"2026-11-29", "garbage", "2026-99-99", "1" * 200):
        assert utc_microseconds(bad) is None

    # End-to-end SQLite ORDER BY normalization on mixed formats + bad rows
    con = sqlite3.connect(":memory:")
    try:
        register_query_functions(con)
        con.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, ts ANY)")
        con.executemany(
            "INSERT INTO t (id, ts) VALUES (?, ?)",
            [
                (1, "2026-11-29 10:00:00.000000"),
                (2, "2026-11-29 10:00:00"),        # same instant as id=1, higher id
                (3, "2026-11-29T09:00:00+00:00"),  # earlier than id=1/2 despite 'T' > ' '
                (4, "2026-11-29T18:00:01+08:00"),  # 10:00:01 UTC, latest
                (5, 1764388800),                   # bad non-string -> NULL
                (6, "corrupt-ts"),                 # bad string -> NULL
            ],
        )
        ordered = [
            row[0]
            for row in con.execute("SELECT id FROM t ORDER BY checkin_utc_epoch(ts) DESC, id DESC")
        ]
        assert ordered == [4, 2, 1, 3, 6, 5]
        # Verify UDFs are safe on SQLite non-string inputs inside SQL expressions
        bad_day = con.execute("SELECT checkin_business_day(1764388800, 'Asia/Shanghai')").fetchone()[0]
        assert bad_day is None
    finally:
        con.close()


def test_reward_is_known_handles_corrupt_deeply_nested_and_edge_json():
    assert reward_is_known('{"reward_confirmed": 0}', 0.0, "success") == 1
    assert reward_is_known('{"reward_confirmed": 0.0}', 0.0, "already") == 1
    assert reward_is_known('{"reward_confirmed": 25}', 25.0, "success") == 1
    assert reward_is_known('{"reward_confirmed": null}', 25.0, "success") == 0
    assert reward_is_known("{}", 25.0, "success") == 1
    assert reward_is_known("{}", 0.0, "success") == 0
    assert reward_is_known('{"reward_confirmed": 0}', 0.0, "failed") == 0
    assert reward_is_known('{"reward_confirmed": true}', 1.0, "success") == 0
    assert reward_is_known('{"reward_confirmed": -1}', 1.0, "success") == 0
    assert reward_is_known('{"reward_confirmed": "0"}', 0.0, "success") == 0
    assert reward_is_known(None, 10.0, "success") == 1
    assert reward_is_known(None, float("inf"), "success") == 0
    assert reward_is_known(None, float("nan"), "success") == 0
    assert reward_is_known(None, True, "success") == 0

    # Corrupt, invalid UTF-8 bytes, non-object JSON, and RecursionError-deep JSON must fail closed to 0
    deep_list = "[" * 12000 + "]" * 12000
    deep_obj = '{"a":' * 12000 + "1" + "}" * 12000
    for bad_json in ("{not-json", b"\xff\xfe", "[1, 2]", '"text"', "123", deep_list, deep_obj):
        assert reward_is_known(bad_json, 25.0, "success") == 0

    # Verify deeply nested & corrupt JSON never raise inside SQLite UDF execution
    con = sqlite3.connect(":memory:")
    try:
        register_query_functions(con)
        rows = [
            (deep_list, 25.0, "success"),
            (deep_obj, 25.0, "success"),
            ("{corrupt", 25.0, "success"),
            ('{"reward_confirmed": 0}', 0.0, "already"),
        ]
        results = [
            con.execute("SELECT checkin_reward_known(?, ?, ?)", row).fetchone()[0]
            for row in rows
        ]
        assert results == [0, 0, 0, 1]
    finally:
        con.close()


def test_ensure_query_functions_is_idempotent():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    try:
        ensure_query_functions(engine)
        ensure_query_functions(engine)
        assert event.contains(engine, "connect", _on_connect_register_udfs)
        assert event.contains(engine, "checkout", _on_checkout_register_udfs)
    finally:
        engine.dispose()
