"""管理后台：按 CLI 会话看上下文（item 243 S2，设计稿 §5.5 / §6.3 / §6.4）。

三个主端点 + 一个原始事件流：

- `GET /admin/agents/{agent_id}/context-sessions`：一个 CLI 会话一行（游标分页）
- `GET /admin/agents/{agent_id}/context-sessions/{session_key}`：会话内每轮摘要
- `GET /admin/runs/{run_id}/context`：单轮完整上下文（实际发送 / 未发送备选分开）
- `GET /admin/runs/{run_id}/events`：一轮的原始事件流（看某次 tool_result 全文用）

鉴权沿用 `agent:prompt:read`（不新造权限点）；打开具体会话/轮次时写一条 `admin.context.*`
审计，**detail 里不放 prompt 正文、messages 正文或 tool 结果**——那些可能含持仓/本机路径。
列表本身不写审计（翻页会把审计刷成噪音，且列表响应里没有任何正文）。

为什么单独一个 router 而不塞进 `admin_prompt_routes.py`：那边的语义是「一行 prompt」，
这里的主键是「一个 CLI 会话」和「一轮（run）」；混在一个模块里，权限测试和文档都会
跟着糊。tag 分开也让 openapi 里两组端点分得清。
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Query

from app.agent.application.context_audit import (
    EVENT_KINDS,
    decode_session_cursor,
    encode_session_cursor,
    event_item,
    parse_session_key,
    prompt_section,
    run_context_payload,
    session_item,
    turn_items,
)
from app.agent.application.session_settings import GetSessionPolicy
from app.agent.infrastructure.context_repository import SqlContextReader
from app.agent.infrastructure.sql_repository import SqlConversationRepository
from app.identity.api.admin_deps import require_admin
from app.identity.domain.admin import AdminPrincipal
from app.shared.audit.records import AuditRecord
from app.shared.audit.store import record as audit_record
from app.shared.infra.db import session_scope
from app.shared.kernel.envelope import api_ok
from app.shared.kernel.errors import InvalidArgument, NotFound
from app.shared.kernel.query import reject_unknown_query_params
from app.shared.kernel.time import to_utc

router = APIRouter(
    prefix="/api/v1/admin",
    tags=["admin-context"],
    dependencies=[Depends(reject_unknown_query_params)],
)
_ReadDep = Annotated[AdminPrincipal, Depends(require_admin("agent:prompt:read"))]


def _parse_time(value: str | None, field: str) -> datetime | None:
    if not value:
        return None
    try:
        return to_utc(datetime.fromisoformat(value))
    except ValueError as exc:
        raise InvalidArgument(
            f"{field} 不是合法时间（ISO 8601）",
            detail={"field": field, "value": value},
        ) from exc


def _window(from_: str | None, to: str | None) -> tuple[datetime | None, datetime | None]:
    since = _parse_time(from_, "from")
    until = _parse_time(to, "to")
    if since and until and since > until:
        raise InvalidArgument("from 不能晚于 to", detail={"field": "from"})
    return since, until


def _include_content(value: str | None) -> bool:
    """`include=content` 才给正文；其它值 422（拼错不该静默降级成「没有正文」）。"""
    if not value:
        return False
    parts = {part.strip() for part in value.split(",") if part.strip()}
    unknown = parts - {"content"}
    if unknown:
        raise InvalidArgument(
            "include 只支持 content",
            detail={
                "field": "include",
                "unknown": sorted(unknown),
                "allowed": ["content"],
            },
        )
    return "content" in parts


async def _audit_view(
    session: Any,
    admin: AdminPrincipal,
    *,
    action: str,
    agent_id: UUID,
    detail: dict[str, Any],
) -> None:
    await audit_record(
        session,
        AuditRecord(
            actor_type="admin",
            actor_id=admin.user.id,
            action=action,
            # 复用已登记的 subject_type：`prompt`/`context_session` 还没进前端审计枚举，
            # 本期不动前端任务约束；归属仍按 agent 筛得到，具体 id 放 detail。
            subject_type="agent",
            subject_id=str(agent_id),
            result="success",
            detail=detail,
        ),
    )


@router.get("/agents/{agent_id}/context-sessions")
async def list_context_sessions(
    agent_id: UUID,
    admin: _ReadDep,
    from_: Annotated[str | None, Query(alias="from")] = None,
    to: str | None = None,
    cli: str | None = None,
    transport: str | None = None,
    cursor: str | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 20,
    include_ungrouped: Annotated[
        bool, Query(description="把 context_session_id IS NULL 的老数据也当一行返回（默认 false）")
    ] = False,
) -> dict[str, Any]:
    """一个 CLI 会话一行。默认**不返回**「未分组」桶（`context_session_id IS NULL`）。

    这个桶里的行没有会话号——老 listener、CLI 新开会话的首轮快照（先于 spawn 上报）、
    会话无关的运行都会落进来，把不同 CLI 会话按时间混在一起。它既不是会话也点不开，
    所以默认只在真实会话里分页；按 run 看单轮上下文仍走 `/admin/runs/{run_id}/context`，
    排查「库里还剩哪些没会话号的行」时显式传 `include_ungrouped=true`，`total` 同口径。

    游标分页而不是 page/page_size：列表是 `GROUP BY context_session_id` 的聚合，
    offset 会随新数据写入而漂移，`last_at + session_key` 才是稳定游标。`total` 是
    会话数（不是 prompt 行数），前端「共 N 个会话」直接用。

    列表不写审计（翻页会把审计刷成噪音，且响应里没有任何正文）；打开具体会话/轮次才记。
    """
    since, until = _window(from_, to)
    parsed = decode_session_cursor(cursor) if cursor else None
    async with session_scope() as session:
        rows, has_more, total = await SqlContextReader(session).sessions(
            agent_id,
            since=since,
            until=until,
            cli=cli,
            transport=transport,
            cursor=parsed,
            limit=limit,
            include_ungrouped=include_ungrouped,
        )
    items = [session_item(row) for row in rows]
    next_cursor = None
    if has_more and rows:
        next_cursor = encode_session_cursor(rows[-1]["last_at"], rows[-1]["context_session_id"])
    return api_ok(
        {
            "items": items,
            "next_cursor": next_cursor,
            "has_more": has_more,
            "total": total,
            "limit": limit,
        }
    )


@router.get("/agents/{agent_id}/context-sessions/{session_key}")
async def get_context_session(
    agent_id: UUID,
    session_key: str,
    admin: _ReadDep,
) -> dict[str, Any]:
    """会话详情：聚合头 + 每轮摘要（最近一轮在前）。

    「未分组」桶（`__ungrouped__`）已从列表下线：它把不同 CLI 会话的轮次混在一起
    （老 listener、CLI 新开会话首轮等都没有会话号），既不是会话也没有可追的 id。
    深链访问给 404 并说明原因——返回一堆历史轮次只会让人误以为它们是同一个会话。
    原始数据仍在：单轮上下文走 `/admin/runs/{run_id}/context`，要看桶里有谁就
    `include_ungrouped=true` 查列表。
    """
    sid = parse_session_key(session_key)
    if sid is None:
        raise NotFound(
            "老分组已不再展示",
            detail={
                "agent_id": agent_id,
                "session_key": session_key,
                "reason": "ungrouped_retired",
                "hint": (
                    "按 run_id 看单轮上下文：GET /api/v1/admin/runs/{run_id}/context；"
                    "看这个桶里有哪些行：列表加 ?include_ungrouped=true"
                ),
            },
        )
    async with session_scope() as session:
        reader = SqlContextReader(session)
        aggregate = await reader.session(agent_id, sid)
        if aggregate is None:
            raise NotFound(
                "上下文会话不存在",
                detail={"agent_id": agent_id, "session_key": session_key},
            )
        prompts = await reader.context_prompts(agent_id, sid)
        latest = aggregate.get("latest") or {}
        latest_session = latest.get("session_info") or {}
        policy = await GetSessionPolicy(SqlConversationRepository(session)).execute(
            agent_id=agent_id,
            cli=latest.get("cli"),
            # 能力来自最近一轮传输层实际握手/回调上报；没有上报事实时为 unknown，
            # 不能因为 cli 叫 dsh/claude 就代替 capabilities 决定是否支持 resume。
            observed={
                "transport": latest.get("transport") or "",
                "resume_supported": latest_session.get("resume_supported"),
                "resume_method": latest_session.get("resume_method") or "",
                "native_memory": latest_session.get("native_memory"),
            },
        )
        run_ids = sorted({int(row.run_id) for row in prompts if row.run_id is not None})
        runs = await reader.runs_by_ids(run_ids)
        batch_ids = sorted({row.batch_id for row in prompts if row.batch_id})
        tool_counts = await reader.tool_counts(agent_id, batch_ids)
        tool_name_counts = await reader.tool_name_counts(agent_id, batch_ids)
        await _audit_view(
            session,
            admin,
            action="admin.context.session.read",
            agent_id=agent_id,
            detail={
                "session_key": session_key,
                "prompt_rows": len(prompts),
            },
        )
    turns = turn_items(prompts, runs, tool_counts, tool_name_counts)
    return api_ok(
        {
            "session": session_item(aggregate),
            # 有效会话策略 + 最近一次真正换会话的原因：Admin 定位用，不含私聊正文
            "session_policy": policy,
            "turns": turns,
            # 轮数不是 prompt 行数：续用轮会同时有 full(used=false) + resume(used=true) 两行
            "turns_total": len(turns),
        }
    )


@router.get("/runs/{run_id}/context")
async def get_run_context(
    run_id: int,
    admin: _ReadDep,
    include: str | None = None,
    tool_page: Annotated[int, Query(ge=1)] = 1,
    tool_page_size: Annotated[int, Query(ge=1, le=200)] = 50,
) -> dict[str, Any]:
    """单轮完整上下文。

    `sent` 只放 `used=true` 的变体（实际发送），`alternates` 放 `used=false` 的
    full 备选（默认折叠、标「未发送」）——两者绝不混在一列。正文/工具返回默认摘要，
    `include=content` 才给全文（仍有 200KB 硬上限）。
    """
    include_content = _include_content(include)
    async with session_scope() as session:
        reader = SqlContextReader(session)
        prompts = await reader.prompts_for_run(run_id)
        if not prompts:
            raise NotFound("run 不存在或没有 prompt 快照", detail={"run_id": run_id})
        agent_id = prompts[0].agent_id
        run = await reader.run(run_id)
        batch_ids = sorted({row.batch_id for row in prompts if row.batch_id})
        messages = await reader.chat_messages(agent_id, batch_ids)
        events = await reader.tool_events(agent_id, batch_ids)
        kind_counts = await reader.event_kind_counts(agent_id, batch_ids)
        await _audit_view(
            session,
            admin,
            action="admin.context.run.read",
            agent_id=agent_id,
            detail={
                "run_id": run_id,
                "batch_ids": batch_ids,
                "include_content": include_content,
                "variants": len(prompts),
            },
        )
    return api_ok(
        run_context_payload(
            run=run,
            prompts=prompts,
            messages=messages,
            events=events,
            kind_counts=kind_counts,
            include_content=include_content,
            tool_page=tool_page,
            tool_page_size=tool_page_size,
        )
    )


@router.get("/runs/{run_id}/prompts/{prompt_id}/sections/{section_index}")
async def get_prompt_section(
    run_id: int,
    prompt_id: int,
    section_index: int,
    admin: _ReadDep,
) -> dict[str, Any]:
    async with session_scope() as session:
        reader = SqlContextReader(session)
        prompts = await reader.prompts_for_run(run_id)
        row = next((row for row in prompts if row.id == prompt_id), None)
        if row is None:
            raise NotFound("本轮没有这个 prompt")
        section = prompt_section(row, section_index)
        await _audit_view(
            session,
            admin,
            action="admin.context.run.read",
            agent_id=row.agent_id,
            detail={"run_id": run_id, "prompt_id": prompt_id, "section_index": section_index},
        )
    return api_ok(section)


@router.get("/runs/{run_id}/events")
async def list_run_events(
    run_id: int,
    admin: _ReadDep,
    kind: str | None = None,
    cursor: Annotated[int | None, Query(ge=0)] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    include: str | None = None,
) -> dict[str, Any]:
    """一轮的原始事件流（游标=会话内 `sequence`）。

    默认正文截断到 600 字符；要看全文传 `?include=content`——那时每页上限收到 20 条，
    否则一条 tool_result 200KB × 200 条会把响应撑到几十兆。
    """
    if kind is not None and kind not in EVENT_KINDS:
        raise InvalidArgument(
            "kind 不是已知的事件类型",
            detail={"field": "kind", "allowed": sorted(EVENT_KINDS)},
        )
    include_content = _include_content(include)
    size = min(limit, 20) if include_content else limit
    async with session_scope() as session:
        reader = SqlContextReader(session)
        prompts = await reader.prompts_for_run(run_id)
        if not prompts:
            raise NotFound("run 不存在或没有 prompt 快照", detail={"run_id": run_id})
        agent_id = prompts[0].agent_id
        batch_ids = sorted({row.batch_id for row in prompts if row.batch_id})
        rows, has_more, total = await reader.events(
            agent_id,
            batch_ids,
            kind=kind,
            after_sequence=cursor,
            limit=size,
        )
        await _audit_view(
            session,
            admin,
            action="admin.context.events.read",
            agent_id=agent_id,
            detail={
                "run_id": run_id,
                "kind": kind,
                "cursor": cursor,
                "limit": size,
                "include_content": include_content,
                "returned": len(rows),
            },
        )
    return api_ok(
        {
            "items": [event_item(row, include_content=include_content) for row in rows],
            "next_cursor": rows[-1].sequence if has_more and rows else None,
            "has_more": has_more,
            "total": total,
            "limit": size,
        }
    )
