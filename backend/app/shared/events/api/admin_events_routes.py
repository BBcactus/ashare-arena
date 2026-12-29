"""管理后台：事件管理（`docs/admin-console.md` §3.6 / §四 事件 API）。

后台对事件中枢只开三个口：**看**（检索 / 详情 / 死信）、**重投**（重放 / 死信复投）、
**手工发一条 P0/P1**。agent/listener 那条通道（`shared/events/api/routes.py` 的
`/events`、`/wakes/*`、SSE）一行没动——后台是运维视角，不是第二个 agent 入口。

权限沿用迁移里已种子的三个点位，不新增：`event:stream:read` / `event:stream:replay` /
`event:dlq:write`。写请求由 `require_admin` 强制 `X-Admin-Request` 头，写操作全部落
`audit_log`（`actor_type=admin`、`actor_id=admin_user.id`）。
"""
from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.identity.api.admin_deps import require_admin
from app.identity.domain.admin import AdminPrincipal
from app.shared.events.api.routes import PublishEventBody
from app.shared.events.application.admin import (
    DiscardDeadLetter,
    GetAdminEvent,
    GetAdminEventDelivery,
    GetSubscription,
    ListAdminEvents,
    ListDeadLetters,
    ListSubscriptions,
    PublishAdminEvent,
    ReplayEvent,
    RequeueDeadLetter,
)
from app.shared.events.domain.catalog import is_registered
from app.shared.events.domain.models import Severity
from app.shared.events.infrastructure.directory import (
    SqlAccountAudience,
    SqlAgentDirectory,
)
from app.shared.events.infrastructure.sql_store import SqlEventStore
from app.shared.infra.db import get_session
from app.shared.kernel.envelope import api_ok
from app.shared.kernel.errors import DomainError
from app.shared.kernel.pagination import (
    DEFAULT_PAGE_SIZE,
    MAX_PAGE_SIZE,
    attach_pagination,
)
from app.shared.kernel.query import reject_unknown_query_params
from app.shared.kernel.time import to_utc

router = APIRouter(
    prefix="/api/v1/admin/events", tags=["admin-events"],
    # 未声明的查询参数直接 422：FastAPI 默认静默忽略，调用方会拿着默认值当查询结果用。
    dependencies=[Depends(reject_unknown_query_params)],
)

EVENT_READ_PERMISSION = "event:stream:read"
EVENT_REPLAY_PERMISSION = "event:stream:replay"
EVENT_DLQ_PERMISSION = "event:dlq:write"

SEVERITY_VALUES = frozenset(int(item) for item in Severity)

_EventReadDep = Annotated[AdminPrincipal, Depends(require_admin(EVENT_READ_PERMISSION))]
_EventReplayDep = Annotated[
    AdminPrincipal, Depends(require_admin(EVENT_REPLAY_PERMISSION))
]
_EventDlqDep = Annotated[AdminPrincipal, Depends(require_admin(EVENT_DLQ_PERMISSION))]
_SessionDep = Annotated[AsyncSession, Depends(get_session)]


class DiscardBody(BaseModel):
    """丢弃死信必带原因：`event.dlq_discard` 的审计 detail 里它是唯一可读的解释。"""

    reason: str = Field(..., max_length=200, description="为什么丢弃这条死信")


def _bad_filter(message: str, **detail: Any) -> DomainError:
    """非法过滤值 → 400（`DomainError` 默认 400；`InvalidArgument` 是 422，别混用）。"""
    return DomainError(message, code="event.invalid_filter", detail=detail)


def _text(value: str | None) -> str | None:
    if value is None:
        return None
    return value.strip() or None


def _event_types(values: list[str] | None) -> list[str] | None:
    cleaned = [item.strip() for item in (values or []) if item and item.strip()]
    if not cleaned:
        return None
    unknown = sorted({item for item in cleaned if not is_registered(item)})
    if unknown:
        # 拼错一个字母就「悄悄查出空列表」是事件检索最坏的失败模式
        raise _bad_filter(f"未注册的事件类型：{unknown}", types=unknown)
    return cleaned


def _severities(values: list[int] | None) -> list[int] | None:
    cleaned = sorted({int(item) for item in (values or [])})
    if not cleaned:
        return None
    bad = [item for item in cleaned if item not in SEVERITY_VALUES]
    if bad:
        raise _bad_filter(
            f"severity 取值不合法：{bad}，可选 {sorted(SEVERITY_VALUES)}", severities=bad
        )
    return cleaned


def _parse_time(value: str | None, field: str) -> datetime | None:
    """ISO 时间（可带 `Z` / `+08:00`）；不带时区按上海墙上时间（`to_utc` 口径）。"""
    raw = _text(value)
    if raw is None:
        return None
    try:
        return to_utc(datetime.fromisoformat(raw))
    except ValueError as exc:
        raise _bad_filter(
            f"{field} 需要 ISO 时间（如 2026-11-01T09:30:00+08:00）", field=field
        ) from exc


def _window(since: datetime | None, until: datetime | None) -> tuple[datetime | None, datetime | None]:
    if since and until and since > until:
        raise _bad_filter("from 不能晚于 to", since=since.isoformat(), until=until.isoformat())
    return since, until


def _actor_id(admin: AdminPrincipal) -> str:
    return str(admin.user.id)


def _store(session: AsyncSession) -> SqlEventStore:
    return SqlEventStore(session)


def _paged(paged: dict[str, Any], *, page: int, page_size: int) -> dict[str, Any]:
    """扁平分页页（`{items,total,page,page_size,total_pages}`）补嵌套 `pagination`。

    历史扁平字段原样保留（后台前端已在读），新调用方只读 `pagination`——信封唯一口径
    见 docs/standards/api-contract.md §2.2，别在管理端另起一套。
    """
    return attach_pagination(
        paged, key="items", page=page, page_size=page_size, total=paged.get("total")
    )


# --------------------------------------------------------------- 死信 / 手动发
# 注意路由顺序：`/dead-letters`、`/publish` 必须声明在 `/{event_id}` 之前，
# 否则 "dead-letters" 会被当成 event_id 去解析。


@router.get("/dead-letters")
async def admin_list_dead_letters(
    _admin: _EventReadDep,
    session: _SessionDep,
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE)] = DEFAULT_PAGE_SIZE,
):
    """死信列表：按 attempts 降序（死得越多越靠前），带关联事件摘要。"""
    paged = await ListDeadLetters(_store(session)).execute(page=page, page_size=page_size)
    return api_ok(_paged(paged, page=page, page_size=page_size))


@router.post("/dead-letters/{wake_id}/requeue")
async def admin_requeue_dead_letter(
    wake_id: int, admin: _EventDlqDep, session: _SessionDep
):
    """重投死信：dead → queued，attempts 清零（给满重试额度）。"""
    result = await RequeueDeadLetter(_store(session)).execute(
        wake_id, actor_id=_actor_id(admin)
    )
    return api_ok(result)


@router.post("/dead-letters/{wake_id}/discard")
async def admin_discard_dead_letter(
    wake_id: int, body: DiscardBody, admin: _EventDlqDep, session: _SessionDep
):
    """丢弃死信：dead → discarded（不删行，reason 进审计）。"""
    result = await DiscardDeadLetter(_store(session)).execute(
        wake_id, reason=body.reason, actor_id=_actor_id(admin)
    )
    return api_ok(result)


@router.post("/publish")
async def admin_publish_event(
    body: PublishEventBody, admin: _EventReplayDep, session: _SessionDep
):
    """手动发一条事件（仅 P0/P1）。

    `body.origin` **被忽略**：来源强制 `admin:{admin_user.id}`，后台事件不能冒充
    `rule` / `agent:{id}`（否则回灌防护与审计口径都会失真）。其余字段与 agent 侧
    `PublishEventBody` 同口径，`PublishEvent` 的类型注册 / 预算 / 合并 / 回灌防护照常生效。
    """
    result = await PublishAdminEvent(
        _store(session), audience=SqlAccountAudience(session)
    ).execute(
        event_type=body.type,
        subject_type=body.subject_type,
        subject_id=body.subject_id,
        payload=body.payload,
        dedupe_key=_text(body.dedupe_key),
        severity=body.severity,
        trace_id=_text(body.trace_id),
        as_of=body.as_of,
        actor_id=_actor_id(admin),
    )
    return api_ok(result)


# ------------------------------------------------------------------ 检索与详情


@router.get("")
async def admin_list_events(
    _admin: _EventReadDep,
    session: _SessionDep,
    types: Annotated[list[str] | None, Query(alias="type")] = None,
    severities: Annotated[list[int] | None, Query(alias="severity")] = None,
    agent: UUID | None = None,
    trace_id: str | None = None,
    dedupe_key: str | None = None,
    from_: Annotated[str | None, Query(alias="from")] = None,
    to: str | None = None,
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE)] = DEFAULT_PAGE_SIZE,
):
    """事件检索：`{items,total,page,page_size,total_pages}`，新的在前。

    `agent` 过滤的是「投递给该 agent 的事件」（走 `wake_queue`），不是事件 subject。
    每条 item 带 `delivery` 三档计数，列表页直接显示投递徽标。
    """
    since, until = _window(_parse_time(from_, "from"), _parse_time(to, "to"))
    paged = await ListAdminEvents(_store(session)).execute(
        types=_event_types(types),
        severities=_severities(severities),
        agent_id=agent,
        trace_id=_text(trace_id),
        dedupe_key=_text(dedupe_key),
        since=since,
        until=until,
        page=page,
        page_size=page_size,
    )
    return api_ok(_paged(paged, page=page, page_size=page_size))


@router.get("/subscriptions")
async def admin_list_event_subscriptions(
    _admin: _EventReadDep,
    session: _SessionDep,
    event_type: str | None = None,
    has_budget: Annotated[bool | None, Query()] = None,
    include_orphans: Annotated[bool, Query()] = False,
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE)] = DEFAULT_PAGE_SIZE,
):
    """跨 agent 的订阅清单（`wake_policy` 只读），按事件类型反查订阅者。

    回答的是「**谁**订阅了 `market.limit_up`」——单个 agent 的订阅在 Agent 详情里，
    这里补的是反过来那一半。

    - `event_type` 命中判定走 `domain/matching.py`（通配 `market.*` 同样命中），
      **不在 SQL 里做 `on @> '["x"]'` 精确匹配**——那样会把通配订阅漏掉；
      传了就是 `subscribed_to_event_type: true`，没传是 `null`（不编 `false`）。
    - `has_budget`：只看配了注意力预算（`budget` 非空）的订阅。
    - **没有 `wake_policy` 行的 agent 不出现**：这是订阅清单，不是 agent 清单。
    - **`agent` 行已不存在的订阅默认不出现**，条数由 `orphan_count` 告知；
      `include_orphans=true` 才返回（`agent_name: null`），供排查残留。
    """
    raw = _text(event_type)
    if raw is not None and not is_registered(raw):
        # 拼错一个字母就「悄悄查出空列表」是排查最坏的失败模式
        raise _bad_filter(f"未注册的事件类型：{raw}", types=[raw])
    paged = await ListSubscriptions(_store(session), SqlAgentDirectory(session)).execute(
        event_type=raw,
        has_budget=has_budget,
        include_orphans=include_orphans,
        page=page,
        page_size=page_size,
    )
    return api_ok(_paged(paged, page=page, page_size=page_size))


@router.get("/subscriptions/{agent_id}")
async def admin_get_event_subscription(
    agent_id: UUID, _admin: _EventReadDep, session: _SessionDep
):
    """单个 agent 的订阅详情：`on` 里的通配展开 + 最近 10 条唤醒。

    `matched_event_types` 由后端展开（`market.*` 覆盖哪些类型只有注册表知道），
    前端不硬编事件类型全集。没有 `wake_policy` 行 → 404 `subscription.not_found`：
    「这个 agent 没配订阅」要和「没这个 agent」分得开。
    """
    result = await GetSubscription(_store(session), SqlAgentDirectory(session)).execute(
        agent_id=agent_id
    )
    return api_ok(result)


@router.get("/{event_id}")
async def admin_get_event(event_id: int, _admin: _EventReadDep, session: _SessionDep):
    """事件详情：payload（jsonb 原样）+ 订阅命中列表 + 投递三档计数。"""
    result = await GetAdminEvent(_store(session)).execute(event_id)
    return api_ok(result)


@router.get("/{event_id}/delivery")
async def admin_get_event_delivery(
    event_id: int,
    _admin: _EventReadDep,
    session: _SessionDep,
    limit: Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE)] = DEFAULT_PAGE_SIZE,
):
    """事件闭环：候选（按当前订阅重算）→ 闸门 → 投递 → 运行 → 产出 → 回执。

    `matched.source` 恒为 `current_policy`：这是**今天**的订阅算出来的结果，不是发布
    时刻的历史；四种没落表的原因（未订阅 / 定向排除 / 级别上限 / 主角收敛）只能这样反推。
    """
    result = await GetAdminEventDelivery(
        _store(session), SqlAgentDirectory(session), SqlAccountAudience(session)
    ).execute(event_id, limit=limit)
    return api_ok(result)


@router.post("/{event_id}/replay")
async def admin_replay_event(
    event_id: int, admin: _EventReplayDep, session: _SessionDep
):
    """重放既有事件：不新建事件行，按当前订阅复位/新建唤醒项，写 `event.replay` 审计。"""
    result = await ReplayEvent(_store(session)).execute(
        event_id, actor_id=_actor_id(admin)
    )
    return api_ok(result)
