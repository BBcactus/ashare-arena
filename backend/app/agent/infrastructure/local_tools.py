"""本地工具总闸的持久化读写（配置中心 `agent.local_tools_allowed`）。

读取是**每轮一次**的低频查询（listener 每轮调 `/agent/me`），不缓存：管理员在配置
中心改完，下一轮唤醒 / 下一条用户消息立即生效，不用等 TTL、也不用重启 listener。

不新建表：配置中心已经有 `(key, scope)` 唯一约束、热更新、审计与回滚，正好就是
owner 要的「服务端配置 + 一键收回」。
"""
from __future__ import annotations

import logging

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.domain.local_tools import (
    LOCAL_TOOLS_CONFIG_DESCRIPTION,
    LOCAL_TOOLS_CONFIG_KEY,
    LOCAL_TOOLS_DEFAULT,
    resolve_local_tools_allowed,
)
from app.shared.infra.models import ConfigEntry
from app.system.domain.config import SCOPE_GLOBAL

logger = logging.getLogger(__name__)


async def is_local_tools_allowed(session: AsyncSession) -> bool:
    """当前是否放行本地工具；缺行按默认（放行）。

    值不是布尔（例如管理员手写成字符串）时回落默认并 warning：宁可放行，也不让一个
    笔误把全平台 agent 的本地能力悄悄关掉。
    """
    row = (
        await session.execute(
            select(ConfigEntry.value).where(
                ConfigEntry.key == LOCAL_TOOLS_CONFIG_KEY,
                ConfigEntry.scope == SCOPE_GLOBAL,
            )
        )
    ).scalar_one_or_none()
    if row is None:
        return LOCAL_TOOLS_DEFAULT
    if not isinstance(row, bool):
        logger.warning(
            "配置 %s 不是布尔（%s），按默认值 %s 处理",
            LOCAL_TOOLS_CONFIG_KEY,
            type(row).__name__,
            LOCAL_TOOLS_DEFAULT,
        )
    return resolve_local_tools_allowed(row)


async def ensure_local_tools_entry(session: AsyncSession) -> None:
    """幂等补一行默认值，让配置中心页面能看到并一键关闭这个开关。

    已有行（管理员改过）不动；并发启动多个 worker 也不会互相覆盖（`ON CONFLICT DO NOTHING`）。
    """
    await session.execute(
        pg_insert(ConfigEntry)
        .values(
            key=LOCAL_TOOLS_CONFIG_KEY,
            scope=SCOPE_GLOBAL,
            value=LOCAL_TOOLS_DEFAULT,
            value_type="bool",
            description=LOCAL_TOOLS_CONFIG_DESCRIPTION,
            updated_by="system",
        )
        .on_conflict_do_nothing(index_elements=["key", "scope"])
    )


__all__ = ["ensure_local_tools_entry", "is_local_tools_allowed"]
