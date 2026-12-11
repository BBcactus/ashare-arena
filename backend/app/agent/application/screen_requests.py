"""选股请求状态机（链路 A：前端一句话 → agent 解析 → 结构化条件回传）。

设计：`docs/design/stock-screener-design.md` §6。三条正交职责：

- **事件**：`human.screen_request`（P0、定向）负责叫醒 agent；
  `agent.screen_result`（P2、`wake_agents=False`）负责留档供控制台/审计。
- **表**：`screen_request` 负责状态机、幂等（`client_request_id`）与 TTL。
- **REST**：前端只轮询表状态拿强类型结果，不订阅事件、不写 `event_delivery`。

状态：`pending → parsed / rejected / expired / failed`。`expired` 只能由服务端
过期扫描写入，agent 不能提交；`rejected` 必须带 `unparsed` 原文片段（禁止猜一个
相近条件），`parsed` 允许部分识别（`unparsed` 非空）。

DSL 校验复用 `analysis` 的 `parse()`，本文件不重复实现字段/算子/类型判断。
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Protocol
from uuid import UUID

from app.analysis.domain.screen_dsl import ParsedQuery, parse
from app.identity.application.presence import is_online
from app.identity.domain.models import Agent
from app.shared.audit.records import AuditRecord
from app.shared.events.application.publish import PublishEvent
from app.shared.events.domain.models import NewEvent
from app.shared.kernel.errors import Conflict, InvalidArgument, NotFound, RateLimited
from app.shared.kernel.time import now_utc, to_beijing_iso
from app.shared.kernel.trace import ensure_trace_id

#: 请求在 10 分钟内未被 agent 回调即视为过期（§6.4）。
SCREEN_REQUEST_TTL = timedelta(minutes=10)
#: 同一用户同一 agent 同时 pending 的上限（防滥用，§6.4）。
MAX_PENDING_PER_AGENT = 5
#: `question` 字数上限（§6.2）。
MAX_QUESTION_CHARS = 200

STATUS_PENDING = "pending"
STATUS_PARSED = "parsed"
STATUS_REJECTED = "rejected"
STATUS_EXPIRED = "expired"
STATUS_FAILED = "failed"


def pending_quota_lock_key(agent_id: UUID) -> str:
    """同一 agent 的 pending 配额锁 key（item 105）。

    应用层与 SQL 仓储共用同一个 key，避免两处各拼一份字符串后漂移
    （与 item 92 的 `self_trigger_quota_key` 同思路）。
    """
    return f"screen-pending:{agent_id}"

REQUEST_STATUSES = (
    STATUS_PENDING,
    STATUS_PARSED,
    STATUS_REJECTED,
    STATUS_EXPIRED,
    STATUS_FAILED,
)
#: agent 只能提交这三种终态；`expired` 由服务端扫描写入。
AGENT_SUBMIT_STATUSES = (STATUS_PARSED, STATUS_REJECTED, STATUS_FAILED)
#: 可以重试的终态（生成新 request_id，不覆盖历史）。
RETRYABLE_STATUSES = (STATUS_EXPIRED, STATUS_FAILED, STATUS_REJECTED)


@dataclass(frozen=True, slots=True)
class ScreenRequestRecord:
    """表行投影（application 层只认这个结构，不依赖 ORM）。"""

    id: int
    request_id: UUID
    user_id: UUID
    agent_id: UUID
    question: str
    client_request_id: str | None
    status: str
    parsed: dict[str, Any] | None
    parse_error: dict[str, Any] | None
    wake_id: int | None
    event_id: int | None
    created_at: datetime
    updated_at: datetime
    expires_at: datetime


class ScreenRequestRepositoryPort(Protocol):
    async def get(self, request_id: UUID) -> ScreenRequestRecord | None: ...

    async def get_by_client_id(
        self, *, user_id: UUID, client_request_id: str
    ) -> ScreenRequestRecord | None: ...

    async def add(
        self,
        *,
        request_id: UUID,
        user_id: UUID,
        agent_id: UUID,
        question: str,
        client_request_id: str | None,
        expires_at: datetime,
        trace_id: str,
    ) -> tuple[ScreenRequestRecord, bool]:
        """插入请求行；返回 `(行投影, 是否真正新建)`。

        带幂等键时并发插入同一 key 必须幂等：唯一索引冲突时返回已存在的行且
        `created=False`，调用方据此走 `deduped` 回执、不重复发事件。
        """
        ...

    async def update_result(
        self,
        request_id: UUID,
        *,
        status: str,
        parsed: dict[str, Any],
        parse_error: dict[str, Any] | None,
    ) -> ScreenRequestRecord | None:
        """状态机条件更新：仅 `pending` 行可迁移；返回 `None` 表示已被并发迁移。"""
        ...

    async def mark_expired(self, request_id: UUID) -> bool:
        """把 `pending` 行条件迁移到 `expired`；返回是否由本次调用完成迁移。

        `False` 表示行已被并发提交 / 扫描迁移，调用方必须重读行状态再答复。
        """
        ...

    async def set_event_refs(
        self, request_id: UUID, *, event_id: int | None, wake_id: int | None
    ) -> None: ...

    async def list_for_user(
        self,
        *,
        user_id: UUID,
        agent_id: UUID | None,
        status: str | None,
        limit: int,
    ) -> list[ScreenRequestRecord]: ...

    async def lock_pending_quota(self, *, agent_id: UUID) -> None:
        """串行化同一 agent 的「pending 计数 → 插入」（item 105，事务级 advisory lock）。

        调用方必须在同一事务内先调用本方法、再 `count_pending`、再 `add`：锁持有到
        事务提交/回滚，并发创建者会阻塞到前一个事务结束，其计数才能看到前一个已
        提交的 pending 行。实现方不得退化成进程内锁（多 worker 下不生效）。
        """
        ...

    async def count_pending(self, *, user_id: UUID, agent_id: UUID) -> int: ...

    async def expire_pending(self, now: datetime) -> int: ...

    async def wake_id_for(self, *, event_id: int, agent_id: UUID) -> int | None: ...

    async def listener_last_seen(self, agent_id: UUID) -> datetime | None: ...

    async def audit(self, entry: AuditRecord) -> None: ...

    async def commit(self) -> None: ...


class AgentLookupPort(Protocol):
    async def get_agent(self, agent_id: UUID) -> Agent | None: ...


@dataclass(frozen=True, slots=True)
class RequestOutcome:
    fact: dict[str, Any]
    deduped: bool = False


@dataclass(frozen=True, slots=True)
class SubmitOutcome:
    fact: dict[str, Any]
    deduped: bool = False


def _condition_view(parsed: ParsedQuery) -> list[dict[str, Any]]:
    """把 DSL 叶子条件投影成前端可编辑视图（category/label 来自字段注册表）。

    `expr` 是右值字段名（字段对字段比较）；带 expr 时 `value` 是系数（默认 1），
    前端据此重建 where，不会把「收盘价 ≥ 5 日均线」退化成常量比较。
    """
    return [
        {
            "text": condition.text,
            "field": condition.field,
            "op": condition.op,
            **({"expr": condition.rhs.name} if condition.rhs is not None else {}),
            "value": condition.value,
            **({"amp_cap": condition.amp_cap} if condition.amp_cap is not None else {}),
            "category": condition.spec.category,
            "label": condition.spec.label,
        }
        for condition in parsed.conditions
    ]


def _signature(result: dict[str, Any]) -> dict[str, Any]:
    """幂等比较口径：内容相同即视为同一结果（`responded_at` 不参与）。"""
    return {
        "status": result.get("status"),
        "query": result.get("query"),
        "conditions": result.get("conditions") or [],
        "unparsed": result.get("unparsed") or [],
        "confidence": result.get("confidence"),
        "note": result.get("note"),
    }


def _stored_signature(parsed: dict[str, Any] | None) -> dict[str, Any] | None:
    if not parsed:
        return None
    # 老结果可能没有 status 键：以行状态为准的调用方传入 status 后再比较。
    return _signature(parsed)


async def _view(
    row: ScreenRequestRecord,
    *,
    agents: AgentLookupPort,
    requests: ScreenRequestRepositoryPort,
    now: datetime,
) -> dict[str, Any]:
    """单条 `fact`（§6.5）：前端渲染条件区所需的一切，不暴露内部 id。"""
    agent = await agents.get_agent(row.agent_id)
    parsed = row.parsed or {}
    last_seen = await requests.listener_last_seen(row.agent_id)
    expired_by_clock = row.status == STATUS_PENDING and row.expires_at <= now
    return {
        "request_id": str(row.request_id),
        "status": row.status,
        "question": row.question,
        "agent_id": str(row.agent_id),
        "agent_name": agent.name if agent is not None else None,
        "query": parsed.get("query"),
        "conditions": parsed.get("conditions") or [],
        "unparsed": parsed.get("unparsed") or [],
        "confidence": parsed.get("confidence"),
        "note": parsed.get("note"),
        "created_at": to_beijing_iso(row.created_at),
        "responded_at": parsed.get("responded_at"),
        "expires_at": to_beijing_iso(row.expires_at),
        "is_expired": row.status == STATUS_EXPIRED or expired_by_clock,
        "agent_online": is_online(last_seen, now=now),
    }


class CreateScreenRequest:
    """用户发起一句话选股：落 `pending` + 发 `human.screen_request`（P0、定向）。

    幂等口径：同一 `(user_id, client_request_id)` 重复提交返回原请求
    （`deduped=true`），不重复发事件。限流：每用户每 agent 同时 pending ≤5，
    「计数 + 插入」由事务级 advisory lock 按 agent 串行化（item 105）。
    """

    def __init__(
        self,
        requests: ScreenRequestRepositoryPort,
        agents: AgentLookupPort,
        publish: PublishEvent,
    ) -> None:
        self.requests = requests
        self.agents = agents
        self.publish = publish

    async def execute(
        self,
        *,
        user_id: UUID,
        agent_id: UUID,
        question: str,
        client_request_id: str | None = None,
        hint_trade_date: str | None = None,
        trace_id: str | None = None,
        now: datetime | None = None,
    ) -> RequestOutcome:
        now = now or now_utc()
        text = (question or "").strip()
        if not text:
            raise InvalidArgument("question 不能为空", code="screen.question_required")
        if len(text) > MAX_QUESTION_CHARS:
            raise InvalidArgument(
                f"question 超过 {MAX_QUESTION_CHARS} 字",
                code="screen.question_too_long",
                detail={"max_chars": MAX_QUESTION_CHARS},
            )
        if client_request_id is not None and not client_request_id.strip():
            # 空串不是合法幂等键：显式拒绝，避免把「没填」与「填了空」混成一件事。
            raise InvalidArgument(
                "client_request_id 不能为空字符串",
                code="screen.client_request_id_invalid",
            )
        client_key = (client_request_id or "").strip() or None
        existing = await self._existing_by_client_key(
            user_id=user_id, client_request_id=client_key, now=now
        )
        if existing is not None:
            return existing

        agent = await self.agents.get_agent(agent_id)
        if (
            agent is None
            or agent.deleted_at is not None
            or agent.owner_user_id != user_id
        ):
            # 越权与不存在同口径：不泄露别人名下 agent 是否存在（§6.5）。
            raise NotFound("agent 不存在或不属于当前用户", code="agent.not_found")
        if not agent.tradable:
            raise InvalidArgument(
                "agent 当前不是 active，不能接收选股请求", code="agent.not_active"
            )

        # item 105：`count_pending` → `add` 是 check-then-insert，并发下每个请求都
        # 可能数到旧值、一起越过上限（PR #305 评审 R1 实测 20/20 落库）。用事务级
        # advisory lock 把同一 agent 的创建串行化：锁持有到本事务提交，后来者的
        # count 一定能看到前一个已提交的 pending 行（与 item 92 的发布配额同做法）。
        await self.requests.lock_pending_quota(agent_id=agent_id)
        existing = await self._existing_by_client_key(
            user_id=user_id, client_request_id=client_key, now=now
        )
        if existing is not None:
            # 等锁期间并发同 key 的赢家可能已提交：幂等回执必须先于限流判定——
            # 已存在的请求即便把 pending 顶到上限，重试也返回原请求（§6.4）。
            return existing

        pending = await self.requests.count_pending(user_id=user_id, agent_id=agent_id)
        if pending >= MAX_PENDING_PER_AGENT:
            raise RateLimited(
                f"同一 agent 同时最多 {MAX_PENDING_PER_AGENT} 条待解析的选股请求",
                code="screen.too_many_pending",
                detail={"pending": pending, "max_pending": MAX_PENDING_PER_AGENT},
            )

        request_id = uuid.uuid4()
        trace = trace_id or ensure_trace_id()
        expires_at = now + SCREEN_REQUEST_TTL
        row, created = await self.requests.add(
            request_id=request_id,
            user_id=user_id,
            agent_id=agent_id,
            question=text,
            client_request_id=client_key,
            expires_at=expires_at,
            trace_id=trace,
        )
        if not created:
            # 并发下另一个事务先插入成功（审计 P2-2）：唯一索引判我们输，按幂等回执。
            # 事件 / 唤醒 / 审计都已由赢家那一次完成，这里不再产生任何副作用。
            return RequestOutcome(
                fact=await _view(row, agents=self.agents, requests=self.requests, now=now),
                deduped=True,
            )
        receipt = await self.publish.execute(
            NewEvent(
                type="human.screen_request",
                subject_type="agent",
                subject_id=str(agent_id),
                payload={
                    "request_id": str(request_id),
                    "agent_id": str(agent_id),
                    "target_agent_id": str(agent_id),
                    "user_id": str(user_id),
                    "question": text,
                    "hint_trade_date": hint_trade_date,
                    "client_request_id": client_key,
                    "reply_tool": "screen_result_submit",
                    "field_catalog_tool": "screen_fields",
                    "expires_at": to_beijing_iso(expires_at),
                },
                dedupe_key=f"screen-request:{request_id}",
                origin=f"human:{user_id}",
                trace_id=trace,
            )
        )
        event_id = receipt.event.id if receipt.event is not None else None
        wake_id = (
            await self.requests.wake_id_for(event_id=event_id, agent_id=agent_id)
            if event_id is not None
            else None
        )
        await self.requests.set_event_refs(
            request_id, event_id=event_id, wake_id=wake_id
        )
        await self.requests.audit(
            AuditRecord(
                actor_type="owner",
                actor_id=str(user_id),
                action="screen.request.create",
                subject_type="screen_request",
                subject_id=str(request_id),
                trace_id=trace,
                result="success",
                detail={
                    "agent_id": str(agent_id),
                    "event_id": event_id,
                    "deduped": False,
                },
            )
        )
        return RequestOutcome(
            fact=await _view(row, agents=self.agents, requests=self.requests, now=now),
            deduped=False,
        )

    async def _existing_by_client_key(
        self, *, user_id: UUID, client_request_id: str | None, now: datetime
    ) -> RequestOutcome | None:
        """幂等回查：同一 `(user_id, client_request_id)` 已存在则返回原请求回执。

        在限流判定之前调用两次：进锁前走快路径，拿锁后再查一次兜住并发同 key 的
        赢家（它已在本次等锁期间提交）。
        """
        if client_request_id is None:
            return None
        existing = await self.requests.get_by_client_id(
            user_id=user_id, client_request_id=client_request_id
        )
        if existing is None:
            return None
        return RequestOutcome(
            fact=await _view(
                existing, agents=self.agents, requests=self.requests, now=now
            ),
            deduped=True,
        )


class GetScreenRequest:
    """按 request_id 读状态；不存在 / 不属于当前用户一律 404（防枚举）。"""

    def __init__(
        self,
        requests: ScreenRequestRepositoryPort,
        agents: AgentLookupPort,
    ) -> None:
        self.requests = requests
        self.agents = agents

    async def execute(
        self, *, user_id: UUID, request_id: UUID, now: datetime | None = None
    ) -> dict[str, Any]:
        now = now or now_utc()
        row = await self.requests.get(request_id)
        if row is None or row.user_id != user_id:
            raise NotFound("选股请求不存在", code="screen.request_not_found")
        return await _view(row, agents=self.agents, requests=self.requests, now=now)


class ListScreenRequests:
    """最近请求列表（默认 20 条，limit ≤100）。"""

    def __init__(
        self,
        requests: ScreenRequestRepositoryPort,
        agents: AgentLookupPort,
    ) -> None:
        self.requests = requests
        self.agents = agents

    async def execute(
        self,
        *,
        user_id: UUID,
        agent_id: UUID | None = None,
        status: str | None = None,
        limit: int = 20,
        now: datetime | None = None,
    ) -> list[dict[str, Any]]:
        now = now or now_utc()
        if status is not None and status not in REQUEST_STATUSES:
            raise InvalidArgument(
                f"未知状态 {status}",
                code="screen.status_invalid",
                detail={"allowed": list(REQUEST_STATUSES)},
            )
        if agent_id is not None:
            agent = await self.agents.get_agent(agent_id)
            if (
                agent is None
                or agent.deleted_at is not None
                or agent.owner_user_id != user_id
            ):
                raise NotFound("agent 不存在或不属于当前用户", code="agent.not_found")
        rows = await self.requests.list_for_user(
            user_id=user_id,
            agent_id=agent_id,
            status=status,
            limit=max(1, min(int(limit), 100)),
        )
        return [
            await _view(row, agents=self.agents, requests=self.requests, now=now)
            for row in rows
        ]


class RetryScreenRequest:
    """重试过期/失败/被拒的请求：生成新 request_id，不覆盖历史行。"""

    def __init__(
        self,
        requests: ScreenRequestRepositoryPort,
        agents: AgentLookupPort,
        create: CreateScreenRequest,
    ) -> None:
        self.requests = requests
        self.agents = agents
        self.create = create

    async def execute(
        self,
        *,
        user_id: UUID,
        request_id: UUID,
        now: datetime | None = None,
    ) -> RequestOutcome:
        now = now or now_utc()
        row = await self.requests.get(request_id)
        if row is None or row.user_id != user_id:
            raise NotFound("选股请求不存在", code="screen.request_not_found")
        if row.status not in RETRYABLE_STATUSES:
            raise Conflict(
                "只有 expired / failed / rejected 的请求可以重试",
                code="screen.request_not_retryable",
                detail={"status": row.status},
            )
        outcome = await self.create.execute(
            user_id=user_id,
            agent_id=row.agent_id,
            question=row.question,
            now=now,
        )
        return RequestOutcome(
            fact={**outcome.fact, "retried_from": str(request_id)},
            deduped=outcome.deduped,
        )


class SubmitScreenResult:
    """agent 回传结构化条件（`screen_result_submit` 的后端用例）。

    - 先过 `analysis` DSL 校验；不合法 422，不落结果、不发事件；
    - `rejected` 必须带 `unparsed`；`parsed` 允许部分识别；
    - 已终态的行：内容完全相同 → 200 + `deduped=true`；不同 → 409。
    """

    def __init__(
        self,
        requests: ScreenRequestRepositoryPort,
        publish: PublishEvent,
    ) -> None:
        self.requests = requests
        self.publish = publish

    async def execute(
        self,
        *,
        agent_id: UUID,
        request_id: UUID,
        status: str,
        query: dict[str, Any] | None = None,
        conditions: list[dict[str, Any]] | None = None,
        unparsed: list[str] | None = None,
        confidence: float | None = None,
        note: str | None = None,
        trace_id: str | None = None,
        now: datetime | None = None,
    ) -> SubmitOutcome:
        now = now or now_utc()
        row = await self.requests.get(request_id)
        if row is None or row.agent_id != agent_id:
            raise NotFound("选股请求不存在", code="screen.request_not_found")
        status = (status or "").strip()
        if status not in AGENT_SUBMIT_STATUSES:
            raise InvalidArgument(
                "agent 只能提交 parsed / rejected / failed",
                code="screen.status_invalid",
                detail={"allowed": list(AGENT_SUBMIT_STATUSES)},
            )

        fragments = [str(item).strip() for item in (unparsed or []) if str(item).strip()]
        text_note = (note or "").strip() or None
        result: dict[str, Any] = {
            "status": status,
            "query": None,
            "conditions": [],
            "unparsed": fragments,
            "confidence": confidence,
            "note": text_note,
            "responded_at": to_beijing_iso(now),
        }
        if status == STATUS_PARSED:
            if not isinstance(query, dict):
                raise InvalidArgument(
                    "status=parsed 必须提供 query", code="screen.query_required"
                )
            parsed_query = parse(query)
            result["query"] = query
            result["conditions"] = _condition_view(parsed_query)
        elif status == STATUS_REJECTED and not fragments:
            # v2 §4.3 的教训：未识别片段必须进 unparsed，不允许猜一个相近条件。
            raise InvalidArgument(
                "status=rejected 必须给出 unparsed 原文片段",
                code="screen.unparsed_required",
            )

        if row.status in AGENT_SUBMIT_STATUSES:
            return self._terminal_reply(row, result)

        if row.status == STATUS_EXPIRED or (
            row.status == STATUS_PENDING and row.expires_at <= now
        ):
            if row.status == STATUS_PENDING:
                # 先把「已过期」落到库里再答复：过期是服务端写的事实，不因拒绝而回滚。
                # 条件迁移返回 False 说明读→写之间被并发抢先迁移（评审 F1）——行已是
                # parsed/failed，此时仍回「已过期」就与库内事实矛盾，按最新行重新答复。
                migrated = await self.requests.mark_expired(request_id)
                await self.requests.commit()
                if not migrated:
                    latest = await self.requests.get(request_id)
                    if latest is None:
                        raise NotFound(
                            "选股请求不存在", code="screen.request_not_found"
                        )
                    return self._terminal_reply(latest, result)
            raise Conflict("选股请求已过期，请让用户重试", code="screen.request_expired")

        trace = trace_id or ensure_trace_id()
        updated = await self.requests.update_result(
            request_id,
            status=status,
            parsed=result,
            parse_error=(
                None
                if status == STATUS_PARSED
                else {"status": status, "note": text_note, "unparsed": fragments}
            ),
        )
        if updated is None:
            # 条件更新落空（审计 P2-3）：读到检查完到写入之间，行被并发迁移到终态
            # （另一个提交赢了，或过期扫描先落库）。按最新状态答复——同内容幂等回执、
            # 不同内容 / 已过期冲突；绝不把 expired 覆盖回 parsed/failed。
            latest = await self.requests.get(request_id)
            if latest is None:
                raise NotFound("选股请求不存在", code="screen.request_not_found")
            return self._terminal_reply(latest, result)
        event_status = "success" if status == STATUS_PARSED else status
        receipt = await self.publish.execute(
            NewEvent(
                type="agent.screen_result",
                subject_type="screen_request",
                subject_id=str(request_id),
                payload={
                    "request_id": str(request_id),
                    "agent_id": str(agent_id),
                    "user_id": str(row.user_id),
                    "status": status,
                    "query": result["query"],
                    "conditions": result["conditions"],
                    "unparsed": fragments,
                    "confidence": confidence,
                    "note": text_note,
                    "responded_at": result["responded_at"],
                },
                dedupe_key=f"screen-result:{request_id}",
                origin=f"agent:{agent_id}",
                trace_id=trace,
            ),
            wake_agents=False,
        )
        await self.requests.audit(
            AuditRecord(
                actor_type="agent",
                actor_id=str(agent_id),
                action="screen.result.submit",
                subject_type="screen_request",
                subject_id=str(request_id),
                trace_id=trace,
                result=event_status,
                detail={
                    "request_id": str(request_id),
                    "status": status,
                    "condition_count": len(result["conditions"]),
                    "event_id": receipt.event.id if receipt.event is not None else None,
                },
            ),
        )
        return SubmitOutcome(
            fact=self._fact(updated, result, deduped=False), deduped=False
        )

    def _terminal_reply(
        self, row: ScreenRequestRecord, result: dict[str, Any]
    ) -> SubmitOutcome:
        """已终态行的统一答复口径（串行检查与并发落空共用一套）：

        - 内容完全相同 → 幂等回执 `deduped=true`；
        - 内容不同 → 409 `screen.request_already_parsed`；
        - `expired` → 409 `screen.request_expired`（迟到结果不覆盖）。
        """
        if row.status in AGENT_SUBMIT_STATUSES:
            stored = _stored_signature(row.parsed)
            candidate = _signature(result)
            if stored is not None and stored == candidate:
                return SubmitOutcome(
                    fact=self._fact(row, result, deduped=True), deduped=True
                )
            raise Conflict(
                "该选股请求已有结果，内容不同不再接受",
                code="screen.request_already_parsed",
                detail={"status": row.status},
            )
        raise Conflict("选股请求已过期，请让用户重试", code="screen.request_expired")

    @staticmethod
    def _fact(
        row: ScreenRequestRecord, result: dict[str, Any], *, deduped: bool
    ) -> dict[str, Any]:
        return {
            "request_id": str(row.request_id),
            "status": row.status if deduped else result["status"],
            "query": result["query"],
            "conditions": result["conditions"],
            "unparsed": result["unparsed"],
            "confidence": result["confidence"],
            "note": result["note"],
            "responded_at": result["responded_at"],
            "deduped": deduped,
        }


class ExpireScreenRequests:
    """每 5 分钟的过期扫描：`pending` 且超过 `expires_at` → `expired`（不删行）。"""

    def __init__(self, requests: ScreenRequestRepositoryPort) -> None:
        self.requests = requests

    async def execute(self, *, now: datetime | None = None) -> int:
        now = now or now_utc()
        count = await self.requests.expire_pending(now)
        if count:
            await self.requests.commit()
        return count


__all__ = [
    "AGENT_SUBMIT_STATUSES",
    "MAX_PENDING_PER_AGENT",
    "MAX_QUESTION_CHARS",
    "REQUEST_STATUSES",
    "SCREEN_REQUEST_TTL",
    "CreateScreenRequest",
    "ExpireScreenRequests",
    "GetScreenRequest",
    "ListScreenRequests",
    "RetryScreenRequest",
    "ScreenRequestRecord",
    "SubmitScreenResult",
    "pending_quota_lock_key",
]
