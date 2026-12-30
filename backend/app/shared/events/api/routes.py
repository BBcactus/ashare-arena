"""事件中枢 REST + SSE（`docs/agent-bridge.md` §4、`docs/agent-listener.md` §4）。

两条通道互补：
- **SSE 长连接**（`GET /api/v1/agent/events/stream`）：唤醒信号即时推送，认领即标 running；
- **轮询兜底**（`POST /api/v1/wakes/claim`）：长连接断了不漏事件。

两者都走同一套 `FOR UPDATE SKIP LOCKED` 认领，`dedupe_key` + `wake_queue` 唯一键保证不重复唤醒。
"""

from __future__ import annotations

import json
import logging
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from app.agent.application.autonomy_experiment import resolve_autonomy_flags
from app.agent.application.prompt_claim import freeze_prompt_claim
from app.agent.application.utterance_actions import (
    pending_unclosed_promises,
    resolve_actions,
)
from app.analysis.application.wake_snapshot import GetWakeQuoteSnapshot, payload_or_none
from app.analysis.infrastructure.wake_snapshot_repository import SqlWakeSnapshotRepository
from app.core.config import settings
from app.identity.api.deps import (
    SSE_AUTH_RECHECK_SECONDS,
    AgentIdentityDep,
    EventPublisherDep,
    OwnerOrServiceDep,
    WakeReaderDep,
    extract_key,
    identity_credentials_current,
)
from app.identity.application.capability_upgrade import (
    ClaimCapabilityNotices,
    ReleaseCapabilityNotices,
)
from app.identity.application.presence import (
    listener_capability_gap,
    note_claim_listener,
    note_listener_conflict_audit,
)
from app.identity.domain.models import AgentStatus
from app.identity.infrastructure.capability_upgrade_repository import (
    SqlCapabilityUpgradeRepository,
)
from app.identity.infrastructure.role_catalog import SqlRoleCatalog
from app.identity.infrastructure.sql_repository import SqlIdentityRepository
from app.marketdata.application.read_quote_stream import BuildWakeStreamSummary
from app.marketdata.domain.quote_stream_view import StreamSummaryConfig
from app.marketdata.infrastructure.quote_stream_scope import SqlAgentStreamScope
from app.shared.audit.records import AuditRecord
from app.shared.audit.store import record as audit_record
from app.shared.events.application.publish import PublishEvent
from app.shared.events.application.quiet_backlog import ClaimQuietBacklog
from app.shared.events.application.quiet_news_digest import ClaimQuietNewsDigest
from app.shared.events.application.wake import (
    ClaimWakes,
    CompleteWake,
    FailWake,
    PeekWakes,
    ReapOrphanWakes,
    ReapStaleClaims,
    ReapTimeouts,
    RequeueUnexecutedWake,
    expired_receipt_fact,
)
from app.shared.events.application.wake_signal import wait_wake_queued
from app.shared.events.domain.authorization import DeliveryActor
from app.shared.events.domain.budget import (
    CODE_TOKEN_BUDGET,
    LEVEL_ROOM_DAY,
    BudgetLimits,
    day_start,
)
from app.shared.events.domain.catalog import is_registered, severity_of
from app.shared.events.domain.models import NewEvent, RunState, WakeOutcome
from app.shared.events.domain.ports import EventStorePort
from app.shared.events.domain.producer import (
    agent_may_publish,
    owner_may_publish,
    service_origin_for,
)
from app.shared.events.domain.timeouts import TaskKind, TimeoutPolicy
from app.shared.events.domain.turn_batch import turn_batch_for_wake
from app.shared.events.domain.usage import TokenUsage
from app.shared.events.domain.visibility import visible_to_agent
from app.shared.events.infrastructure.batch_delivery import record_results
from app.shared.events.infrastructure.directory import (
    SqlAccountAudience,
    SqlDeliveryScope,
    SqlRoomAudience,
)
from app.shared.events.infrastructure.models import WakeQueue
from app.shared.events.infrastructure.sql_store import SqlEventStore
from app.shared.infra.db import session_scope
from app.shared.kernel.envelope import api_ok
from app.shared.kernel.errors import (
    Conflict,
    Forbidden,
    InvalidArgument,
    NotFound,
    RateLimited,
)
from app.shared.kernel.query import reject_unknown_query_params
from app.shared.kernel.result import jsonable
from app.shared.kernel.schemas import AwareDateTime
from app.shared.kernel.time import now_utc
from app.shared.kernel.uuid_values import json_dumps, optional_uuid
from app.strategy.domain.role_profile import resolve_run_profile

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/api/v1", tags=["events"],
    # 未声明的查询参数直接 422：FastAPI 默认静默忽略，调用方会拿着默认值当查询结果用。
    dependencies=[Depends(reject_unknown_query_params)],
)

# SSE 轮询间隔 / 心跳间隔（秒）
SSE_TICK_SECONDS = 2.0
SSE_HEARTBEAT_SECONDS = 15.0
#: agent 状态复查间隔。SSE 建连时快照 `awake`（`paused` 不再被唤醒），但停用/删除
#: 发生在连接之后——管理端停用 agent 的 apikey 会被认证层拒绝，长连接却还挂着，
#: 继续把 wake 推给一个已经不能执行的身份。每 10s 重读一次 `agent.status` /
#: `deleted_at`，有变化就结束流（listener 重连时由身份闸按新状态拒）；10s 与心跳
#: 同量级，停用后最长一个心跳周期断流，也不会每个 tick 都打库。
SSE_STATUS_RECHECK_SECONDS = 10.0


def _store(request: Request) -> EventStorePort:
    """容器优先（可注入假仓储做测试），没装容器时退化为直连 session。"""
    container = getattr(request.app.state, "events", None)
    return container.store if container is not None else SqlEventStore  # type: ignore[return-value]


def _wake_live_indexes(request: Request) -> Any:
    """唤醒快照的实时指数来源（`ListIndexes.execute`）。

    交易时段指数的日线永远落后一个交易日（当天那根 15:05 后才落库），prompt 的
    行情流段必须叠实时，否则会把上一交易日收盘写成「本轮行情」（owner 2026-11-30）。
    直接复用行情容器的 `ListIndexes`：批量请求 + 10s 缓存 + 两档会话判定都在里面，
    不在认领热路径上另起一套取数。没装配行情容器时返回 `None`（退化为纯库读）。
    """
    marketdata = getattr(request.app.state, "marketdata", None)
    list_indexes = getattr(marketdata, "list_indexes", None)
    return getattr(list_indexes, "execute", None)


def _wake_stream_calendar(request: Request) -> Any:
    """唤醒行情流摘要的交易日历端口（`TradingCalendarPort`）；未装配则退化纯函数。"""
    marketdata = getattr(request.app.state, "marketdata", None)
    return getattr(marketdata, "calendar", None)


def _wake_stream_summary_config() -> StreamSummaryConfig:
    """从统一配置读摘要上限/阈值；配置缺省时回落到领域默认值。"""
    return StreamSummaryConfig(
        max_chars=settings.quote_stream_summary_max_chars,
        max_symbols=settings.quote_stream_summary_max_symbols,
        window_seconds=settings.quote_stream_summary_window_seconds,
        change_pct=Decimal(str(settings.quote_stream_summary_change_pct)),
        book_imbalance=Decimal(str(settings.quote_stream_summary_book_imbalance)),
        stale_after_seconds=settings.quote_stream_summary_stale_seconds,
    )


class PublishEventBody(BaseModel):
    type: str = Field(..., description="事件类型，见 docs/event-catalog.md")
    subject_type: str = Field(..., description="stock/agent/plan/order/board...")
    subject_id: str
    payload: dict[str, Any] = Field(default_factory=dict)
    dedupe_key: str | None = Field(None, max_length=200)
    #: 已废弃（agent/owner）：origin 由写通道凭证推导（agent → `agent:{id}`；owner key →
    #: `human:owner:main`）。字段保留只为兼容旧调用方；传了也不落库，与推导值不同
    #: 时打 warning 留痕。origin 决定被唤醒会话的授权级别，不能由调用方自报（item 86）。
    #: 服务间 token 例外：origin 由事件类型在目录里的生产者推导，自报只用于一致性校验
    #: （不一致 → 403 `event.origin_forbidden`）。
    origin: str | None = Field(
        None,
        description="已废弃：由服务端按凭证推导（agent → agent:{id}；owner → human:owner:main）",
    )
    severity: int | None = Field(None, ge=0, le=2)
    trace_id: str = ""
    as_of: datetime | None = None


class EventReceipt(BaseModel):
    event_id: int = Field(gt=0)
    outcome: WakeOutcome
    summary: str = Field("", max_length=1000)


class ActionResolution(BaseModel):
    id: int = Field(gt=0)
    action: str = Field(..., min_length=1, max_length=32)
    note: str = Field("", max_length=500)
    commitment_id: str | None = Field(None, max_length=128)


class WakeDoneBody(BaseModel):
    expected_run_id: int | None = Field(None, gt=0)
    run_id: int | None = Field(None, gt=0)
    event_results: list[EventReceipt] | None = None
    finish_attempt: bool = False
    #: `False` = 本轮**根本没跑**（上游认证失败 / CLI 不存在）：服务端记真实失败原因、
    #: 唤醒按租约回队列、`attempts` 回退——上游故障不能算成 agent 违约（item 318）。
    attempt_executed: bool = True
    #: 显式失败（provider 在 prompt 提交后报 quota/服务错误等）：CompleteWake 落
    #: `state=failed` + `failure_reason`，不再记成 `state=ok`。旧 listener 不带时语义不变。
    failed: bool = False
    failure_code: str = Field("", max_length=64)
    #: prompt 已交给 provider（ACP `session/prompt` 已发出）。批次缺逐项回执时不能再
    #: 走 FailWake 退避重投（可能让 DSH 重复执行同一 prompt），改落明确 failed 终态。
    prompt_submitted: bool = False
    session_id: str
    outcome: WakeOutcome | None = None
    summary: str = Field("", max_length=2000)
    #: naive 按上海墙上时间补时区（`AwareDateTime`）：这类「下次唤醒时间」字段迟早要和
    #: `now` 比较，不能留 naive 在库/下游。
    next_at: AwareDateTime | None = None
    token_used: int = Field(0, ge=0)
    #: 计量的拆分口径（item 111 / S1）。**都不传 = 未计量**，不是「消耗 0」：
    #: 服务端落 `token_measured=False` 并按每次估算记账（见 `domain/budget.py`）。
    #: claude：input 不含缓存，总量 = input + cache_write + cache_read + output；
    #: codex：cached 是 input 的子集，总量 = input + output。
    token_input: int | None = Field(None, ge=0)
    token_output: int | None = Field(None, ge=0)
    token_cache_read: int | None = Field(None, ge=0)
    token_cache_write: int | None = Field(None, ge=0)
    usage_source: str = Field("", max_length=64, description="claude-result / codex-turn / …")
    #: ACP adapter 实报的上下文窗口快照（used/size）；都不传 = 未提供，不写 0。
    context_used: int | None = Field(None, ge=0)
    context_size: int | None = Field(None, gt=0)
    context_source: str = Field("", max_length=64)
    #: listener 侧观察到快照的 Unix 秒（UTC）；转成带时区时间落库。
    context_updated_at: float | None = Field(None, ge=0)
    #: 本轮对平台抽取的未结动作/承诺草稿的明确处置。仅当平台启用未结承诺
    #: 收尾校验（`autonomy_promise_gate_enabled`）时，未处置承诺才使收尾被拒
    #: （`wake.unclosed_promises`，outcome=blocked/failed 除外）；默认不拦截。
    promise_resolutions: list[ActionResolution] | None = Field(None, max_length=20)
    #: 给平台/审计看的未解决说明（不代替登记，仅留痕）。
    unresolved: list[str] = Field(default_factory=list, max_length=10)

    def to_usage(self) -> TokenUsage:
        """归一成 domain 的 `TokenUsage`；一个计数都没给就是未计量。"""
        has_context = self.context_used is not None and self.context_size is not None
        context_updated_at = (
            datetime.fromtimestamp(self.context_updated_at, tz=UTC)
            if has_context and self.context_updated_at is not None
            else None
        )
        if (
            self.token_input is None
            and self.token_output is None
            and self.token_cache_read is None
            and self.token_cache_write is None
        ):
            base = TokenUsage.unmeasured(self.usage_source or "unmeasured")
        else:
            base = TokenUsage(
                input=self.token_input or 0,
                output=self.token_output or 0,
                cache_read=self.token_cache_read or 0,
                cache_write=self.token_cache_write or 0,
                measured=True,
                source=self.usage_source or "listener",
            )
        if not has_context:
            return base
        return replace(
            base,
            context_used=self.context_used,
            context_size=self.context_size,
            context_source=self.context_source or "acp_usage_update",
            context_updated_at=context_updated_at,
        )


@router.post("/events")
async def publish_event(body: PublishEventBody, publisher: EventPublisherDep):
    """发布事件（写通道，item 86 / item 92）：必须显式凭证，origin 与类型都受控。

    匿名一律 401，**与 `api_auth_required` 无关**——读接口的 dev 回落不扩到写通道。
    凭证决定能发什么：

    - agent apikey → 只能发目录标为 agent 产出的 `agent.*`，origin 固定
      `agent:{id}`，dedupe_key 自动加 `agent:{id}:` 前缀；
    - owner key → 只能发 `human.*`，origin 固定 `human:owner:main`，dedupe_key 不加前缀；
    - 服务间 token → 只能发内部服务类别（rule/scheduler/trading/system）的类型，
      origin 由目录推导、请求体只做一致性校验，dedupe_key 加 `service:` 前缀。

    请求体里的 `origin` 不参与落库（agent/owner 与推导值不同打 warning；服务身份
    不一致直接 403）。agent 不能自报 `severity=0`（会绕过唤醒预算/静默/冷却）。
    同一调用方同 `dedupe_key` 重复发布不新建事件；跨身份去重键互不可见。
    """
    event_type = body.type
    # 未注册类型先给 422（与 item 86 的契约一致）：白名单只回答「能不能发」，
    # 「这个类型存不存在」在目录层回答，错误码不能混。
    if not is_registered(event_type):
        raise InvalidArgument(
            f"未注册的事件类型 {event_type}，先在 docs/event-catalog.md 登记",
            detail={"type": event_type},
        )
    if publisher.kind == "agent":
        if not agent_may_publish(event_type):
            raise Forbidden(
                f"agent 不能发布事件类型 {event_type}：只允许 agent.* 里标为 agent 产出的类型",
                code="event.type_forbidden",
            )
        origin = publisher.origin
    elif publisher.kind == "owner":
        if not owner_may_publish(event_type):
            raise Forbidden(
                f"owner 通道不能发布事件类型 {event_type}：只允许 human.*",
                code="event.type_forbidden",
            )
        origin = publisher.origin
    else:  # service
        derived = service_origin_for(event_type)
        if derived is None:
            raise Forbidden(
                f"服务间通道不能发布事件类型 {event_type}：只允许内部服务产出的类型",
                code="event.type_forbidden",
            )
        if body.origin is not None and body.origin != derived:
            raise Forbidden(
                f"事件类型 {event_type} 的生产者固定为 {derived!r}，与请求体 origin "
                f"{body.origin!r} 不一致",
                code="event.origin_forbidden",
            )
        origin = derived
    if body.origin is not None and publisher.kind != "service" and body.origin != origin:
        logger.warning(
            "POST /events 忽略调用方自报 origin=%r，按凭证推导为 %r（kind=%s）",
            body.origin,
            origin,
            publisher.kind,
        )
    # 事件级别只允许「不高于目录」：severity 数字越小越急，agent 自报更小的值等于
    # 把 P2 抬成 P1/P0（P0 会跳过唤醒预算 / 静默 / 冷却三闸，审计 P2-6 / P2-1 派生）。
    if publisher.kind == "agent" and body.severity is not None:
        catalog_severity = severity_of(event_type)
        if body.severity < catalog_severity:
            raise Forbidden(
                f"{event_type} 的目录级别是 P{catalog_severity}，agent 不能自报更高优先级"
                "（severity=0 会跳过预算/静默/冷却三闸）",
                code="event.severity_forbidden",
            )
    dedupe_key = publisher.scoped_dedupe_key(body.dedupe_key)
    async with session_scope() as session:
        store = SqlEventStore(session)
        # 来源限流（item 92）：只按 agent 自己的 origin 计（owner/服务是受信通道）。
        # 并发下 count → insert 同样是竞态（审计 P2-1）：先拿事务级 advisory lock，
        # 把同一 origin 的「计数 → 插入」串行化到本次提交（跨进程生效）。
        rate_limit = settings.agent_event_publish_rate_per_min
        if publisher.kind == "agent" and rate_limit > 0:
            now = now_utc()
            await store.lock_publish_quota(key=f"publish-quota:rate:{origin}")
            used = await store.count_events(
                origin=origin, since=now - timedelta(minutes=1)
            )
            if used >= rate_limit:
                raise RateLimited(
                    f"事件发布过快：每分钟最多 {rate_limit} 条",
                    detail={"used": used, "limit": rate_limit},
                )
        receipt = await PublishEvent(
            store,
            audience=SqlAccountAudience(session),
            delivery_scope=SqlDeliveryScope(session),
            actor=DeliveryActor(kind=publisher.kind, agent_id=publisher.agent_id),
        ).execute(
            NewEvent(
                type=event_type,
                subject_type=body.subject_type,
                subject_id=body.subject_id,
                payload=body.payload,
                dedupe_key=dedupe_key,
                origin=origin,
                # 不传就按事件类型查目录定级（risk.* 是 P0），别把 P0 降成 P2
                severity=body.severity,
                trace_id=body.trace_id,
                as_of=body.as_of,
            ),
            # 事件与审计同一事务：审计写失败时事件不能单独提交（写操作必须可审计）
            commit=False,
        )
        await audit_record(
            session,
            AuditRecord(
                actor_type=publisher.actor_type,
                actor_id=publisher.actor_id,
                action="event.publish",
                subject_type=body.subject_type,
                subject_id=body.subject_id,
                trace_id=body.trace_id,
                result="success",
                detail={
                    "event_id": receipt.event.id,
                    "type": event_type,
                    "origin": origin,
                    # 去重命中时事件不新建：与 admin 发布审计同口径，调用方可据此区分
                    # 「真的产生了事件」和「被已有 dedupe_key 幂等吸收」。
                    "created": receipt.created,
                },
            ),
        )
    return api_ok(
        {
            "event_id": receipt.event.id,
            "type": receipt.event.type,
            "severity": receipt.event.severity,
            "dedupe_key": receipt.event.dedupe_key,
            # origin 描述「本次调用方是谁」而非事件归属：去重命中时 event 行属于首次
            # 发布者，回显它的 origin 会让本次调用方看到别人的身份。
            "origin": origin,
            "deduped": not receipt.created,
            "woken_agents": receipt.woken_agents,
            "batched_agents": receipt.batched_agents,
            "skipped_agents": receipt.skipped_agents,
        }
    )


@router.get("/events")
async def list_events(
    identity: AgentIdentityDep,
    types: Annotated[list[str] | None, Query(description="事件类型，可多值")] = None,
    subject_type: Annotated[str | None, Query()] = None,
    subject_id: Annotated[str | None, Query()] = None,
    since: Annotated[datetime | None, Query(description="只要该时间（含）之后的事件")] = None,
    after_id: Annotated[int | None, Query(ge=1, description="只要 id 大于该值的事件")] = None,
    event_ids: Annotated[
        list[int] | None, Query(description="按事件 id 取回（可多值），仍受可见性过滤")
    ] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
):
    """读事件流（agent 通道）。

    带 agent 身份时只看得到**与自己有关**的事件：别的 agent 的事件（subject 是它 /
    payload 里点名它）一律不返回。这是投递收敛在「读」侧的对应项，不能把别人的事件串进来。
    `subject_type='room'` 的事件（房间聊天全文）只返回读者所在房间的（item 92 P2-2）。

    `since` / `after_id` 是增量入口（S4 起 prompt 不再贴最近事件，agent 用它们拉自上次
    唤醒以来的新增）；两个同时给是交集。
    """
    async with session_scope() as session:
        room_ids = await SqlRoomAudience(session).room_ids_for_agent(identity.agent.id)
        rows = await SqlEventStore(session).list_events(
            types=types,
            subject_type=subject_type,
            subject_id=subject_id,
            since=since,
            after_id=after_id,
            ids=event_ids,
            viewer_agent_id=identity.agent.id,
            viewer_room_ids=room_ids,
            limit=limit,
            offset=offset,
        )
    return api_ok(
        {
            "events": [
                {
                    "id": r.id,
                    "type": r.type,
                    "severity": r.severity,
                    "subject_type": r.subject_type,
                    "subject_id": r.subject_id,
                    "payload": r.payload,
                    "dedupe_key": r.dedupe_key,
                    "origin": r.origin,
                    "trace_id": r.trace_id,
                    "as_of": jsonable(r.as_of),
                    "created_at": jsonable(r.created_at),
                }
                for r in rows
            ],
            "count": len(rows),
        }
    )



@router.get("/events/{event_id}")
async def get_event_detail(
    event_id: int,
    identity: AgentIdentityDep,
    trace_limit: Annotated[int, Query(ge=1, le=200)] = 50,
):
    """单条事件详情 + 同 `trace_id` 的上下游链路（活动流详情面板用）。

    只读：事件是 append-only 事实，详情面板不允许改任何东西。

    可见性与 `GET /events` 列表同口径（`visible_to_agent`，item 92 / 审计 P1-3）：
    subject 是别的 agent、或 payload.agent_id 点名别人的事件，单条详情同样不可见，
    返回 404 不泄露存在性；同一 trace 的 chain 也逐条过滤，不能借链路把别人的
    事件带出来。`subject_type='room'` 的事件只对房间成员可见（item 92 P2-2），
    房间成员集与会话一致。
    """

    def _payload(record) -> dict[str, Any]:
        return {
            "id": record.id,
            "type": record.type,
            "severity": record.severity,
            "subject_type": record.subject_type,
            "subject_id": record.subject_id,
            "payload": record.payload,
            "origin": record.origin,
            "trace_id": record.trace_id,
            "as_of": jsonable(record.as_of),
            "created_at": jsonable(record.created_at),
        }

    async with session_scope() as session:
        store = SqlEventStore(session)
        room_ids = await SqlRoomAudience(session).room_ids_for_agent(identity.agent.id)
        event = await store.get_event(event_id)
        if event is None or not visible_to_agent(
            event, identity.agent.id, room_ids=room_ids
        ):
            raise NotFound(f"事件 {event_id} 不存在")
        chain = (
            await store.list_events_by_trace(event.trace_id, limit=trace_limit)
            if event.trace_id
            else [event]
        )
        chain = [
            item
            for item in chain
            if visible_to_agent(item, identity.agent.id, room_ids=room_ids)
        ]
    return api_ok(
        {
            "event": _payload(event),
            "chain": [_payload(item) for item in chain],
            "agent_id": identity.agent.id,
        }
    )


def _agent_scope(request: Request, identity, requested: UUID | None) -> UUID:
    """带凭证时只认自己（防领他人队列）；dev 无凭证时沿用 query 的 agent_id。

    唤醒通道是「谁的 agent 谁来领」，不是管理员通道：凭证 = apikey 或用户 JWT。
    """
    if extract_key(request):
        return identity.agent.id
    return requested or identity.agent.id


def _awake(identity) -> bool:
    """用户端「暂停」= 不再被唤醒（`docs/my-agent.md` §7）。

    状态属于 identity 领域，这里只在**投递口**做一道闸：暂停的 agent 既不收 SSE 通知
    也不认领队列，但事件仍留在 `wake_queue` 里，恢复后照常补送（at-least-once 不破）。
    """
    return identity.agent.status is AgentStatus.ACTIVE


@router.get("/agent/events/stream")
async def stream_events(
    request: Request,
    identity: AgentIdentityDep,
    agent_id: Annotated[UUID | None, Query(description="订阅唤醒的 agent")] = None,
):
    """SSE 长连接：只是**通知**，不认领（有人类消息落队时立刻 peek，否则每 2 秒看一眼）。

    认领必须留给 listener 的 `POST /wakes/claim`：SSE 一旦代认领，
    listener 随后轮询就拿不到该项，唤醒会被饿死成 dead（wake 88 事故）。
    """
    agent_id = _agent_scope(request, identity, agent_id)
    awake = _awake(identity)
    # 连接时的状态快照：暂停/恢复/停用/删除都算变化，复查到不同就结束流。
    connected_status = identity.agent.status

    async def event_source():
        last_beat = now_utc()
        last_auth_check = now_utc()
        last_status_check = now_utc()
        last_ids: tuple[int, ...] = ()
        while True:
            if await request.is_disconnected():
                break
            # 先复查身份再 peek：停用之后不再把队列里的 wake 推给一个已被认证层
            # 拒绝的身份（`docs/my-agent.md` §7「停用即全停」）。
            if (
                now_utc() - last_status_check
            ).total_seconds() >= SSE_STATUS_RECHECK_SECONDS:
                last_status_check = now_utc()
                try:
                    async with session_scope() as session:
                        fresh = await SqlIdentityRepository(session).get_agent(agent_id)
                except Exception:  # pragma: no cover - 数据库抖动不应断流
                    logger.exception("SSE 复查 agent 状态失败")
                else:
                    if (
                        fresh is None
                        or fresh.deleted_at is not None
                        or fresh.status is not connected_status
                    ):
                        # 行没了 / 刚软删 / 状态变了：结束流。不吞成「继续推」——
                        # listener 拿到断流后会重连，身份闸会按新状态给出 401。
                        logger.info(
                            "SSE 结束：agent 状态变化 agent=%s from=%s",
                            agent_id,
                            connected_status,
                        )
                        break
            # 口令重置后不主动杀已建立的连接：按固定间隔复查凭证水位，落后立即收流
            # （先复查再 peek，避免判定失效后还推一条新唤醒）。
            if (now_utc() - last_auth_check).total_seconds() >= SSE_AUTH_RECHECK_SECONDS:
                last_auth_check = now_utc()
                problem = await identity_credentials_current(identity)
                if problem is not None:
                    payload = json.dumps({"reason": "token_version", "code": problem})
                    yield f"event: auth_revoked\ndata: {payload}\n\n"
                    return
            try:
                if not awake:
                    queued = []
                else:
                    async with session_scope() as session:
                        queued = await PeekWakes(SqlEventStore(session)).execute(
                            limit=5, agent_id=agent_id
                        )
            except Exception:  # pragma: no cover - 数据库抖动不应断流
                logger.exception("SSE 查看唤醒队列失败")
                queued = []
            ids = tuple(w.id for w in queued)
            if ids and ids != last_ids:
                # 同一条唤醒只推一次；listener 拿到信号后自己去 claim
                for wake in queued:
                    payload = {
                        "wake_id": wake.id,
                        "agent_id": wake.agent_id,
                        "priority": wake.priority,
                        "status": wake.status,
                    }
                    yield f"event: wake\ndata: {json_dumps(payload)}\n\n"
                last_ids = ids
                last_beat = now_utc()
            elif not ids:
                last_ids = ()
            if (now_utc() - last_beat).total_seconds() >= SSE_HEARTBEAT_SECONDS:
                yield ": ping\n\n"
                last_beat = now_utc()
            # 入队即唤醒：人类消息落队时发布侧会置进程内信号（`application/wake_signal.py`），
            # 这里立刻进入下一轮 peek，不用等满一个 tick；没有信号就按 SSE_TICK_SECONDS 轮询。
            await wait_wake_queued(SSE_TICK_SECONDS)

    return StreamingResponse(
        event_source(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


async def _announce_budget_blocked(
    publish: PublishEvent,
    *,
    agent_id: UUID | None,
    rejected: list[dict],
    limits: BudgetLimits,
) -> None:
    """超预算时先「知会」再拒（item 111 §硬闸）：每个 agent × 级别 × 当日只发一条事件。

    不指望 agent 自己读到（它的唤醒正是被拦掉的那批），这条事件的读者是**人和后台**：
    `/admin/events` 能看到「谁在哪一级撞了上限、上限多少、已用多少」。dedupe_key 带日期，
    同一天反复撞不会刷屏。
    """
    now = now_utc()
    seen: set[tuple[UUID, str]] = set()
    for item in rejected:
        target = optional_uuid(item.get("agent_id")) or agent_id
        if target is None:
            continue
        level = str(item.get("level") or "")
        if (target, level) in seen:
            continue
        seen.add((target, level))
        limit = int(item.get("limit") or 0) or (
            limits.max_room_tokens_per_day
            if level == LEVEL_ROOM_DAY
            else limits.max_agent_tokens_per_day
        )
        try:
            await publish.execute(
                NewEvent(
                    type="budget.exceeded",
                    subject_type="agent",
                    subject_id=str(target),
                    payload={
                        "agent_id": target,
                        "level": level,
                        "code": item.get("code", CODE_TOKEN_BUDGET),
                        "limit": limit,
                        "used": item.get("used", 0),
                        "remaining": item.get("remaining", 0),
                        "wake_id": item.get("wake_id"),
                    },
                    dedupe_key=f"budget.exceeded:{target}:{level}:{day_start(now).date()}",
                    origin="system",
                ),
                now=now, commit=False,
            )
        except InvalidArgument:  # 类型没注册时不该把认领整条链路打挂
            logger.warning("budget.exceeded 未在事件目录登记，跳过知会")


#: 没有角色 / 角色没配时的单 run 墙钟上限：与 listener 的历史默认一致。
#: **不能**回落到平台的 `agent_wake` 分档（6h）——那是 reaper 的兜底上限，
#: 拿来当下发值会把交易 agent 的 900s 顺带放宽（item 111 / S3 的硬要求）。
FALLBACK_RUN_TIMEOUT_SECONDS = 900
#: 平台侧对「超时续跑」的硬封顶：角色只能更严，不能更松（listener 也各有一份同值封顶）
MAX_TIMEOUT_RESUMES = 1


def run_limits(profile: dict[str, Any] | None, *, cap_seconds: int) -> dict[str, Any]:
    """角色的 `run_profile` → claim 回执里的执行档位（item 111 / S3）。

    档位从角色流到 listener 的唯一入口就是这里：`role.run_profile` 是配置事实，
    默认值由 strategy 域的 `resolve_run_profile` 补（与角色编辑校验同一份口径），
    这里只做两件事——给没有角色的 agent 回落交易档、按平台分档夹上限。

    为什么夹上限：listener 若按 8 小时跑，平台 6 小时就会把 run 判 timeout 并
    按退避重投同一条唤醒，续跑与重投撞在一起；下发值必须 ≤ reaper 的分档上限。
    """
    raw = (profile or {}).get("run_profile")
    kind = str((profile or {}).get("kind") or "trading")
    try:
        resolved = resolve_run_profile(raw if isinstance(raw, dict) else {}, kind)
    except InvalidArgument:
        # 库里存着非法档位（手工改库 / 老版本写进去的脏值）时**不能连坐认领**：
        # 抛出去会让这个 agent 永远领不到唤醒。回落交易档并留 warning 让人来修。
        logger.warning("角色 %s 的 run_profile 非法，按交易档下发：%s", kind, raw)
        resolved = resolve_run_profile({}, "trading")
    timeout = int(resolved.get("run_timeout_seconds") or FALLBACK_RUN_TIMEOUT_SECONDS)
    clamped = max(1, min(timeout, cap_seconds))
    if clamped != timeout:
        logger.warning(
            "角色档位 run_timeout=%ss 超过平台 agent_wake 分档 %ss，按平台上限下发",
            timeout,
            cap_seconds,
        )
    resume_limit = int(resolved.get("resume_limit") or 0)
    return {
        "run_timeout_seconds": clamped,
        "resume_limit": max(0, min(resume_limit, MAX_TIMEOUT_RESUMES)),
        "checkpoint_required": bool(resolved.get("checkpoint_required")),
    }


#: 静默补看不跟在生命周期/状态通知轮后面（那些轮不改业务上下文，也不需要看历史积压）。
_QUIET_BACKLOG_SKIP_EVENT_TYPES = frozenset(
    {"agent.deleted", "agent.unbound", "agent.status_changed"}
)


def _quiet_backlog_eligible(event: Any) -> bool:
    """这一轮是否适合顺带展示「静默期未读普通事件」。

    - P0（`severity=0`）不挂：风控/止损/人类指令的紧急语义不能被历史摘要稀释；
    - 群聊轮（payload 带 `room_id`）不挂：静默补看只走默认会话线，群聊/私聊不混；
    - 生命周期通知不挂；其余普通唤醒（含资讯批、任务、规则事件）都可由静默摘要随行。
    """
    if event is None:
        return False
    if int(event.severity) == 0:
        return False
    return event.type not in _QUIET_BACKLOG_SKIP_EVENT_TYPES and not event.payload.get("room_id")


@router.post("/wakes/claim")
async def claim_wakes(
    request: Request,
    identity: AgentIdentityDep,
    agent_id: Annotated[UUID | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
):
    """轮询兜底：长连接不可用时，listener 定时来这里取唤醒项。

    agent 被用户暂停时返回空页（不认领），事件留在队列里等恢复；listener 看到
    `paused=true` 只打一行日志，不当成错误重试。

    回执除事件载荷外还带**这一轮的执行档位**（`run_timeout_seconds` /
    `resume_limit` / `checkpoint_required`，来自该 agent 角色的 `run_profile`）：
    listener 是执行端，档位由平台下发，改角色不用重装本机（item 111 / S3）。
    """
    agent_id = _agent_scope(request, identity, agent_id)
    if not _awake(identity):
        return api_ok({"items": [], "count": 0, "paused": True})
    limits = BudgetLimits.from_settings(settings)
    policy = TimeoutPolicy.from_config(
        settings.task_timeout_tiers, settings.task_timeout_default_seconds
    )
    cap_seconds = policy.cap_for(TaskKind.AGENT_WAKE)
    async with session_scope() as session:
        store = SqlEventStore(session, event_receipts=request.headers.get("x-arena-event-receipts") == "1")
        catalog = SqlRoleCatalog(session)
        claimer = ClaimWakes(store, limits=limits)
        # 静默期资讯摘要（owner 2026-11-30）：静默窗口结束后第一次唤醒才有值，认领即标记
        # 已补投——同一窗口每个 agent 只附一次；没有待补资讯时不往 item 里加键。
        digest_claim = ClaimQuietNewsDigest(
            store, max_items=settings.quiet_news_digest_max_items
        )
        # 静默期普通事件补看（owner 2026-12-16）：静默窗口外下一次普通唤醒附摘要；
        # 认领只挂运行账，成功收尾才标已读（见 ClaimQuietBacklog / settle_quiet_backlog）。
        backlog_claim = ClaimQuietBacklog(
            store, max_items=settings.quiet_backlog_max_items
        )
        claimed = await claimer.execute(limit=limit, agent_id=agent_id, commit=False)
        backlog_agents: set[UUID] = set()
        # 每个 agent 只查一次角色档案（一次认领里常见的是同一个 agent 的多条唤醒）
        profiles: dict[int, dict[str, Any] | None] = {}
        for wake, _run in claimed:
            if wake.agent_id not in profiles:
                profiles[wake.agent_id] = await catalog.run_profile_of_agent(wake.agent_id)
        if claimed:
            # 谁认领的必须可查：曾在无 wake 目录的情况下出现 dead，排查无从下手
            logger.info(
                "wake.claim by=%s agent=%s ua=%s count=%d sessions=%s",
                request.headers.get("x-arena-listener") or "-",
                agent_id,
                request.headers.get("user-agent", "-")[:60],
                len(claimed),
                [wake.id for wake, _ in claimed],
            )
            # 同一个 agent 被多个 listener 进程同时认领 = 双跑（item 183 的现场：一个进程
            # 发了 wake.done 报 unmeasured，另一个进程 8 秒后才写完日志）。锁只在同一把锁
            # 上互斥，不同 apikey 的两个进程各握各的锁，只有服务端能把它们对上。
            listener = request.headers.get("x-arena-listener") or "-"
            others = note_claim_listener(agent_id, listener)
            if others:
                logger.warning(
                    "同一 agent 有多个 listener 在认领 agent=%s 本进程=%s 其它=%s"
                    "（旧版收尾报不出用量，先停旧进程再重装）",
                    agent_id,
                    listener,
                    others,
                )
                # item 621：只在日志里看不到双跑，用户端/Admin 也看不到。
                # 节流落一条审计（只提示、不做互斥），由 presence_map 汇总最近 1 小时。
                if agent_id is not None and note_listener_conflict_audit(
                    agent_id, listener, others
                ):
                    await audit_record(
                        session,
                        AuditRecord(
                            actor_type="system",
                            actor_id="wake.claim",
                            action="agent.listener_conflict",
                            subject_type="agent",
                            subject_id=str(agent_id),
                            result="success",
                            detail={
                                "listener": listener[:80],
                                "peers": [str(item)[:80] for item in others[:10]],
                            },
                        ),
                    )
            # 认领方缺能力 = 这一轮收尾会静默降级（典型：旧版 listener 报不出 token 用量，
            # 服务端只能记 token_measured=false + 估算入账，账上完全看不出「跑的是旧进程」，
            # 只能翻机器进程表才查得出来——item 183）。认领这一刻留痕，降级才有据可查。
            try:
                gap = await listener_capability_gap(
                    SqlIdentityRepository(session), agent_id=agent_id
                )
            except Exception:  # 观测不能挡认领
                logger.warning("listener 能力查询失败 agent=%s", agent_id, exc_info=True)
            else:
                if gap is not None:
                    logger.warning(
                        "listener 能力落后 agent=%s version=%s missing=%s"
                        "（这一轮收尾可能报不出用量，账单按未计量估算）",
                        agent_id,
                        gap[0],
                        gap[1],
                    )
        if claimer.rejected:
            await _announce_budget_blocked(
                PublishEvent(store, audience=SqlAccountAudience(session)),
                agent_id=agent_id,
                rejected=claimer.rejected,
                limits=limits,
            )
        # 唤醒项带上事件类型与载荷：listener 要用它写 prompt（它不懂业务，只负责转述）
        events = {wake.event_id: await store.get_event(wake.event_id) for wake, _ in claimed}
        news_batches = {
            wake.id: await store.news_batch_events(wake.id)
            for wake, _ in claimed
            if wake.item_receipts or ((trigger := events[wake.event_id]) and trigger.type == "market.news_flash")
        }
        items: list[dict[str, Any]] = []
        for wake, run in claimed:
            event = events.get(wake.event_id)
            payload = event.payload if event is not None else {}
            members = news_batches.get(wake.id)
            if members:
                # 静默期累计的资讯在这一刻整批投出：日志里能看到 agent、条数与到期时刻（item 323）。
                logger.info(
                    "资讯批次投递 wake=%s agent=%s count=%d due=%s",
                    wake.id,
                    wake.agent_id,
                    len(members),
                    wake.run_after,
                )
            if wake.item_receipts:
                payload = {
                    "receipt_run_id": run.id,
                    "events": [
                        {
                            "event_id": m.id,
                            "type": m.type,
                            "as_of": jsonable(m.as_of),
                            "data": m.payload,
                        }
                        for m in members or []
                    ],
                }
            elif members:
                # 集合以认领时已冻结的数据库成员为准；旧 listener 也会原样把 event_payload 交给 CLI。
                payload = {
                    "count": len(members),
                    "events": [
                        {
                            **member.payload, "event_id": member.id,
                            "published_at": jsonable(member.as_of),
                        }
                        for member in members
                    ],
                }
            # 这一轮的 turn batch（顶层字段，与载荷分开）：人工指令自带 `turn-{cmid}`；
            # 规则唤醒没有用户消息，按 run 主键派生（见 `turn_batch.py`）。
            # 只走回执，不进 `event_payload`——载荷会原样进 prompt，多一个字段就改了提示词。
            batch_id = turn_batch_for_wake(run.id, payload)
            # 这一轮的执行档位（角色 run_profile 下发，item 111 / S3）：一次认领只查一次角色
            item = {
                **run_limits(profiles.get(wake.agent_id), cap_seconds=cap_seconds),
                "wake_id": wake.id,
                "event_id": wake.event_id,
                "agent_id": wake.agent_id,
                "priority": wake.priority,
                "session_id": run.session_id,
                "run_id": run.id,
                "batch_id": batch_id,
                "origin": run.origin,
                "access": run.access,
                "event_type": event.type if event is not None else "",
                "event_payload": payload,
                # 单 run 上限由平台给（listener 只是执行端，落库配置变了不用重装它）：
                # 从这一轮开始计，超过 listener 就掐断进程树
                "token_budget": limits.max_run_tokens,
            }
            if wake.item_receipts:
                item["event_receipts"] = True
            # 静默期资讯摘要：只在这条唤醒确实要发出去时才认领（认领即标记已补投），
            # 没有待补资讯时**不加键**——listener 侧的 prompt 一个字都不会变。
            digest = await digest_claim.execute(wake.agent_id, now=now_utc())
            if digest is not None:
                item["quiet_news_digest"] = digest.to_payload()
            # 静默期未读普通事件：只附在普通（非 P0、非群聊、非生命周期）唤醒上，
            # 同一 agent 一次认领只给一次；静默期内 / 已有在途补看时应用层返回 None。
            if wake.agent_id not in backlog_agents and _quiet_backlog_eligible(event):
                backlog = await backlog_claim.execute(
                    wake.agent_id, run_id=run.id, now=now_utc()
                )
                if backlog is not None:
                    item["quiet_backlog"] = backlog.to_payload()
                    backlog_agents.add(wake.agent_id)
            if request.headers.get("x-arena-prompt-snapshot") == "1":
                # 行情快照在**这一层**装配：认领路由是这条链路的组合根，它已经握着
                # session 与 `app.state.marketdata`。`agent/application` 只收算好的
                # `quote_snapshot`，不再 import `analysis` 的仓储实现（分层门禁）。
                # item 632：平台能力升级告知（skill / listener 版本变化）只在本 agent 下一次
                # 正常唤醒时附一次。认领即挂到 item（随 freeze_prompt_claim 冻进本轮，
                # 随 prompt 快照下发，不进 event_payload）；成功送达由 record_delivery 标
                # `delivered_at`，未送达/失败由正式收尾释放重投。不依赖订阅、不额外唤醒、
                # 不占唤醒预算。
                notices = await ClaimCapabilityNotices(
                    SqlCapabilityUpgradeRepository(session)
                ).execute(
                    agent_id=wake.agent_id, run_id=run.id, now=now_utc()
                )
                if notices:
                    item["capability_upgrades"] = notices
                quote = await GetWakeQuoteSnapshot(
                    SqlWakeSnapshotRepository(session),
                    live_indexes=_wake_live_indexes(request),
                ).execute(agent_id=item["agent_id"])
                # M2：有界入口摘要（≤800 字、最多 5 只重点）只随正常唤醒附一次；
                # 非查询上限（更多/更长/原始短窗走 stream_read）；不额外唤醒、不占
                # wake 预算、不改静默/去重/coalesce；失败/未启用/非交易时段显式给原因。
                stream_summary = await BuildWakeStreamSummary(
                    ring=getattr(request.app.state, "quote_stream_ring", None),
                    enabled=getattr(request.app.state, "quote_stream_ring", None)
                    is not None,
                    config=_wake_stream_summary_config(),
                    focus_scope=SqlAgentStreamScope(session),
                    calendar=_wake_stream_calendar(request),
                ).execute(agent_id=wake.agent_id, now=now_utc())
                if stream_summary:
                    item["stream_summary"] = stream_summary
                await freeze_prompt_claim(session, item, quote_snapshot=payload_or_none(quote))
            items.append(item)
        await store.commit()
    # `rejected` 是加成字段（契约只加不改）：listener 只 log 一行，不当错误
    return api_ok({"items": items, "count": len(items), "rejected": claimer.rejected})


@router.get("/wakes")
async def list_wakes(
    reader: WakeReaderDep,
    agent_id: Annotated[UUID | None, Query()] = None,
    status: Annotated[str | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
):
    """唤醒队列查看（item 92，审计 P2-5）。

    owner key（`X-ZT-Key`）可查任意 agent；agent apikey / 用户 JWT / dev 兜底只能看
    自己的队列——显式查别人的 `agent_id` 返回 404（与 `require_agent_scope` 同口径，
    不泄露存在性）。原实现无任何身份依赖，匿名可读全平台唤醒队列。
    """
    if reader.agent_id is not None:
        if agent_id is not None and agent_id != reader.agent_id:
            raise NotFound("agent 不存在", code="agent.not_found")
        agent_id = reader.agent_id
    async with session_scope() as session:
        rows = await SqlEventStore(session).list_wakes(
            agent_id=agent_id, status=status, limit=limit
        )
    return api_ok(
        {
            "items": [
                {
                    "id": r.id,
                    "agent_id": r.agent_id,
                    "event_id": r.event_id,
                    "priority": r.priority,
                    "status": r.status,
                    "attempts": r.attempts,
                    "run_after": jsonable(r.run_after),
                    "claimed_at": jsonable(r.claimed_at),
                    "created_at": jsonable(r.created_at),
                }
                for r in rows
            ],
            "count": len(rows),
        }
    )


async def _advance_chat_queue_after_wake(agent_id: UUID) -> None:
    """wake.done 收尾后推进该 agent 的持久对话队列。

    只派发队首且 agent 无其它活跃 wake/run 的项；失败不反噬 wake.done 回执，
    3 秒调度兜底会再次扫描重试。
    """
    from app.agent.application.chat_queue import advance_chat_queue

    try:
        # 非阻塞抢锁：wake.done 的调用方事务/测试包装可能仍持有锁，抢不到交给 3s 调度兜底
        await advance_chat_queue(agent_id, try_lock=True)
    except Exception:
        logger.exception("wake.done 后推进对话队列失败 agent_id=%s", agent_id)


async def _check_unclosed_promises(
    session: Any,
    *,
    agent_id: UUID,
    attempt_executed: bool,
    failed: bool,
    outcome: WakeOutcome,
) -> None:
    """未结承诺收尾校验：按 agent 的 A/B effective flag 决定，默认不阻断收尾。"""
    flags = await resolve_autonomy_flags(session, agent_id, settings=settings)
    if not flags.promise_gate_enabled:
        return
    if not attempt_executed or failed or outcome == WakeOutcome.BLOCKED:
        return
    pending_promises = await pending_unclosed_promises(session, agent_id=agent_id)
    if pending_promises:
        raise Conflict(
            "还有未登记/未关闭的口头承诺草稿，先把它们登记为承诺或说明不做"
            "（promise_resolutions / promise_add）后再收尾",
            code="wake.unclosed_promises",
            detail={"promises": pending_promises},
        )


@router.post("/agent/wake/done")
async def wake_done(request: Request, body: WakeDoneBody, identity: AgentIdentityDep):
    """`wake.done`：结束本轮，必须给 outcome（不回调则由心跳判活收尸：90 秒无心跳，6 小时硬上限）。

    带 run 身份的回执（批次 `run_id` / 普通轮 `expected_run_id`）按 run 判归属：
    不是当前这条 run 就按过期回执幂等拒绝，**绝不按 session 去关当前那一轮**
    （同一个 `wake:{id}` 被超时代关后会重新开 run，按 session 收尾会误杀新一轮）。
    """
    async with session_scope() as session:
        store = SqlEventStore(session)
        if extract_key(request):
            run = await store.get_run_by_session(body.session_id)
            if run is None or run.agent_id != identity.agent.id:
                raise Forbidden("这个唤醒会话不属于当前 agent", code="wake.not_owned")
        outcome = body.outcome
        public_summary = None
        prefix, _, wid = body.session_id.partition(":")
        wake = (await session.get(WakeQueue, int(wid), with_for_update=True)
                if prefix == "wake" and wid.isascii() and wid.isdigit() and len(wid) < 19 else None)
        # 认领（claim）与收尾（done）都先锁 wake 行，所以拿到锁之后重读的 run 就是
        # 这条回执真正面对的那一轮：期间被超时代关+重新认领也只会看到新 run。
        receipt_run_id = body.expected_run_id if body.expected_run_id is not None else body.run_id
        if receipt_run_id is not None:
            current = await store.get_run_by_session(body.session_id)
            # 过期 = 回执指的 run 不是当前这条，或者它已经收过尾、唤醒已回队列
            # （超时代关/失败重投）。后者仍是迟到回执：当前轮要么还没开始，要么是
            # 新的一轮，都不能拿这条回执去关它。
            expired = (
                current is None
                or current.id != receipt_run_id
                or (
                    wake is not None
                    and wake.status != "done"
                    and current.state != RunState.RUNNING.value
                )
            )
            if expired:
                # 幂等拒绝：不落任何状态。跨 agent 的会话上面已经 403 掉，这里是
                # 「同一个 agent、但不是当前轮」。
                logger.info(
                    "wake.done 忽略过期回执：session=%s 回执 run=%s 当前 run=%s 唤醒=%s",
                    body.session_id,
                    receipt_run_id,
                    current.id if current is not None else None,
                    wake.status if wake is not None else None,
                )
                return api_ok(expired_receipt_fact())
        # 收尾前先落明确处置；仅当平台启用未结承诺收尾校验时再检查是否仍有草稿。
        if body.promise_resolutions:
            await resolve_actions(
                session,
                agent_id=identity.agent.id,
                resolutions=[item.model_dump() for item in body.promise_resolutions],
            )
        await _check_unclosed_promises(
            session,
            agent_id=identity.agent.id,
            attempt_executed=body.attempt_executed,
            failed=body.failed,
            outcome=outcome,
        )
        advance_after_wake = False
        skip_complete = False
        used_receipts = False
        release_run_id: int | None = None
        if not body.attempt_executed:
            # 本轮根本没跑：关账记真实原因，唤醒回队列且不消耗尝试额度。
            # 这种收尾不能带 run_id——带了就是「跑过并交回执」，与语义冲突。
            if body.run_id is not None:
                raise InvalidArgument("未执行的一轮不能提交运行编号 run_id")
            fact = await RequeueUnexecutedWake(store).execute(
                session_id=body.session_id,
                reason=body.summary[:200] or "上游未执行，本轮回队列",
                expected_run_id=body.expected_run_id,
            )
            if fact.get("run_closed") and body.expected_run_id is not None:
                release_run_id = body.expected_run_id
            # 本轮已收尾（wake 即使延后重试也已是未来项），允许排队的用户消息，
            # 不能等到 3s 恢复扫描才发现空闲。
            advance_after_wake = True
        else:
            if wake and wake.item_receipts:
                used_receipts = True
                if body.run_id is None:
                    raise InvalidArgument("批次回执须带 Prompt 中的运行编号 run_id")
                missing, outcome, public_summary = await record_results(
                    session,
                    wake,
                    body.run_id,
                    [r.model_dump() for r in body.event_results or []],
                )
                if missing:
                    if body.finish_attempt and body.prompt_submitted:
                        # prompt 已提交给 provider 后结果缺失：重投可能让同一 prompt 被
                        # 再次执行（DSH quota/超时等无法确认 provider 是否已消费）。禁止
                        # FailWake 自动重投，直接把本轮落成明确 failed 终态并保留原因。
                        fact = await CompleteWake(store).execute(
                            session_id=body.session_id,
                            outcome=body.outcome or WakeOutcome.BLOCKED.value,
                            summary=body.summary[:200]
                            or "provider 已接收 prompt，但本轮最终结果不确定；"
                            "已停止自动重投，请显式确认后再操作",
                            next_at=body.next_at,
                            token_used=body.token_used,
                            usage=body.to_usage(),
                            unmeasured_charge=settings.budget_unmeasured_run_tokens,
                            expected_run_id=body.run_id,
                            failed=True,
                            failure_code=body.failure_code or "uncertain",
                        )
                        fact.update(
                            pending_event_ids=missing,
                            attempt_finished=True,
                            requeue_suppressed=True,
                        )
                        if fact.get("run_closed"):
                            release_run_id = body.run_id
                        advance_after_wake = True
                    else:
                        if body.finish_attempt:
                            # 优先用 listener 报上来的原始原因（如 CLI 崩溃的 stderr 尾巴），
                            # 让人一眼看出这轮为什么没交回执；listener 没给才用兜底文案。
                            await FailWake(store).execute(
                                wake_id=wake.id,
                                run_id=body.run_id,
                                reason=body.summary[:200] or "缺少逐事件回执",
                                usage=body.to_usage(),
                                unmeasured_charge=settings.budget_unmeasured_run_tokens,
                            )
                            advance_after_wake = True
                            release_run_id = body.run_id
                        fact = {
                            "run_closed": False,
                            "pending_event_ids": missing,
                            "attempt_finished": body.finish_attempt,
                        }
                    skip_complete = True
            if not used_receipts and (body.event_results is not None or body.run_id is not None):
                raise InvalidArgument("本轮未使用逐事件回执")
            if not skip_complete:
                if outcome is None:
                    raise InvalidArgument("请提供本轮 outcome")
                fact = await CompleteWake(store).execute(
                    session_id=body.session_id,
                    outcome=outcome,
                    summary=body.summary,
                    next_at=body.next_at,
                    token_used=body.token_used,
                    usage=body.to_usage(),
                    unmeasured_charge=settings.budget_unmeasured_run_tokens,
                    expected_run_id=receipt_run_id,
                    failed=body.failed,
                    failure_code=body.failure_code,
                )
                if body.failed and fact.get("run_closed") and receipt_run_id is not None:
                    release_run_id = receipt_run_id
                if public_summary is not None:
                    fact["public_summary"] = public_summary
                acknowledged = await store.completed_news_ids(body.session_id, identity.agent.id)
                if acknowledged:
                    fact["acknowledged_event_ids"] = acknowledged
                advance_after_wake = True
        if release_run_id is not None:
            # item 632：本轮失败/取消/未执行收尾后释放尚未送达的升级告知，下一次正常
            # 唤醒再告知（成功送达由 record_delivery=completed 标 delivered_at，不在这).
            await ReleaseCapabilityNotices(
                SqlCapabilityUpgradeRepository(session)
            ).execute(run_id=release_run_id)
    # 唤醒已关闭/回队列后，队首排队消息此时才允许派发（绝不向运行中的同一 session 并发 prompt）
    if advance_after_wake:
        await _advance_chat_queue_after_wake(identity.agent.id)
    return api_ok(fact)


@router.post("/wakes/reap")
async def reap_timeouts(
    actor: OwnerOrServiceDep,
    timeout_seconds: Annotated[int | None, Query(ge=1)] = None,
):
    """存活判定代关 + 超租约认领回收 + 孤儿行清理：供调度器/运维手动触发（幂等）。

    只接受 owner key 或服务间 token（item 92，审计 P2-5）：这条路由会代关正在跑的
    run 并把唤醒回队，原实现匿名就能触发。60 秒调度任务进程内直接调用用例，不经
    这里，不受影响；dev 环境保留无凭证兜底（本机排障）。

    `timeout_seconds` 不传 = 按 listener 心跳活性收（活着不杀、心跳停了 90 秒后收），
    再按任务类型的分档上限兜底（agent_wake / model_call / task_run，配置见
    `TASK_TIMEOUT_TIERS`，默认档 `TASK_TIMEOUT_DEFAULT_SECONDS`）；传了 = 强制按
    「started_at 距今超过 N 秒」收，只作为运维手段。返回的每条 run 带 `kind` /
    `elapsed_seconds` / `limit_seconds` / `limit_source`，方便判断它是不是被误收。
    """
    async with session_scope() as session:
        store = SqlEventStore(session)
        policy = TimeoutPolicy.from_config(
            settings.task_timeout_tiers, settings.task_timeout_default_seconds
        )
        reaped = await ReapTimeouts(
            store, policy=policy, timeout_seconds=timeout_seconds
        ).execute()
        requeued = await ReapStaleClaims(store).execute()
        # agent 行已不存在的残留（wake_queue / wake_policy / run_record）：
        # 数据残留，不是消费侧卡住（`reaped`/`requeued` 语义不变）
        orphans = await ReapOrphanWakes(store).execute()
    affected_agents = {item.run.agent_id for item in reaped} | {
        wake.agent_id for wake in requeued
    }
    for agent_id in affected_agents:
        await _advance_chat_queue_after_wake(agent_id)
    return api_ok(
        {
            "reaped": len(reaped),
            "requeued": len(requeued),
            "orphans": orphans,
            "runs": [
                {
                    "id": item.run.id,
                    "agent_id": item.run.agent_id,
                    "session_id": item.run.session_id,
                    "kind": item.kind.value,
                    "elapsed_seconds": round(item.elapsed_seconds),
                    "limit_seconds": item.limit_seconds,
                    "limit_source": item.limit_source,
                }
                for item in reaped
            ],
            "wakes": [{"id": w.id, "agent_id": w.agent_id, "attempts": w.attempts} for w in requeued],
        }
    )
