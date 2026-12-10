"""Issue an immutable, agent-scoped delivery snapshot while its run is open."""

import hashlib
import json
from dataclasses import replace
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import undefer

from app.agent.application.chat import ListMessages
from app.agent.application.prompt_report import ReportPrompt
from app.agent.domain.tool_capabilities import tool_item
from app.agent.infrastructure.models import RunPrompt
from app.agent.infrastructure.prompt_repository import SqlPromptStore
from app.agent.infrastructure.sql_repository import SqlAgentRepository
from app.agent.listener.acp.session_reuse import build_handoff_summary, decode_record
from app.agent.listener.memory_files import memory_index_from_files
from app.agent.listener.prompt import (
    EventDelta,
    build_resume_sections,
    rebuild_fingerprint,
    room_prompt_signature,
    section_spans,
    split_prompt,
    split_sections,
    wake_context,
)
from app.identity.application.prompt_identity import prompt_identity
from app.identity.domain.models import AgentIdentity
from app.identity.infrastructure.agent_environment import (
    contest_rows,
    environment_snapshot,
    prompt_environment_signature,
)
from app.marketdata.domain.trading_days import market_session
from app.shared.events.infrastructure.directory import SqlRoomAudience
from app.shared.events.infrastructure.models import RunRecord
from app.shared.events.infrastructure.sql_store import SqlEventStore
from app.shared.kernel.errors import Conflict, Forbidden, NotFound
from app.shared.kernel.prompt_key import competition_signature
from app.shared.kernel.result import jsonable
from app.shared.kernel.time import now_cn


async def locked_prompt_run(
    session: AsyncSession, identity: AgentIdentity, run_id: int
) -> RunRecord:
    if identity.api_key_id is None:
        raise Forbidden("需要 Agent API key")
    run = await session.scalar(
        select(RunRecord)
        .options(undefer(RunRecord.prompt_claim), undefer(RunRecord.prompt_snapshot))
        .where(RunRecord.id == run_id, RunRecord.agent_id == identity.agent.id)
        .with_for_update()
    )
    if run is None:
        raise NotFound("run 不存在")
    if run.state != "running" or not run.prompt_claim:
        raise Conflict("run 未开放 prompt 签发")
    return run


async def issue_prompt(
    session: AsyncSession,
    identity: AgentIdentity,
    run_id: int,
    *,
    owner_notes: str,
    candidate_key: str,
    last_notes_hash: str,
    rotation_reason: str,
    candidate_record: str,
    handoff_limit: int,
    event_cursor: int | None,
    memory_enabled: bool,
    memory_notices: list[str],
) -> dict:
    from app.agent.api.mcp_server import registered_tools

    run = await locked_prompt_run(session, identity, run_id)
    if run.prompt_snapshot:
        return run.prompt_snapshot
    agent = identity.agent
    me = jsonable(await prompt_identity(session, identity))
    env = jsonable(
        await environment_snapshot(session, agent_id=agent.id, owner_user_id=agent.owner_user_id)
    )
    now = now_cn()
    market = market_session(now)
    ctx = wake_context(
        run.prompt_claim,
        me,
        env,
        now_text=now.strftime("%Y-%m-%d %H:%M:%S"),
        session_label=market.label,
        is_trading_day=market.is_trading_day,
    )
    # 工具全放开（S1）：所有已注册工具对所有角色可见，不再按 capabilities 过滤；
    # `descriptions` 仍是「全量描述」——描述变了说明工具契约变了，会话要重建。
    catalog = [tool_item(tool) for tool in registered_tools()]
    descriptions = {tool["name"]: tool["description"] for tool in catalog}
    signature = competition_signature(await contest_rows(session, agent_id=agent.id))
    environment_key = await prompt_environment_signature(
        session, agent_id=agent.id, owner_user_id=agent.owner_user_id
    )
    # 签名用**完整描述**：描述变了说明工具契约变了，必须重建会话；而渲染时
    # `_tool_list` 只输出工具名（item 368 片 1）。
    # 两者刻意分开——省的是常驻 token，不是重建判定。
    registry_key = json.dumps(descriptions, ensure_ascii=False, sort_keys=True)
    # room 段在静态层：换房间 / 成员变了要换会话，签名和本地 daemon 用同一个派生函数
    # （`room_prompt_signature`），否则服务端与本地算出的重建键对不上
    # （`docs/design/agent-room-event-hub.md` §3.3 Phase 1 第 2 条）。
    room_sig = room_prompt_signature((run.prompt_claim or {}).get("event_payload"))
    key = rebuild_fingerprint(me, f"{signature}:{environment_key}:{registry_key}", room_sig)
    notes_hash = (
        hashlib.sha256(owner_notes.encode()).hexdigest()[:12] if owner_notes.strip() else ""
    )
    ctx = replace(ctx, registered_tools=descriptions, notes_hash=notes_hash)
    events = await SqlEventStore(session).list_events(
        viewer_agent_id=agent.id,
        viewer_room_ids=await SqlRoomAudience(session).room_ids_for_agent(agent.id),
        limit=10,
    )
    ids = [event.id for event in events]
    delta = EventDelta(
        len(ids),
        sum(i > event_cursor for i in ids) if event_cursor is not None else 0,
        event_cursor is not None,
    )
    handoff = ""
    record = decode_record(candidate_record)
    if candidate_key == key and rotation_reason and record and record.rebuild_key == key:
        messages = []
        if handoff_limit:
            page = await ListMessages(SqlAgentRepository(session)).execute(
                agent_id=agent.id,
                before_id=ctx.event_payload.get("message_id") or None,
                limit=handoff_limit,
            )
            messages = page["items"]
        handoff = build_handoff_summary(
            record, messages, reason=rotation_reason, limit=handoff_limit
        )
    versions = {}
    memory = ""
    if memory_enabled:
        files = await SqlAgentRepository(session).list_memory_files(agent.id)
        versions = {f.path: f.version for f in files}
        memory = memory_index_from_files(
            {f.path: f.content for f in files}, notices=memory_notices, versions=versions
        )
    common = {"owner_notes": owner_notes, "event_delta": delta, "memory_index": memory}
    full = split_prompt(ctx, handoff=handoff, **common)
    resume = split_sections(
        build_resume_sections(
            ctx, last_notes_hash=last_notes_hash if candidate_key == key else "", **common
        )
    )
    snapshot = {
        "snapshot_id": str(uuid4()),
        "run_id": run.id,
        "rebuild_key": key,
        "event_cursor": max(
            ids + ([event_cursor] if event_cursor is not None else []), default=None
        ),
        "local_tools_allowed": ctx.local_tools_allowed,
        "allow_web": ctx.allow_web,
        "system": full.static,
    }
    for variant, parts in (("full", full), ("resume", resume)):
        snapshot[variant] = {
            "inline": parts.full,
            "user": parts.dynamic,
            "sections": section_spans(list(parts.sections), parts.full),
        }
        await ReportPrompt(SqlPromptStore(session)).execute(
            agent_id=agent.id,
            run_id=run.id,
            session_id=run.session_id,
            variant=variant,
            content=parts.full,
            sections=snapshot[variant]["sections"],
            origin=run.origin,
            access=run.access,
            batch_id=run.prompt_claim["batch_id"],
            trigger_event_id=run.prompt_claim["event_id"],
            session={
                "snapshot_id": snapshot["snapshot_id"],
                "status": "generated",
                "memory_versions": versions,
                "rebuild_key": key,
                "static_chars": len(full.static),
            },
        )
    run.prompt_snapshot = snapshot
    return snapshot


async def record_delivery(
    session: AsyncSession,
    identity: AgentIdentity,
    run_id: int,
    *,
    snapshot_id,
    variant: str,
    attempt: int,
    transport: str,
    cli: str,
    listener_version: str,
    system_channel: str | None,
    context_session_id: str | None,
    outcome: str,
    session_info: dict,
) -> dict:
    # wake_done may already have closed this run. Resolve only against the scoped audit copy.
    if identity.api_key_id is None:
        raise Forbidden("需要 Agent API key")
    scope = (RunPrompt.agent_id == identity.agent.id, RunPrompt.run_id == run_id)
    base = await session.scalar(
        select(RunPrompt)
        .where(
            *scope,
            RunPrompt.attempt == 0,
            RunPrompt.variant == variant,
        )
        .with_for_update()
    )
    if base is None or base.session_info.get("snapshot_id") != str(snapshot_id):
        raise NotFound("prompt 快照不存在")
    row = base
    if attempt:
        row = await session.scalar(
            select(RunPrompt).where(
                *scope,
                RunPrompt.attempt == attempt,
                RunPrompt.variant == variant,
            )
        )
    if row and row.session_info.get("status") != "generated":
        return {"id": row.id, "created": False}
    if row is None:
        row = RunPrompt(
            agent_id=base.agent_id,
            run_id=run_id,
            session_id=base.session_id,
            variant=variant,
            attempt=attempt,
            batch_id=base.batch_id,
            origin=base.origin,
            access=base.access,
            trigger_event_id=base.trigger_event_id,
            content=base.content,
            content_sha256=base.content_sha256,
            content_chars=base.content_chars,
            truncated=base.truncated,
            sections=base.sections,
        )
        session.add(row)
    row.session_info = {
        **session_info,
        **{
            k: base.session_info[k]
            for k in ("snapshot_id", "static_chars", "memory_versions", "rebuild_key")
        },
        "status": outcome,
    }
    row.used = system_channel is not None
    row.system_channel = system_channel
    row.system_chars = (
        base.session_info["static_chars"]
        if system_channel in ("acp_session_new", "cli_flag")
        else 0
    )
    row.context_session_id = context_session_id
    row.fallback = bool(session_info.get("load_failed"))
    row.rotated = bool(session_info.get("rotated"))
    row.transport = transport
    row.cli = cli
    row.listener_version = listener_version
    row.reported_at = now_cn()
    await session.flush()
    return {"id": row.id, "created": True}
