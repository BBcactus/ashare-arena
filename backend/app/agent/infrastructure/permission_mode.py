"""逐 agent 权限档位配置持久化（ConfigEntry key=`agent.permission_mode`，scope=agent id）。"""

from __future__ import annotations

import logging
from uuid import UUID

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.domain.permission_mode import (
    PERMISSION_MODE_CONFIG_KEY,
    PERMISSION_MODE_DESCRIPTION,
)
from app.shared.infra.models import ConfigEntry

logger = logging.getLogger(__name__)


async def get_permission_mode(session: AsyncSession, agent_id: UUID | str) -> str | None:
    value = (
        await session.execute(
            select(ConfigEntry.value).where(
                ConfigEntry.key == PERMISSION_MODE_CONFIG_KEY,
                ConfigEntry.scope == str(agent_id),
            )
        )
    ).scalar_one_or_none()
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        logger.warning(
            "配置 %s（scope=%s）不是非空字符串，按未设置处理", PERMISSION_MODE_CONFIG_KEY, agent_id
        )
        return None
    return value.strip()


async def set_permission_mode(
    session: AsyncSession, agent_id: UUID | str, mode: str | None, *, updated_by: str
) -> None:
    scope = str(agent_id)
    if mode is None:
        await session.execute(
            delete(ConfigEntry).where(
                ConfigEntry.key == PERMISSION_MODE_CONFIG_KEY,
                ConfigEntry.scope == scope,
            )
        )
        return
    await session.execute(
        pg_insert(ConfigEntry)
        .values(
            key=PERMISSION_MODE_CONFIG_KEY,
            scope=scope,
            value=mode,
            value_type="str",
            description=PERMISSION_MODE_DESCRIPTION,
            updated_by=updated_by,
        )
        .on_conflict_do_update(
            index_elements=["key", "scope"],
            set_={
                "value": mode,
                "value_type": "str",
                "updated_by": updated_by,
                "updated_at": func.now(),
            },
        )
    )


__all__ = ["get_permission_mode", "set_permission_mode"]
