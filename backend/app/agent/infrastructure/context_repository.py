"""上下文读侧仓储（item 243 S2）：按 CLI 会话聚合 `run_prompt` + 读取单轮上下文。

只读。和 `SqlPromptReader` 分开是因为这里的主键是「CLI 会话」而不是「一行 prompt」：
聚合走 SQL `GROUP BY context_session_id`（`context_session_id IS NULL` 单独一组：老 listener、
CLI 新开会话的首轮快照、以及会话无关的运行都可能没有会话号），详情再按会话取
元数据行；正文列在会话/轮次列表里 `defer` 掉，避免一页几百 KB。

跨域（`agent_conversation_events` / `chat_message` / `run_record`）都是本领域内或
shared 的只读投影，不写任何数据。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer

from app.agent.infrastructure.models import (
    AgentConversation,
    AgentConversationEvent,
    ChatMessage,
    RunPrompt,
)
from app.shared.events.infrastructure.models import RunRecord


def _turn_key():
    """一轮的唯一键：优先 `run_id`，老数据没有 run 时退回本次唤醒的 `session_id`。

    不能用 `'turn-run-'||run_id` 拼 batch（人工轮是 `turn-<client_message_id>`，
    见 design §5.4）；`session_id`（`wake:1234`）每轮唯一，天然是一轮的标识。
    """
    return func.coalesce(sa.cast(RunPrompt.run_id, sa.Text), RunPrompt.session_id)


def _token_expr():
    """`session.total_tokens`（整数，累计吞吐）→ bigint；缺列/空串按 NULL，不填 0。"""
    return sa.cast(
        func.nullif(RunPrompt.session_info["total_tokens"].astext, ""),
        sa.BigInteger,
    )


def _load_failed_expr():
    """JSON 布尔在 `->>` 下是 'true'；缺字段为 NULL，按 false 计。"""
    return func.coalesce(RunPrompt.session_info["load_failed"].astext, "false") == "true"


def _call_id_expr():
    """tool_call/tool_result 的配对键，兼容三种历史字段名（见 `turns.py:_call_id_of`）。"""
    return func.coalesce(
        AgentConversationEvent.payload["call_id"].astext,
        AgentConversationEvent.payload["tool_call_id"].astext,
        AgentConversationEvent.payload["tool_use_id"].astext,
        AgentConversationEvent.source_event_id,
        sa.cast(AgentConversationEvent.id, sa.Text),
    )


class SqlContextReader:
    """按 CLI 会话聚合 + 单轮详情。所有时间过滤都用 `run_prompt.ingested_at`。"""

    def __init__(self, session: AsyncSession) -> None:
        self.db = session

    # ------------------------------------------------------------ 公共过滤

    @staticmethod
    def _filters(
        agent_id: UUID,
        *,
        since: datetime | None = None,
        until: datetime | None = None,
        cli: str | None = None,
        transport: str | None = None,
    ) -> list[Any]:
        filters: list[Any] = [RunPrompt.agent_id == agent_id]
        if since is not None:
            filters.append(RunPrompt.ingested_at >= since)
        if until is not None:
            filters.append(RunPrompt.ingested_at <= until)
        if cli:
            filters.append(RunPrompt.cli == cli)
        if transport:
            filters.append(RunPrompt.transport == transport)
        return filters

    @staticmethod
    def _sid_condition(sids: list[str | None]):
        """页面里可能同时有真实会话与 NULL（未分组）桶。"""
        clauses = []
        real = [sid for sid in sids if sid is not None]
        if real:
            clauses.append(RunPrompt.context_session_id.in_(real))
        if any(sid is None for sid in sids):
            clauses.append(RunPrompt.context_session_id.is_(None))
        return or_(*clauses) if clauses else sa.false()

    # ------------------------------------------------------------ 会话聚合

    async def sessions(
        self,
        agent_id: UUID,
        *,
        since: datetime | None = None,
        until: datetime | None = None,
        cli: str | None = None,
        transport: str | None = None,
        cursor: tuple[datetime, str | None] | None = None,
        limit: int = 20,
        include_ungrouped: bool = False,
    ) -> tuple[list[dict[str, Any]], bool, int]:
        """一页会话（按最后一轮时间倒序），返回 `(items, has_more, total_sessions)`。

        `context_session_id IS NULL` 的行默认不参与聚合（不出「未分组」桶）。注意它不全是
        历史数据：CLI 新开会话的首轮快照在 spawn 前上报，那时还拿不到会话号，同样是 NULL。
        `include_ungrouped=True` 只在排查时用，`total` 也跟着包含它。
        """
        filters = self._filters(agent_id, since=since, until=until, cli=cli, transport=transport)
        if not include_ungrouped:
            filters.append(RunPrompt.context_session_id.is_not(None))
        return await self._session_items(filters, cursor=cursor, limit=limit)

    async def session(
        self, agent_id: UUID, context_session_id: str | None
    ) -> dict[str, Any] | None:
        """单个会话的聚合头；`None` 表示未分组桶（老 listener、CLI 新会话首轮等没会话号的行）。"""
        filters = self._filters(agent_id)
        filters.append(
            RunPrompt.context_session_id.is_(None)
            if context_session_id is None
            else RunPrompt.context_session_id == context_session_id
        )
        items, _, _ = await self._session_items(filters, cursor=None, limit=None)
        return items[0] if items else None

    async def _session_items(
        self,
        filters: list[Any],
        *,
        cursor: tuple[datetime, str | None] | None,
        limit: int | None,
    ) -> tuple[list[dict[str, Any]], bool, int]:
        sid = RunPrompt.context_session_id
        aggregate = (
            select(
                sid.label("context_session_id"),
                func.count(sa.distinct(_turn_key())).label("turns"),
                func.count().label("prompt_rows"),
                func.count()
                .filter(and_(RunPrompt.variant == "full", RunPrompt.used.is_(True)))
                .label("full_used"),
                func.count()
                .filter(and_(RunPrompt.variant == "resume", RunPrompt.used.is_(True)))
                .label("resume_used"),
                func.count()
                .filter(and_(RunPrompt.variant == "full", RunPrompt.used.is_(False)))
                .label("unused_full"),
                func.min(RunPrompt.ingested_at).label("first_at"),
                func.max(RunPrompt.ingested_at).label("last_at"),
                func.max(_token_expr()).label("token_total"),
                func.min(_token_expr()).label("token_min"),
                func.count().filter(_token_expr().is_not(None)).label("token_samples"),
                func.count().filter(_load_failed_expr()).label("load_failed"),
            )
            .where(*filters)
            .group_by(sid)
            .subquery("context_session_agg")
        )
        sort_key = func.coalesce(aggregate.c.context_session_id, "")
        total = int(
            (await self.db.execute(select(func.count()).select_from(aggregate))).scalar_one()
        )
        statement = select(aggregate)
        if cursor is not None:
            last_at, cursor_sid = cursor
            statement = statement.where(
                or_(
                    aggregate.c.last_at < last_at,
                    and_(
                        aggregate.c.last_at == last_at,
                        sort_key > (cursor_sid or ""),
                    ),
                )
            )
        statement = statement.order_by(aggregate.c.last_at.desc(), sort_key.asc())
        if limit is not None:
            statement = statement.limit(limit + 1)
        rows = list((await self.db.execute(statement)).mappings())
        has_more = limit is not None and len(rows) > limit
        page = rows[:limit] if limit is not None else rows

        page_sids = [row["context_session_id"] for row in page]
        latest = await self._latest_snapshots(filters, page_sids, used_full=False)
        latest_full = await self._latest_snapshots(filters, page_sids, used_full=True)
        origins = await self._origin_counts(filters, page_sids)
        usage = await self._usage_totals(filters, page_sids)
        items = [
            {
                **dict(row),
                "usage": usage.get(row["context_session_id"]),
                "latest": latest.get(row["context_session_id"]),
                "latest_full": latest_full.get(row["context_session_id"]),
                "origins": origins.get(row["context_session_id"], {}),
            }
            for row in page
        ]
        return items, has_more, total

    async def _usage_totals(self, filters: list[Any], sids: list[str | None]) -> dict:
        """按去重 run 汇总实测用量，备选 prompt 和重试不重复入账。"""
        if not sids:
            return {}
        selected = (
            select(RunPrompt.context_session_id.label("sid"), RunPrompt.run_id.label("run_id"))
            .where(*filters, self._sid_condition(sids))
            .distinct()
            .subquery()
        )
        statement = (
            select(
                selected.c.sid,
                func.count(RunRecord.id).label("measured_runs"),
                func.sum(RunRecord.token_input).label("input"),
                func.sum(RunRecord.token_output).label("output"),
                func.sum(RunRecord.token_cache_read).label("cache_read"),
                func.sum(RunRecord.token_cache_write).label("cache_write"),
            )
            .join(RunRecord, RunRecord.id == selected.c.run_id)
            .where(RunRecord.token_measured.is_(True))
            .group_by(selected.c.sid)
        )
        return {
            row["sid"]: {
                key: int(row[key]) if row[key] is not None else None
                for key in ("measured_runs", "input", "output", "cache_read", "cache_write")
            }
            for row in (await self.db.execute(statement)).mappings()
        }

    async def _latest_snapshots(
        self,
        filters: list[Any],
        sids: list[str | None],
        *,
        used_full: bool,
    ) -> dict[str | None, dict[str, Any]]:
        """每组最近一行的 cli/transport/listener_version/session；`used_full` 只看实际发送的全量。

        用窗口函数而不是 `DISTINCT ON`：后者在 SQLAlchemy 2.0 里已标记弃用，
        而 `row_number()` 的 `partition by NULL` 恰好把全部老数据当一个分区（未分组桶）。
        """
        if not sids:
            return {}
        ranked = select(
            RunPrompt.context_session_id.label("sid"),
            RunPrompt.cli,
            RunPrompt.transport,
            RunPrompt.listener_version,
            RunPrompt.session_info,
            RunPrompt.ingested_at,
            RunPrompt.id,
            func.row_number()
            .over(
                partition_by=RunPrompt.context_session_id,
                order_by=(RunPrompt.ingested_at.desc(), RunPrompt.id.desc()),
            )
            .label("rn"),
        ).where(*filters, self._sid_condition(sids))
        if used_full:
            ranked = ranked.where(RunPrompt.used.is_(True), RunPrompt.variant == "full")
        ranked_sub = ranked.subquery()
        statement = select(ranked_sub).where(ranked_sub.c.rn == 1)
        rows = (await self.db.execute(statement)).mappings()
        return {
            row["sid"]: {
                "cli": row["cli"],
                "transport": row["transport"],
                "listener_version": row["listener_version"],
                "session_info": row["session_info"] or {},
                "ingested_at": row["ingested_at"],
                "prompt_id": row["id"],
            }
            for row in rows
        }

    async def _origin_counts(
        self, filters: list[Any], sids: list[str | None]
    ) -> dict[str | None, dict[str, int]]:
        """唤醒来源分布：只数实际发送的行，同一轮的重试用 `_turn_key` 去重。"""
        if not sids:
            return {}
        statement = (
            select(
                RunPrompt.context_session_id,
                RunPrompt.origin,
                func.count(sa.distinct(_turn_key())).label("turns"),
            )
            .where(
                *filters,
                RunPrompt.used.is_(True),
                self._sid_condition(sids),
            )
            .group_by(RunPrompt.context_session_id, RunPrompt.origin)
        )
        out: dict[str | None, dict[str, int]] = {}
        for row in (await self.db.execute(statement)).mappings():
            out.setdefault(row["context_session_id"], {})[row["origin"] or ""] = int(
                row["turns"] or 0
            )
        return out

    # ------------------------------------------------------------ 会话内轮次

    async def context_prompts(
        self, agent_id: UUID, context_session_id: str | None
    ) -> list[RunPrompt]:
        """一个会话下所有轮的元数据行（`content` 延迟加载，列表不吐正文）。"""
        statement = (
            select(RunPrompt)
            .options(defer(RunPrompt.content))
            .where(
                RunPrompt.agent_id == agent_id,
                RunPrompt.context_session_id.is_(None)
                if context_session_id is None
                else RunPrompt.context_session_id == context_session_id,
            )
            .order_by(RunPrompt.ingested_at.asc(), RunPrompt.id.asc())
        )
        return list((await self.db.execute(statement)).scalars())

    async def runs_by_ids(self, run_ids: list[int]) -> dict[int, RunRecord]:
        if not run_ids:
            return {}
        statement = select(RunRecord).where(RunRecord.id.in_(run_ids))
        return {int(row.id): row for row in (await self.db.execute(statement)).scalars()}

    async def tool_counts(self, agent_id: UUID, batch_ids: list[str]) -> dict[str, int]:
        """每个 batch 的 tool_call 次数（按 call_id 去重，状态推进不重复计数）。"""
        if not batch_ids:
            return {}
        statement = (
            select(
                AgentConversationEvent.batch_id,
                func.count(sa.distinct(_call_id_expr())).label("calls"),
            )
            .join(
                AgentConversation,
                AgentConversation.id == AgentConversationEvent.conversation_id,
            )
            .where(
                AgentConversation.agent_id == agent_id,
                AgentConversationEvent.batch_id.in_(batch_ids),
                AgentConversationEvent.kind == "tool_call",
            )
            .group_by(AgentConversationEvent.batch_id)
        )
        return {
            str(row["batch_id"]): int(row["calls"] or 0)
            for row in (await self.db.execute(statement)).mappings()
        }

    async def tool_name_counts(
        self, agent_id: UUID, batch_ids: list[str]
    ) -> dict[str, dict[str, int]]:
        """每个 batch 按工具名统计调用次数（按 call_id 去重，看同轮是否重复调用）。"""
        if not batch_ids:
            return {}
        name_expr = AgentConversationEvent.payload["name"].astext
        statement = (
            select(
                AgentConversationEvent.batch_id,
                name_expr.label("name"),
                func.count(sa.distinct(_call_id_expr())).label("calls"),
            )
            .join(
                AgentConversation,
                AgentConversation.id == AgentConversationEvent.conversation_id,
            )
            .where(
                AgentConversation.agent_id == agent_id,
                AgentConversationEvent.batch_id.in_(batch_ids),
                AgentConversationEvent.kind == "tool_call",
                name_expr.is_not(None),
            )
            .group_by(AgentConversationEvent.batch_id, name_expr)
        )
        out: dict[str, dict[str, int]] = {}
        for row in (await self.db.execute(statement)).mappings():
            batch = str(row["batch_id"])
            name = str(row["name"] or "")
            if not name:
                continue
            out.setdefault(batch, {})[name] = int(row["calls"] or 0)
        return out

    # ------------------------------------------------------------ 单轮上下文

    async def prompts_for_run(self, run_id: int) -> list[RunPrompt]:
        """单轮全部变体（含正文）：实际发送 + 未发送的 full 备选要一起看。"""
        statement = (
            select(RunPrompt)
            .where(RunPrompt.run_id == run_id)
            .order_by(RunPrompt.attempt.asc(), RunPrompt.id.asc())
        )
        return list((await self.db.execute(statement)).scalars())

    async def run(self, run_id: int) -> RunRecord | None:
        return await self.db.get(RunRecord, run_id)

    async def chat_messages(self, agent_id: UUID, batch_ids: list[str]) -> list[ChatMessage]:
        if not batch_ids:
            return []
        statement = (
            select(ChatMessage)
            .where(
                ChatMessage.agent_id == agent_id,
                ChatMessage.batch_id.in_(batch_ids),
                ChatMessage.role.in_(("user", "agent")),
            )
            .order_by(ChatMessage.created_at.asc(), ChatMessage.id.asc())
        )
        return list((await self.db.execute(statement)).scalars())

    async def tool_events(
        self, agent_id: UUID, batch_ids: list[str]
    ) -> list[AgentConversationEvent]:
        """单轮所有 tool_call/tool_result，按会话序号升序，供应用层配对。"""
        if not batch_ids:
            return []
        statement = (
            select(AgentConversationEvent)
            .join(
                AgentConversation,
                AgentConversation.id == AgentConversationEvent.conversation_id,
            )
            .where(
                AgentConversation.agent_id == agent_id,
                AgentConversationEvent.batch_id.in_(batch_ids),
                AgentConversationEvent.kind.in_(("tool_call", "tool_result")),
            )
            .order_by(
                AgentConversationEvent.sequence.asc(),
                AgentConversationEvent.id.asc(),
            )
        )
        return list((await self.db.execute(statement)).scalars())

    async def event_kind_counts(self, agent_id: UUID, batch_ids: list[str]) -> dict[str, int]:
        if not batch_ids:
            return {}
        statement = (
            select(
                AgentConversationEvent.kind,
                func.count().label("n"),
            )
            .join(
                AgentConversation,
                AgentConversation.id == AgentConversationEvent.conversation_id,
            )
            .where(
                AgentConversation.agent_id == agent_id,
                AgentConversationEvent.batch_id.in_(batch_ids),
            )
            .group_by(AgentConversationEvent.kind)
        )
        return {
            str(row["kind"]): int(row["n"] or 0)
            for row in (await self.db.execute(statement)).mappings()
        }

    async def events(
        self,
        agent_id: UUID,
        batch_ids: list[str],
        *,
        kind: str | None = None,
        after_sequence: int | None = None,
        limit: int = 50,
    ) -> tuple[list[AgentConversationEvent], bool, int]:
        """原始事件流（游标=会话内 `sequence`），给「看某次工具返回全文」用。"""
        if not batch_ids:
            return [], False, 0
        base = [
            AgentConversation.agent_id == agent_id,
            AgentConversationEvent.batch_id.in_(batch_ids),
        ]
        if kind:
            base.append(AgentConversationEvent.kind == kind)
        total = int(
            (
                await self.db.execute(
                    select(func.count())
                    .select_from(AgentConversationEvent)
                    .join(
                        AgentConversation,
                        AgentConversation.id == AgentConversationEvent.conversation_id,
                    )
                    .where(*base)
                )
            ).scalar_one()
        )
        statement = (
            select(AgentConversationEvent)
            .join(
                AgentConversation,
                AgentConversation.id == AgentConversationEvent.conversation_id,
            )
            .where(*base)
        )
        if after_sequence is not None:
            statement = statement.where(AgentConversationEvent.sequence > after_sequence)
        statement = statement.order_by(
            AgentConversationEvent.sequence.asc(),
            AgentConversationEvent.id.asc(),
        ).limit(limit + 1)
        rows = list((await self.db.execute(statement)).scalars())
        has_more = len(rows) > limit
        return rows[:limit], has_more, total
