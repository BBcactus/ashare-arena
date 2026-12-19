"""DSH ACP 模型选择持久化（独立表 `agent_model_selection`，不写会话记录）。"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.infrastructure.models import AgentModelSelection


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
            }
        return {
            "agent_id": row.agent_id,
            "selected_value": row.selected_value,
            "config_options": row.config_options if isinstance(row.config_options, list) else [],
            "config_options_observed": bool(row.config_options_observed),
            "observed_at": row.observed_at.timestamp() if row.observed_at is not None else None,
            "observed_transport": row.observed_transport or "",
            "observed_cli": row.observed_cli or "",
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

    async def report_model_options(
        self,
        *,
        agent_id: UUID,
        config_options: list[dict[str, Any]],
        observed: bool,
        observed_at: float,
        transport: str = "",
        cli: str = "",
    ) -> None:
        moment = datetime.fromtimestamp(observed_at, tz=UTC)
        await self.session.execute(
            pg_insert(AgentModelSelection)
            .values(
                agent_id=agent_id,
                selected_value=None,
                config_options=config_options,
                config_options_observed=observed,
                observed_at=moment,
                observed_transport=transport,
                observed_cli=cli,
            )
            .on_conflict_do_update(
                index_elements=["agent_id"],
                set_={
                    "config_options": config_options,
                    "config_options_observed": observed,
                    "observed_at": moment,
                    "observed_transport": transport,
                    "observed_cli": cli,
                    "updated_at": moment,
                },
            )
        )


def model_selection_record(row: Mapping[str, Any] | None) -> dict[str, Any]:
    return dict(row) if isinstance(row, Mapping) else {}


__all__ = ["SqlModelSelectionRepository", "model_selection_record"]
