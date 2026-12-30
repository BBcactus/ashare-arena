"""Issue an immutable, agent-scoped delivery snapshot while its run is open."""

import hashlib
import json
import logging
import re
from dataclasses import replace
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import column, select, table
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import undefer

from app.agent.application.acp_sessions import (
    ACP_REUSE_CLIS,
    encode_rotate_intent,
    resolve_rotate_intent,
    rotate_intent_key,
)
from app.agent.application.autonomy_experiment import resolve_autonomy_flags
from app.agent.application.chat import ListMessages
from app.agent.application.contest_pressure import contest_pressure_text
from app.agent.application.context_delivery import (
    already_delivered,
    content_hash,
    mark_delivered,
)
from app.agent.application.disciplines import PrepareSceneContext
from app.agent.application.memory_graph_search import (
    SearchMemoryGraph,
    render_memory_graph_prompt,
)
from app.agent.application.memory_search import SearchMemoryFiles
from app.agent.application.prompt_report import ReportPrompt
from app.agent.application.session_digest import (
    EnqueueContinuousDigest,
    EnqueueSessionDigest,
)
from app.agent.application.session_settings import NEW_SESSION_REASON
from app.agent.application.utterance_actions import (
    open_actions_for_prompt,
    render_unclosed_actions,
    render_unclosed_actions_anchor,
)
from app.agent.domain.discipline import SCENE_ALWAYS
from app.agent.domain.models import AgendaStatus
from app.agent.domain.session_recall import (
    RecallMessage,
    has_message_reference,
    needs_recall,
    recall_terms,
    render_recall_block,
)
from app.agent.domain.tool_capabilities import tool_item
from app.agent.infrastructure.account_scope import resolve_buy_account_id
from app.agent.infrastructure.models import RunPrompt
from app.agent.infrastructure.prompt_repository import SqlPromptStore
from app.agent.infrastructure.room_repository import SqlRoomRepository
from app.agent.infrastructure.session_digest_repository import SqlSessionDigestRepository
from app.agent.infrastructure.sql_repository import (
    SqlAgentRepository,
    SqlConversationRepository,
)
from app.agent.listener.acp.session_reuse import (
    SessionRecord,
    build_handoff_summary,
    decode_record,
    evaluate_model_state,
    line_key,
    model_state_key,
    owner_scope_key,
    session_reuse_decision,
)
from app.agent.listener.config_snapshot import (
    config_fingerprint,
    current_config_unchanged_text,
)
from app.agent.listener.memory_files import memory_index_from_files
from app.agent.listener.prompt import (
    SCENE_TEXT_EVENT_TYPES,
    EventDelta,
    build_resume_sections,
    market_stream_text,
    rebuild_fingerprint,
    room_context_from_payload,
    room_prompt_signature,
    scene_memory_injected_ids,
    scene_memory_text,
    scenes_for_wake,
    section_spans,
    split_prompt,
    split_sections,
    wake_context,
)
from app.agent.listener.session_policy import context_refresh_text, parse_policy
from app.core.config import settings as app_settings
from app.identity.application.agent_environment import (
    contest_rows,
    environment_snapshot,
    prompt_environment_signature,
)
from app.identity.application.prompt_identity import prompt_identity
from app.identity.domain.models import AgentIdentity
from app.marketdata.domain.trading_days import market_session
from app.shared.audit.records import AuditRecord
from app.shared.audit.store import record as audit_record
from app.shared.events.infrastructure.directory import SqlRoomAudience
from app.shared.events.infrastructure.models import RunRecord
from app.shared.events.infrastructure.sql_store import SqlEventStore
from app.shared.infra.db import session_scope
from app.shared.kernel.errors import Conflict, Forbidden, NotFound
from app.shared.kernel.prompt_key import competition_signature
from app.shared.kernel.result import jsonable
from app.shared.kernel.time import now_cn

logger = logging.getLogger(__name__)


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


_TRADE_RULES = table(
    "trade_rule",
    column("id"),
    column("agent_id"),
    column("rule_type"),
    column("enabled"),
)


async def _handoff_agenda(session: AsyncSession, agent_id) -> list[dict]:
    """未决承诺引用（id/问题/到期），不复制正文；读取失败留给表格空值不阻塞 prompt。"""
    try:
        rows = await SqlAgentRepository(session).list_agenda(agent_id=agent_id, limit=50)
    except Exception:  # noqa: BLE001 - 交接引用是辅助信息，读取失败不阻塞签发
        return []
    out: list[dict] = []
    for item in rows:
        if item.status not in (AgendaStatus.PENDING, AgendaStatus.DUE):
            continue
        out.append(
            {
                "id": item.id,
                "title": item.question,
                "due_at": item.due_at.strftime("%Y-%m-%d %H:%M") if item.due_at else "",
            }
        )
    return out[:12]


async def _handoff_rules(session: AsyncSession, agent_id) -> list[dict]:
    """有效交易规则引用（只读投影，不 import trading ORM；只给 id/类型）。"""
    try:
        rows = (
            await session.execute(
                select(_TRADE_RULES.c.id, _TRADE_RULES.c.rule_type).where(
                    _TRADE_RULES.c.agent_id == agent_id,
                    _TRADE_RULES.c.enabled.is_(True),
                )
            )
        ).all()
    except Exception:  # noqa: BLE001 - 同上
        return []
    return [{"id": row.id, "rule_type": row.rule_type} for row in rows[:12]]


async def _handoff_messages(
    session: AsyncSession,
    *,
    agent,
    payload: dict,
    handoff_limit: int,
    previous_owner_scope: str,
    line: str,
) -> tuple[list[dict], str, str]:
    """按会话线/归属取有界最近消息；返回 `(messages, scope_text, scope_note)`。"""
    if handoff_limit <= 0:
        return [], "", ""
    room = room_context_from_payload(payload)
    try:
        before_id = int(payload.get("message_id") or 0)
    except (TypeError, ValueError):
        before_id = 0
    if room is not None:
        scope = f"本卡属于群聊房间 #{room.room_id} 的会话线；只含该房间可见消息，不复制私聊。"
        current_scope = owner_scope_key(agent.owner_user_id, line_key(room.room_id))
        if previous_owner_scope and previous_owner_scope != current_scope:
            return [], scope, "（上一会话归属已变化，旧消息未复制）"
        repo = SqlRoomRepository(session)
        room_row = await repo.get_room(room_id=int(room.room_id))
        if (
            room_row is None
            or room_row.owner_user_id != agent.owner_user_id
            or agent.id not in room_row.agent_ids
        ):
            # 不是当前 owner 的房、或本 agent 已不在房内：不复制任何房间消息（404 口径）
            return [], scope, "（当前已不可见该房间会话，旧消息未复制）"
        rows = await repo.list_messages(room_id=int(room.room_id), limit=min(handoff_limit + 1, 51))
        messages = [
            {
                "id": row.id,
                "role": row.sender.value,
                "content": row.content,
                "recalled_at": row.recalled_at,
            }
            for row in rows
            if row.sender.value in ("user", "agent")
        ]
        if before_id:
            messages = [m for m in messages if int(m.get("id") or 0) < before_id]
        return messages[-handoff_limit:], scope, ""
    scope = "本卡属于当前 agent 与 owner 的私聊会话线；不跨房间、不带走群聊内容。"
    current_scope = owner_scope_key(agent.owner_user_id, "")
    if not previous_owner_scope or previous_owner_scope != current_scope:
        # 老记录没有归属摘要 / owner 已换绑：不复制旧私聊（宁可少给背景，也不泄漏给换人后的 owner）
        return [], scope, "（上一会话归属未知或已变化，旧私聊未复制）"
    page = await ListMessages(SqlAgentRepository(session)).execute(
        agent_id=agent.id,
        before_id=before_id or None,
        limit=min(handoff_limit + 1, 51),
    )
    messages = [
        {
            "id": item.get("id"),
            "role": item.get("role"),
            "content": item.get("content"),
            "recalled_at": item.get("created_at") if item.get("recalled") else None,
        }
        for item in page.get("items", [])
        if item.get("role") in ("user", "agent")
    ]
    if before_id:
        messages = [m for m in messages if int(m.get("id") or 0) < before_id]
    return messages[-handoff_limit:], scope, ""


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
    session_policy: dict | None = None,
    previous_session: dict | None = None,
    workdir: str = "",
    rotate_protocol: int = 1,
    model_reset_protocol: int = 0,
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
    payload = run.prompt_claim or {}
    event_payload = payload.get("event_payload") if isinstance(payload, dict) else {}
    event_payload = event_payload if isinstance(event_payload, dict) else {}
    room = room_context_from_payload(event_payload)
    line = line_key(room.room_id) if room is not None else ""
    # 轮换意图独立键（item 534）：协议 2 的 listener 才能读；协议 1（老 listener）
    # 只看记录里的 `ra/rr` 兼容镜像，快照结构与判定保持原样。
    server_rotate_protocol = 2 if rotate_protocol >= 2 else 1
    engine = getattr(agent, "engine", None)
    cli_name = getattr(engine, "value", engine) if engine is not None else None
    rotate_intent: dict[str, Any] | None = None
    if server_rotate_protocol >= 2 and cli_name in ACP_REUSE_CLIS:
        intent_key = rotate_intent_key(str(cli_name), line)
        intent_repo = SqlConversationRepository(session)
        intent_raw = await intent_repo.get_cli_session(agent_id=agent.id, cli=intent_key)
        rotate_intent = resolve_rotate_intent(intent_raw, record)
        if rotate_intent["source"] == "intent" and rotate_intent["applied"]:
            # 请求已经执行（新记录带 `rq` 记忆）：惰性退役遗留的待处理意图，
            # 避免消费回执丢失后下一轮再切一次。
            memory = encode_rotate_intent(request_id=rotate_intent["rotate_request_id"])
            await intent_repo.compare_and_set_cli_session(
                agent_id=agent.id,
                cli=intent_key,
                expected=intent_raw if isinstance(intent_raw, str) else "",
                session_id=memory,
            )
    # 上一会话摘要：ACP 用候选记录；CLI 没有记录对象，由 listener 传 previous_session。
    previous: dict[str, Any] = {
        key_: value for key_, value in (previous_session or {}).items() if value is not None
    }
    if record is not None:
        previous.setdefault("session_id", record.session_id)
        previous.setdefault("turns", record.turns)
        previous.setdefault("total_tokens", record.total_tokens)
        previous.setdefault("stop_reason", record.stop_reason)
        previous.setdefault("ended_at", record.ended_at)
        previous.setdefault("rebuild_key", record.rebuild_key)
        if record.owner_scope:
            previous.setdefault("owner_scope", record.owner_scope)
    if not candidate_key and record is not None:
        candidate_key = record.rebuild_key
    # 统一判定（服务端与 listener 本地共用 session_reuse_decision）：ACP 用候选记录，
    # CLI 用 listener 传来的 previous_session 合成同形记录（allow_rotate=False）。
    policy_data = session_policy if isinstance(session_policy, dict) else {}
    policy = parse_policy(
        policy_data,
        enabled=policy_data.get("reuse_enabled") is not False,
        env={},
        default_rotate_tokens=int(policy_data.get("rotate_tokens") or 0),
        default_handoff_turns=handoff_limit,
    )
    if not workdir:
        workdir = record.workdir if record is not None else str(previous.get("workdir") or "")
    decision_record: SessionRecord | None = record
    if decision_record is None and str(previous.get("session_id") or "").strip():
        decision_record = SessionRecord(
            session_id=str(previous.get("session_id")),
            workdir=workdir,
            ended_at=float(previous.get("ended_at") or 0),
            stop_reason=str(previous.get("stop_reason") or "end_turn"),
            turns=int(previous.get("turns") or 0),
            total_tokens=int(previous.get("total_tokens") or 0),
            rebuild_key=str(previous.get("rebuild_key") or candidate_key),
            owner_scope=str(previous.get("owner_scope") or ""),
        )
    rotate_pending_at = 0.0
    rotate_pending_id = ""
    if record is not None and rotate_intent is not None:
        if rotate_intent["pending"]:
            rotate_pending_at = rotate_intent["rotate_requested_at"]
            rotate_pending_id = rotate_intent["rotate_request_id"]
        if rotate_intent["source"] == "intent" and decision_record is record:
            # 独立意图键是权威状态：覆盖候选记录里可能残留的旧 `ra/rr/rq` 镜像，
            # 让复用闸按意图判定；已消费/已应用时按无待处理请求处理。
            decision_record = replace(
                record,
                rotate_requested_at=rotate_pending_at,
                rotate_reason=rotate_intent["rotate_reason"] if rotate_pending_at > 0 else "",
                rotate_request_id=rotate_intent["rotate_request_id"] or record.rotate_request_id,
            )
    # 换会话标记：`/new` 会清空记录，listener 恢复失败/策略重建则在换完后才上报；
    # 两条路都要让「切换后的下一轮」登记一次摘要。标记由服务端落库、这里只消费一次，
    # 且必须匹配当前会话线（默认线标记不能被群聊轮吃掉）。普通续用没有标记，不会反复登记。
    switch_note = ""
    if not rotation_reason:
        conversations = SqlConversationRepository(session)
        settings = await conversations.get_session_settings(agent_id=agent.id)
        last_switch = settings.get("last_switch")
        if isinstance(last_switch, dict):
            marker_line = str(last_switch.get("line") or "")
            marker_reason = str(last_switch.get("reason") or "")
            if marker_line == line and marker_reason:
                switch_note = marker_reason
                await conversations.set_session_last_switch(agent_id=agent.id, info=None)
    digest_reason = switch_note
    rotate_reason = ""
    if switch_note == NEW_SESSION_REASON:
        # `/new` 的记录已被清空，给本轮一个可审计的原因；listener 没有旧记录可接，
        # 本来就会新开。其它「已经换过」的标记只用于登记摘要，不能再让 listener 换一次。
        decision_reason = switch_note
        rotation_reason = switch_note
    elif rotation_reason or not decision_record:
        decision_reason = rotation_reason
        if not decision_record and not policy.reuse_enabled:
            decision_reason = "会话复用已关闭（agent 设置或 ARENA_ACP_REUSE=0）"
    else:
        decision_reason, rotate_reason = session_reuse_decision(
            decision_record,
            rebuild_key=key,
            workdir=workdir,
            now=now.timestamp(),
            policy=policy,
            allow_rotate=record is not None,
        )
        rotation_reason = decision_reason
    # 模型选择独立于会话身份与重建判定：只进快照作为本轮固定配置，绝不影响 rebuild_key。
    from app.agent.application.model_selection import (
        load_model_selection_view,
        model_selection_snapshot,
    )

    model_view = await load_model_selection_view(session, agent_id=agent.id)
    # 清除模型覆盖回到 follow_local 时，ACP 没有 unset：被写过覆盖的会话必须显式重置回
    # 已验证的本地默认，否则换新会话。状态记在 `am:` 旁路键（绑定 session digest）。
    model_reset_values: dict[str, str | bool] | None = None
    model_checked = False
    # 只有声明支持在线重置的新 listener 才由服务端判定；老 listener 不写也不读 `am:`
    # 状态，按旧语义透传，避免把它的普通会话每轮误判成「覆盖状态未知」而反复重建。
    if (
        model_reset_protocol >= 1
        and not decision_reason
        and record is not None
        and cli_name in ACP_REUSE_CLIS
    ):
        model_checked = True
        selected_value = model_view.get("selected_value")
        follow_local = not (
            isinstance(selected_value, str) and selected_value.strip()
        )
        state_raw = await SqlConversationRepository(session).get_cli_session(
            agent_id=agent.id, cli=model_state_key(str(cli_name), line)
        )
        rebuild_reason, model_reset_values = evaluate_model_state(
            record.session_id,
            state_raw,
            follow_local=follow_local,
            model_supported=bool(model_view.get("supported")),
            can_reset=True,
        )
        if rebuild_reason:
            decision_reason = rebuild_reason
            rotation_reason = rebuild_reason
    # 确定会复用（硬键一致且没有重建原因）才补跨日刷新；daily/idle/配置重建由交接卡说明。
    reuse_possible = bool(decision_record) and not decision_reason
    # 交接卡只在**确定换会话**时生成：复用命中不预置（每轮预置会白烧 token，且会让
    # agent 误以为自己是新会话）；`session/load` 未预期失败由传输层补一行降级说明。
    if handoff_limit > 0 and decision_record and decision_reason:
        messages, scope_text, scope_note = await _handoff_messages(
            session,
            agent=agent,
            payload=event_payload,
            handoff_limit=handoff_limit,
            previous_owner_scope=str(previous.get("owner_scope") or ""),
            line=line,
        )
        agenda = await _handoff_agenda(session, agent.id)
        rules = await _handoff_rules(session, agent.id)
        trigger_id = event_payload.get("message_id")
        boundary = (
            f"触发消息 id={trigger_id}；只处理它和之后的新消息，上一会话已回执的指令不重播。"
            if trigger_id is not None
            else "只处理本轮唤醒事件；上一会话已回执的指令不重播。"
        )
        handoff = build_handoff_summary(
            previous,
            messages,
            reason=decision_reason,
            limit=handoff_limit,
            agenda=agenda,
            rules=rules,
            boundary=boundary,
            scope=scope_text,
            line=line,
            scope_note=scope_note,
            now=now.timestamp(),
        )
    if reuse_possible and previous.get("ended_at"):
        try:
            prior_ended = float(previous["ended_at"])
        except (TypeError, ValueError):
            prior_ended = 0.0
        refresh = context_refresh_text(prior_ended, now=now.timestamp())
        if refresh:
            ctx = replace(ctx, context_refresh=refresh)
    versions = {}
    memory = ""
    if memory_enabled:
        files = await SqlAgentRepository(session).list_memory_files(agent.id)
        versions = {f.path: f.version for f in files}
        memory = memory_index_from_files(
            {f.path: f.content for f in files}, notices=memory_notices, versions=versions
        )
    # 切会话时**只登记**摘要区间，不等生成：cutoff 用该线最新可见消息（后台唤醒可能没有
    # message_id，交接卡边界才用它）。真正的摘要在调度器里低优先跑，失败不阻塞交接。
    # 连续复用没有切换点：普通唤醒也看一眼累计新增消息，到阈值才登记一次增量摘要
    # （`EnqueueContinuousDigest`），不强制换会话、不限制长度。
    if memory_enabled:
        # 摘要登记是派生材料的「待办」，失败只记日志：交接卡和本轮 prompt 必须照发。
        try:
            digest_repo = SqlSessionDigestRepository(session)
            room_id = int(room.room_id) if room is not None else None
            visibility = "room" if room is not None else "private"
            if digest_reason or decision_reason:
                cutoff = await digest_repo.latest_seq(agent_id=agent.id, line=line)
                if cutoff:
                    await EnqueueSessionDigest(digest_repo).execute(
                        agent_id=agent.id,
                        line=line,
                        room_id=room_id,
                        visibility=visibility,
                        cutoff_seq=cutoff,
                        now=now,
                    )
            else:
                await EnqueueContinuousDigest(digest_repo).execute(
                    agent_id=agent.id,
                    line=line,
                    room_id=room_id,
                    visibility=visibility,
                    min_messages=app_settings.session_digest_continuous_min_messages,
                    now=now,
                )
        except Exception:
            logger.warning(
                "session digest enqueue failed agent=%s: %s",
                agent.id,
                line or "main",
                exc_info=True,
            )
    # 用户在问过去（「上次你答应我什么」/显式引用消息 id）时主动召回双方原话；
    # 与交接卡独立——交接是「上一轮的必要上下文」，召回是「按需追问历史」。
    recall = ""
    if memory_enabled:
        # 召回是可选增强：查询失败退回「没有召回」，不能把整轮唤醒卡死。
        try:
            trigger = event_payload.get("message_id")
            exclude_seq = (
                int(trigger)
                if isinstance(trigger, int)
                else int(trigger)
                if isinstance(trigger, str) and trigger.isdigit()
                else None
            )
            recall = await _recall_section(
                session,
                agent_id=agent.id,
                owner_user_id=agent.owner_user_id,
                line=line,
                text=_trigger_text(event_payload),
                exclude_seq=exclude_seq,
            )
        except Exception:
            logger.warning(
                "session recall failed agent=%s: %s",
                agent.id,
                line or "main",
                exc_info=True,
            )
    # 自动肌肉记忆：按唤醒事件确定性映射场景，在首轮输入里直接准备有效习惯/核心认知，
    # 不依赖模型自己想起调 memory_scene，也不改静态段/重建键（动态段每轮都发，full+resume 同带）。
    scene_memory: dict[str, Any] | None = None
    wake_event_type = str(payload.get("event_type") or "")
    scenes = scenes_for_wake(wake_event_type, event_payload)
    if memory_enabled and not scenes and wake_event_type in SCENE_TEXT_EVENT_TYPES:
        # 普通对话/议程到点未命中明确意图词：仍把「三个场景全部生效」的通用纪律
        # 注入首轮，避免常驻习惯只在带「买入/复盘」关键词时才出现。
        scenes = (SCENE_ALWAYS,)
    prepared_scenes: list[dict[str, Any]] = []
    prepared_audits: list[tuple[str, UUID | None, dict[str, Any]]] = []
    if memory_enabled and scenes:
        for scene in scenes:
            try:
                # 用 savepoint 隔离：准备期间的数据库错误只回滚这一段，后续 ReportPrompt
                # 仍能复用同一个 session 签发本轮 prompt。
                async with session.begin_nested():
                    # buy 场景在下单前准备：按唤醒指向（显式 id/点名账户/默认个人账户）
                    # 解析目标账户，让对应账户级买前习惯进入首轮，不串到别的账户。
                    account_id = (
                        await resolve_buy_account_id(session, agent.id, event_payload)
                        if scene == "buy"
                        else None
                    )
                    fact = await PrepareSceneContext(SqlAgentRepository(session)).execute(
                        agent.id, scene=scene, account_id=account_id
                    )
                    prepared = {**fact, "source": "agent.discipline"}
                    prepared_scenes.append(prepared)
                    prepared_audits.append((scene, account_id, fact))
            except Exception as exc:
                # 场景记忆是增强输入：读取失败退回不注入，不阻塞本轮 prompt 签发。
                # 但仍要留 failure 审计，让 owner/Admin 能区分「没有习惯」和「准备失败」。
                logger.warning(
                    "scene memory preparation failed agent=%s scene=%s",
                    agent.id,
                    scene,
                    exc_info=True,
                )
                try:
                    # 用独立事务写失败审计：准备失败可能已让当前事务进入 aborted 状态，
                    # 在同一 session 上补写只会二次失败。
                    async with session_scope() as audit_session:
                        await audit_record(
                            audit_session,
                            AuditRecord(
                                actor_type="agent",
                                actor_id=str(agent.id),
                                action="memory.scene_prepare",
                                subject_type="agent_scene",
                                subject_id=scene,
                                result="failed",
                                detail={
                                    "agent_id": str(agent.id),
                                    "scene": scene,
                                    "automatic": True,
                                    "trigger": f"wake:{wake_event_type or 'unknown'}",
                                    "error_type": type(exc).__name__,
                                    "item_ids": [],
                                    "candidate_count": 0,
                                    "suspended_ids": [],
                                    "checks": [],
                                },
                            ),
                        )
                except Exception:
                    # 审计失败也不能反过来阻塞 prompt；只留日志。
                    logger.warning(
                        "scene memory failure audit failed agent=%s scene=%s",
                        agent.id,
                        scene,
                        exc_info=True,
                    )
    if len(prepared_scenes) == 1:
        scene_memory = prepared_scenes[0]
    elif prepared_scenes:
        items: list[dict[str, Any]] = []
        item_ids: list[str] = []
        suspended: list[dict[str, Any]] = []
        seen_items: set[str] = set()
        seen_suspended: set[str] = set()
        for fact in prepared_scenes:
            for item in fact["items"]:
                item_id = str(item.get("id") or "")
                if item_id and item_id not in seen_items:
                    seen_items.add(item_id)
                    items.append(item)
            for item in fact["suspended"]:
                item_id = str(item.get("id") or "")
                if item_id and item_id not in seen_suspended:
                    seen_suspended.add(item_id)
                    suspended.append(item)
            for item_id in fact["item_ids"]:
                if item_id not in item_ids:
                    item_ids.append(item_id)
        scene_memory = {
            "scene": ",".join(fact["scene"] for fact in prepared_scenes),
            "scenes": [fact["scene"] for fact in prepared_scenes],
            "as_of": prepared_scenes[0]["as_of"],
            "evaluated_at": prepared_scenes[-1]["evaluated_at"],
            "items": items,
            "candidate_count": sum(fact["candidate_count"] for fact in prepared_scenes),
            "suspended": suspended,
            "item_ids": item_ids,
            "source": "agent.discipline",
        }
    if scene_memory is not None:
        # 审计以最终合并渲染后的集合为准：多场景共用一个预算，后面的场景可能被
        # 条数/字符上限截掉，不能按单场景预算提前记成已注入。
        final_injected = set(scene_memory_injected_ids(scene_memory))
        for scene, account_id, fact in prepared_audits:
            injected_ids = [item_id for item_id in fact["item_ids"] if item_id in final_injected]
            try:
                # 审计用独立事务：成功审计失败（插入/刷新异常）不能把本轮 prompt
                # 的主事务打成 aborted，否则后续 ReportPrompt 也写不出去。
                async with session_scope() as audit_session:
                    await audit_record(
                        audit_session,
                        AuditRecord(
                            actor_type="agent",
                            actor_id=str(agent.id),
                            action="memory.scene_prepare",
                            subject_type="agent_scene",
                            subject_id=scene,
                            result="success",
                            detail={
                                "agent_id": str(agent.id),
                                "scene": scene,
                                "automatic": True,
                                "trigger": f"wake:{wake_event_type or 'unknown'}",
                                "account_id": str(account_id) if account_id else None,
                                "item_ids": injected_ids,
                                "eligible_item_ids": fact["item_ids"],
                                "reminder_count": len(injected_ids),
                                "candidate_count": fact["candidate_count"],
                                "suspended_ids": [item["id"] for item in fact["suspended"]],
                                "checks": [],
                            },
                        ),
                    )
            except Exception:
                logger.warning(
                    "scene memory audit failed agent=%s scene=%s", agent.id, scene, exc_info=True
                )
    # 未结动作/承诺：平台从历史回复抽取的未闭环事项，固定置于动态尾部；不依赖
    # 模型自己想起调 note/commitment_list，也不进静态段（不破 session 前缀）。
    # A/B 实验：control 强制开启旧机制，treatment/未分配按全局默认（Phase 1 默认关）。
    autonomy_flags = await resolve_autonomy_flags(
        session, agent.id, settings=app_settings
    )
    unclosed_actions = ""
    open_actions: list[Any] = []
    active_commitments: list[Any] = []
    if autonomy_flags.promise_gate_enabled:
        try:
            open_actions, active_commitments = await open_actions_for_prompt(
                session, agent_id=agent.id
            )
            unclosed_actions = render_unclosed_actions(open_actions, active_commitments)
        except Exception:
            logger.warning(
                "unclosed actions prompt failed agent=%s", agent.id, exc_info=True
            )
            unclosed_actions = ""
    # 比赛策略处方（m02728）：只要在参加 running 赛事就每轮计算当前名次差距与追赶
    # 处方。新会话/full 必带；同一 provider session 复用且内容不变时不重复注入，
    # 变化（名次/仓位/成交/剩余天数变了）才重发并记账。
    contest_pressure = ""
    if autonomy_flags.contest_prescriptions_enabled:
        try:
            contest_pressure = await contest_pressure_text(
                session,
                agent_id=agent.id,
                now=now,
                enabled=autonomy_flags.contest_prescriptions_enabled,
            )
        except Exception:
            logger.warning("contest pressure prompt failed agent=%s", agent.id, exc_info=True)
            contest_pressure = ""
    # 记忆图谱自动检索：用本轮事件文本作为查询，命中 + 1 跳互引注入动态尾部，
    # 让 agent 不用先想起来调 memory_search。新会话/full 必带；同 session 同内容
    # 不重复注入（delivery ledger）。
    memory_graph = ""
    try:
        graph_query = " ".join(
            part
            for part in (
                str((payload or {}).get("event_type") or ""),
                _trigger_text(event_payload),
            )
            if part.strip()
        ).strip()
        if memory_enabled and graph_query:
            graph_result = await SearchMemoryGraph(SqlAgentRepository(session)).execute(
                agent.id, q=graph_query, max_hops=1, limit=5, status="active"
            )
            memory_graph = render_memory_graph_prompt(graph_result)
    except Exception:
        logger.warning("memory graph prompt failed agent=%s", agent.id, exc_info=True)
        memory_graph = ""
    # 上下文增量投递（Phase 2）：同一 provider session 复用时，记忆索引/场景记忆/
    # 比赛处方只在版本变化时重发；新会话/重建轮走 full（pid 未知），下一轮首次复用会
    # 补发一次并记账，此后同版本不再重复占用上下文。
    memory_for_resume = memory
    scene_for_resume = scene_memory
    pressure_for_resume = contest_pressure
    memory_graph_for_resume = memory_graph
    unclosed_for_resume = unclosed_actions
    config_for_resume: str | None = None
    try:
        stream_text = market_stream_text(ctx)
    except Exception:
        logger.warning("market stream prompt failed agent=%s", agent.id, exc_info=True)
        stream_text = ""
    stream_for_resume: str | None = stream_text
    delivered_items: list[tuple[str, str, str]] = []
    delivery_session = str(record.session_id) if reuse_possible and record is not None else ""
    if delivery_session:
        if memory_enabled and memory.strip():
            mh = content_hash(memory)
            if await already_delivered(
                session,
                agent_id=agent.id,
                context_session_id=delivery_session,
                item_kind="memory_index",
                item_key="MEMORY.md",
                version_hash=mh,
            ):
                memory_for_resume = ""
            else:
                delivered_items.append(("memory_index", "MEMORY.md", mh))
        if memory_enabled and scene_memory is not None:
            # 按渲染后文本哈希，而不是整个 scene_memory dict（item_ids/计数等未渲染
            # 字段每轮变化会让去重永远失效）。
            scene_text = scene_memory_text(scene_memory)
            if scene_text.strip():
                sh = content_hash(scene_text)
                if await already_delivered(
                    session,
                    agent_id=agent.id,
                    context_session_id=delivery_session,
                    item_kind="scene_memory",
                    item_key="scene",
                    version_hash=sh,
                ):
                    scene_for_resume = None
                else:
                    delivered_items.append(("scene_memory", "scene", sh))
            else:
                scene_for_resume = None
        if stream_text.strip():
            mh_stream = content_hash(stream_text)
            if await already_delivered(
                session,
                agent_id=agent.id,
                context_session_id=delivery_session,
                item_kind="market_stream",
                item_key="current",
                version_hash=mh_stream,
            ):
                stream_for_resume = ""
            else:
                delivered_items.append(("market_stream", "current", mh_stream))
        if contest_pressure.strip():
            ch = content_hash(contest_pressure)
            if await already_delivered(
                session,
                agent_id=agent.id,
                context_session_id=delivery_session,
                item_kind="contest_pressure",
                item_key="current",
                version_hash=ch,
            ):
                pressure_for_resume = ""
            else:
                delivered_items.append(("contest_pressure", "current", ch))
        if memory_graph.strip():
            gh = content_hash(memory_graph)
            if await already_delivered(
                session,
                agent_id=agent.id,
                context_session_id=delivery_session,
                item_kind="memory_graph",
                item_key="current",
                version_hash=gh,
            ):
                memory_graph_for_resume = ""
            else:
                delivered_items.append(("memory_graph", "current", gh))
        if unclosed_actions.strip():
            uh = content_hash(unclosed_actions)
            if await already_delivered(
                session,
                agent_id=agent.id,
                context_session_id=delivery_session,
                item_kind="unclosed_actions",
                item_key="current",
                version_hash=uh,
            ):
                unclosed_for_resume = render_unclosed_actions_anchor(
                    open_actions, active_commitments
                )
            else:
                delivered_items.append(("unclosed_actions", "current", uh))
        # 配置：同会话配置未变时只发约百字锚点，变化才整段重发（2KB+）。
        cfp = config_fingerprint(ctx)
        if await already_delivered(
            session,
            agent_id=agent.id,
            context_session_id=delivery_session,
            item_kind="current_config",
            item_key="current",
            version_hash=cfp,
        ):
            config_for_resume = current_config_unchanged_text(ctx)
        else:
            delivered_items.append(("current_config", "current", cfp))
        if delivered_items:
            try:
                await mark_delivered(
                    session,
                    agent_id=agent.id,
                    context_session_id=delivery_session,
                    items=delivered_items,
                )
            except Exception:
                logger.warning(
                    "context delivery ledger failed agent=%s", agent.id, exc_info=True
                )
    full = split_prompt(
        ctx,
        owner_notes=owner_notes,
        event_delta=delta,
        memory_index=memory,
        recall=recall,
        scene_memory=scene_memory,
        unclosed_actions=unclosed_actions,
        contest_pressure=contest_pressure,
        memory_graph=memory_graph,
        handoff=handoff,
    )
    resume = split_sections(
        build_resume_sections(
            ctx,
            owner_notes=owner_notes,
            event_delta=delta,
            memory_index=memory_for_resume,
            recall=recall,
            scene_memory=scene_for_resume,
            last_notes_hash=last_notes_hash if candidate_key == key else "",
            unclosed_actions=unclosed_for_resume,
            contest_pressure=pressure_for_resume,
            memory_graph=memory_graph_for_resume,
            current_config=config_for_resume,
            market_stream=stream_for_resume,
        )
    )
    decision_payload: dict[str, Any] = {
        "reason": decision_reason,
        "rotate_reason": rotate_reason,
        "reuse_hit": reuse_possible,
    }
    if model_checked:
        decision_payload["model_checked"] = True
    if model_reset_values:
        decision_payload["model_reset"] = dict(model_reset_values)
    if server_rotate_protocol >= 2:
        # 独立意图键里的待处理请求（含记录里放不下镜像的临近 200 字符场景）：listener
        # 用 requested_at/request_id 执行轮换和消费，不依赖记录剩余空间。
        decision_payload["rotate_requested_at"] = round(rotate_pending_at, 3)
        decision_payload["rotate_request_id"] = rotate_pending_id
    snapshot = {
        "snapshot_id": str(uuid4()),
        "run_id": run.id,
        "rebuild_key": key,
        "event_cursor": max(
            ids + ([event_cursor] if event_cursor is not None else []), default=None
        ),
        "local_tools_allowed": ctx.local_tools_allowed,
        "allow_web": ctx.allow_web,
        "permission_mode": ctx.permission_mode,
        "permission_mode_source": ctx.permission_mode_source,
        "model_selection": model_selection_snapshot(model_view),
        "session_policy": session_policy or {},
        "owner_user_id": str(agent.owner_user_id) if agent.owner_user_id else "",
        "session_decision": decision_payload,
        "config_version": config_fingerprint(ctx),
        "system": full.static,
    }
    if server_rotate_protocol >= 2:
        snapshot["rotate_protocol"] = 2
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


def _trigger_text(payload: dict) -> str:
    """本轮唤醒的触发文本：群聊 `content`、私聊合并后的 `directives`，或议程/自触发字段。"""
    content = payload.get("content")
    if isinstance(content, str) and content.strip():
        return content
    parts: list[str] = []
    for field in ("question", "title", "body", "reason"):
        value = payload.get(field)
        if isinstance(value, str) and value.strip():
            parts.append(value.strip())
    directives = payload.get("directives")
    if isinstance(directives, list):
        for item in directives:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and isinstance(item.get("content"), str):
                parts.append(item["content"])
    return "\n".join(part for part in parts if part.strip())


async def _recall_section(
    session: AsyncSession,
    *,
    agent_id: Any,
    owner_user_id: Any,
    line: str,
    text: str,
    exclude_seq: int | None = None,
) -> str:
    """问过去时取双方可见原话 + 相关记忆片段；结果有界，且明确标成历史材料。

    `exclude_seq` 是本轮触发消息：它已经在 event_delta 里，不能再当「历史」重复一遍。
    """
    if not text.strip():
        return ""
    reference = has_message_reference(text)
    if not needs_recall(text, has_reference=reference):
        return ""
    repo = SqlSessionDigestRepository(session)
    terms = recall_terms(text)
    collected: dict[int, Any] = {}
    if reference:
        # 显式引用消息 id：直接按 id 取，不靠关键词。私聊与房间各查各的表，
        # 房间还要 owner+成员双校验，不能拿别的群的消息 id 来试。
        room_id = int(line.split(":", 1)[1]) if line.startswith("room:") else None
        for number in re.findall(r"\d{1,9}", text):
            hit = (
                await repo.find_room_message(
                    agent_id=agent_id,
                    owner_user_id=owner_user_id,
                    room_id=room_id,
                    message_id=int(number),
                )
                if room_id is not None
                else await repo.find_private_message(agent_id=agent_id, message_id=int(number))
            )
            if hit is not None and hit.seq != exclude_seq:
                collected.setdefault(hit.seq, hit)
    for term in terms[:4]:
        rows = await repo.search_messages(agent_id=agent_id, query=term, line=line, limit=4)
        for row in rows:
            if row.seq != exclude_seq:
                collected.setdefault(row.seq, row)
    if not collected:
        # 抽不出词也别空手：「上次你答应我什么」这种问句用该线最近原话兜底。
        for row in await repo.recent_messages(agent_id=agent_id, line=line, limit=6):
            if row.seq != exclude_seq:
                collected.setdefault(row.seq, row)
    ordered = sorted(collected.values(), key=lambda row: (row.created_at, row.seq), reverse=True)[
        :8
    ]
    memory_hits: list[tuple[str, str]] = []
    if terms:
        result = await SearchMemoryFiles(
            SqlAgentRepository(session),
            digests=repo,
            owner_user_id=owner_user_id,
        ).execute(agent_id, q=terms[0], limit=3)
        memory_hits = [(item["path"], item["snippet"]) for item in result.get("items", [])]
    return render_recall_block(
        messages=[
            RecallMessage(
                seq=row.seq,
                role=row.role,
                content=row.content,
                created_at=row.created_at,
                recalled=row.recalled,
            )
            for row in ordered
        ],
        memory_hits=memory_hits,
        terms=terms,
        line=line,
    )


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
