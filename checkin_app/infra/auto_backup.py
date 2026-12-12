"""Local SQLite snapshots owned by the Web instance; no key or ORM access."""
from __future__ import annotations

import asyncio
import fcntl
import logging
import os
import re
import sqlite3
import stat
import tempfile
import time
from contextlib import closing
from datetime import UTC, date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

_LOG = logging.getLogger(__name__)
_ZONE = ZoneInfo("Asia/Shanghai")
_NAME = re.compile(r"checkin-auto-([0-9]{4}-[0-9]{2}-[0-9]{2})-[0-9a-f]+-[0-9a-f]+\.db")


def _name(day: date, info: os.stat_result) -> str:
    # A date alone cannot distinguish our snapshots from manual copies or
    # replacements. Losing the identity on a filesystem migration is safe:
    # those copies are no longer eligible for automatic removal.
    return f"checkin-auto-{day.isoformat()}-{info.st_ino:x}-{info.st_mtime_ns:x}.db"


def _owned(directory: int, name: str, day: date, *, pruning: bool = False) -> bool:
    info = os.stat(name, dir_fd=directory, follow_symlinks=False)
    # A crash between link() and temporary cleanup may leave two names for
    # today's snapshot. Recognise it for deduplication, never for removal.
    return (stat.S_ISREG(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o600
            and info.st_uid == os.geteuid() and (not pruning or info.st_nlink == 1)
            and name == _name(day, info))


def _copy(database: Path, temporary: Path) -> None:
    # A WAL writer can keep restarting a large backup, and sqlite3.backup
    # retries SQLITE_BUSY even after connect(timeout=...). Bound both phases.
    deadline = time.monotonic() + 30

    def progress(status, remaining, total):
        if time.monotonic() > deadline:
            raise TimeoutError("SQLite snapshot timed out")

    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=5)) as source, \
            closing(sqlite3.connect(temporary.as_uri() + "?mode=rw", uri=True, timeout=5)) as target:
        source.backup(target, pages=256, sleep=0.05, progress=progress)
        # A restored copy must not need any WAL or journal sidecars.
        target.execute("PRAGMA journal_mode=DELETE")
        target.set_progress_handler(lambda: time.monotonic() > deadline, 10000)
        # SQLite also reports 'ok' for a freshly truncated source. Such a
        # snapshot must never evict a restorable database during rotation.
        if (target.execute("PRAGMA integrity_check").fetchone() != ("ok",)
                or not target.execute("SELECT 1 FROM sqlite_schema WHERE type = 'table' LIMIT 1").fetchone()):
            raise RuntimeError("SQLite snapshot integrity check failed")


def _publish(database: Path, folder: Path, directory: int, day: date) -> None:
    source = database.lstat()
    if not stat.S_ISREG(source.st_mode) or not os.path.samestat(folder.lstat(), os.fstat(directory)):
        raise RuntimeError("Snapshot location changed")
    with tempfile.NamedTemporaryFile(dir=folder, prefix=".pending-") as temporary:
        path = Path(temporary.name)
        os.fchmod(temporary.fileno(), 0o600)
        _copy(database, path)
        os.fsync(temporary.fileno())
        info = os.fstat(temporary.fileno())
        if (not info.st_size or not os.path.samestat(source, database.lstat())
                or not os.path.samestat(folder.lstat(), os.fstat(directory))
                or not os.path.samestat(info, os.stat(path.name, dir_fd=directory, follow_symlinks=False))):
            raise RuntimeError("Invalid snapshot file")
        # Publish only the verified inode. link() never overwrites a target.
        os.link(path.name, _name(day, info), src_dir_fd=directory, dst_dir_fd=directory, follow_symlinks=False)
    os.fsync(directory)


def backup_day(database: Path, day: date, keep: int) -> bool:
    """Publish at most once per day. Only a new successful copy permits pruning."""
    if type(keep) is not int or not 1 <= keep <= 365:
        raise ValueError("Invalid snapshot retention")
    database = Path(os.path.abspath(database))
    if database.resolve(strict=True) != database or not database.is_file():
        raise ValueError("Expected a regular local database")
    if any(Path(str(database) + suffix).is_symlink() for suffix in ("-wal", "-shm", "-journal")):
        raise ValueError("Unexpected SQLite sidecar link")
    folder = database.with_name(database.name + ".auto-backups")
    folder.mkdir(mode=0o700, exist_ok=True)
    directory = os.open(folder, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
    try:
        info = os.fstat(directory)
        if stat.S_IMODE(info.st_mode) != 0o700 or info.st_uid != os.geteuid():
            raise PermissionError("Expected private snapshot directory")
        # Also serialize separate workers racing to create the same day's copy.
        fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
        previous = []
        for name in os.listdir(directory):
            match = _NAME.fullmatch(name)
            if not match:
                continue
            try:
                stamp = date.fromisoformat(match[1])
            except ValueError:
                continue
            if stamp == day and _owned(directory, name, stamp):
                return False
            if stamp < day and _owned(directory, name, stamp, pruning=True):
                previous.append((stamp, name))
        _publish(database, folder, directory, day)
        for stamp, name in sorted(previous, reverse=True)[keep - 1:]:
            try:
                if _owned(directory, name, stamp, pruning=True):
                    os.unlink(name, dir_fd=directory)
            except OSError:
                _LOG.warning("自动备份已完成，部分旧快照未清理")
        return True
    finally:
        os.close(directory)


class AutoBackup:
    """Single asynchronous timer, drained before the Web instance lock is released."""

    def __init__(self, database: Path, at: str, keep: int, *, clock=None):
        self.database, self.at, self.keep = database, at, keep
        self.clock = clock or (lambda: datetime.now(UTC))
        self._done: date | None = None
        self._lock = asyncio.Lock()
        self._stop = asyncio.Event()
        self._task: asyncio.Task | None = None

    async def tick(self) -> bool:
        async with self._lock:
            now = self.clock().astimezone(_ZONE)
            day = now.date()
            if self._stop.is_set() or self._done == day or now.strftime("%H:%M") < self.at:
                return False
            worker = asyncio.create_task(asyncio.to_thread(backup_day, self.database, day, self.keep))
            try:
                created = await asyncio.shield(worker)
            except BlockingIOError:
                # Another worker owns the directory. Recheck next tick instead
                # of marking this day done before it has actually published.
                return False
            except asyncio.CancelledError:
                # Cancelling the coroutine does not stop SQLite on its thread.
                await asyncio.gather(worker, return_exceptions=True)
                raise
            self._done = day
            if created:
                _LOG.info("数据库自动备份完成")
            return created

    async def _run(self) -> None:
        while not self._stop.is_set():
            try:
                await self.tick()
                delay = 30
            except Exception:
                _LOG.warning("数据库自动备份失败，请检查本地存储、权限及数据库状态；5 分钟后再次检查")
                delay = 300
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=delay)
            except TimeoutError:
                pass

    async def start(self) -> None:
        if self._task is None or self._task.done():
            self._stop.clear()
            self._task = asyncio.create_task(self._run(), name="sqlite-auto-backup")

    async def stop(self) -> None:
        self._stop.set()
        if self._task is not None:
            await self._task
            self._task = None
