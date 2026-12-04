"""Conservative, explicit SQLite maintenance with dry-run default and bounded batches.

Design invariants:
- Dry-run is the default and opens SQLite in strict read-only URI mode without
  PRAGMA journal_mode changes, preventing any .db/-wal/-shm file creation.
- For cleanly closed WAL DBs without sidecars, immutable=1 prevents leftover
  -wal/-shm creation, paired with before/during/after file & sidecar verification
  that fails closed if any concurrent modification is detected.
- Never calls init_db() or runs schema migrations; refuses missing or unrecognized DBs.
- Apply mode requires explicit backup confirmation and executes small bounded
  BEGIN IMMEDIATE batches with wall-clock and row caps to avoid long writer locks.
- RunLog rows, rewards, dates and verification evidence are never deleted; only old
  HTTP traces are pruned to [] with evidence.traces_pruned = True (strict JSON:
  malformed, empty-string evidence, NaN/Infinity, and deeply nested JSON are skipped).
- Permanently preserves bot_messages, batch_runs, batch_items and app_settings so
  idempotency keys and notification seed tombstones can never replay or resurrect.
- Never runs blocking TRUNCATE checkpoints; optional checkpoint uses PASSIVE mode
  and reports busy frames honestly.
"""

from __future__ import annotations

import json
import math
import os
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

_SQLITE_MAGIC = b"SQLite format 3\x00"
_REQUIRED_TABLES: dict[str, frozenset[str]] = {
    "sites": frozenset({"id", "key"}),
    "accounts": frozenset({"id", "site_key", "secret_cipher"}),
    "run_logs": frozenset({"id", "traces", "evidence", "started_at", "finished_at", "created_at"}),
    "notification_outbox": frozenset({"id", "status", "created_at", "sent_at"}),
    "bot_bindings": frozenset({"id", "enabled", "binding_code", "expires_at"}),
    "app_settings": frozenset({"key", "value"}),
}
_OPTIONAL_BINDING_REQUEST_COLS = frozenset({"id", "status", "expires_at", "resolved_at"})
_TERMINAL_OUTBOX_STATUSES = frozenset({"sent", "failed"})
_DELETABLE_REQUEST_STATUSES = frozenset({"issued", "rejected", "approved", "pending"})
_PRESERVED_TABLES = ("bot_messages", "batch_runs", "batch_items", "app_settings", "run_logs_rows")


class MaintenanceError(RuntimeError):
    """Fixed, sanitized maintenance error without raw DB paths, rows or secrets."""


@dataclass(frozen=True)
class MaintenancePolicy:
    trace_retention_days: int = 90
    outbox_retention_days: int = 30
    binding_request_retention_days: int = 7
    binding_placeholder_retention_days: int = 1
    batch_size: int = 200
    max_total_rows: int = 20_000
    max_duration_seconds: float = 30.0
    checkpoint: bool = False

    def __post_init__(self) -> None:
        for name in (
            "trace_retention_days",
            "outbox_retention_days",
            "binding_request_retention_days",
            "binding_placeholder_retention_days",
        ):
            val = getattr(self, name)
            if type(val) is not int or val < 1 or val > 36500:
                raise MaintenanceError("Invalid retention days configuration.")
        if type(self.batch_size) is not int or not 100 <= self.batch_size <= 1000:
            raise MaintenanceError("Batch size must be an integer between 100 and 1000.")
        if type(self.max_total_rows) is not int or self.max_total_rows < 1:
            raise MaintenanceError("Maximum row limit must be a positive integer.")
        if (
            isinstance(self.max_duration_seconds, bool)
            or not isinstance(self.max_duration_seconds, (int, float))
            or not math.isfinite(self.max_duration_seconds)
            or self.max_duration_seconds <= 0
        ):
            raise MaintenanceError("Maximum duration must be a positive finite number.")
        if type(self.checkpoint) is not bool:
            raise MaintenanceError("Checkpoint flag must be a boolean.")


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _parse_utc(raw: Any) -> datetime | None:
    if raw is None:
        return None
    if isinstance(raw, datetime):
        return _utc(raw)
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return _utc(parsed)


def _reject_json_constant(token: str) -> Any:
    raise ValueError("Non-standard JSON constant")


def _parse_json_strict(raw: Any) -> Any:
    """Parse strict RFC 8259 JSON strings; reject NaN/Infinity, empty strings and non-strings."""
    if not isinstance(raw, str):
        raise ValueError("Expected JSON string")
    return json.loads(raw, parse_constant=_reject_json_constant)


def _validate_existing_file(database: Path | str) -> Path:
    try:
        path = Path(database)
    except TypeError:
        raise MaintenanceError("Invalid database path.") from None
    if not path.exists():
        raise MaintenanceError("Database file does not exist; maintenance never creates a new database.")
    if not path.is_file():
        raise MaintenanceError("Database path is not a regular file.")
    try:
        return path.resolve(strict=True)
    except OSError:
        raise MaintenanceError("Unable to resolve database file path.") from None


def _is_wal_header(resolved: Path) -> bool:
    try:
        with resolved.open("rb") as fh:
            header = fh.read(20)
    except OSError:
        raise MaintenanceError("Unable to read database header.") from None
    if len(header) < 20 or header[:16] != _SQLITE_MAGIC:
        return False
    # SQLite header byte 18 (file format write version) and 19 (read version): 2 = WAL.
    return header[18] == 2 or header[19] == 2


def _db_snapshot(resolved: Path) -> tuple[int, int, int, int, bool, bool]:
    try:
        st = os.stat(resolved)
    except OSError:
        raise MaintenanceError("Unable to stat database file.") from None
    wal_exists = Path(f"{resolved}-wal").exists()
    shm_exists = Path(f"{resolved}-shm").exists()
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, wal_exists, shm_exists)


def _verify_immutable_unchanged(
    resolved: Path,
    expected: tuple[int, int, int, int, bool, bool] | None,
) -> None:
    if expected is None:
        return
    current = _db_snapshot(resolved)
    if current != expected:
        raise MaintenanceError(
            "Database changed concurrently during immutable read-only dry-run; aborting rather than returning a stale plan."
        )


def _open_connection(
    resolved: Path,
    *,
    apply: bool,
) -> tuple[sqlite3.Connection, tuple[int, int, int, int, bool, bool] | None]:
    immutable_snapshot: tuple[int, int, int, int, bool, bool] | None = None
    if apply:
        uri = f"{resolved.as_uri()}?mode=rw"
    else:
        snap = _db_snapshot(resolved)
        _, _, _, _, wal_exists, shm_exists = snap
        # A lone sidecar is an incomplete WAL snapshot. Plain mode=ro may
        # create the missing companion, while immutable=1 could ignore commits.
        # Refuse before SQLite opens anything; use a verified backup instead.
        if wal_exists != shm_exists:
            raise MaintenanceError(
                "Incomplete SQLite WAL sidecars; use a consistent database or verified backup for dry-run."
            )
        # Non-WAL files never create -wal/-shm under ?mode=ro and keep normal shared locks.
        # WAL files with existing sidecars use plain ?mode=ro to see live WAL frames.
        # Cleanly closed WAL files without sidecars use ?mode=ro&immutable=1 to avoid
        # creating leftover -wal/-shm files, guarded by fail-closed snapshot checks.
        if not wal_exists and not shm_exists and _is_wal_header(resolved):
            uri = f"{resolved.as_uri()}?mode=ro&immutable=1"
            immutable_snapshot = snap
        else:
            uri = f"{resolved.as_uri()}?mode=ro"
    try:
        # isolation_level=None gives explicit BEGIN IMMEDIATE / COMMIT / ROLLBACK control.
        con = sqlite3.connect(uri, uri=True, timeout=10, isolation_level=None)
    except sqlite3.Error:
        raise MaintenanceError("Unable to open database file with requested access mode.") from None
    con.row_factory = sqlite3.Row
    try:
        if apply:
            con.execute("PRAGMA foreign_keys = ON")
            con.execute("PRAGMA busy_timeout = 10000")
        else:
            con.execute("PRAGMA query_only = ON")
            _verify_immutable_unchanged(resolved, immutable_snapshot)
    except MaintenanceError:
        con.close()
        raise
    except sqlite3.Error:
        con.close()
        raise MaintenanceError("Unable to initialize database connection settings.") from None
    return con, immutable_snapshot


def _inspect_schema(con: sqlite3.Connection) -> tuple[bool, bool]:
    """Validate this is a recognized checkin database; never create or migrate tables.

    Returns (outbox_has_last_attempt_at, has_binding_requests_table).
    """
    try:
        tables = {
            row["name"]
            for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
    except sqlite3.Error:
        raise MaintenanceError("Target file is not a valid SQLite database.") from None

    if not set(_REQUIRED_TABLES).issubset(tables):
        raise MaintenanceError("Target database is not a recognized checkin database.")

    outbox_has_attempt = False
    try:
        for table, required_cols in _REQUIRED_TABLES.items():
            cols = {row["name"] for row in con.execute(f'PRAGMA table_info("{table}")').fetchall()}
            if not required_cols.issubset(cols):
                raise MaintenanceError("Target database schema is unrecognized or incomplete.")
            if table == "notification_outbox":
                outbox_has_attempt = "last_attempt_at" in cols

        has_binding_requests = "bot_binding_requests" in tables
        if has_binding_requests:
            req_cols = {row["name"] for row in con.execute('PRAGMA table_info("bot_binding_requests")').fetchall()}
            if not _OPTIONAL_BINDING_REQUEST_COLS.issubset(req_cols):
                raise MaintenanceError("Target database schema is unrecognized or incomplete.")
    except MaintenanceError:
        raise
    except sqlite3.Error:
        raise MaintenanceError("Failed to inspect target database schema.") from None

    return outbox_has_attempt, has_binding_requests


def _run_batch_transaction(
    con: sqlite3.Connection,
    fn: Callable[[sqlite3.Connection], tuple[int, int]],
) -> tuple[int, int]:
    """Run one bounded write batch inside BEGIN IMMEDIATE with guaranteed rollback."""
    try:
        con.execute("BEGIN IMMEDIATE")
    except sqlite3.Error:
        raise MaintenanceError("Unable to acquire database write lock for maintenance batch.") from None
    try:
        applied, concurrent = fn(con)
        con.execute("COMMIT")
        return applied, concurrent
    except MaintenanceError:
        try:
            con.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    except Exception:
        try:
            con.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise MaintenanceError("Maintenance batch failed and was rolled back.") from None


def _run_passive_checkpoint(con: sqlite3.Connection) -> dict[str, Any]:
    try:
        row = con.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
    except sqlite3.Error:
        raise MaintenanceError("WAL passive checkpoint failed.") from None
    if row is None or len(row) < 3:
        raise MaintenanceError("WAL passive checkpoint returned unexpected result.")
    busy, log_frames, checkpointed_frames = int(row[0]), int(row[1]), int(row[2])
    if log_frames < 0 or checkpointed_frames < 0:
        return {
            "requested": True,
            "executed": True,
            "mode": "PASSIVE",
            "busy": bool(busy),
            "log_frames": log_frames,
            "checkpointed_frames": checkpointed_frames,
            "completed": False,
            "note": "not_wal_mode",
        }
    completed = busy == 0 and checkpointed_frames >= log_frames
    return {
        "requested": True,
        "executed": True,
        "mode": "PASSIVE",
        "busy": bool(busy),
        "log_frames": log_frames,
        "checkpointed_frames": checkpointed_frames,
        "completed": completed,
        "note": "ok" if completed else "busy_or_partial",
    }


def maintain_database(
    database: Path | str,
    *,
    policy: MaintenancePolicy | None = None,
    apply: bool = False,
    backup_confirmed: bool = False,
    clock: Callable[[], datetime] | None = None,
    monotonic: Callable[[], float] | None = None,
) -> dict[str, Any]:
    """Plan (dry-run) or execute conservative bounded maintenance on a checkin SQLite DB."""
    cfg = policy if policy is not None else MaintenancePolicy()
    if type(apply) is not bool or type(backup_confirmed) is not bool:
        raise MaintenanceError("Invalid execution mode flags.")
    if apply and not backup_confirmed:
        raise MaintenanceError("Refusing to write without explicit backup confirmation (--backup-confirmed).")

    resolved = _validate_existing_file(database)
    now = _utc((clock or (lambda: datetime.now(UTC)))())
    mono = monotonic or time.monotonic
    deadline = mono() + cfg.max_duration_seconds

    trace_cutoff = now - timedelta(days=cfg.trace_retention_days)
    outbox_cutoff = now - timedelta(days=cfg.outbox_retention_days)
    req_cutoff = now - timedelta(days=cfg.binding_request_retention_days)
    placeholder_cutoff = now - timedelta(days=cfg.binding_placeholder_retention_days)

    counts = {
        "run_logs_traces_pruned": 0,
        "outbox_deleted": 0,
        "binding_requests_deleted": 0,
        "binding_placeholders_deleted": 0,
    }
    skipped = {
        "malformed_run_logs": 0,
        "concurrent_changes": 0,
    }
    batches_committed = 0
    total_budget_used = 0
    truncated = False
    truncation_reason: str | None = None

    def deadline_exceeded() -> bool:
        nonlocal truncated, truncation_reason
        if mono() >= deadline:
            truncated = True
            truncation_reason = truncation_reason or "max_duration_seconds"
            return True
        return False

    def mark_row_truncated() -> None:
        nonlocal truncated, truncation_reason
        truncated = True
        truncation_reason = truncation_reason or "max_total_rows"

    con, immutable_snapshot = _open_connection(resolved, apply=apply)
    try:
        outbox_has_attempt, has_binding_requests = _inspect_schema(con)
        _verify_immutable_unchanged(resolved, immutable_snapshot)

        # 1. Prune old run_logs.traces -> [] while preserving every row, reward, date & evidence.
        # Scan lightweight timestamp columns first; fetch large traces/evidence only for old candidates.
        last_id = 0
        while not truncated and not deadline_exceeded():
            scan_limit = max(cfg.batch_size, 500)
            try:
                meta_rows = con.execute(
                    "SELECT id, started_at, finished_at, created_at "
                    "FROM run_logs WHERE id > ? AND traces IS NOT NULL AND traces != '[]' "
                    "ORDER BY id ASC LIMIT ?",
                    (last_id, scan_limit),
                ).fetchall()
            except sqlite3.Error:
                raise MaintenanceError("Failed to scan run_logs during maintenance.") from None
            _verify_immutable_unchanged(resolved, immutable_snapshot)
            if not meta_rows:
                break

            remaining = cfg.max_total_rows - total_budget_used
            batch_cap = min(cfg.batch_size, remaining)
            candidate_ids: list[int] = []
            # Collect up to batch_cap + 1 when near the row limit so we know whether more work remains.
            collect_limit = batch_cap + 1 if remaining <= cfg.batch_size else batch_cap
            for row in meta_rows:
                if deadline_exceeded():
                    break
                row_id = int(row["id"])
                event_at = _parse_utc(row["finished_at"]) or _parse_utc(row["started_at"]) or _parse_utc(row["created_at"])
                if event_at is None or event_at >= trace_cutoff:
                    last_id = row_id
                    continue
                if len(candidate_ids) < collect_limit:
                    candidate_ids.append(row_id)
                    if len(candidate_ids) <= batch_cap:
                        last_id = row_id
                if len(candidate_ids) >= collect_limit:
                    break

            if not candidate_ids:
                continue

            placeholders = ",".join("?" for _ in candidate_ids)
            try:
                detail_rows = con.execute(
                    f"SELECT id, traces, evidence, started_at, finished_at, created_at "
                    f"FROM run_logs WHERE id IN ({placeholders}) ORDER BY id ASC",
                    candidate_ids,
                ).fetchall()
            except sqlite3.Error:
                raise MaintenanceError("Failed to load run_logs candidates during maintenance.") from None
            _verify_immutable_unchanged(resolved, immutable_snapshot)

            batch: list[tuple[int, str, str | None, str, Any, Any, Any]] = []
            overflow_valid = False
            for row in detail_rows:
                if deadline_exceeded():
                    break
                row_id = int(row["id"])
                event_at = _parse_utc(row["finished_at"]) or _parse_utc(row["started_at"]) or _parse_utc(row["created_at"])
                if event_at is None or event_at >= trace_cutoff:
                    last_id = max(last_id, row_id)
                    continue
                raw_traces = row["traces"]
                try:
                    parsed_traces = _parse_json_strict(raw_traces)
                except (ValueError, TypeError, RecursionError):
                    skipped["malformed_run_logs"] += 1
                    last_id = max(last_id, row_id)
                    continue
                if not isinstance(parsed_traces, list):
                    skipped["malformed_run_logs"] += 1
                    last_id = max(last_id, row_id)
                    continue
                if len(parsed_traces) == 0:
                    last_id = max(last_id, row_id)
                    continue
                raw_evidence = row["evidence"]
                if raw_evidence is None:
                    evidence_obj: dict[str, Any] = {}
                else:
                    try:
                        parsed_evidence = _parse_json_strict(raw_evidence)
                    except (ValueError, TypeError, RecursionError):
                        skipped["malformed_run_logs"] += 1
                        last_id = max(last_id, row_id)
                        continue
                    if not isinstance(parsed_evidence, dict):
                        skipped["malformed_run_logs"] += 1
                        last_id = max(last_id, row_id)
                        continue
                    evidence_obj = dict(parsed_evidence)
                evidence_obj["traces_pruned"] = True
                try:
                    encoded_evidence = json.dumps(
                        evidence_obj, ensure_ascii=False, separators=(",", ":"), allow_nan=False
                    )
                except (ValueError, TypeError, RecursionError):
                    skipped["malformed_run_logs"] += 1
                    last_id = max(last_id, row_id)
                    continue
                if len(batch) < batch_cap:
                    batch.append((row_id, raw_traces, raw_evidence, encoded_evidence,
                                  row["started_at"], row["finished_at"], row["created_at"]))
                    last_id = max(last_id, row_id)
                else:
                    overflow_valid = True
                    break

            if batch:
                if apply:
                    def _apply_run_logs(conn: sqlite3.Connection, items=batch) -> tuple[int, int]:
                        done = 0
                        changed = 0
                        for item_id, orig_traces, orig_evidence, new_evidence, orig_start, orig_finish, orig_created in items:
                            cur = conn.execute(
                                "UPDATE run_logs SET traces = '[]', evidence = ? "
                                "WHERE id = ? AND traces IS ? AND evidence IS ? "
                                "AND started_at IS ? AND finished_at IS ? AND created_at IS ?",
                                (new_evidence, item_id, orig_traces, orig_evidence,
                                 orig_start, orig_finish, orig_created),
                            )
                            if cur.rowcount == 1:
                                done += 1
                            else:
                                changed += 1
                        return done, changed

                    done, changed = _run_batch_transaction(con, _apply_run_logs)
                    batches_committed += 1
                    counts["run_logs_traces_pruned"] += done
                    skipped["concurrent_changes"] += changed
                    total_budget_used += done + changed
                else:
                    counts["run_logs_traces_pruned"] += len(batch)
                    total_budget_used += len(batch)

            if overflow_valid and total_budget_used >= cfg.max_total_rows:
                mark_row_truncated()
                break

        # 2. Delete old terminal notification_outbox rows (never pending).
        last_id = 0
        outbox_cols = "id, status, created_at, sent_at, last_attempt_at" if outbox_has_attempt else "id, status, created_at, sent_at"
        while not truncated and not deadline_exceeded():
            scan_limit = max(cfg.batch_size, 500)
            try:
                rows = con.execute(
                    f"SELECT {outbox_cols} FROM notification_outbox "
                    "WHERE id > ? AND status IN ('sent', 'failed') ORDER BY id ASC LIMIT ?",
                    (last_id, scan_limit),
                ).fetchall()
            except sqlite3.Error:
                raise MaintenanceError("Failed to scan notification_outbox during maintenance.") from None
            _verify_immutable_unchanged(resolved, immutable_snapshot)
            if not rows:
                break

            remaining = cfg.max_total_rows - total_budget_used
            batch_cap = min(cfg.batch_size, remaining)
            batch_outbox: list[tuple[int, str, Any, Any, Any]] = []
            overflow_valid = False
            for row in rows:
                if deadline_exceeded():
                    break
                row_id = int(row["id"])
                status = row["status"]
                if status not in _TERMINAL_OUTBOX_STATUSES:
                    last_id = row_id
                    continue
                attempt_at = _parse_utc(row["last_attempt_at"]) if outbox_has_attempt else None
                event_at = attempt_at or _parse_utc(row["sent_at"]) or _parse_utc(row["created_at"])
                if event_at is None or event_at >= outbox_cutoff:
                    last_id = row_id
                    continue
                if len(batch_outbox) < batch_cap:
                    batch_outbox.append((row_id, status, row["created_at"], row["sent_at"],
                                         row["last_attempt_at"] if outbox_has_attempt else None))
                    last_id = row_id
                else:
                    if remaining <= cfg.batch_size:
                        overflow_valid = True
                    break

            if batch_outbox:
                if apply:
                    def _apply_outbox(conn: sqlite3.Connection, items=batch_outbox) -> tuple[int, int]:
                        done = 0
                        changed = 0
                        for item_id, orig_status, orig_created, orig_sent, orig_attempt in items:
                            sql = (
                                "DELETE FROM notification_outbox "
                                "WHERE id = ? AND status = ? AND status IN ('sent', 'failed') "
                                "AND created_at IS ? AND sent_at IS ?"
                            )
                            params = (item_id, orig_status, orig_created, orig_sent)
                            if outbox_has_attempt:
                                sql += " AND last_attempt_at IS ?"
                                params += (orig_attempt,)
                            cur = conn.execute(sql, params)
                            if cur.rowcount == 1:
                                done += 1
                            else:
                                changed += 1
                        return done, changed

                    done, changed = _run_batch_transaction(con, _apply_outbox)
                    batches_committed += 1
                    counts["outbox_deleted"] += done
                    skipped["concurrent_changes"] += changed
                    total_budget_used += done + changed
                else:
                    counts["outbox_deleted"] += len(batch_outbox)
                    total_budget_used += len(batch_outbox)

            if overflow_valid and total_budget_used >= cfg.max_total_rows:
                mark_row_truncated()
                break

        # 3. Delete expired/resolved bot_binding_requests (never delete valid unexpired pending approvals).
        if has_binding_requests:
            last_id = 0
            while not truncated and not deadline_exceeded():
                scan_limit = max(cfg.batch_size, 500)
                try:
                    rows = con.execute(
                        "SELECT id, status, expires_at, resolved_at FROM bot_binding_requests "
                        "WHERE id > ? ORDER BY id ASC LIMIT ?",
                        (last_id, scan_limit),
                    ).fetchall()
                except sqlite3.Error:
                    raise MaintenanceError("Failed to scan bot_binding_requests during maintenance.") from None
                _verify_immutable_unchanged(resolved, immutable_snapshot)
                if not rows:
                    break

                remaining = cfg.max_total_rows - total_budget_used
                batch_cap = min(cfg.batch_size, remaining)
                batch_reqs: list[tuple[int, str, Any, Any]] = []
                overflow_valid = False
                for row in rows:
                    if deadline_exceeded():
                        break
                    row_id = int(row["id"])
                    status = row["status"]
                    if status not in _DELETABLE_REQUEST_STATUSES:
                        last_id = row_id
                        continue
                    expires_at = _parse_utc(row["expires_at"])
                    if expires_at is None or expires_at >= now or expires_at >= req_cutoff:
                        # Unexpired pending approvals (and anything inside retention) are never removed.
                        last_id = row_id
                        continue
                    if status in {"rejected", "approved"} and row["resolved_at"] is not None:
                        resolved_at = _parse_utc(row["resolved_at"])
                        if resolved_at is None or resolved_at >= req_cutoff:
                            last_id = row_id
                            continue
                    if len(batch_reqs) < batch_cap:
                        batch_reqs.append((row_id, status, row["expires_at"], row["resolved_at"]))
                        last_id = row_id
                    else:
                        if remaining <= cfg.batch_size:
                            overflow_valid = True
                        break

                if batch_reqs:
                    if apply:
                        def _apply_reqs(conn: sqlite3.Connection, items=batch_reqs) -> tuple[int, int]:
                            done = 0
                            changed = 0
                            for item_id, orig_status, orig_expires, orig_resolved in items:
                                cur = conn.execute(
                                    "DELETE FROM bot_binding_requests "
                                    "WHERE id = ? AND status = ? AND expires_at IS ? AND resolved_at IS ?",
                                    (item_id, orig_status, orig_expires, orig_resolved),
                                )
                                if cur.rowcount == 1:
                                    done += 1
                                else:
                                    changed += 1
                            return done, changed

                        done, changed = _run_batch_transaction(con, _apply_reqs)
                        batches_committed += 1
                        counts["binding_requests_deleted"] += done
                        skipped["concurrent_changes"] += changed
                        total_budget_used += done + changed
                    else:
                        counts["binding_requests_deleted"] += len(batch_reqs)
                        total_budget_used += len(batch_reqs)

                if overflow_valid and total_budget_used >= cfg.max_total_rows:
                    mark_row_truncated()
                    break

        # 4. Delete unconsumed expired bot_bindings placeholders (enabled=0 AND binding_code IS NOT NULL).
        last_id = 0
        while not truncated and not deadline_exceeded():
            scan_limit = max(cfg.batch_size, 500)
            try:
                rows = con.execute(
                    "SELECT id, enabled, binding_code, expires_at FROM bot_bindings "
                    "WHERE id > ? AND enabled = 0 AND binding_code IS NOT NULL AND binding_code != '' "
                    "AND expires_at IS NOT NULL ORDER BY id ASC LIMIT ?",
                    (last_id, scan_limit),
                ).fetchall()
            except sqlite3.Error:
                raise MaintenanceError("Failed to scan bot_bindings during maintenance.") from None
            _verify_immutable_unchanged(resolved, immutable_snapshot)
            if not rows:
                break

            remaining = cfg.max_total_rows - total_budget_used
            batch_cap = min(cfg.batch_size, remaining)
            batch_placeholders: list[tuple[int, Any, str]] = []
            overflow_valid = False
            for row in rows:
                if deadline_exceeded():
                    break
                row_id = int(row["id"])
                if bool(row["enabled"]) or not row["binding_code"]:
                    last_id = row_id
                    continue
                expires_at = _parse_utc(row["expires_at"])
                if expires_at is None or expires_at >= now or expires_at >= placeholder_cutoff:
                    last_id = row_id
                    continue
                if len(batch_placeholders) < batch_cap:
                    batch_placeholders.append((row_id, row["expires_at"], row["binding_code"]))
                    last_id = row_id
                else:
                    if remaining <= cfg.batch_size:
                        overflow_valid = True
                    break

            if batch_placeholders:
                if apply:
                    def _apply_placeholders(conn: sqlite3.Connection, items=batch_placeholders) -> tuple[int, int]:
                        done = 0
                        changed = 0
                        for item_id, orig_expires, orig_code in items:
                            cur = conn.execute(
                                "DELETE FROM bot_bindings "
                                "WHERE id = ? AND enabled = 0 AND binding_code IS ? "
                                "AND expires_at IS ?",
                                (item_id, orig_code, orig_expires),
                            )
                            if cur.rowcount == 1:
                                done += 1
                            else:
                                changed += 1
                        return done, changed

                    done, changed = _run_batch_transaction(con, _apply_placeholders)
                    batches_committed += 1
                    counts["binding_placeholders_deleted"] += done
                    skipped["concurrent_changes"] += changed
                    total_budget_used += done + changed
                else:
                    counts["binding_placeholders_deleted"] += len(batch_placeholders)
                    total_budget_used += len(batch_placeholders)

            if overflow_valid and total_budget_used >= cfg.max_total_rows:
                mark_row_truncated()
                break

        if cfg.checkpoint:
            if apply:
                checkpoint_report = _run_passive_checkpoint(con)
            else:
                checkpoint_report = {
                    "requested": True,
                    "executed": False,
                    "mode": "PASSIVE",
                    "busy": False,
                    "log_frames": None,
                    "checkpointed_frames": None,
                    "completed": False,
                    "note": "dry_run",
                }
        else:
            checkpoint_report = {
                "requested": False,
                "executed": False,
                "mode": None,
                "busy": False,
                "log_frames": None,
                "checkpointed_frames": None,
                "completed": False,
                "note": "disabled",
            }
    finally:
        con.close()

    # Final post-close verification for immutable dry-run: fail closed on any race.
    _verify_immutable_unchanged(resolved, immutable_snapshot)

    return {
        "mode": "apply" if apply else "dry_run",
        "checked_at": now.isoformat(),
        "policy": {
            "trace_retention_days": cfg.trace_retention_days,
            "outbox_retention_days": cfg.outbox_retention_days,
            "binding_request_retention_days": cfg.binding_request_retention_days,
            "binding_placeholder_retention_days": cfg.binding_placeholder_retention_days,
            "batch_size": cfg.batch_size,
            "max_total_rows": cfg.max_total_rows,
            "max_duration_seconds": cfg.max_duration_seconds,
            "checkpoint": cfg.checkpoint,
        },
        "counts": counts,
        "skipped": skipped,
        "batches_committed": batches_committed,
        "truncated": truncated,
        "truncation_reason": truncation_reason,
        "preserved": list(_PRESERVED_TABLES),
        "checkpoint": checkpoint_report,
    }
