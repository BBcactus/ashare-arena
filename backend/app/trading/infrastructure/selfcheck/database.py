"""数据库探针：连得上、迁移版本可读、连接池占用多少。

只读：一条 `SELECT 1` + 一行 `alembic_version`，不写、不建表。
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.shared.infra.db import get_engine, session_scope
from app.trading.domain.selfcheck import CheckResult

# 自检是管理员在页面上点的，不能让人干等：数据库卡住时 5 秒内给结论。
DATABASE_TIMEOUT_SECONDS = 5.0


class DatabaseSelfCheck:
    """`SELECT 1` 通 → ok；连接/查询抛异常 → fail。"""

    name = "database"
    label = "数据库"

    def __init__(
        self,
        *,
        session_factory: Callable[
            [], AbstractAsyncContextManager[AsyncSession]
        ] = session_scope,
        engine_factory: Callable[[], Any] = get_engine,
        timeout_seconds: float = DATABASE_TIMEOUT_SECONDS,
    ) -> None:
        self._session_factory = session_factory
        self._engine_factory = engine_factory
        self._timeout = timeout_seconds

    async def run(self) -> CheckResult:
        try:
            async with asyncio.timeout(self._timeout):
                async with self._session_factory() as session:
                    await session.execute(text("SELECT 1"))
                    version = (
                        await session.execute(
                            text("SELECT version_num FROM alembic_version")
                        )
                    ).scalar_one_or_none()
        except Exception as exc:  # noqa: BLE001 - 任何失败都归到「数据库不可用」，只留类型名
            return CheckResult(
                name=self.name,
                label=self.label,
                status="fail",
                detail=f"数据库连不上或查询失败（{type(exc).__name__}）",
            )

        metrics = self._pool_metrics()
        if version:
            metrics["alembic_version"] = str(version)
        if not version:
            # `SELECT 1` 通但迁移版本为空 = 库还没迁过，能连但不可用。
            return CheckResult(
                name=self.name,
                label=self.label,
                status="warn",
                detail="数据库连得上，但 alembic_version 为空（未执行迁移）",
                metrics=metrics,
            )
        return CheckResult(
            name=self.name,
            label=self.label,
            status="ok",
            detail=f"数据库连得上，迁移版本 {version}",
            metrics=metrics,
        )

    def _pool_metrics(self) -> dict[str, Any]:
        """连接池统计是「锦上添花」：拿不到就留空，不因此把数据库判成 fail。"""
        try:
            pool = self._engine_factory().pool
            return {
                "pool_size": int(pool.size()),
                "pool_checked_out": int(pool.checkedout()),
            }
        except Exception:  # noqa: BLE001 - 连接池统计是锦上添花，拿不到就不展示
            return {}
