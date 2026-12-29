"""出网总闸的持久化读写（配置中心 `agent.allow_web`，scope = agent id）。

读取是**每轮一次**的低频查询（listener 每轮调 `/agent/me`），不缓存：owner 在 agent
设置里改完，下一轮唤醒 / 下一条用户消息立即生效，不用等 TTL、也不用重启 listener。

不新建表：配置中心已经有 `(key, scope)` 唯一约束、热更新、审计与回滚。片 D 之前这一行
是 `scope='global'`；迁移 `20261273_agent_web_scope` 把它拆成每 agent 一行并删掉全局行，
所以这里**不再读写 global**：缺行就返回代码默认（开）。
"""
from __future__ import annotations

import logging
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.domain.web_gate import (
    WEB_CONFIG_DEFAULT,
    WEB_CONFIG_DESCRIPTION,
    WEB_CONFIG_KEY,
    resolve_web_allowed,
    web_config_scope,
)
from app.shared.infra.models import ConfigEntry

logger = logging.getLogger(__name__)


async def is_web_allowed(session: AsyncSession, agent_id: UUID | str) -> bool:
    """这个 agent 是否允许出网；缺行按默认（开）。

    值不是布尔（例如被手写成字符串）时回落默认并 warning，而不是猜成 true/false：
    宁可让 owner 看到一条明确的告警，也不让笔误决定出网边界。
    """
    scope = web_config_scope(agent_id)
    row = (
        await session.execute(
            select(ConfigEntry.value).where(
                ConfigEntry.key == WEB_CONFIG_KEY,
                ConfigEntry.scope == scope,
            )
        )
    ).scalar_one_or_none()
    if row is None:
        return WEB_CONFIG_DEFAULT
    if not isinstance(row, bool):
        logger.warning(
            "配置 %s（scope=%s）不是布尔（%s），按默认值 %s 处理",
            WEB_CONFIG_KEY,
            scope,
            type(row).__name__,
            WEB_CONFIG_DEFAULT,
        )
    return resolve_web_allowed(row)


async def set_web_allowed(
    session: AsyncSession,
    agent_id: UUID | str,
    allowed: bool,
    *,
    updated_by: str,
) -> None:
    """写这个 agent 的出网开关（幂等 upsert）。

    只改 `value / value_type / updated_by / updated_at`：已有行为空的 description 保留
    （可能是管理员在配置中心补的说明），不拿代码里的默认文案覆盖。
    """
    if not isinstance(allowed, bool):
        raise TypeError(f"allow_web 必须是布尔，收到 {type(allowed).__name__}")
    await session.execute(
        pg_insert(ConfigEntry)
        .values(
            key=WEB_CONFIG_KEY,
            scope=web_config_scope(agent_id),
            value=allowed,
            value_type="bool",
            description=WEB_CONFIG_DESCRIPTION,
            updated_by=updated_by,
        )
        .on_conflict_do_update(
            index_elements=["key", "scope"],
            set_={
                "value": allowed,
                "value_type": "bool",
                "updated_by": updated_by,
                "updated_at": func.now(),
            },
        )
    )


__all__ = ["is_web_allowed", "set_web_allowed"]
