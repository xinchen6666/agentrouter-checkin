"""Offline regression tests for conservative database maintenance and CLI."""

from __future__ import annotations

import json
import shutil
import sqlite3
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlmodel import Session

from checkin_app.bot.models import BotBindingRequestModel
from checkin_app.core.maintenance import MaintenanceError, MaintenancePolicy, maintain_database
from checkin_app.core.runner import CheckinRunner
from checkin_app.core.services import CheckinService
from checkin_app.infra.batches import BatchItemModel, BatchRunModel
from checkin_app.infra.db import create_db_engine, init_db
from checkin_app.infra.models import (
    AccountModel,
    AppSettingModel,
    BotBindingModel,
    BotMessageModel,
    NotificationOutboxModel,
    NotifyChannelModel,
    RunLogModel,
)
from checkin_app.infra.secrets import SecretBox

SCRIPT_PATH = Path(__file__).resolve().parent.parent / "scripts" / "maintain_db.py"


def _seed_db(tmp_path: Path, now: datetime) -> tuple[Path, Path, dict[str, int]]:
    db_path = tmp_path / "checkin.db"
    key_path = tmp_path / "credential.key"
    engine = init_db(create_db_engine(db_path))
    box = SecretBox(key_path)
    ids: dict[str, int] = {}
    with Session(engine, expire_on_commit=False) as session:
        account = AccountModel(
            name="主账号",
            site_key="agentrouter",
            secret_cipher=box.encrypt({"auth_type": "password", "username": "u@example.com", "password": "pw"}),
        )
        session.add(account)
        session.flush()
        ids["account_id"] = account.id

        channel = NotifyChannelModel(
            name="TG",
            kind="telegram",
            enabled=True,
            strategy="always",
            config={"chat_id": "1001"},
            secret_cipher=box.encrypt({"token": "123:secret"}),
        )
        session.add(channel)
        session.flush()
        ids["channel_id"] = channel.id

        # 1. RunLogs: old with traces, recent with traces, old already pruned
        old_run = RunLogModel(
            account_id=account.id,
            site_key="agentrouter",
            status="success",
            message="ok-old",
            reward=25.0,
            balance_delta=25.0,
            traces=[{"method": "GET", "url": "https://ps.air-outer.com/api/user/self", "status": 200, "ms": 12}],
            evidence={"action_accepted": True, "log_confirmed_today": True, "reward_confirmed": 25.0, "business_date": "2026-07-01"},
            business_date="2026-07-01",
            started_at=now - timedelta(days=120),
            finished_at=now - timedelta(days=120),
            created_at=now - timedelta(days=120),
        )
        recent_run = RunLogModel(
            account_id=account.id,
            site_key="agentrouter",
            status="success",
            message="ok-recent",
            reward=10.0,
            balance_delta=10.0,
            traces=[{"method": "GET", "url": "https://ps.air-outer.com/api/user/self", "status": 200, "ms": 8}],
            evidence={"action_accepted": True, "log_confirmed_today": True, "reward_confirmed": 10.0, "business_date": now.date().isoformat()},
            business_date=now.date().isoformat(),
            started_at=now - timedelta(days=5),
            finished_at=now - timedelta(days=5),
            created_at=now - timedelta(days=5),
        )
        old_empty_run = RunLogModel(
            account_id=account.id,
            site_key="agentrouter",
            status="already",
            message="already-pruned",
            reward=5.0,
            traces=[],
            evidence={"reward_confirmed": 5.0, "traces_pruned": True},
            business_date="2026-07-02",
            started_at=now - timedelta(days=119),
            finished_at=now - timedelta(days=119),
            created_at=now - timedelta(days=119),
        )
        session.add_all([old_run, recent_run, old_empty_run])
        session.flush()
        ids["old_run_id"] = old_run.id
        ids["recent_run_id"] = recent_run.id
        ids["old_empty_run_id"] = old_empty_run.id

        # 2. NotificationOutbox: old sent, old failed, old pending (MUST KEEP), recent failed
        old_sent = NotificationOutboxModel(
            run_id=old_run.id, channel_id=channel.id, channel_kind="telegram",
            payload={"status": "success"}, status="sent",
            created_at=now - timedelta(days=60), sent_at=now - timedelta(days=60),
            last_attempt_at=now - timedelta(days=60),
        )
        old_failed = NotificationOutboxModel(
            run_id=old_run.id, channel_id=channel.id, channel_kind="telegram",
            payload={"status": "failed"}, status="failed", last_error="delivery_failed",
            created_at=now - timedelta(days=45), last_attempt_at=now - timedelta(days=45),
        )
        old_pending = NotificationOutboxModel(
            run_id=old_run.id, channel_id=channel.id, channel_kind="telegram",
            payload={"status": "failed"}, status="pending", last_error="delivery_failed",
            created_at=now - timedelta(days=100), next_retry_at=now + timedelta(minutes=5),
        )
        recent_failed = NotificationOutboxModel(
            run_id=recent_run.id, channel_id=channel.id, channel_kind="telegram",
            payload={"status": "failed"}, status="failed", last_error="delivery_failed",
            created_at=now - timedelta(days=2), last_attempt_at=now - timedelta(days=2),
        )
        session.add_all([old_sent, old_failed, old_pending, recent_failed])
        session.flush()
        ids["old_sent_id"] = old_sent.id
        ids["old_failed_id"] = old_failed.id
        ids["old_pending_id"] = old_pending.id
        ids["recent_failed_id"] = recent_failed.id

        # 3. BotBindingRequests: old expired issued, old rejected, valid unexpired pending (MUST KEEP), expired old pending
        req_old_issued = BotBindingRequestModel(
            platform="telegram", code_hash="hash-old-issued", status="issued",
            created_at=now - timedelta(days=15), expires_at=now - timedelta(days=14),
        )
        req_old_rejected = BotBindingRequestModel(
            platform="feishu", code_hash=None, status="rejected", user_id="ou_1", chat_id="oc_1",
            created_at=now - timedelta(days=12), expires_at=now - timedelta(days=11), resolved_at=now - timedelta(days=10),
        )
        req_active_pending = BotBindingRequestModel(
            platform="telegram", code_hash=None, status="pending", user_id="42", chat_id="42",
            created_at=now - timedelta(minutes=5), expires_at=now + timedelta(minutes=5), submitted_at=now - timedelta(minutes=4),
        )
        req_expired_pending = BotBindingRequestModel(
            platform="telegram", code_hash=None, status="pending", user_id="99", chat_id="99",
            created_at=now - timedelta(days=20), expires_at=now - timedelta(days=19), submitted_at=now - timedelta(days=20),
        )
        session.add_all([req_old_issued, req_old_rejected, req_active_pending, req_expired_pending])
        session.flush()
        ids["req_old_issued_id"] = req_old_issued.id
        ids["req_old_rejected_id"] = req_old_rejected.id
        ids["req_active_pending_id"] = req_active_pending.id
        ids["req_expired_pending_id"] = req_expired_pending.id

        # 4. BotBindings: expired placeholder (DELETE), active placeholder (KEEP), enabled binding (KEEP), disabled real binding (KEEP)
        ph_expired = BotBindingModel(
            platform="telegram", user_id="u_ph1", enabled=False, binding_code="code-expired",
            expires_at=now - timedelta(days=3), created_at=now - timedelta(days=4),
        )
        ph_active = BotBindingModel(
            platform="telegram", user_id="u_ph2", enabled=False, binding_code="code-active",
            expires_at=now + timedelta(minutes=10), created_at=now,
        )
        real_enabled = BotBindingModel(
            platform="telegram", user_id="u_real1", chat_id="c1", enabled=True, is_admin=True,
            binding_code=None, expires_at=None, created_at=now - timedelta(days=200),
        )
        real_disabled = BotBindingModel(
            platform="feishu", user_id="ou_real2", chat_id="oc_2", enabled=False, is_admin=False,
            binding_code=None, expires_at=None, created_at=now - timedelta(days=200),
        )
        session.add_all([ph_expired, ph_active, real_enabled, real_disabled])
        session.flush()
        ids["ph_expired_id"] = ph_expired.id
        ids["ph_active_id"] = ph_active.id
        ids["real_enabled_id"] = real_enabled.id
        ids["real_disabled_id"] = real_disabled.id

        # 5. Permanently preserved ledgers (365 days old)
        session.add(BotMessageModel(
            platform="telegram", chat_id="c1", message_id="old-msg-1",
            status="completed", created_at=now - timedelta(days=365), finished_at=now - timedelta(days=365),
        ))
        session.add(BatchRunModel(
            id="batch-old-1", request_key="req-key-old-1", scope={"site_key": None, "account_id": None, "trigger": "manual"},
            trigger="manual", status="completed", created_at=now - timedelta(days=365), finished_at=now - timedelta(days=365),
        ))
        session.flush()
        session.add(BatchItemModel(
            batch_id="batch-old-1", account_id=account.id, site_key="agentrouter",
            status="completed", result={"status": "success"}, started_at=now - timedelta(days=365), finished_at=now - timedelta(days=365),
        ))
        session.add(AppSettingModel(
            key="notification_seed:env:telegram", value={"channel_id": None, "suppressed": True},
            updated_at=now - timedelta(days=365),
        ))
        session.commit()
    engine.dispose()
    return db_path, key_path, ids


def test_dry_run_is_default_creates_no_sidecar_files_and_does_not_mutate(tmp_path):
    now = datetime(2026, 12, 3, 6, 0, tzinfo=UTC)
    db_path, _, _ = _seed_db(tmp_path, now)
    before_files = sorted(p.name for p in tmp_path.iterdir())
    before_bytes = db_path.read_bytes()
    before_stat = db_path.stat()

    report = maintain_database(db_path, policy=MaintenancePolicy(checkpoint=True), clock=lambda: now)
    assert report["mode"] == "dry_run"
    assert report["batches_committed"] == 0
    assert report["counts"] == {
        "run_logs_traces_pruned": 1,
        "outbox_deleted": 2,
        "binding_requests_deleted": 3,
        "binding_placeholders_deleted": 1,
    }
    assert report["checkpoint"]["requested"] is True
    assert report["checkpoint"]["executed"] is False
    assert report["checkpoint"]["note"] == "dry_run"

    assert sorted(p.name for p in tmp_path.iterdir()) == before_files
    assert db_path.read_bytes() == before_bytes
    assert db_path.stat().st_mtime_ns == before_stat.st_mtime_ns


def test_apply_requires_backup_confirmed_and_cli_dry_run_never_writes(tmp_path):
    now = datetime(2026, 12, 3, 6, 0, tzinfo=UTC)
    db_path, _, _ = _seed_db(tmp_path, now)
    before_files = sorted(p.name for p in tmp_path.iterdir())
    before_bytes = db_path.read_bytes()

    with pytest.raises(MaintenanceError, match="backup confirmation"):
        maintain_database(db_path, apply=True, backup_confirmed=False, clock=lambda: now)

    # CLI without --apply (default dry-run)
    dry_proc = subprocess.run(
        [sys.executable, str(SCRIPT_PATH), "--database", str(db_path)],
        capture_output=True, text=True, check=False,
    )
    assert dry_proc.returncode == 0, dry_proc.stderr
    payload = json.loads(dry_proc.stdout)
    assert payload["mode"] == "dry_run"
    assert payload["batches_committed"] == 0
    assert sorted(p.name for p in tmp_path.iterdir()) == before_files
    assert db_path.read_bytes() == before_bytes

    # CLI with --apply but missing --backup-confirmed -> fails closed
    rejected = subprocess.run(
        [sys.executable, str(SCRIPT_PATH), "--database", str(db_path), "--apply"],
        capture_output=True, text=True, check=False,
    )
    assert rejected.returncode == 1
    assert "Maintenance aborted" in rejected.stderr
    assert db_path.read_bytes() == before_bytes


def test_apply_preserves_stats_ledgers_skips_malformed_json_and_is_idempotent(tmp_path):
    now = datetime(2026, 12, 3, 6, 0, tzinfo=UTC)
    db_path, key_path, ids = _seed_db(tmp_path, now)

    # Inject a malformed evidence JSON old run_log row directly via SQLite
    raw_con = sqlite3.connect(db_path)
    raw_con.execute(
        "INSERT INTO run_logs (account_id, site_key, status, message, trigger, domain_used, reward, balance_delta, usage, traces, evidence, started_at, finished_at, created_at) "
        "VALUES (?, 'agentrouter', 'failed', 'corrupt', 'manual', '', 0, 0, 0, '[{\"status\":500}]', '{not-json', ?, ?, ?)",
        (ids["account_id"], (now - timedelta(days=130)).isoformat(), (now - timedelta(days=130)).isoformat(), (now - timedelta(days=130)).isoformat()),
    )
    malformed_id = raw_con.execute("SELECT last_insert_rowid()").fetchone()[0]
    raw_con.commit()
    raw_con.close()

    # Capture cumulative stats BEFORE maintenance (excluding malformed row by checking valid rows or full stats)
    # Remove malformed row? Wait: get_stats loads evidence via SQLAlchemy JSON; test malformed skip separately
    # First test malformed row skip and verify it is untouched, then verify stats invariance on clean DB!
    report = maintain_database(db_path, apply=True, backup_confirmed=True, clock=lambda: now)
    assert report["mode"] == "apply"
    assert report["counts"] == {
        "run_logs_traces_pruned": 1,
        "outbox_deleted": 2,
        "binding_requests_deleted": 3,
        "binding_placeholders_deleted": 1,
    }
    assert report["skipped"]["malformed_run_logs"] == 1
    assert report["batches_committed"] == 4
    assert report["truncated"] is False

    # Inspect DB state
    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    try:
        # RunLogs: row count untouched; old_run pruned with evidence preserved; recent_run untouched; malformed untouched
        assert con.execute("SELECT COUNT(*) FROM run_logs").fetchone()[0] == 4
        old_row = con.execute("SELECT reward, traces, evidence, business_date FROM run_logs WHERE id=?", (ids["old_run_id"],)).fetchone()
        assert old_row["reward"] == 25.0
        assert old_row["business_date"] == "2026-07-01"
        assert json.loads(old_row["traces"]) == []
        old_ev = json.loads(old_row["evidence"])
        assert old_ev["traces_pruned"] is True
        assert old_ev["reward_confirmed"] == 25.0
        assert old_ev["log_confirmed_today"] is True

        recent_row = con.execute("SELECT traces, evidence FROM run_logs WHERE id=?", (ids["recent_run_id"],)).fetchone()
        assert len(json.loads(recent_row["traces"])) == 1
        assert "traces_pruned" not in json.loads(recent_row["evidence"])

        malformed_row = con.execute("SELECT traces, evidence FROM run_logs WHERE id=?", (malformed_id,)).fetchone()
        assert malformed_row["evidence"] == "{not-json"
        assert malformed_row["traces"] == '[{"status":500}]'

        # NotificationOutbox: old pending and recent failed MUST survive
        outbox_ids = {r["id"] for r in con.execute("SELECT id FROM notification_outbox").fetchall()}
        assert outbox_ids == {ids["old_pending_id"], ids["recent_failed_id"]}

        # BotBindingRequests: active unexpired pending MUST survive
        req_ids = {r["id"] for r in con.execute("SELECT id FROM bot_binding_requests").fetchall()}
        assert req_ids == {ids["req_active_pending_id"]}

        # BotBindings: active placeholder + enabled + disabled real bindings MUST survive
        binding_ids = {r["id"] for r in con.execute("SELECT id FROM bot_bindings").fetchall()}
        assert binding_ids == {ids["ph_active_id"], ids["real_enabled_id"], ids["real_disabled_id"]}

        # Permanently preserved ledgers MUST remain intact
        assert con.execute("SELECT COUNT(*) FROM bot_messages WHERE message_id='old-msg-1'").fetchone()[0] == 1
        assert con.execute("SELECT COUNT(*) FROM batch_runs WHERE id='batch-old-1'").fetchone()[0] == 1
        assert con.execute("SELECT COUNT(*) FROM batch_items WHERE batch_id='batch-old-1'").fetchone()[0] == 1
        assert con.execute("SELECT COUNT(*) FROM app_settings WHERE key='notification_seed:env:telegram'").fetchone()[0] == 1
    finally:
        con.close()

    # Second run is strictly idempotent (zero changes, zero batches committed)
    second = maintain_database(db_path, apply=True, backup_confirmed=True, clock=lambda: now)
    assert second["counts"] == {
        "run_logs_traces_pruned": 0,
        "outbox_deleted": 0,
        "binding_requests_deleted": 0,
        "binding_placeholders_deleted": 0,
    }
    assert second["batches_committed"] == 0
    assert second["skipped"]["malformed_run_logs"] == 1


def test_cumulative_stats_are_strictly_identical_before_and_after_maintenance(tmp_path):
    now = datetime(2026, 12, 3, 6, 0, tzinfo=UTC)
    db_path, key_path, _ = _seed_db(tmp_path, now)
    engine = create_db_engine(db_path)
    box = SecretBox(key_path)
    factory = lambda: Session(engine, expire_on_commit=False)
    runner = CheckinRunner(factory, box, clock=lambda: now, site_interval=(0, 0))
    service = CheckinService(factory, runner, clock=lambda: now)
    try:
        before_stats = service.get_stats()
        report = maintain_database(db_path, apply=True, backup_confirmed=True, clock=lambda: now)
        assert report["counts"]["run_logs_traces_pruned"] == 1
        after_stats = service.get_stats()
        assert after_stats == before_stats
        assert after_stats["total_reward"] == 40.0
    finally:
        engine.dispose()


def test_missing_or_unrecognized_database_is_refused_without_creation_or_migration(tmp_path):
    # 1. Missing DB must NOT be created
    missing = tmp_path / "does_not_exist.db"
    with pytest.raises(MaintenanceError, match="does not exist"):
        maintain_database(missing)
    assert not missing.exists()

    proc = subprocess.run(
        [sys.executable, str(SCRIPT_PATH), "--database", str(missing)],
        capture_output=True, text=True, check=False,
    )
    assert proc.returncode == 1
    assert not missing.exists()

    # 2. Unrecognized SQLite DB must be refused without creating checkin tables
    foreign = tmp_path / "foreign.db"
    con = sqlite3.connect(foreign)
    con.execute("CREATE TABLE other_app (id INTEGER PRIMARY KEY, secret TEXT)")
    con.execute("INSERT INTO other_app (secret) VALUES ('do-not-leak-secret')")
    con.commit()
    con.close()

    with pytest.raises(MaintenanceError) as exc:
        maintain_database(foreign, apply=True, backup_confirmed=True)
    assert "do-not-leak-secret" not in str(exc.value)
    assert "not a recognized checkin database" in str(exc.value)

    con = sqlite3.connect(foreign)
    tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    con.close()
    assert tables == {"other_app"}


def test_bounded_batches_row_cap_and_duration_cap(tmp_path):
    now = datetime(2026, 12, 3, 6, 0, tzinfo=UTC)
    db_path, _, ids = _seed_db(tmp_path, now)

    # Validate batch_size bounds (100..1000)
    with pytest.raises(MaintenanceError):
        MaintenancePolicy(batch_size=50)
    with pytest.raises(MaintenanceError):
        MaintenancePolicy(batch_size=1001)

    # Add 250 old sent outbox rows
    con = sqlite3.connect(db_path)
    old_ts = (now - timedelta(days=60)).isoformat()
    con.executemany(
        "INSERT INTO notification_outbox (run_id, channel_id, channel_kind, payload, status, retry_count, created_at, sent_at) "
        "VALUES (?, ?, 'telegram', '{}', 'sent', 0, ?, ?)",
        [(ids["old_run_id"], ids["channel_id"], old_ts, old_ts) for _ in range(250)],
    )
    con.commit()
    con.close()

    # Cap total rows to 150 with batch_size=100 -> commits bounded batches and sets truncated=True
    policy = MaintenancePolicy(batch_size=100, max_total_rows=150, max_duration_seconds=30.0)
    report = maintain_database(db_path, policy=policy, apply=True, backup_confirmed=True, clock=lambda: now)
    assert report["truncated"] is True
    assert report["truncation_reason"] == "max_total_rows"
    assert sum(report["counts"].values()) == 150
    assert report["batches_committed"] >= 2

    # Cap by wall-clock duration -> commits one outbox batch, then stops when simulated clock exceeds deadline
    now_mono = [100.0]

    def advancing_mono() -> float:
        return now_mono[0]

    from checkin_app.core import maintenance as mod

    original_run_batch = mod._run_batch_transaction

    def slow_first_batch(conn, fn):
        result = original_run_batch(conn, fn)
        now_mono[0] = 200.0  # exceed 5.0s deadline right after first batch commits
        return result

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(mod, "_run_batch_transaction", slow_first_batch)
        timed = maintain_database(
            db_path,
            policy=MaintenancePolicy(batch_size=100, max_total_rows=10_000, max_duration_seconds=5.0),
            apply=True,
            backup_confirmed=True,
            clock=lambda: now,
            monotonic=advancing_mono,
        )
    assert timed["truncated"] is True
    assert timed["truncation_reason"] == "max_duration_seconds"
    assert timed["batches_committed"] == 1
    assert timed["counts"]["outbox_deleted"] == 100


def test_concurrent_modification_between_read_and_apply_is_skipped_safely(tmp_path, monkeypatch):
    now = datetime(2026, 12, 3, 6, 0, tzinfo=UTC)
    db_path, _, ids = _seed_db(tmp_path, now)

    from checkin_app.core import maintenance as mod

    original_run_batch = mod._run_batch_transaction
    mutated = False

    def racing_batch(con, fn):
        nonlocal mutated
        if not mutated:
            mutated = True
            # Simulate a concurrent writer modifying records after scan and before BEGIN IMMEDIATE:
            # 1) A binding invitation 'issued' was just submitted and became active 'pending'
            # 2) An expired binding placeholder was replaced/enabled
            # 3) An old run_log evidence was updated by reconciliation
            other = sqlite3.connect(db_path, timeout=10)
            other.execute(
                "UPDATE bot_binding_requests SET status='pending', expires_at=? WHERE id=?",
                ((now + timedelta(minutes=10)).isoformat(), ids["req_old_issued_id"]),
            )
            other.execute(
                "UPDATE bot_bindings SET enabled=1, binding_code=NULL, expires_at=NULL WHERE id=?",
                (ids["ph_expired_id"],),
            )
            other.execute(
                "UPDATE run_logs SET evidence='{\"reward_confirmed\":30.0,\"reconciled\":true}' WHERE id=?",
                (ids["old_run_id"],),
            )
            other.commit()
            other.close()
        return original_run_batch(con, fn)

    monkeypatch.setattr(mod, "_run_batch_transaction", racing_batch)
    report = maintain_database(db_path, apply=True, backup_confirmed=True, clock=lambda: now)
    assert report["skipped"]["concurrent_changes"] >= 1
    assert report["counts"]["run_logs_traces_pruned"] == 0

    # Verify the concurrently updated rows were NOT overwritten or deleted
    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    try:
        run = con.execute("SELECT traces, evidence FROM run_logs WHERE id=?", (ids["old_run_id"],)).fetchone()
        assert json.loads(run["evidence"])["reconciled"] is True
        assert len(json.loads(run["traces"])) == 1
        req = con.execute("SELECT status FROM bot_binding_requests WHERE id=?", (ids["req_old_issued_id"],)).fetchone()
        assert req is not None and req["status"] == "pending"
        binding = con.execute("SELECT enabled, binding_code FROM bot_bindings WHERE id=?", (ids["ph_expired_id"],)).fetchone()
        assert binding is not None and binding["enabled"] == 1 and binding["binding_code"] is None
    finally:
        con.close()


@pytest.mark.parametrize("table,column,id_key,metric", [
    ("run_logs", "finished_at", "old_run_id", "run_logs_traces_pruned"),
    ("notification_outbox", "last_attempt_at", "old_failed_id", "outbox_deleted"),
    ("notification_outbox", "sent_at", "old_sent_id", "outbox_deleted"),
    ("notification_outbox", "created_at", "old_failed_id", "outbox_deleted"),
    ("bot_binding_requests", "resolved_at", "req_old_rejected_id", "binding_requests_deleted"),
    ("bot_bindings", "binding_code", "ph_expired_id", "binding_placeholders_deleted"),
])
def test_same_status_retention_edits_after_scan_are_preserved(tmp_path, monkeypatch, table, column, id_key, metric):
    from checkin_app.core import maintenance as mod

    now = datetime(2026, 12, 3, 6, 0, tzinfo=UTC)
    db_path, _, ids = _seed_db(tmp_path, now)
    identifier = ids[id_key]
    with sqlite3.connect(db_path) as other:
        if table == "notification_outbox" and column in {"sent_at", "created_at"}:
            other.execute("UPDATE notification_outbox SET last_attempt_at = NULL WHERE id = ?", (identifier,))
        if table == "notification_outbox" and column == "created_at":
            other.execute("UPDATE notification_outbox SET sent_at = NULL WHERE id = ?", (identifier,))
    original_batch = mod._run_batch_transaction
    mutated = False
    replacement = "rotated-invitation-code" if column == "binding_code" else now.isoformat()

    def change_candidate():
        nonlocal mutated
        assert not mutated
        mutated = True
        with sqlite3.connect(db_path) as writer:
            writer.execute(f'UPDATE "{table}" SET "{column}" = ? WHERE id = ?', (replacement, identifier))

    def race_between_scan_and_batch(con, fn):
        if not mutated and fn.__name__ == {
            "run_logs": "_apply_run_logs", "notification_outbox": "_apply_outbox",
            "bot_binding_requests": "_apply_reqs", "bot_bindings": "_apply_placeholders",
        }[table]:
            change_candidate()
        return original_batch(con, fn)

    monkeypatch.setattr(mod, "_run_batch_transaction", race_between_scan_and_batch)
    before = maintain_database(db_path, clock=lambda: now)
    report = maintain_database(db_path, apply=True, backup_confirmed=True, clock=lambda: now)
    assert mutated
    assert report["skipped"]["concurrent_changes"] == 1
    assert report["counts"][metric] == before["counts"][metric] - 1
    with sqlite3.connect(db_path) as con:
        row = con.execute(f'SELECT "{column}" FROM "{table}" WHERE id = ?', (identifier,)).fetchone()
        assert row is not None and row[0] == replacement
        if table == "run_logs":
            assert json.loads(con.execute("SELECT traces FROM run_logs WHERE id = ?", (identifier,)).fetchone()[0])


def test_batch_failure_rolls_back_atomically_with_sanitized_error(tmp_path):
    now = datetime(2026, 12, 3, 6, 0, tzinfo=UTC)
    db_path, _, ids = _seed_db(tmp_path, now)

    # Add a second old run_log and install a SQLite trigger that aborts on the second row
    con = sqlite3.connect(db_path)
    old_ts = (now - timedelta(days=125)).isoformat()
    con.execute(
        "INSERT INTO run_logs (account_id, site_key, status, message, trigger, domain_used, reward, balance_delta, usage, traces, evidence, started_at, finished_at, created_at) "
        "VALUES (?, 'agentrouter', 'success', 'ok2', 'manual', '', 5, 5, 0, '[{\"status\":200}]', '{\"reward_confirmed\":5}', ?, ?, ?)",
        (ids["account_id"], old_ts, old_ts, old_ts),
    )
    second_run_id = con.execute("SELECT last_insert_rowid()").fetchone()[0]
    con.execute(
        f"CREATE TRIGGER fail_second_prune BEFORE UPDATE ON run_logs "
        f"WHEN NEW.id = {second_run_id} BEGIN SELECT RAISE(ABORT, 'SECRET_INTERNAL_TRIGGER_TOKEN'); END;"
    )
    con.commit()
    con.close()

    with pytest.raises(MaintenanceError) as exc:
        maintain_database(db_path, apply=True, backup_confirmed=True, clock=lambda: now)
    assert "SECRET_INTERNAL_TRIGGER_TOKEN" not in str(exc.value)
    assert "rolled back" in str(exc.value)

    # Verify the first run_log in the same batch was completely rolled back!
    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    first = con.execute("SELECT traces, evidence FROM run_logs WHERE id=?", (ids["old_run_id"],)).fetchone()
    con.close()
    assert len(json.loads(first["traces"])) == 1
    assert "traces_pruned" not in json.loads(first["evidence"])


def test_passive_checkpoint_reports_busy_honestly_without_blocking(tmp_path):
    now = datetime(2026, 12, 3, 6, 0, tzinfo=UTC)
    db_path, _, _ = _seed_db(tmp_path, now)

    # Hold an open read snapshot on WAL before apply writes so PASSIVE checkpoint sees a busy reader.
    reader = sqlite3.connect(db_path, isolation_level=None, timeout=10)
    reader.execute("BEGIN")
    reader.execute("SELECT COUNT(*) FROM run_logs").fetchone()
    try:
        busy_report = maintain_database(
            db_path,
            policy=MaintenancePolicy(checkpoint=True),
            apply=True,
            backup_confirmed=True,
            clock=lambda: now,
        )
        cp = busy_report["checkpoint"]
        assert cp["requested"] is True
        assert cp["executed"] is True
        assert cp["mode"] == "PASSIVE"
        # Reader blocks full checkpoint: must report busy/incomplete honestly rather than blocking or faking ok.
        assert cp["busy"] is True or cp["checkpointed_frames"] < cp["log_frames"]
        assert cp["completed"] is False
    finally:
        reader.execute("ROLLBACK")
        reader.close()

    # Once reader releases snapshot, PASSIVE checkpoint succeeds cleanly.
    clean_report = maintain_database(
        db_path,
        policy=MaintenancePolicy(checkpoint=True),
        apply=True,
        backup_confirmed=True,
        clock=lambda: now,
    )
    cp2 = clean_report["checkpoint"]
    assert cp2["executed"] is True
    assert cp2["mode"] == "PASSIVE"
    assert cp2["busy"] is False
    assert cp2["completed"] is True


def test_legacy_schema_without_last_attempt_at_or_binding_requests_never_migrates(tmp_path):
    now = datetime(2026, 12, 3, 6, 0, tzinfo=UTC)
    db_path = tmp_path / "legacy.db"
    con = sqlite3.connect(db_path)
    con.executescript(
        """
        CREATE TABLE sites (id INTEGER PRIMARY KEY, key TEXT);
        CREATE TABLE accounts (id INTEGER PRIMARY KEY, site_key TEXT, secret_cipher BLOB);
        CREATE TABLE run_logs (id INTEGER PRIMARY KEY, traces TEXT, evidence TEXT, started_at TEXT, finished_at TEXT, created_at TEXT);
        CREATE TABLE notification_outbox (id INTEGER PRIMARY KEY, status TEXT, created_at TEXT, sent_at TEXT);
        CREATE TABLE bot_bindings (id INTEGER PRIMARY KEY, enabled INTEGER, binding_code TEXT, expires_at TEXT);
        CREATE TABLE app_settings (key TEXT PRIMARY KEY, value TEXT);
        """
    )
    old_ts = (now - timedelta(days=50)).isoformat()
    con.execute("INSERT INTO notification_outbox (status, created_at, sent_at) VALUES ('sent', ?, ?)", (old_ts, old_ts))
    con.execute("INSERT INTO notification_outbox (status, created_at, sent_at) VALUES ('pending', ?, NULL)", (old_ts,))
    con.commit()
    con.close()

    report = maintain_database(db_path, apply=True, backup_confirmed=True, clock=lambda: now)
    assert report["counts"]["outbox_deleted"] == 1
    assert report["counts"]["binding_requests_deleted"] == 0

    con = sqlite3.connect(db_path)
    tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    outbox_cols = {r[1] for r in con.execute("PRAGMA table_info(notification_outbox)").fetchall()}
    remaining = [r[0] for r in con.execute("SELECT status FROM notification_outbox").fetchall()]
    con.close()
    assert "bot_binding_requests" not in tables
    assert "last_attempt_at" not in outbox_cols
    assert remaining == ["pending"]


def test_cli_apply_with_backup_confirmed_and_checkpoint_end_to_end(tmp_path):
    now = datetime(2026, 12, 3, 6, 0, tzinfo=UTC)
    db_path, _, _ = _seed_db(tmp_path, now)
    proc = subprocess.run(
        [
            sys.executable,
            str(SCRIPT_PATH),
            "--database",
            str(db_path),
            "--apply",
            "--backup-confirmed",
            "--checkpoint",
            "--batch-size",
            "100",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    result = json.loads(proc.stdout)
    assert result["mode"] == "apply"
    assert result["counts"]["run_logs_traces_pruned"] == 1
    assert result["counts"]["outbox_deleted"] == 2
    assert result["checkpoint"]["executed"] is True
    assert result["checkpoint"]["mode"] == "PASSIVE"


@pytest.mark.parametrize("sidecar", ["wal", "shm"])
def test_dry_run_rejects_incomplete_wal_copy_before_sqlite_opens(tmp_path, monkeypatch, sidecar):
    from checkin_app.core import maintenance as mod

    now = datetime(2026, 12, 3, 6, 0, tzinfo=UTC)
    source, _, ids = _seed_db(tmp_path / "source", now)
    writer = sqlite3.connect(source)
    try:
        writer.execute("UPDATE accounts SET name = 'live-wal' WHERE id = ?", (ids["account_id"],))
        writer.commit()
        copied = tmp_path / "copied.db"
        companion = Path(f"{copied}-{sidecar}")
        missing = Path(f"{copied}-{'shm' if sidecar == 'wal' else 'wal'}")
        shutil.copyfile(source, copied)
        shutil.copyfile(Path(f"{source}-{sidecar}"), companion)
        before_db, before_sidecar = copied.read_bytes(), companion.read_bytes()

        def unexpected_connect(*args, **kwargs):
            raise AssertionError("incomplete WAL copy must be rejected before SQLite opens it")

        monkeypatch.setattr(mod.sqlite3, "connect", unexpected_connect)
        with pytest.raises(MaintenanceError, match="Incomplete SQLite WAL sidecars"):
            maintain_database(copied, clock=lambda: now)
        assert copied.read_bytes() == before_db
        assert companion.read_bytes() == before_sidecar
        assert not missing.exists()
    finally:
        writer.close()


def test_immutable_dry_run_fails_closed_on_concurrent_wal_write(tmp_path, monkeypatch):
    now = datetime(2026, 12, 3, 6, 0, tzinfo=UTC)
    db_path, _, ids = _seed_db(tmp_path, now)
    assert not Path(f"{db_path}-wal").exists()

    from checkin_app.core import maintenance as mod

    original_inspect = mod._inspect_schema
    writer: list[sqlite3.Connection] = []

    def inspect_then_write_wal(con):
        result = original_inspect(con)
        # Concurrent process starts writing WAL while immutable dry-run is open.
        w = sqlite3.connect(db_path, timeout=10)
        w.execute(
            "INSERT INTO notification_outbox (run_id, channel_id, channel_kind, payload, status, retry_count, created_at) "
            "VALUES (?, ?, 'telegram', '{}', 'sent', 0, ?)",
            (ids["old_run_id"], ids["channel_id"], (now - timedelta(days=50)).isoformat()),
        )
        w.commit()
        writer.append(w)
        return result

    monkeypatch.setattr(mod, "_inspect_schema", inspect_then_write_wal)
    try:
        with pytest.raises(MaintenanceError, match="changed concurrently"):
            maintain_database(db_path, apply=False, clock=lambda: now)
    finally:
        for w in writer:
            w.close()


def test_strict_json_skips_recursion_error_nan_infinity_and_empty_string_evidence(tmp_path):
    now = datetime(2026, 12, 3, 6, 0, tzinfo=UTC)
    db_path, _, ids = _seed_db(tmp_path, now)
    old_ts = (now - timedelta(days=120)).isoformat()

    con = sqlite3.connect(db_path)
    # Remove the single valid old_run trace so we test strictly the 4 malformed cases.
    con.execute("UPDATE run_logs SET traces='[]' WHERE id=?", (ids["old_run_id"],))
    deep_traces = "[" * 50000 + "]" * 50000
    cases = [
        (deep_traces, "{}"),
        ('[{"status":200}]', '{"reward_confirmed": NaN}'),
        ('[{"status":200}]', '{"reward_confirmed": Infinity}'),
        ('[{"status":200}]', ""),
    ]
    inserted_ids = []
    for raw_traces, raw_evidence in cases:
        con.execute(
            "INSERT INTO run_logs (account_id, site_key, status, message, trigger, domain_used, reward, balance_delta, usage, traces, evidence, started_at, finished_at, created_at) "
            "VALUES (?, 'agentrouter', 'failed', 'bad-json', 'manual', '', 0, 0, 0, ?, ?, ?, ?, ?)",
            (ids["account_id"], raw_traces, raw_evidence, old_ts, old_ts, old_ts),
        )
        inserted_ids.append(con.execute("SELECT last_insert_rowid()").fetchone()[0])
    con.commit()
    con.close()

    report = maintain_database(db_path, apply=True, backup_confirmed=True, clock=lambda: now)
    assert report["counts"]["run_logs_traces_pruned"] == 0
    assert report["skipped"]["malformed_run_logs"] == 4

    con = sqlite3.connect(db_path)
    for row_id, (expected_traces, expected_evidence) in zip(inserted_ids, cases, strict=True):
        got_traces, got_evidence = con.execute("SELECT traces, evidence FROM run_logs WHERE id=?", (row_id,)).fetchone()
        assert got_traces == expected_traces
        assert got_evidence == expected_evidence
    con.close()


def test_exact_row_cap_not_falsely_truncated_and_conflicts_count_toward_budget(tmp_path, monkeypatch):
    now = datetime(2026, 12, 3, 6, 0, tzinfo=UTC)
    db_path = tmp_path / "exact_cap.db"
    engine = init_db(create_db_engine(db_path))
    with Session(engine) as session:
        acc = AccountModel(name="a", site_key="agentrouter", secret_cipher=b"x")
        session.add(acc)
        session.flush()
        run = RunLogModel(account_id=acc.id, site_key="agentrouter", status="success", traces=[], evidence={}, started_at=now, finished_at=now, created_at=now)
        session.add(run)
        session.flush()
        old_ts = now - timedelta(days=50)
        for _ in range(100):
            session.add(NotificationOutboxModel(
                run_id=run.id, channel_id=None, channel_kind="telegram",
                payload={}, status="sent", created_at=old_ts, sent_at=old_ts, last_attempt_at=old_ts,
            ))
        session.commit()
    engine.dispose()

    # Exactly 100 eligible rows with max_total_rows=100 -> must NOT falsely report truncated=True.
    report = maintain_database(
        db_path,
        policy=MaintenancePolicy(batch_size=100, max_total_rows=100),
        apply=True,
        backup_confirmed=True,
        clock=lambda: now,
    )
    assert report["counts"]["outbox_deleted"] == 100
    assert report["truncated"] is False
    assert report["truncation_reason"] is None

    # Now insert 105 old outbox rows and simulate concurrent changes on the first 100 -> budget counts conflicts too.
    con = sqlite3.connect(db_path)
    old_iso = (now - timedelta(days=50)).isoformat()
    con.executemany(
        "INSERT INTO notification_outbox (run_id, channel_id, channel_kind, payload, status, retry_count, created_at, sent_at, last_attempt_at) "
        "VALUES (1, NULL, 'telegram', '{}', 'sent', 0, ?, ?, ?)",
        [(old_iso, old_iso, old_iso) for _ in range(105)],
    )
    con.commit()
    con.close()

    from checkin_app.core import maintenance as mod

    original_run_batch = mod._run_batch_transaction

    def always_conflict_batch(conn, fn):
        # Simulate every item in the batch encountering concurrent modification (0 done, 100 changed)
        return (0, 100)

    monkeypatch.setattr(mod, "_run_batch_transaction", always_conflict_batch)
    conflict_report = maintain_database(
        db_path,
        policy=MaintenancePolicy(batch_size=100, max_total_rows=100),
        apply=True,
        backup_confirmed=True,
        clock=lambda: now,
    )
    assert conflict_report["skipped"]["concurrent_changes"] == 100
    assert conflict_report["truncated"] is True
    assert conflict_report["truncation_reason"] == "max_total_rows"
    assert conflict_report["batches_committed"] == 1


def test_per_row_deadline_interrupts_inside_scan_loop(tmp_path):
    now = datetime(2026, 12, 3, 6, 0, tzinfo=UTC)
    db_path, _, ids = _seed_db(tmp_path, now)
    con = sqlite3.connect(db_path)
    old_iso = (now - timedelta(days=120)).isoformat()
    con.executemany(
        "INSERT INTO run_logs (account_id, site_key, status, message, trigger, domain_used, reward, balance_delta, usage, traces, evidence, started_at, finished_at, created_at) "
        "VALUES (?, 'agentrouter', 'success', 'old', 'manual', '', 0, 0, 0, '[{\"status\":200}]', '{}', ?, ?, ?)",
        [(ids["account_id"], old_iso, old_iso, old_iso) for _ in range(20)],
    )
    con.commit()
    con.close()

    # Deadline = 100.0 + 5.0 = 105.0; exceed deadline mid-way through scanning rows.
    calls = [0]

    def mid_scan_mono() -> float:
        calls[0] += 1
        return 100.0 if calls[0] <= 5 else 200.0

    report = maintain_database(
        db_path,
        policy=MaintenancePolicy(batch_size=100, max_duration_seconds=5.0),
        apply=False,
        clock=lambda: now,
        monotonic=mid_scan_mono,
    )
    assert report["truncated"] is True
    assert report["truncation_reason"] == "max_duration_seconds"
    assert report["counts"]["run_logs_traces_pruned"] < 21


