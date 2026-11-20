"""编排领域仓储端口（domain 层，零框架依赖）。"""
from __future__ import annotations

from datetime import date, datetime
from typing import Protocol

from app.agent.domain.models import (
    AgendaItem,
    AgendaKind,
    AgendaStatus,
    ChatMessage,
    ChatRole,
    Desk,
    Note,
    Plan,
    PlanStatus,
    WatchItem,
    WatchSource,
)


class AgentRepositoryPort(Protocol):
    # -- desk -------------------------------------------------------------

    async def get_desk(self, agent_id: int) -> Desk | None: ...

    async def upsert_desk(
        self,
        *,
        agent_id: int,
        thesis: str | None = None,
        watchlist: list[str] | None = None,
        open_questions: list[str] | None = None,
        constraints: dict | None = None,
        last_review: date | None = None,
    ) -> Desk: ...

    # -- agenda -----------------------------------------------------------

    async def create_agenda(
        self,
        *,
        agent_id: int,
        kind: AgendaKind | str,
        question: str,
        due_at: datetime,
        priority: int = 2,
        created_by: str = "agent",
    ) -> AgendaItem: ...

    async def get_agenda(self, agenda_id: int) -> AgendaItem | None: ...

    async def list_agenda(
        self,
        *,
        agent_id: int,
        status: AgendaStatus | str | None = None,
        limit: int = 50,
    ) -> list[AgendaItem]: ...

    async def count_pending_agenda(self, agent_id: int) -> int: ...

    async def update_agenda(
        self,
        agenda_id: int,
        *,
        status: AgendaStatus | str | None = None,
        result_note_id: int | None = None,
    ) -> None: ...

    async def due_agenda(self, now: datetime) -> list[AgendaItem]: ...

    # -- note -------------------------------------------------------------

    async def create_note(
        self,
        *,
        agent_id: int,
        subject: str,
        claim: str,
        evidence: str,
        confidence: float,
        as_of: datetime,
    ) -> Note: ...

    async def list_notes(
        self, *, agent_id: int, subject: str | None = None, limit: int = 50
    ) -> list[Note]: ...

    # -- plan -------------------------------------------------------------

    async def create_plan(
        self,
        *,
        plan_id: str,
        agent_id: int,
        thesis: str,
        evidence: str,
        triggers: dict,
        sizing: dict,
        stop: dict,
        invalidations: list,
        expiry: datetime | None,
        status: PlanStatus | str,
    ) -> Plan: ...

    async def get_plan(self, plan_id: str) -> Plan | None: ...

    async def list_plans(
        self,
        *,
        agent_id: int,
        status: PlanStatus | str | None = None,
        limit: int = 50,
    ) -> list[Plan]: ...

    async def update_plan(self, plan_id: str, fields: dict) -> Plan | None: ...

    async def expire_plans(self, now: datetime) -> int: ...

    # -- chat -------------------------------------------------------------

    async def create_chat_message(
        self,
        *,
        agent_id: int,
        role: ChatRole | str,
        content: str,
        trace_id: str | None = None,
        meta: dict | None = None,
    ) -> ChatMessage: ...

    async def list_chat_messages(
        self, *, agent_id: int, after_id: int | None = None, limit: int = 50
    ) -> list[ChatMessage]: ...

    # -- watchlist --------------------------------------------------------

    async def create_watch_item(
        self,
        *,
        agent_id: int,
        code: str,
        name: str = "",
        source: WatchSource | str = WatchSource.USER,
        note: str = "",
    ) -> WatchItem: ...

    async def list_watch_items(
        self, *, agent_id: int, source: WatchSource | str | None = None
    ) -> list[WatchItem]: ...

    async def get_watch_item(
        self, *, agent_id: int, code: str, source: WatchSource | str
    ) -> WatchItem | None: ...

    async def delete_watch_item(
        self, *, agent_id: int, code: str, source: WatchSource | str | None = None
    ) -> int: ...

    async def count_watch_items(
        self, *, agent_id: int, source: WatchSource | str | None = None
    ) -> int: ...

    async def commit(self) -> None: ...
