"""Explicit, dry-run-first SQLite maintenance CLI for agentrouter-checkin.

Default mode is read-only dry-run (?mode=ro) with zero writes and no sidecar files.
Applying changes requires both --apply and --backup-confirmed. Never calls init_db(),
never runs schema migrations, and never deletes run_logs rows, bot_messages,
batch_runs/batch_items, or app_settings.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from checkin_app.core.maintenance import MaintenanceError, MaintenancePolicy, maintain_database


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--database",
        type=Path,
        default=Path("/app/data/checkin.db"),
        help="Path to an existing checkin SQLite database (never created if missing).",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Execute bounded maintenance writes (requires --backup-confirmed).",
    )
    parser.add_argument(
        "--backup-confirmed",
        action="store_true",
        help="Confirm you have taken and verified a current online backup before --apply.",
    )
    parser.add_argument(
        "--checkpoint",
        action="store_true",
        help="Run a non-blocking PRAGMA wal_checkpoint(PASSIVE) after --apply (never TRUNCATE).",
    )
    parser.add_argument("--trace-retention-days", type=int, default=90)
    parser.add_argument("--outbox-retention-days", type=int, default=30)
    parser.add_argument("--binding-request-retention-days", type=int, default=7)
    parser.add_argument("--binding-placeholder-retention-days", type=int, default=1)
    parser.add_argument("--batch-size", type=int, default=200, help="Bounded write batch size (100-1000).")
    parser.add_argument("--max-rows", type=int, default=20_000, help="Maximum total rows modified per invocation.")
    parser.add_argument("--max-seconds", type=float, default=30.0, help="Wall-clock budget in seconds.")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        policy = MaintenancePolicy(
            trace_retention_days=args.trace_retention_days,
            outbox_retention_days=args.outbox_retention_days,
            binding_request_retention_days=args.binding_request_retention_days,
            binding_placeholder_retention_days=args.binding_placeholder_retention_days,
            batch_size=args.batch_size,
            max_total_rows=args.max_rows,
            max_duration_seconds=args.max_seconds,
            checkpoint=args.checkpoint,
        )
        report = maintain_database(
            args.database,
            policy=policy,
            apply=args.apply,
            backup_confirmed=args.backup_confirmed,
        )
    except MaintenanceError as exc:
        sys.stderr.write(f"Maintenance aborted: {exc}\n")
        return 1
    except Exception:
        sys.stderr.write("Maintenance aborted due to an unexpected internal error.\n")
        return 1
    sys.stdout.write(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
