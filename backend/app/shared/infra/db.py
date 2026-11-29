"""数据库基础设施：async engine / session / 声明式基类。

约定（`backend/CLAUDE.md` §9）：URL 只来自 `app.core.config.settings`，不散落 `os.environ`；
驱动统一 asyncpg（`postgresql+asyncpg://`）。

命名约定固定下来，Alembic 迁移里的约束名才稳定可预期（否则 PG 自动生成的名字
和 SQLAlchemy 推断的名字会漂移，后续改表容易 `Can't locate revision` 式的意外）。
"""
from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy import MetaData
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase

from app.core.config import settings
from app.shared.kernel.uuid_values import json_dumps

NAMING_CONVENTION = {
    "ix": "ix_%(table_name)s_%(column_0_N_name)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    """全部 ORM 模型的基类（`Base.metadata` 是 Alembic 的 target_metadata）。"""

    metadata = MetaData(naming_convention=NAMING_CONVENTION)


_engine: AsyncEngine | None = None
_session_factory: async_sessionmaker[AsyncSession] | None = None


def get_engine() -> AsyncEngine:
    """进程内单例 engine（懒创建，便于测试替换 URL）。"""
    global _engine
    if _engine is None:
        _engine = create_async_engine(
            settings.database_url,
            pool_pre_ping=True,
            json_serializer=json_dumps,
            pool_size=10,
            max_overflow=20,
        )
    return _engine


def get_session_factory() -> async_sessionmaker[AsyncSession]:
    global _session_factory
    if _session_factory is None:
        _session_factory = async_sessionmaker(
            get_engine(), expire_on_commit=False, autoflush=False
        )
    return _session_factory


async def get_session() -> AsyncIterator[AsyncSession]:
    """FastAPI 依赖：一个请求一个 session，异常回滚。"""
    async with get_session_factory()() as session:
        try:
            yield session
        except Exception:
            await session.rollback()
            raise


@asynccontextmanager
async def session_scope() -> AsyncIterator[AsyncSession]:
    """非 HTTP 场景（采集任务 / matcher / 定时任务）用的事务边界。"""
    async with get_session_factory()() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise


async def dispose_engine() -> None:
    """进程退出时释放连接池。"""
    global _engine, _session_factory
    if _engine is not None:
        await _engine.dispose()
        _engine = None
        _session_factory = None


def import_all_models() -> None:
    """把全部 ORM 模型导入一遍，让 `Base.metadata` 完整。

    Alembic autogenerate 只认「已经被 import 过的模型」，漏一个就会丢一张表，
    所以这里集中登记，env.py 和测试都调它。
    """
    from app.agent.infrastructure import models as _agent  # noqa: F401
    from app.analysis.infrastructure import models as _analysis  # noqa: F401
    from app.competition.infrastructure import models as _competition  # noqa: F401
    from app.identity.infrastructure import models as _identity  # noqa: F401
    from app.marketdata.infrastructure import models as _marketdata  # noqa: F401
    from app.notification.infrastructure import models as _notification  # noqa: F401
    from app.shared.events.infrastructure import models as _events  # noqa: F401
    from app.shared.infra import models as _shared  # noqa: F401
    from app.strategy.infrastructure import models as _strategy  # noqa: F401
    from app.system.infrastructure import models as _system  # noqa: F401
    from app.trading.infrastructure import models as _trading  # noqa: F401
