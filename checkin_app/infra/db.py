"""SQLite WAL 引擎与种子初始化（D-04/D-08/D-09/D-10）。"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from sqlalchemy import Engine, event
from sqlalchemy.pool import SingletonThreadPool, StaticPool
from sqlmodel import SQLModel, Session, create_engine, select

from checkin_app.infra.models import SiteModel
from checkin_app.providers.types import BUILTIN_SITES


_UDF_REGISTERED_KEY = "checkin_query_functions_registered"


def _on_connect_register_udfs(dbapi_connection: Any, connection_record: Any) -> None:
    from checkin_app.infra.query_functions import register_query_functions
    register_query_functions(dbapi_connection)
    connection_record.info[_UDF_REGISTERED_KEY] = True


def _on_checkout_register_udfs(dbapi_connection: Any, connection_record: Any, connection_proxy: Any) -> None:
    if not connection_record.info.get(_UDF_REGISTERED_KEY):
        from checkin_app.infra.query_functions import register_query_functions
        register_query_functions(dbapi_connection)
        connection_record.info[_UDF_REGISTERED_KEY] = True


def ensure_query_functions(db_engine: Engine) -> None:
    """Idempotently register SQLite query UDFs for both new and existing pooled connections."""
    if db_engine.dialect.name != "sqlite":
        return
    if not event.contains(db_engine, "connect", _on_connect_register_udfs):
        event.listen(db_engine, "connect", _on_connect_register_udfs)
    if not event.contains(db_engine, "checkout", _on_checkout_register_udfs):
        event.listen(db_engine, "checkout", _on_checkout_register_udfs)


def create_db_engine(database_url: str | Path | None = None, **kwargs: Any) -> Engine:
    """创建 SQLite WAL 引擎；D-08 保证事务、外键和有界锁等待。"""
    target = str(database_url or os.environ.get("CHECKIN_DATABASE_URL", "sqlite:///data/checkin.db"))
    if not target.startswith("sqlite:"):
        target = f"sqlite:///{Path(target)}"
    if target.startswith("sqlite:///") and not target.endswith(":memory:"):
        Path(target.removeprefix("sqlite:///")).parent.mkdir(parents=True, exist_ok=True)
    connect_args = {"check_same_thread": False, "timeout": 10, **kwargs.pop("connect_args", {})}
    db_engine = create_engine(target, connect_args=connect_args, **kwargs)
    ensure_query_functions(db_engine)

    @event.listens_for(db_engine, "connect")
    def sqlite_pragmas(dbapi_connection: Any, connection_record: Any) -> None:
        """每个连接统一设置 WAL，D-08 的通知与运行记录使用同一连接事务。"""
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute("PRAGMA busy_timeout=10000")
        finally:
            cursor.close()

    return db_engine


_engine: Engine | None = None


def get_engine() -> Engine:
    """延迟初始化默认数据库；D-08 避免导入模块时创建业务文件。"""
    global _engine
    if _engine is None:
        _engine = create_db_engine()
    return _engine


def begin_immediate(session: Session) -> None:
    """Reserve SQLite's writer before a read/modify/write identity operation."""
    session.connection().exec_driver_sql("BEGIN IMMEDIATE")


async def run_db_job(factory, function, *args):
    """Offload work for file databases, draining its transaction on shutdown."""
    with factory() as session:
        local = isinstance(session.get_bind().pool, (SingletonThreadPool, StaticPool))
    if local:  # In-memory pools are thread-local or share a single connection.
        return function(*args)
    worker = asyncio.create_task(asyncio.to_thread(function, *args))
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        # Cancelling to_thread cannot stop its SQLite transaction. Never
        # release the instance lock while a worker may still be writing.
        await asyncio.gather(worker, return_exceptions=True)
        raise


def init_db(engine: Engine | None = None, secret_box=None) -> Engine:
    """Upgrade atomically and insert missing seeds without replacing user config."""
    from checkin_app.infra import batches  # noqa: F401 - register durable job tables
    from checkin_app.infra import site_health  # noqa: F401 - register latest public site status
    from checkin_app.bot import models as bot_models  # noqa: F401 - register invitation table
    from checkin_app.infra.migrations import migrate
    db_engine = engine or get_engine()
    ensure_query_functions(db_engine)
    with db_engine.connect() as connection:
        connection.exec_driver_sql("BEGIN IMMEDIATE")
        try:
            migrate(connection, secret_box)
            with Session(bind=connection) as session:
                for key, spec in BUILTIN_SITES.items():
                    if session.exec(select(SiteModel).where(SiteModel.key == key)).first() is None:
                        seed = SiteModel.from_spec(spec)
                        if spec.proxy_url:
                            if secret_box is None:
                                raise ValueError("SecretBox is required for seed proxy configuration")
                            from checkin_app.providers.session_codec import redact_url
                            seed.proxy_cipher = secret_box.encrypt({"proxy_url": spec.proxy_url})
                            seed.proxy_url = redact_url(spec.proxy_url)
                        session.add(seed)
                session.flush()
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
    return db_engine


def session_factory(engine: Engine | None = None) -> Session:
    """返回独立 Session，D-08 由调用方控制 commit/rollback。"""
    return Session(engine or get_engine(), expire_on_commit=False)


def SessionLocal() -> Session:
    """默认 Session 工厂，D-08 可作为上下文管理器使用。"""
    return session_factory()


def get_session() -> Iterator[Session]:
    """FastAPI 依赖生成器；D-08 不隐式提交半成品事务。"""
    with session_factory() as session:
        yield session
