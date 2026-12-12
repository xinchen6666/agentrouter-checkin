"""Offline query-count, projection, EXPLAIN plan, UTC sorting, and schema v4 regressions."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta

from sqlalchemy import event, inspect, text
from sqlmodel import Session, select

from checkin_app.core.queries import aggregate_stats
from checkin_app.core.services import AccountService, CheckinService
from checkin_app.infra import query_functions
from checkin_app.infra.db import create_db_engine, init_db
from checkin_app.infra.models import AccountModel, RunLogModel, SiteModel
from checkin_app.infra.secrets import SecretBox

EXPECTED_V4_INDEXES = {
    "ix_runs_account_latest",
    "ix_runs_account_status_latest",
    "ix_runs_site_day_account",
    "ix_outbox_due",
    "ix_outbox_channel_attempt",
    "ix_batch_items_account_active",
    "ix_batch_items_site_active",
    "ix_accounts_enabled_due",
}
UDF_NAMES = ("checkin_business_day", "checkin_reward_known", "checkin_utc_epoch")


def _seed_large_ledger(tmp_path, *, account_count: int = 100, days: int = 30):
    engine = init_db(create_db_engine(tmp_path / f"perf-{account_count}.db"))
    box = SecretBox(tmp_path / f"perf-{account_count}.key")
    now = datetime(2026, 11, 29, 4, 0, tzinfo=UTC)
    cipher = box.encrypt({"auth_type": "session", "cookies": {"session": "SECRET_COOKIE_SENTINEL"}})
    big_trace = [{"method": "GET", "url": "https://example.test", "note": "BIG_TRACE_SENTINEL_" + ("x" * 256)}]

    with Session(engine) as session:
        ag = session.exec(select(SiteModel).where(SiteModel.key == "agentrouter")).one()
        anyr = session.exec(select(SiteModel).where(SiteModel.key == "anyrouter")).one()
        for idx in range(1, account_count + 1):
            site = ag if idx % 2 == 1 else anyr
            session.add(
                AccountModel(
                    id=idx,
                    site_id=site.id,
                    site_key=site.key,
                    name=f"acct-{idx}",
                    secret_cipher=cipher,
                    last_status="success",
                    last_success_date="2026-11-29",
                    last_run_at=now,
                    next_run_at=now + timedelta(days=1),
                )
            )
        session.commit()

        for idx in range(1, account_count + 1):
            site_key = "agentrouter" if idx % 2 == 1 else "anyrouter"
            for day_offset in range(days):
                dt = now - timedelta(days=day_offset)
                # Mix regular business_date rows with a few legacy NULL / empty-string rows.
                if idx == 1 and day_offset == 0:
                    bday = None
                elif idx == 2 and day_offset == 0:
                    bday = ""
                else:
                    bday = dt.date().isoformat()
                session.add(
                    RunLogModel(
                        account_id=idx,
                        site_key=site_key,
                        status="success",
                        message="ok",
                        trigger="cron",
                        reward=1.5,
                        balance_before={"quota": 10.0},
                        balance_after={"quota": 11.5},
                        balance_delta=1.5,
                        usage=0.0,
                        evidence={"reward_confirmed": 1.5, "extra": {"big": "EVIDENCE_SENTINEL"}},
                        traces=big_trace,
                        business_date=bday,
                        started_at=dt,
                        provider_started_at=dt,
                        finished_at=dt,
                    )
                )
        session.commit()

    return engine, box, now


def _capture_sql(engine):
    captured: list[tuple[str, object]] = []

    def listener(conn, cursor, statement, parameters, context, executemany):
        if not statement.lstrip().upper().startswith("EXPLAIN"):
            captured.append((statement, parameters))

    event.listen(engine, "before_cursor_execute", listener)
    return captured, listener


async def test_idle_scheduler_batches_queries_and_avoids_large_fields(tmp_path):
    import threading
    from checkin_app.core.runner import CheckinRunner
    from checkin_app.core.scheduler import CheckinScheduler

    now = datetime(2026, 11, 29, 4, tzinfo=UTC)
    counts = []
    for size in (10, 100):
        engine = init_db(create_db_engine(tmp_path / f"idle-{size}.db"))
        factory = lambda: Session(engine, expire_on_commit=False)
        with factory() as session:
            sites = session.exec(select(SiteModel)).all()
            for i in range(size):
                site = sites[i % 2]
                session.add(AccountModel(site_id=site.id if i % 3 else None, site_key=site.key,
                                         name=f"idle-{i}", secret_cipher=b"unused",
                                         next_run_at=now + timedelta(minutes=30)))
            session.commit()
        threads = set()
        runner = CheckinRunner(factory, SecretBox(tmp_path / f"idle-{size}.key"), clock=lambda: now)
        scheduler = CheckinScheduler(factory, runner, clock=lambda: now)
        captured, listener = _capture_sql(engine)
        event.listen(engine, "before_cursor_execute", lambda *_: threads.add(threading.get_ident()))
        try:
            assert await scheduler.tick() == []
            assert threads and threading.get_ident() not in threads
            counts.append(len(captured))
            sql = " ".join(stmt.lower() for stmt, _ in captured)
            assert "secret_cipher" not in sql and "run_logs.traces" not in sql
            assert "run_logs.evidence" in sql
        finally:
            event.remove(engine, "before_cursor_execute", listener)
            engine.dispose()
    assert counts[0] == counts[1] <= 8


def test_recent_batches_query_count_and_snapshot_equivalence(tmp_path):
    from checkin_app.infra.batches import BatchItemModel, BatchRunModel

    engine = init_db(create_db_engine(tmp_path / "recent.db"))
    service = CheckinService(lambda: Session(engine), object())
    with Session(engine) as session:
        for i in range(10):
            session.add(BatchRunModel(id=str(i), request_key=str(i), status="completed",
                                      created_at=datetime(2026, 11, 29, i, tzinfo=UTC)))
            session.flush()
            if i:
                for identifier in (2, 1):
                    session.add(BatchItemModel(batch_id=str(i), account_id=identifier, site_key="anyrouter",
                                               status="completed", result={"status": "success", "reward": i}))
        session.commit()
    captured, listener = _capture_sql(engine)
    try:
        jobs = service.list_batches()
        assert len(captured) == 2
        assert jobs == [service.get_batch(str(i)) for i in reversed(range(10))]
        assert service.list_batches(limit=1) == jobs[:1]
    finally:
        event.remove(engine, "before_cursor_execute", listener)
        engine.dispose()


def test_large_ledger_query_counts_projection_and_materialized_udf_once_per_row(tmp_path):
    small_engine, small_box, small_now = _seed_large_ledger(tmp_path, account_count=10, days=5)
    large_engine, large_box, now = _seed_large_ledger(tmp_path, account_count=100, days=30)
    try:
        # 1. list_accounts & get_account SQL counts stay constant (no N+1 from 10 -> 100 accounts).
        small_svc = AccountService(lambda: Session(small_engine, expire_on_commit=False), small_box, clock=lambda: small_now)
        large_svc = AccountService(lambda: Session(large_engine, expire_on_commit=False), large_box, clock=lambda: now)

        small_sql, small_cb = _capture_sql(small_engine)
        try:
            small_views = small_svc.list_accounts()
        finally:
            event.remove(small_engine, "before_cursor_execute", small_cb)

        large_sql, large_cb = _capture_sql(large_engine)
        try:
            large_views = large_svc.list_accounts()
            list_sql = list(large_sql)
            large_sql.clear()
            single_view = large_svc.get_account(1)
            get_sql = list(large_sql)
            large_sql.clear()
            filtered = large_svc.list_accounts(today="success")
            filter_sql = list(large_sql)
        finally:
            event.remove(large_engine, "before_cursor_execute", large_cb)

        assert len(small_views) == 10 and len(large_views) == 100
        assert len(list_sql) == len(small_sql) == 3
        assert len(get_sql) == len(filter_sql) == 3
        assert filtered == large_views
        assert "ranked_today" in filter_sql[0][0] and "ranked_today" not in list_sql[0][0]

        # No traces or raw secret_cipher selected or leaked in account summaries.
        for stmt, _ in (*list_sql, *get_sql, *filter_sql):
            low = stmt.lower()
            assert "run_logs.traces" not in low
            assert "accounts.secret_cipher," not in low and "select accounts.secret_cipher" not in low
        serialized_accounts = json.dumps([large_views, single_view], default=str)
        assert "BIG_TRACE_SENTINEL_" not in serialized_accounts
        assert "SECRET_COOKIE_SENTINEL" not in serialized_accounts
        assert all(view["has_credentials"] is True for view in large_views)
        assert all(view["latest_run"]["traces"] == [] and view["latest_run"]["evidence"] == {} for view in large_views)
        assert all(view["latest_run"]["reward_known"] is True for view in large_views)

        # 2. aggregate_stats: constant SQL count, MATERIALIZED reward_inputs calls reward_is_known once per row.
        with Session(large_engine) as session:
            udf_calls = [0]
            original_reward_fn = query_functions.reward_is_known

            def counted_reward_is_known(evidence, reward, status):
                udf_calls[0] += 1
                return original_reward_fn(evidence, reward, status)

            raw_con = session.connection().connection.driver_connection
            raw_con.create_function("checkin_reward_known", 3, counted_reward_is_known, deterministic=True)

            stats_sql, stats_cb = _capture_sql(large_engine)
            try:
                stats = aggregate_stats(session, now)
            finally:
                event.remove(large_engine, "before_cursor_execute", stats_cb)

            # Fixed 4 queries: sites, account_counts, money_query (MATERIALIZED), merged attempts+latest counts_query.
            assert len(stats_sql) == 4
            assert udf_calls[0] == 100 * 30
            assert stats["total_accounts"] == 100
            assert stats["success"] == 100 and stats["not_run"] == 0
            assert stats["run_count"] == 100
            assert stats["reward"] == 150.0 and stats["reward_known"] == 100 and stats["reward_unknown"] == 0
            assert stats["total_reward"] == 4500.0 and stats["total_reward_known"] == 3000 and stats["total_reward_unknown"] == 0

            # No traces or credentials selected by stats queries; MATERIALIZED present on money_query.
            for stmt, _ in stats_sql:
                low = stmt.lower()
                assert "traces" not in low
                assert "secret_cipher" not in low
            assert "as materialized" in stats_sql[2][0].lower()

            # 3. EXPLAIN QUERY PLAN checks.
            # (a) latest_public_runs hits ix_runs_account_latest covering index SEARCH.
            latest_stmt, latest_params = list_sql[2]
            latest_plan = "\n".join(
                row[3] for row in session.connection().exec_driver_sql("EXPLAIN QUERY PLAN " + latest_stmt, latest_params).fetchall()
            )
            assert "SEARCH run_logs USING COVERING INDEX ix_runs_account_latest" in latest_plan

            # (b) money_query materializes reward_inputs.
            money_stmt, money_params = stats_sql[2]
            money_plan = "\n".join(
                row[3] for row in session.connection().exec_driver_sql("EXPLAIN QUERY PLAN " + money_stmt, money_params).fetchall()
            )
            assert "MATERIALIZE reward_inputs" in money_plan

            # (c) merged attempts+latest counts_query uses ix_runs_site_day_account SEARCH (not full SCAN)
            #     on all three fixed branches: dated business_date, legacy NULL, and legacy empty string.
            counts_stmt, counts_params = stats_sql[3]
            counts_plan_lines = [
                row[3] for row in session.connection().exec_driver_sql("EXPLAIN QUERY PLAN " + counts_stmt, counts_params).fetchall()
            ]
            counts_plan = "\n".join(counts_plan_lines)
            assert "SCAN run_logs" not in counts_plan, f"Unexpected full scan of run_logs in today counts plan:\n{counts_plan}"
            site_day_searches = [
                line for line in counts_plan_lines
                if "SEARCH run_logs USING INDEX ix_runs_site_day_account (site_key=? AND business_date=?)" in line
            ]
            assert len(site_day_searches) == 3, f"Expected 3 ix_runs_site_day_account SEARCH branches (dated/NULL/empty):\n{counts_plan}"
    finally:
        small_engine.dispose()
        large_engine.dispose()


def test_mixed_finished_at_formats_and_same_instant_tie_order_by_utc_epoch(tmp_path):
    engine = init_db(create_db_engine(tmp_path / "utc-sort.db"))
    box = SecretBox(tmp_path / "utc-sort.key")
    now = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
    cipher = box.encrypt({"auth_type": "session", "cookies": {"session": "s"}})
    try:
        with Session(engine) as session:
            ag = session.exec(select(SiteModel).where(SiteModel.key == "agentrouter")).one()
            a1 = AccountModel(site_id=ag.id, site_key="agentrouter", name="iso-vs-space", secret_cipher=cipher)
            a2 = AccountModel(site_id=ag.id, site_key="agentrouter", name="same-instant-tie", secret_cipher=cipher)
            a3 = AccountModel(site_id=ag.id, site_key="agentrouter", name="offset-order", secret_cipher=cipher)
            session.add_all([a1, a2, a3])
            session.commit()
            for account in (a1, a2, a3):
                session.refresh(account)

            insert_sql = (
                "INSERT INTO run_logs (account_id, site_key, status, message, trigger, domain_used, "
                "reward, balance_delta, usage, traces, evidence, business_date, started_at, finished_at, created_at) "
                "VALUES (?, 'agentrouter', ?, 'm', 'manual', '', ?, 0, 0, '[]', ?, '2026-11-29', ?, ?, ?)"
            )
            # a1: 10:00 space format (success) is LATER than 09:00 ISO 'T' format (failed),
            # even though textually '2026-11-29T09:00:00+00:00' > '2026-11-29 10:00:00.000000'.
            session.connection().exec_driver_sql(
                insert_sql,
                (a1.id, "success", 5.0, '{"reward_confirmed":5}', "2026-11-29 10:00:00.000000", "2026-11-29 10:00:00.000000", "2026-11-29 10:00:00.000000"),
            )
            session.connection().exec_driver_sql(
                insert_sql,
                (a1.id, "failed", 0.0, "{}", "2026-11-29T09:00:00+00:00", "2026-11-29T09:00:00+00:00", "2026-11-29T09:00:00+00:00"),
            )
            # a2: identical instant, lower id has .000000 (failed), higher id has no microseconds (success).
            session.connection().exec_driver_sql(
                insert_sql,
                (a2.id, "failed", 0.0, "{}", "2026-11-29 10:00:00.000000", "2026-11-29 10:00:00.000000", "2026-11-29 10:00:00.000000"),
            )
            session.connection().exec_driver_sql(
                insert_sql,
                (a2.id, "success", 3.0, '{"reward_confirmed":3}', "2026-11-29 10:00:00", "2026-11-29 10:00:00", "2026-11-29 10:00:00"),
            )
            # a3: +08:00 offset (18:00+08:00 == 10:00 UTC, failed) vs 11:00Z (11:00 UTC, unverified -> latest).
            session.connection().exec_driver_sql(
                insert_sql,
                (a3.id, "failed", 0.0, "{}", "2026-11-29T18:00:00+08:00", "2026-11-29T18:00:00+08:00", "2026-11-29T18:00:00+08:00"),
            )
            session.connection().exec_driver_sql(
                insert_sql,
                (a3.id, "unverified", 0.0, "{}", "2026-11-29T11:00:00Z", "2026-11-29T11:00:00Z", "2026-11-29T11:00:00Z"),
            )
            session.commit()

            stats = aggregate_stats(session, now)
            ag_stats = stats["sites"]["agentrouter"]
            assert ag_stats["success"] == 2
            assert ag_stats["unverified"] == 1
            assert ag_stats["failed"] == 0
            assert ag_stats["not_run"] == 0
            assert ag_stats["run_count"] == 6
            assert ag_stats["run_counts"]["success"] == 2
            assert ag_stats["run_counts"]["failed"] == 3
            assert ag_stats["run_counts"]["unverified"] == 1
    finally:
        engine.dispose()


def test_reward_legacy_explicit_zero_unknown_and_empty_db_semantics(tmp_path):
    engine = init_db(create_db_engine(tmp_path / "rewards-compat.db"))
    box = SecretBox(tmp_path / "rewards-compat.key")
    now = datetime(2026, 11, 29, 4, 0, tzinfo=UTC)
    cipher = box.encrypt({"auth_type": "session", "cookies": {"session": "s"}})
    try:
        with Session(engine) as session:
            empty = aggregate_stats(session, now)
            assert empty["total_reward"] == 0.0 and isinstance(empty["total_reward"], float)
            assert empty["reward"] == 0.0 and isinstance(empty["reward"], float)

            ag = session.exec(select(SiteModel).where(SiteModel.key == "agentrouter")).one()
            a1 = AccountModel(site_id=ag.id, site_key="agentrouter", name="r1", secret_cipher=cipher)
            a2 = AccountModel(site_id=ag.id, site_key="agentrouter", name="r2", secret_cipher=cipher)
            a3 = AccountModel(site_id=ag.id, site_key="agentrouter", name="r3", secret_cipher=cipher)
            session.add_all([a1, a2, a3])
            session.commit()
            for account in (a1, a2, a3):
                session.refresh(account)

            # a1: unknown -> explicit zero -> +10 -> later failed (day stays known, reward=10, latest=failed)
            session.add_all([
                RunLogModel(account_id=a1.id, site_key="agentrouter", status="success", reward=0.0,
                            evidence={"reward_confirmed": None}, business_date="2026-11-29",
                            started_at=now - timedelta(hours=3), finished_at=now - timedelta(hours=3)),
                RunLogModel(account_id=a1.id, site_key="agentrouter", status="already", reward=0.0,
                            evidence={"reward_confirmed": 0}, business_date="2026-11-29",
                            started_at=now - timedelta(hours=2), finished_at=now - timedelta(hours=2)),
                RunLogModel(account_id=a1.id, site_key="agentrouter", status="already", reward=10.0,
                            evidence={"reward_confirmed": 10.0}, business_date="2026-11-29",
                            started_at=now - timedelta(hours=1), finished_at=now - timedelta(hours=1)),
                RunLogModel(account_id=a1.id, site_key="agentrouter", status="failed", reward=0.0,
                            evidence={}, business_date="2026-11-29",
                            started_at=now - timedelta(minutes=5), finished_at=now - timedelta(minutes=5)),
                # a2: legacy positive reward without reward_confirmed key
                RunLogModel(account_id=a2.id, site_key="agentrouter", status="success", reward=7.5,
                            evidence={}, business_date="2026-11-29",
                            started_at=now - timedelta(minutes=4), finished_at=now - timedelta(minutes=4)),
                # a3: success with reward_confirmed=None stays unknown even if reward>0
                RunLogModel(account_id=a3.id, site_key="agentrouter", status="success", reward=99.0,
                            evidence={"reward_confirmed": None}, business_date="2026-11-29",
                            started_at=now - timedelta(minutes=3), finished_at=now - timedelta(minutes=3)),
                # a2 yesterday: explicit confirmed zero
                RunLogModel(account_id=a2.id, site_key="agentrouter", status="already", reward=0.0,
                            evidence={"reward_confirmed": 0.0}, business_date="2026-11-28",
                            started_at=now - timedelta(days=1), finished_at=now - timedelta(days=1)),
            ])
            session.commit()

            stats = aggregate_stats(session, now)
            ag_stats = stats["sites"]["agentrouter"]
            assert ag_stats["success"] == 2 and ag_stats["failed"] == 1 and ag_stats["not_run"] == 0
            assert ag_stats["reward"] == 17.5
            assert ag_stats["reward_known"] == 2 and ag_stats["reward_unknown"] == 1
            assert ag_stats["total_reward"] == 17.5
            assert ag_stats["total_reward_known"] == 3 and ag_stats["total_reward_unknown"] == 1
            assert stats["total_reward"] == 17.5
            assert stats["total_reward_known"] == 3 and stats["total_reward_unknown"] == 1
    finally:
        engine.dispose()


def test_schema_upgrade_is_idempotent_and_indexes_do_not_depend_on_udfs(tmp_path):
    db_path = tmp_path / "upgrade-v3-to-current.db"
    # Strip both generations of additive changes to simulate an existing v3 DB.
    engine = init_db(create_db_engine(db_path))
    with engine.begin() as conn:
        conn.exec_driver_sql("DROP TABLE daily_digests")
        conn.exec_driver_sql("DROP INDEX ix_batch_runs_recent")
        for index_name in EXPECTED_V4_INDEXES:
            conn.exec_driver_sql(f"DROP INDEX IF EXISTS {index_name}")
        conn.exec_driver_sql("ALTER TABLE notification_outbox DROP COLUMN last_attempt_at")
        conn.exec_driver_sql("UPDATE app_settings SET value='3' WHERE key='schema_version'")
    engine.dispose()

    # Run init_db twice to verify upgrade and idempotency.
    upgraded = init_db(create_db_engine(db_path))
    try:
        init_db(upgraded)
        with upgraded.connect() as conn:
            inspector = inspect(conn)
            outbox_columns = {col["name"] for col in inspector.get_columns("notification_outbox")}
            assert "last_attempt_at" in outbox_columns

            index_rows = conn.execute(
                text("SELECT name, sql FROM sqlite_master WHERE type='index' AND sql IS NOT NULL")
            ).all()
            index_names = {name for name, _ in index_rows}
            assert EXPECTED_V4_INDEXES <= index_names
            for name, ddl in index_rows:
                for udf in UDF_NAMES:
                    assert udf not in ddl.lower(), f"Index {name} must not depend on UDF {udf}: {ddl}"

            version = conn.execute(text("SELECT value FROM app_settings WHERE key='schema_version'")).scalar_one()
            assert str(version) == "8"
            assert "ix_batch_runs_recent" in index_names
            assert inspector.has_table("daily_digests")
    finally:
        upgraded.dispose()

    # Plain external sqlite3 connection (without any Python UDF registered) can write safely to all indexed tables.
    plain = sqlite3.connect(db_path)
    try:
        plain.execute("PRAGMA foreign_keys=ON")
        site_id = plain.execute("SELECT id FROM sites WHERE key='agentrouter'").fetchone()[0]
        plain.execute(
            "INSERT INTO accounts (site_id, site_key, name, auth_type, secret_cipher, enabled, cron_expr, "
            "jitter_seconds, manual_hold, consecutive_failures, credential_version, note, created_at, updated_at) "
            "VALUES (?, 'agentrouter', 'ext', 'session', X'01', 1, '0 1 * * *', 0, 0, 0, 1, '', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)",
            (site_id,),
        )
        account_id = plain.execute("SELECT last_insert_rowid()").fetchone()[0]
        plain.execute(
            "INSERT INTO run_logs (account_id, site_key, status, message, trigger, domain_used, reward, "
            "balance_delta, usage, traces, evidence, business_date, started_at, created_at) "
            "VALUES (?, 'agentrouter', 'success', 'ext', 'manual', '', 1.0, 0, 0, '[]', '{}', '2026-11-29', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)",
            (account_id,),
        )
        run_id = plain.execute("SELECT last_insert_rowid()").fetchone()[0]
        plain.execute(
            "INSERT INTO notification_outbox (run_id, channel_kind, payload, status, retry_count, created_at, last_attempt_at) "
            "VALUES (?, '', '{}', 'pending', 0, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)",
            (run_id,),
        )
        plain.commit()
    finally:
        plain.close()
