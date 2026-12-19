"""ACP 模型选择持久化（独立表 `agent_model_selection`，不写会话记录）。

item 551：新增观测来源（`observed_source`）与手动刷新请求/确认时间
（`refresh_requested_at` / `refresh_acked_at`）；观测写入按 `observed_at` 新者为准，
旧轮次/延迟重投的观测不会覆盖更新的预检结果。
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy import func, or_, select, update
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.domain.model_selection import OBSERVED_SOURCE_TURN
from app.agent.infrastructure.models import AgentModelSelection

#: 跨域只读投影：`bridge_channel` 属于 identity，agent 只读能力位，不 import 对方 ORM。
_BRIDGE_CHANNEL = sa.Table(
    "bridge_channel",
    sa.MetaData(),
    sa.Column("id", sa.BigInteger()),
    sa.Column("agent_id", sa.Uuid()),
    sa.Column("kind", sa.Text()),
    sa.Column("capabilities", JSONB),
)


def _epoch(value: datetime | None) -> float | None:
    return value.timestamp() if value is not None else None


class SqlModelSelectionRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get_model_selection(self, *, agent_id: UUID) -> dict[str, Any]:
        row = (
            await self.session.execute(
                select(AgentModelSelection).where(AgentModelSelection.agent_id == agent_id)
            )
        ).scalar_one_or_none()
        if row is None:
            return {
                "agent_id": agent_id,
                "selected_value": None,
                "config_options": [],
                "config_options_observed": False,
                "observed_at": None,
                "observed_transport": "",
                "observed_cli": "",
                "observed_source": "",
                "refresh_requested_at": None,
                "refresh_acked_at": None,
            }
        return {
            "agent_id": row.agent_id,
            "selected_value": row.selected_value,
            "config_options": row.config_options if isinstance(row.config_options, list) else [],
            "config_options_observed": bool(row.config_options_observed),
            "observed_at": _epoch(row.observed_at),
            "observed_transport": row.observed_transport or "",
            "observed_cli": row.observed_cli or "",
            "observed_source": row.observed_source or "",
            "refresh_requested_at": _epoch(row.refresh_requested_at),
            "refresh_acked_at": _epoch(row.refresh_acked_at),
        }

    async def set_model_selection(self, *, agent_id: UUID, value: str) -> None:
        await self.session.execute(
            pg_insert(AgentModelSelection)
            .values(agent_id=agent_id, selected_value=value)
            .on_conflict_do_update(
                index_elements=["agent_id"],
                set_={
                    "selected_value": value,
                    "updated_at": datetime.now(UTC),
                },
            )
        )

    async def clear_model_selection(self, *, agent_id: UUID) -> None:
        """清除 owner 覆盖（幂等）：selected_value 回到 NULL = 跟随本地默认。"""
        await self.session.execute(
            update(AgentModelSelection)
            .where(AgentModelSelection.agent_id == agent_id)
            .values(selected_value=None, updated_at=datetime.now(UTC))
        )

    async def report_model_options(
        self,
        *,
        agent_id: UUID,
        config_options: list[dict[str, Any]],
        observed: bool,
        observed_at: float,
        transport: str = "",
        cli: str = "",
        source: str = OBSERVED_SOURCE_TURN,
    ) -> bool:
        """落一次握手观测；只有新观测不旧于现值才覆盖（``observed_at`` 新者为准）。"""
        moment = datetime.fromtimestamp(observed_at, tz=UTC)
        result = await self.session.execute(
            pg_insert(AgentModelSelection)
            .values(
                agent_id=agent_id,
                selected_value=None,
                config_options=config_options,
                config_options_observed=observed,
                observed_at=moment,
                observed_transport=transport,
                observed_cli=cli,
                observed_source=source,
            )
            .on_conflict_do_update(
                index_elements=["agent_id"],
                set_={
                    "config_options": config_options,
                    "config_options_observed": observed,
                    "observed_at": moment,
                    "observed_transport": transport,
                    "observed_cli": cli,
                    "observed_source": source,
                    "updated_at": moment,
                },
                where=or_(
                    AgentModelSelection.observed_at.is_(None),
                    AgentModelSelection.observed_at <= moment,
                ),
            )
            .returning(AgentModelSelection.agent_id)
        )
        return result.scalar_one_or_none() is not None

    async def listener_capabilities(self, *, agent_id: UUID) -> list[str]:
        """最近一次心跳（最大 ``id`` 行）自报的能力位；没有通道行返回空列表。"""
        statement = (
            select(_BRIDGE_CHANNEL.c.capabilities)
            .where(
                _BRIDGE_CHANNEL.c.agent_id == agent_id,
                _BRIDGE_CHANNEL.c.kind == "listener",
            )
            .order_by(_BRIDGE_CHANNEL.c.id.desc())
            .limit(1)
        )
        raw = (await self.session.execute(statement)).scalar_one_or_none()
        if not isinstance(raw, list):
            return []
        return [item for item in raw if isinstance(item, str)]

    async def request_model_refresh(
        self, *, agent_id: UUID, at: float, cooldown_seconds: float
    ) -> float | None:
        """登记手动刷新：冷却期外才写 ``refresh_requested_at``，返回生效时间戳或 None。"""
        moment = _refresh_moment(at)
        cutoff = moment - timedelta(seconds=max(0.0, float(cooldown_seconds)))
        result = await self.session.execute(
            pg_insert(AgentModelSelection)
            .values(agent_id=agent_id, refresh_requested_at=moment)
            .on_conflict_do_update(
                index_elements=["agent_id"],
                set_={"refresh_requested_at": moment, "updated_at": moment},
                where=or_(
                    AgentModelSelection.refresh_requested_at.is_(None),
                    AgentModelSelection.refresh_requested_at <= cutoff,
                ),
            )
            .returning(AgentModelSelection.refresh_requested_at)
        )
        applied = result.scalar_one_or_none()
        return _epoch(applied)

    async def ack_model_refresh(self, *, agent_id: UUID, acked_at: float) -> None:
        """listener 心跳确认已处理到该请求时间戳（单调向前，不倒退）。"""
        moment = _refresh_moment(acked_at)
        await self.session.execute(
            update(AgentModelSelection)
            .where(AgentModelSelection.agent_id == agent_id)
            .values(
                refresh_acked_at=func.greatest(
                    func.coalesce(AgentModelSelection.refresh_acked_at, moment), moment
                ),
                updated_at=moment,
            )
        )


def _refresh_moment(at: float) -> datetime:
    """刷新请求/确认时刻按毫秒落库：与 API 视图 `round(..., 3)` 对齐，回传即可精确 ack。"""
    moment = datetime.fromtimestamp(float(at), tz=UTC)
    return moment.replace(microsecond=(moment.microsecond // 1000) * 1000)


def model_selection_record(row: Mapping[str, Any] | None) -> dict[str, Any]:
    return dict(row) if isinstance(row, Mapping) else {}


__all__ = ["SqlModelSelectionRepository", "model_selection_record"]
