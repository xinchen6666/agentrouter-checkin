"""D-04/D-07/D-08/D-09/D-10：密文、权限、数据库种子回归。"""

import os
import stat
from dataclasses import asdict

from cryptography.fernet import InvalidToken
from sqlalchemy import text
from sqlmodel import Session, select
import pytest

from importlib.metadata import version

import checkin_app
from checkin_app.infra.db import create_db_engine, init_db
from checkin_app.infra.models import AccountModel, NotificationOutboxModel, RunLogModel, SiteModel
from checkin_app.infra.secrets import PasswordHasher, SecretBox
from checkin_app.providers.types import BUILTIN_SITES


def test_secretbox_roundtrip_and_persistent_key(tmp_path):
    # D-07：数据库仅有密文，重启仍能使用同一密钥读取。
    path = tmp_path / "secret.key"
    box = SecretBox(path)
    credentials = {"username": "邮箱@example.test", "password": "private-passphrase", "cookies": {"session": "private-session"}}
    ciphertext = box.encrypt(credentials)
    assert b"private-passphrase" not in ciphertext
    assert b"private-session" not in ciphertext
    assert box.decrypt(ciphertext) == credentials
    assert SecretBox(path).decrypt(ciphertext) == credentials
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    with pytest.raises(InvalidToken):
        SecretBox(tmp_path / "different.key").decrypt(ciphertext)


def test_secretbox_rejects_insecure_key_permissions(tmp_path):
    # D-07：已有密钥过宽权限直接拒绝，不静默接受泄露风险。
    path = tmp_path / "secret.key"
    SecretBox(path)
    os.chmod(path, 0o644)
    with pytest.raises(PermissionError):
        SecretBox(path)


def test_secretbox_rejects_symlink(tmp_path):
    path = tmp_path / "secret.key"
    SecretBox(path)
    link = tmp_path / "link.key"
    link.symlink_to(path)
    with pytest.raises(OSError):
        SecretBox(link)


def test_argon2_hash_verify():
    hasher = PasswordHasher(time_cost=1, memory_cost=8192)
    digest = hasher.hash("private-passphrase")
    assert digest.startswith("$argon2id$")
    assert hasher.verify(digest, "private-passphrase")
    assert not hasher.verify(digest, "wrong-passphrase")
    assert not hasher.verify("invalid", "private-passphrase")


def test_sqlite_wal_tables_and_builtin_seed(tmp_path):
    # D-04/D-09/D-10：从固定契约同步站点，包含现用主域与退出路径。
    engine = create_db_engine(tmp_path / "checkin.db")
    init_db(engine)
    init_db(engine)
    with Session(engine) as session:
        sites = session.exec(select(SiteModel)).all()
        assert {site.key for site in sites} == set(BUILTIN_SITES)
        assert len(sites) == len(BUILTIN_SITES)
        for site in sites:
            assert asdict(site.to_spec()) == asdict(BUILTIN_SITES[site.key])
        agent = next(site for site in sites if site.key == "agentrouter")
        assert agent.base_url == "https://ps.air-outer.com"
        assert agent.backup_urls == ["https://agentrouter.org"]
        assert agent.logout_api_path == "/api/user/logout"
    with engine.connect() as connection:
        assert connection.execute(text("PRAGMA journal_mode")).scalar() == "wal"
        assert connection.execute(text("PRAGMA foreign_keys")).scalar() == 1


def test_runlog_and_outbox_rollback_together(tmp_path):
    # D-08：运行结果和待发通知必须能由一个事务一并提交或回滚。
    engine = init_db(create_db_engine(tmp_path / "checkin.db"))
    with Session(engine) as session:
        account = AccountModel(name="demo", site_key="agentrouter", secret_cipher=b"encrypted")
        session.add(account)
        session.commit()
        account_id = account.id
    with Session(engine) as session:
        run = RunLogModel(account_id=account_id, status="unverified", trigger="manual", traces=[{"snippet": "***"}], evidence={"action_accepted": True})
        session.add(run)
        session.flush()
        session.add(NotificationOutboxModel(run_id=run.id, channel_kind="feishu", payload={"text": "result"}))
        session.flush()
        session.rollback()
    with Session(engine) as session:
        assert session.exec(select(RunLogModel)).all() == []
        assert session.exec(select(NotificationOutboxModel)).all() == []


def test_package_version_matches_distribution_metadata():
    assert checkin_app.__version__ == version("agentrouter-checkin")
    assert checkin_app.__file__ is not None
