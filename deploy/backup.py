"""Create a consistent SQLite online backup without copying its secret key."""

from __future__ import annotations

import argparse
import os
import sqlite3
from pathlib import Path


def backup(database: Path, output: Path) -> Path:
    database, output = database.resolve(strict=True), output.resolve()
    if database == output:
        raise ValueError("Backup target must differ from source database")
    output.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    os.close(fd)
    # SQLite backup API includes committed WAL transactions and produces a
    # standalone snapshot; a raw copy of a live .db file cannot guarantee this.
    source = sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=10)
    target = sqlite3.connect(output, timeout=10)
    try:
        source.backup(target, pages=256, sleep=0.05)
        if target.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise RuntimeError("Backup integrity check failed")
    finally:
        target.close()
        source.close()
    return output


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, default=Path("/app/data/checkin.db"))
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        result = backup(args.database, args.output)
    except Exception:
        parser.exit(1, "Database backup failed; check source/target paths and permissions.\n")
    print(f"Database snapshot saved to {result}")


if __name__ == "__main__":
    main()
