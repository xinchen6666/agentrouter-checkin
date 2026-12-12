"""Local-only SQLite backup tests. Every database and key is under tmp_path."""
from __future__ import annotations

import asyncio
import os
import sqlite3
import stat
import threading
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from checkin_app.infra import auto_backup as snapshots
from checkin_app.infra.auto_backup import AutoBackup, backup_day
from checkin_app.infra.secrets import SecretBox
from checkin_app.web import WebSettings, create_app
from checkin_app.web.runtime import InstanceLock

DAY = date(2026, 1, 1)


@pytest.fixture
def database(tmp_path):
    db = tmp_path / '本地 #1.db'
    with closing(sqlite3.connect(db)) as writer:
        assert writer.execute('PRAGMA journal_mode=WAL').fetchone() == ('wal',)
        writer.execute('CREATE TABLE ledger (value TEXT)')
    return db


def folder(db):
    return db.with_name(db.name + '.auto-backups')


def copies(db):
    return sorted(folder(db).glob('checkin-auto-*.db'))


def settings(tmp_path, **overrides):
    values = dict(_env_file=None, admin_token='local-test-administrator', db_url=f'sqlite:///{tmp_path}/app.db',
                  secret_key_path=tmp_path / 'key', instance_lock_path=tmp_path / '.web.lock')
    return WebSettings(**{**values, **overrides})


def test_settings_defaults_and_environment(tmp_path, monkeypatch):
    config = settings(tmp_path)
    assert not config.auto_backup_enabled and config.auto_backup_time == '03:00' and config.auto_backup_keep == 7
    monkeypatch.setenv('AUTO_BACKUP_ENABLED', 'true')
    monkeypatch.setenv('AUTO_BACKUP_TIME', '23:59')
    monkeypatch.setenv('AUTO_BACKUP_KEEP', '365')
    config = settings(tmp_path)
    assert config.auto_backup_enabled and config.auto_backup_time == '23:59' and config.auto_backup_keep == 365


@pytest.mark.parametrize('fields', [
    {'auto_backup_time': '3:00'}, {'auto_backup_time': '20:60'}, {'auto_backup_time': '24:00'},
    {'auto_backup_time': '12:30:00'}, {'auto_backup_keep': 0}, {'auto_backup_keep': 366},
    {'db_url': 'sqlite:///:memory:'}, {'db_url': 'sqlite:///file:foo?mode=memory&cache=shared'},
    {'db_url': 'sqlite:///file:relative.db'}, {'db_url': 'sqlite:///db?uri=true'}, {'db_url': 'sqlite:///'},
])
def test_invalid_schedule_or_unsupported_database_rejected(tmp_path, fields):
    with pytest.raises(ValidationError):
        settings(tmp_path, auto_backup_enabled=True, **fields)
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(('background', 'enabled'), [(True, False), (False, True), (False, False)])
def test_lifespan_both_switches_required(tmp_path, background, enabled):
    app = create_app(settings(tmp_path, background_tasks_enabled=background, auto_backup_enabled=enabled,
                              auto_backup_time='00:00'))
    with TestClient(app):
        assert app.state.runtime.auto_backup is None
    assert not folder(tmp_path / 'app.db').exists()


def test_real_runtime_single_instance_and_encrypted_restoration(tmp_path):
    db, key = tmp_path / 'app.db', tmp_path / 'key'
    config = settings(tmp_path, auto_backup_enabled=True, auto_backup_time='00:00', auto_backup_keep=3)
    # Seed a private field through the actual encrypted service, no providers or network.
    with TestClient(create_app(config.model_copy(update={'background_tasks_enabled': False}))) as setup:
        setup.app.state.services.notification_service.create_channel(kind='telegram', token='test-only',
                                                                     chat_id='123', enabled=False)
    app = create_app(config)
    with TestClient(app) as client:
        service = app.state.runtime.auto_backup
        assert service is not None and service.keep == 3 and service._task is not None
        with pytest.raises(RuntimeError, match='Another checkin Web instance'):
            InstanceLock(config.instance_lock_path).acquire()
        client.portal.call(service.tick)  # joins the in-flight startup snapshot, if needed
        assert client.get('/healthz').json() == {'status': 'ok'}
    assert service._task is None
    snapshot, = copies(db)
    assert list(folder(db).iterdir()) == [snapshot]
    assert key.read_bytes() not in snapshot.read_bytes() and b'test-only' not in snapshot.read_bytes()
    with closing(sqlite3.connect(snapshot.as_uri() + '?mode=ro', uri=True)) as restored:
        cipher, = restored.execute('SELECT secret_cipher FROM notify_channels').fetchone()
        assert SecretBox(key, create=False).decrypt(cipher)['token'] == 'test-only'
        assert restored.execute('PRAGMA foreign_key_check').fetchall() == []
    with TestClient(create_app(config)) as restarted:
        assert not restarted.portal.call(restarted.app.state.runtime.auto_backup.tick)
    assert copies(db) == [snapshot]


def test_online_snapshot_includes_committed_wal_only_and_is_standalone(database, tmp_path):
    with closing(sqlite3.connect(database)) as writer:
        writer.execute('INSERT INTO ledger VALUES (\'committed\')')
        writer.commit()
        writer.execute('INSERT INTO ledger VALUES (\'uncommitted\')')
        assert Path(str(database) + '-wal').stat().st_size > 0
        assert backup_day(database, DAY, keep=1)
        snapshot, = copies(database)
        assert stat.S_IMODE(folder(database).stat().st_mode) == 0o700
        assert stat.S_IMODE(snapshot.stat().st_mode) == 0o600
        assert list(folder(database).iterdir()) == [snapshot]
        restore = tmp_path / 'restored.db'
        restore.write_bytes(snapshot.read_bytes())
        with closing(sqlite3.connect(restore)) as recovered:
            assert recovered.execute('PRAGMA integrity_check').fetchall() == [('ok',)]
            assert recovered.execute('SELECT value FROM ledger').fetchall() == [('committed',)]
        writer.commit()
    assert not backup_day(database, DAY, keep=1)
    assert copies(database) == [snapshot] and snapshot.read_bytes() == restore.read_bytes()


def test_retention_is_by_date_not_directory_order_and_excludes_unowned_files(database, tmp_path):
    assert backup_day(database, DAY, 3)
    replaced, = copies(database)
    replacement = tmp_path / 'manual.db'
    replacement.write_bytes(b'not automatic')
    replacement.chmod(0o600)
    assert replaced.resolve().parent == folder(database).resolve()
    replacement.replace(replaced)
    assert backup_day(database, DAY + timedelta(days=1), 3)
    hardlinked = copies(database)[-1]
    os.link(hardlinked, tmp_path / 'manual-hardlink.db')
    manual = folder(database) / 'manual.db'
    manual.write_bytes(b'manual')
    alias = folder(database) / 'checkin-auto-2025-11-15-1-1.db'
    alias.symlink_to(manual)
    decoy = folder(database) / 'checkin-auto-2025-11-17-1-1.db'
    decoy.write_bytes(b'decoy')
    decoy.chmod(0o600)
    pending = folder(database) / '.pending-unrelated'
    pending.write_bytes(b'unrelated')
    for offset in (2, 3, 4, 5):
        assert backup_day(database, DAY + timedelta(days=offset), 2)
    assert manual.read_bytes() == b'manual' and alias.is_symlink() and decoy.read_bytes() == b'decoy'
    assert replaced.read_bytes() == b'not automatic' and pending.read_bytes() == b'unrelated'
    assert hardlinked.exists() and hardlinked.stat().st_nlink == 2
    assert [p.name[13:23] for p in copies(database) if p not in (alias, decoy, replaced, hardlinked)] == [
        '2026-01-05', '2026-01-06']


@pytest.mark.parametrize('unsafe', ['directory', 'database', 'sidecar', 'permissions'])
def test_invalid_paths_never_follow_links_or_repair_permissions(database, tmp_path, unsafe):
    other = tmp_path / 'other'
    other.mkdir()
    source = database
    if unsafe == 'database':
        source = tmp_path / 'linked.db'
        source.symlink_to(database)
    elif unsafe == 'sidecar':
        Path(str(database) + '-wal').symlink_to(other / 'wal')
    elif unsafe == 'permissions':
        folder(database).mkdir()
        folder(database).chmod(0o755)
    else:
        folder(database).symlink_to(other, target_is_directory=True)
    with pytest.raises((OSError, ValueError)):
        backup_day(source, DAY, 1)
    assert not list(other.iterdir()) and not copies(source)
    if unsafe == 'permissions':
        assert stat.S_IMODE(folder(database).stat().st_mode) == 0o755


def test_failed_integrity_check_never_publishes_or_prunes_and_can_retry(database, monkeypatch):
    assert backup_day(database, DAY, 1)
    original, = copies(database)
    connect = sqlite3.connect

    class BadIntegrity(sqlite3.Connection):
        def execute(self, sql, *args):
            if sql == 'PRAGMA integrity_check':
                return super().execute("SELECT 'broken'")
            return super().execute(sql, *args)

    tomorrow = DAY + timedelta(days=1)
    with monkeypatch.context() as patch:
        patch.setattr(snapshots.sqlite3, 'connect', lambda *a, **kw: connect(*a, **kw, factory=BadIntegrity))
        with pytest.raises(RuntimeError, match='integrity'):
            backup_day(database, tomorrow, 1)
    assert list(folder(database).iterdir()) == [original]
    assert backup_day(database, tomorrow, 1) and not original.exists()


def test_truncated_source_does_not_replace_the_last_good_copy(database):
    assert backup_day(database, DAY, 1)
    good, = copies(database)
    database.write_bytes(b'')
    with pytest.raises(RuntimeError, match='integrity'):
        backup_day(database, DAY + timedelta(days=1), 1)
    assert list(folder(database).iterdir()) == [good]


def test_published_snapshot_with_interrupted_temp_cleanup_is_not_repeated(database):
    assert backup_day(database, DAY, 1)
    snapshot, = copies(database)
    os.link(snapshot, folder(database) / '.pending-simulated-interruption')
    assert not backup_day(database, DAY, 1)
    assert copies(database) == [snapshot]


def test_publish_race_never_overwrites_or_prunes(database, monkeypatch):
    assert backup_day(database, DAY, 1)
    previous, = copies(database)
    real_link = os.link

    def race(source, destination, **kwargs):
        collision = folder(database) / destination
        with collision.open('xb') as stream:
            stream.write(b'private manual file')
        real_link(source, destination, **kwargs)

    monkeypatch.setattr(snapshots.os, 'link', race)
    with pytest.raises(FileExistsError):
        backup_day(database, DAY + timedelta(days=1), 1)
    assert previous.exists() and copies(database)[-1].read_bytes() == b'private manual file'
    assert len(list(folder(database).iterdir())) == 2


async def test_shanghai_timing_concurrency_restart_and_missed_days(database):
    now = datetime(2025, 12, 31, 18, 59, 59, tzinfo=UTC)
    service = AutoBackup(database, '03:00', 7, clock=lambda: now)
    assert not await service.tick() and not folder(database).exists()
    now += timedelta(seconds=1)
    assert (await asyncio.gather(*(service.tick() for _ in range(5)))).count(True) == 1
    restart = AutoBackup(database, '03:00', 7, clock=lambda: now)
    assert not await restart.tick()
    now += timedelta(days=3, hours=1)
    assert await restart.tick()
    assert [p.name[13:23] for p in copies(database)] == ['2026-01-01', '2026-01-04']


async def test_directory_contention_does_not_reserve_the_day(database):
    service = AutoBackup(database, '00:00', 7)
    folder(database).mkdir(mode=0o700)
    fd = os.open(folder(database), os.O_DIRECTORY | os.O_RDONLY)
    try:
        snapshots.fcntl.flock(fd, snapshots.fcntl.LOCK_EX | snapshots.fcntl.LOCK_NB)
        assert not await service.tick()
        assert not copies(database)
    finally:
        os.close(fd)
    assert await service.tick()
    assert len(copies(database)) == 1


async def test_worker_does_not_block_loop_and_shutdown_drains(database, monkeypatch):
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    release, finished = threading.Event(), threading.Event()
    main_thread = threading.get_ident()

    def block(*args):
        assert threading.get_ident() != main_thread
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(timeout=5)
        finished.set()
        return True

    monkeypatch.setattr(snapshots, 'backup_day', block)
    service = AutoBackup(database, '00:00', 1)
    await service.start()
    task = service._task
    await service.start()
    assert service._task is task
    try:
        await asyncio.wait_for(entered.wait(), 2)
        stopping = asyncio.create_task(service.stop())
        await asyncio.wait_for(service._stop.wait(), 2)
        assert not stopping.done() and not finished.is_set()
    finally:
        release.set()
    await asyncio.wait_for(stopping, 2)
    assert finished.is_set() and task.done()
    await service.stop()


async def test_failure_logs_no_detail_and_retry_is_not_suppressed(database, caplog, monkeypatch):
    service = AutoBackup(database, '00:00', 1)
    failed = asyncio.Event()
    loop = asyncio.get_running_loop()

    def fail(*args):
        loop.call_soon_threadsafe(failed.set)
        raise OSError('private-path-and-user-info')

    with monkeypatch.context() as patch:
        patch.setattr(snapshots, 'backup_day', Mock(side_effect=fail))
        await service.start()
        await asyncio.wait_for(failed.wait(), timeout=2)
        await service.stop()
    assert '自动备份失败' in caplog.text and 'private-path-and-user-info' not in caplog.text
    assert str(database) not in caplog.text and not folder(database).exists()
    await service.start()
    try:
        await service.tick()
        assert len(copies(database)) == 1
    finally:
        await service.stop()
