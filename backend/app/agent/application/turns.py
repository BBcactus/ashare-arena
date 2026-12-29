"""turn 事件流用例：listener 写、前端/agent 读，服务端不再拼消息。

一次唤醒 = 一个 batch（单聊 `turn-{client_message_id}`、群聊 `room{id}-{cmid}-{agent}`）。
listener 只把 CLI 输出映射成 `delta/progress/done/error/reset/...` 事件写库；
`done` 由**服务端按 batch_id 决定这条回复落哪**：
- 单聊 batch → 物化成一条 `chat_message(agent)`（`(agent_id, batch_id)` 唯一）；
- 群聊 batch → 物化成 `chat_room_message(agent)`，**不写单聊**（回复属于 @ 它的那个群）。

路由放在服务端而不是 listener：房间号在 batch_id 里是确定的，listener 的回灌只是
「额外尽力一次」（同 `dedupe_key` 幂等），旧版 listener 不回灌也不会把回复丢到单聊。
"""
from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from typing import Any
from uuid import UUID

from app.agent.application.acp_sessions import (
    ACP_KEY_PREFIX,
    HISTORY_LIMIT,
    history_key,
    upsert_history,
)
from app.agent.application.content_guard import fold_cli_event_text, strip_invisible_chars
from app.agent.application.rooms import AppendRoomAgentReply, parse_room_batch_id
from app.agent.domain.models import (
    ChatRole,
    ConversationEventKind,
)
from app.agent.domain.ports import (
    AgentRepositoryPort,
    BatchScope,
    ConversationRepositoryPort,
    RoomRepositoryPort,
)
from app.agent.domain.verbal_commitment import turn_tool_names
from app.agent.domain.web_gate import is_web_tool_name, normalize_web_tool_name
from app.shared.events.application.publish import PublishEvent
from app.shared.events.domain.catalog import AGENT_REPLY_TYPE
from app.shared.events.domain.models import NewEvent
from app.shared.events.domain.ports import AgentDirectoryPort
from app.shared.kernel.errors import Conflict, InvalidArgument
from app.shared.kernel.time import to_beijing_iso
from app.shared.security.redact import egress_target, redact_text

MAX_TURN_EVENTS = 200
#: 物化进 `meta.blocks` 的上限：卡片条数与思考全文长度（避免一条消息撑爆）
MAX_BLOCKS = 20
MAX_THINKING_CHARS = 8000
#: `agent.reply.payload.content` 上限（设计 §4.1）：只带截断后的正文给外部通道，
#: 完整内容留在控制台（`chat_message` / `chat_room_message`）。
REPLY_CONTENT_CHARS = 16000
#: `thinking_summary` 保留首尾各一半，合计约 500 字
REPLY_THINKING_CHARS = 500
#: `tool_summary` 最多列多少个不同的工具
REPLY_TOOL_SUMMARY_LIMIT = 20

#: 出网审计的动作码（`app/shared/audit/actions.py` 里有中文名）。
WEB_FETCH_ACTION = "agent.web.fetch"
WEB_SEARCH_ACTION = "agent.web.search"

#: 为什么纯读也记审计：出网是安全事件，不是业务读（与「纯读不记审计」的唯一例外）。
WEB_EGRESS_NOTE = (
    "出网是安全事件，不是业务读：WebFetch/WebSearch 的调用一律落审计（S3）。"
    "query/URL 里的敏感参数已脱敏，目标保留可读以便回溯。"
)


def _event_kind(kind: object) -> str:
    """事件 kind 可能是枚举也可能是字符串（listener 回灌的两条路径）。"""
    return str(getattr(kind, "value", kind) or "")


def _egress_result(status: str) -> str:
    """审计的 result 三态：工具自己报错算 failed，其余算 success（原始 status 进 detail）。"""
    return "failed" if status.lower() in {"error", "failed"} else "success"


def web_egress_calls(
    events: Sequence[tuple[object, Mapping[str, Any], str]],
) -> list[dict[str, Any]]:
    """本批事件里要落审计的出网调用，每个 `call_id` 一条（保持首次出现顺序）。

    ACP 一个工具调用会发多帧（pending → running → ok/error）：只取第一帧的入参
    （带 URL/query），`status` 用最后一帧覆盖，作为这次出网的 result。

    为什么按工具名而不是 payload 的 `kind`：ACP 的 `kind` 已被 mapper 归一成
    read/write/exec/mcp/other（fetch 与 search 都落 "other"），拿不到原始种类。
    """
    calls: dict[str, dict[str, Any]] = {}
    for kind, payload, source_event_id in events:
        if _event_kind(kind) != ConversationEventKind.TOOL_CALL.value:
            continue
        if not isinstance(payload, Mapping):
            continue
        name = str(payload.get("name") or "")
        if not is_web_tool_name(name):
            continue
        call_id = str(payload.get("call_id") or source_event_id or "")
        status = str(payload.get("status") or "")
        existing = calls.get(call_id)
        if existing is not None:
            if status:
                existing["status"] = status
                existing["result"] = _egress_result(status)
            continue
        is_fetch = normalize_web_tool_name(name) == "webfetch"
        calls[call_id] = {
            "call_id": call_id,
            "tool": name,
            "action": WEB_FETCH_ACTION if is_fetch else WEB_SEARCH_ACTION,
            "target": egress_target(payload.get("input")),
            "status": status,
            "result": _egress_result(status),
            "source_event_id": str(source_event_id or ""),
        }
    return list(calls.values())
#: 收尾兜底扫一个 batch 已落库事件的条数上限（与 `batch_text` 同口径）
TURN_EVENTS_SCAN_LIMIT = 10000
#: 终态事件：一轮在这里结束，之后不会再有人补工具结果
TERMINAL_EVENT_KINDS = frozenset(
    {ConversationEventKind.DONE.value, ConversationEventKind.ERROR.value}
)
_RESET = ConversationEventKind.RESET.value
_TOOL_CALL = ConversationEventKind.TOOL_CALL.value
_TOOL_RESULT = ConversationEventKind.TOOL_RESULT.value
#: 收尾补的「未见结果」内容（前端也按 payload.unreported 显示成「未回传」）
MISSING_TOOL_RESULT_TEXT = "本轮结束时仍未收到这个工具调用的结果（adapter 未回传）"

logger = logging.getLogger(__name__)


def _failure_from_error(payload: Mapping[str, Any]) -> dict[str, Any]:
    """把 error 终态事件归一成持久化的失败记录（写进消息 meta.failure）。

    只做结构化与脱敏，不丢分类：`code`（quota / rate_limit / auth / timeout /
    cancelled / session_gone / …）、`prompt_submitted` 与 `uncertain` 是前端区分
    「提交前未执行」与「已交给 provider 但结果不确定」的依据。
    """
    raw = str(
        payload.get("message")
        or payload.get("reason")
        or payload.get("content")
        or ""
    ).strip()
    text, removed = strip_invisible_chars(raw)
    if removed:
        logger.warning("turn 失败原因含不可见字符，已清洗 removed=%d", removed)
    if text.strip():
        text, folded = fold_cli_event_text(text.strip())
        if folded:
            logger.warning("turn 失败原因是 CLI 原始事件 JSON，已折叠为说明")
    text = redact_text(text.strip())
    if not text:
        text = "listener 未返回失败原因"
    code = str(
        payload.get("code") or payload.get("failure_code") or "error"
    ).strip()[:64] or "error"
    submitted = bool(payload.get("prompt_submitted") or payload.get("prompt_started"))
    failure: dict[str, Any] = {
        "code": code,
        "reason": text,
        "retryable": bool(payload.get("retryable")),
        "prompt_submitted": submitted,
        # 已交给 provider 却没有终态结果：不能当成确定失败静默重发
        "uncertain": bool(payload.get("uncertain")) or submitted,
    }
    for flag in ("cancelled", "timed_out", "stopped", "token_cutoff"):
        if payload.get(flag):
            failure[flag] = True
    return failure


class AppendTurnEvents:
    """listener → 平台：追加一批事件（按 source_event_id 幂等），done 时物化 agent 气泡。"""

    def __init__(
        self,
        conversations: ConversationRepositoryPort,
        chat: AgentRepositoryPort,
        rooms: RoomRepositoryPort | None = None,
        events: PublishEvent | None = None,
        directory: AgentDirectoryPort | None = None,
    ) -> None:
        self.conversations = conversations
        self.chat = chat
        # 群聊轮要写回房间；不传时退化为「一律当单聊」（旧调用方 / 单测）
        self.rooms = rooms
        # 群聊回复要产 `room.mention` / `room.message`（设计 §3.5）；不传时不产事件
        self.events = events
        self.directory = directory

    async def execute(
        self,
        *,
        agent_id: UUID,
        batch_id: str,
        events: list[tuple[ConversationEventKind, dict, str]],
    ) -> dict:
        if not batch_id.strip():
            raise InvalidArgument("batch_id 不能为空")
        if not events:
            raise InvalidArgument("events 不能为空")
        if len(events) > MAX_TURN_EVENTS:
            raise InvalidArgument(f"单批事件不能超过 {MAX_TURN_EVENTS} 条")

        conversation = await self.conversations.get_or_create_conversation(agent_id=agent_id)
        events = await self._close_unfinished_tool_calls(
            conversation_id=conversation.id, batch_id=batch_id, events=events
        )
        stored = await self.conversations.append_events(
            conversation_id=conversation.id, batch_id=batch_id, events=events
        )

        message = None
        # 本轮已落库的工具调用名（最后一次 reset 之后；跨多次 POST 拼齐同一 batch）：
        # 口头承诺未登记判定要看「整轮」而不是只看这次请求，否则 `tool_call` 与
        # `done` 分两次 POST 时会把已登记的工具误判成没调。
        tool_names: list[str] = []
        done_payload = next(
            (payload for kind, payload, _ in events if kind == ConversationEventKind.DONE),
            None,
        )
        # 本轮没有成功终态时才看 error：两者都出现时 done 仍是契约里的成功口径。
        error_payload = (
            None
            if done_payload is not None
            else next(
                (payload for kind, payload, _ in events if _kind_of(kind) == ConversationEventKind.ERROR.value),
                None,
            )
        )
        if done_payload is not None:
            text = str(done_payload.get("text") or done_payload.get("content") or "")
            if not text:
                # done 没带全文：按 sequence 拼接已落库的 delta
                text = await self.conversations.batch_text(
                    conversation_id=conversation.id, batch_id=batch_id
                )
            text, removed = strip_invisible_chars(text.strip())
            if removed:
                # 这条链路没有 HTTP 调用方（listener 批量重投），400 只会让整批事件反复重试，
                # 所以降级为清洗 + 告警；主动发消息的入口仍然是 400（见 content_guard）。
                logger.warning(
                    "turn 物化正文含不可见字符，已清洗 removed=%d agent=%s batch=%s",
                    removed,
                    agent_id,
                    batch_id,
                )
            text, folded_event = fold_cli_event_text(text)
            if folded_event:
                # 兜底：适配器把 CLI 的原始事件 JSON（hook_started 之类）当成了 reply 正文。
                # 落库前换成一句人话，别让用户气泡里出现一屏 JSON（item 223）。
                logger.warning(
                    "turn 物化正文是 CLI 原始事件 JSON，已折叠成说明 agent=%s batch=%s",
                    agent_id,
                    batch_id,
                )
            if not text:
                # 空正文不物化消息：这是 agent 的 noop 轮（listener 侧已按 wake_done 判定收尾），
                # 物化出来就是 /chat 里一条空气泡（历史脏数据 `content=''` 即此来源）。
                logger.info(
                    "turn.empty agent=%s batch=%s 空正文不物化消息", agent_id, batch_id
                )
            else:
                # 超时中断标记：单聊物化与群聊回灌写同一份（`partial` / `timed_out`），
                # 刷新/换端后前端据此展示「已完成的部分 + 被中断」（owner 2026-11-30）。
                marks = _interruption_marks(done_payload)
                # 本批已落库事件（含刚补的工具结果）：单聊拼 blocks、群聊做回复摘要，
                # 两处共用一次查询。
                turn_events = await self.conversations.list_events(
                    conversation_id=conversation.id, batch_id=batch_id, limit=5000
                )
                tool_names = batch_tool_names(turn_events)
                # 群聊与单聊同一口径：思考/工具块随回复落 meta.blocks，刷新/换端后
                # 历史消息（含「完成后隐藏过程」开关）不依赖 SSE 回放还能按设置派生。
                blocks = _collect_blocks(turn_events)
                room_meta = dict(marks)
                if blocks:
                    room_meta["blocks"] = blocks
                room_message, room_id, room_name = await self._append_room_reply(
                    agent_id=agent_id, batch_id=batch_id, text=text, meta=room_meta
                )
                if room_message is not None:
                    # 群聊轮：回复只落房间，绝不写进单聊（否则用户在单聊里会看到群里的回答）
                    message = {
                        "id": room_message["id"],
                        "batch_id": batch_id,
                        "room_id": room_id,
                        "content": room_message["content"],
                        "blocks": blocks,
                        "meta": room_message.get("meta") or {},
                        "created_at": room_message.get("created_at"),
                        # 回复自动引用唤醒它的源消息（人 @ / agentA @）：回执与事件同一口径
                        "reply_to_id": room_message.get("reply_to_id"),
                        "reply_to": room_message.get("reply_to"),
                        **marks,
                    }
                else:
                    meta: dict = {"batch_id": batch_id, "streaming": False, "done": True}
                    # 跑到档位超时被中断：正文是「已产出的部分」，不是完整回复。标记落
                    # 在消息 meta 上（`partial` 与 `timed_out`），刷新/换端后前端据此
                    # 展示「部分完成 + 被中断」，不再当成正常收尾（owner 2026-11-30）。
                    meta.update(marks)
                    # 离线队列合并：这一轮回答的是哪几条用户消息带来的几个 batch
                    # （回复只物化在最新 batch 上，原始 batch 记在 meta 里可追溯）
                    merged_batch_ids = done_payload.get("merged_batch_ids")
                    if isinstance(merged_batch_ids, list) and merged_batch_ids:
                        meta["merged_batch_ids"] = [str(item) for item in merged_batch_ids]
                    if blocks:
                        meta["blocks"] = blocks
                    row, _created = await self.chat.ensure_chat_message(
                        agent_id=agent_id,
                        role=ChatRole.AGENT,
                        content=text,
                        batch_id=batch_id,
                        meta=meta,
                    )
                    message = {
                        "id": row.id,
                        "batch_id": batch_id,
                        "content": row.content,
                        "blocks": blocks,
                        "created_at": to_beijing_iso(row.created_at) if row.created_at else None,
                        **marks,
                    }
                await self._publish_reply(
                    agent_id=agent_id,
                    batch_id=batch_id,
                    text=text,
                    message=message,
                    events=turn_events,
                    room_message=room_message,
                    room_name=room_name,
                )
        elif error_payload is not None:
            # 失败终态同样要落聊天记录：以前只存 error 事件，刷新/换端后历史里
            # 只剩用户那条提问，用户看不到「这轮失败了」。不新建错误表——复用
            # chat_message / chat_room_message 的 meta.failure，消息正文是清晰的
            # 失败说明而非伪造的成功回答；不产 agent.reply（失败不是回复）。
            part_text = ""
            raw_text = await self.conversations.batch_text(
                conversation_id=conversation.id, batch_id=batch_id
            )
            if raw_text:
                part_text, _removed = strip_invisible_chars(raw_text.strip())
                part_text, _folded = fold_cli_event_text(part_text)
                # 半截流式正文同样可能带凭据，持久化前统一脱敏
                part_text = redact_text(part_text)
            failure = _failure_from_error(error_payload)
            if part_text:
                failure["partial_text"] = part_text
            text = f"本轮执行失败：{failure['reason']}"
            marks = _interruption_marks(error_payload)
            meta: dict[str, Any] = {
                "batch_id": batch_id,
                "streaming": False,
                "done": True,
                "failure": failure,
                **marks,
            }
            turn_events = await self.conversations.list_events(
                conversation_id=conversation.id, batch_id=batch_id, limit=5000
            )
            blocks = _collect_blocks(turn_events)
            if blocks:
                meta["blocks"] = blocks
            room_message, room_id, _room_name = await self._append_room_reply(
                agent_id=agent_id, batch_id=batch_id, text=text, meta=meta
            )
            if room_message is not None:
                message = {
                    "id": room_message["id"],
                    "batch_id": batch_id,
                    "room_id": room_id,
                    "content": room_message["content"],
                    "blocks": blocks,
                    "meta": room_message.get("meta") or {},
                    "created_at": room_message.get("created_at"),
                    "reply_to_id": room_message.get("reply_to_id"),
                    "reply_to": room_message.get("reply_to"),
                    "failure": failure,
                    **marks,
                }
            else:
                row, _created = await self.chat.ensure_chat_message(
                    agent_id=agent_id,
                    role=ChatRole.AGENT,
                    content=text,
                    batch_id=batch_id,
                    meta=meta,
                )
                message = {
                    "id": row.id,
                    "batch_id": batch_id,
                    "content": row.content,
                    "blocks": blocks,
                    "meta": meta,
                    "created_at": to_beijing_iso(row.created_at) if row.created_at else None,
                    "failure": failure,
                    **marks,
                }

        return {
            "conversation_id": conversation.id,
            "batch_id": batch_id,
            "stored": [_event_payload(e) for e in stored],
            "count": len(stored),
            "message": message,
            # 整轮（同 batch 已落库、最后一次 reset 之后）调用过的工具名；
            # 路由层据此判断口头承诺是否已走登记链路（只审计提示，不拦消息）。
            "tool_names": tool_names,
        }

    async def _close_unfinished_tool_calls(
        self,
        *,
        conversation_id: int,
        batch_id: str,
        events: list[tuple[ConversationEventKind, dict, str]],
    ) -> list[tuple[ConversationEventKind, dict, str]]:
        """收尾兜底：给「建了卡、没等到结果」的工具调用补一条终态 `tool_result`。

        为什么会缺（`docs/agent-listener.md` §13.8 排障表）：adapter 对 MCP 启动、一次性
        工具只发一帧 `tool_call` 不发 `tool_call_update`，或进程收尾时丢帧。前端按
        `call_id` 配对（`frontend/src/lib/turn-events.ts`），缺结果这张卡就永远转圈。
        补在事件层而不是前端：刷新页面、换端、别的 agent 接入都看得到。
        **必须排在 done/error 之前**——SSE 一发出终态就关流（`api/routes.py`），补在后面
        live 流永远投递不到。
        """
        terminal_index = next(
            (
                index
                for index, (kind, _payload, _source) in enumerate(events)
                if _kind_of(kind) in TERMINAL_EVENT_KINDS
            ),
            None,
        )
        if terminal_index is None:
            return events
        stored = await self.conversations.list_events(
            conversation_id=conversation_id,
            batch_id=batch_id,
            limit=TURN_EVENTS_SCAN_LIMIT,
        )
        base = max((event.sequence for event in stored), default=0)
        # 已落库 + 本批终态之前的事件拼成一条时间线，统一按「最后一次 reset 之后」判定
        timeline: list[tuple[int, str, dict, str]] = [
            (event.sequence, _kind(event), event.payload or {}, event.source_event_id or "")
            for event in stored
        ]
        timeline += [
            (base + 1 + index, _kind_of(kind), payload or {}, source or "")
            for index, (kind, payload, source) in enumerate(events[:terminal_index])
        ]
        fallbacks = [
            (
                ConversationEventKind.TOOL_RESULT,
                _missing_tool_result(call_id),
                f"{run_id or batch_id}:tool_result:{call_id}:turn_end",
            )
            for call_id, run_id in _unfinished_tool_calls(timeline)
        ]
        if not fallbacks:
            return events
        logger.info(
            "turn 收尾补工具结果 batch=%s calls=%s",
            batch_id,
            [payload["call_id"] for _kind, payload, _source in fallbacks],
        )
        return [*events[:terminal_index], *fallbacks, *events[terminal_index:]]

    async def _append_room_reply(
        self, *, agent_id: UUID, batch_id: str, text: str, meta: dict | None = None
    ) -> tuple[dict | None, int | None, str | None]:
        """群聊轮：把回复写回 batch 指定的房间。

        不是群聊轮或房间已不可写时返回 `(None, None, None)`——房间被解散 / agent 被
        移出成员退回单聊物化，回复不能凭空丢掉。
        `meta` 是终态消息的元数据（成功轮放超时中断标记；失败轮放 `failure`），
        与单聊物化写同一份。
        `room_name` 只用于 `agent.reply.payload`（外部通道要展示群名），不改消息契约。
        """
        parsed = parse_room_batch_id(batch_id)
        if not text or parsed is None or self.rooms is None:
            return None, None, None
        room_id, batch_agent_id = parsed
        if batch_agent_id != agent_id:
            # batch 内嵌归属不是本轮 agent（审计 P2-4）：按「不是群聊轮」处理，
            # 退回单聊物化。既不能借他人 batch 写进房间，也不能让整轮写回报错。
            return None, None, None
        room = await self.rooms.get_room(room_id=room_id)
        if room is None or room.archived_at is not None or agent_id not in room.agent_ids:
            return None, None, None
        fact = await AppendRoomAgentReply(
            self.rooms, self.events, self.directory
        ).execute(
            room_id=room_id,
            agent_id=agent_id,
            content=text,
            batch_id=batch_id,
            meta=meta,
            # 本函数跑在「写回一轮事件」的事务里，提交由调用方负责；事件发布跟着
            # 这份事务走，不能在这里 commit（否则半轮事件提前落库）
            commit=False,
        )
        return fact["message"], room_id, room.name

    async def _publish_reply(
        self,
        *,
        agent_id: UUID,
        batch_id: str,
        text: str,
        message: dict,
        events: Sequence[object],
        room_message: dict | None = None,
        room_name: str | None = None,
    ) -> None:
        """物化后同事务发 `agent.reply`（设计 §4.1 / §4.2）。

        `commit=False`：事件与消息同生共死（提交由路由外层负责）。
        `wake_agents=False`：回复是**输出事实**，不唤醒任何 agent——否则一轮回复会
        触发下一轮，直接自激。

        正文超限只截断进事件，完整内容仍在控制台消息里；`thinking_summary` /
        `tool_summary` 是摘要，不是全文。
        """
        if self.events is None:
            return
        thinking, tools = reply_summaries(events)
        payload: dict[str, Any] = {
            "agent_id": str(agent_id),
            "batch_id": batch_id,
            "message_id": str(message["id"]),
            "content": text[:REPLY_CONTENT_CHARS],
            "content_format": "markdown",
            "mentions": _reply_mentions(room_message),
        }
        agent_name = await self._agent_name(agent_id)
        if agent_name:
            payload["agent_name"] = agent_name
        room_id = message.get("room_id")
        if room_id is not None:
            payload["room_id"] = str(room_id)
            if room_name:
                payload["room_name"] = room_name
            reply_to = (room_message or {}).get("reply_to_id")
        else:
            reply_to = message.get("reply_to_id")
        if reply_to:
            payload["reply_to"] = str(reply_to)
        if len(text) > REPLY_CONTENT_CHARS:
            payload["truncated"] = True
        if thinking:
            payload["thinking_summary"] = thinking
        if tools:
            payload["tool_summary"] = tools

        await self.events.execute(
            NewEvent(
                type=AGENT_REPLY_TYPE,
                subject_type="agent",
                subject_id=str(agent_id),
                payload=payload,
                # 一批一回复 → 一批最多一条；listener 重投同一 batch 也不会重复
                dedupe_key=f"reply:{agent_id}:{batch_id}",
                origin=f"agent:{agent_id}",
            ),
            commit=False,
            wake_agents=False,
        )

    async def _agent_name(self, agent_id: UUID) -> str | None:
        """agent 展示名（只读投影，可选）；查不到就退回无名字的载荷。"""
        if self.directory is None:
            return None
        try:
            summary = (await self.directory.get_many([agent_id])).get(agent_id)
        except Exception:
            # 名字只是展示字段：读失败不能拖垮本轮回复的物化与事件发布
            logger.warning(
                "agent.reply 解析 agent_name 失败 agent=%s", agent_id, exc_info=True
            )
            return None
        name = getattr(summary, "name", None) if summary is not None else None
        return str(name) if name else None


class ListTurnEvents:
    """按 sequence 回放一个 batch 的事件（SSE 与轮询共用）。"""

    def __init__(self, conversations: ConversationRepositoryPort) -> None:
        self.conversations = conversations

    async def execute(
        self,
        *,
        agent_id: UUID,
        batch_id: str,
        after_sequence: int | None = None,
        limit: int = 500,
    ) -> dict:
        conversation = await self.conversations.get_or_create_conversation(agent_id=agent_id)
        events = await self.conversations.list_events(
            conversation_id=conversation.id,
            batch_id=batch_id,
            after_sequence=after_sequence,
            limit=limit,
        )
        return {
            "conversation_id": conversation.id,
            "batch_id": batch_id,
            "items": [_event_payload(e) for e in events],
            "count": len(events),
            # 终态看整个 batch，不看本次切片：断线重连读到空切片也要能收尾
            "finished": await self.conversations.has_terminal_event(
                conversation_id=conversation.id, batch_id=batch_id
            ),
        }


class RequestTurnCancel:
    """用户点「中断」：往该 batch 写一条 `cancel` 事件（幂等），listener 轮询到就杀 CLI。

    写事件而不是直接杀进程，是因为平台不知道 CLI 在本机哪个进程里；
    事件流是唯一双向通道（`docs/agent-lifecycle.md` §S2）。
    """

    def __init__(self, conversations: ConversationRepositoryPort) -> None:
        self.conversations = conversations

    async def execute(self, *, agent_id: UUID, batch_id: str) -> dict:
        if not batch_id.strip():
            raise InvalidArgument("batch_id 不能为空")
        scope = await _batch_scope(
            self.conversations, agent_id=agent_id, batch_id=batch_id
        )
        if scope == "expired":
            # 过期的 batch（轮次已轮换 / 库里已无凭据 / 平台唤醒还没写第一条事件）：
            # 中断请求晚到了，没有可中断的东西。幂等成功，不建会话、不写事件。
            logger.debug(
                "turn.cancel 忽略过期 batch：batch_id=%s agent_id=%s", batch_id, agent_id
            )
            return {"batch_id": batch_id, "cancelled": False, "reason": "expired"}
        conversation = await self.conversations.get_or_create_conversation(agent_id=agent_id)
        if await self.conversations.has_terminal_event(
            conversation_id=conversation.id, batch_id=batch_id
        ):
            # 已经结束的轮次没有可中断的东西——幂等返回，前端刷新状态即可
            return {"batch_id": batch_id, "cancelled": False, "reason": "finished"}
        stored = await self.conversations.append_events(
            conversation_id=conversation.id,
            batch_id=batch_id,
            events=[(ConversationEventKind.CANCEL, {"message": "用户请求中断"}, f"{batch_id}:cancel")],
        )
        return {
            "batch_id": batch_id,
            "cancelled": bool(stored),
            # 重复点：事件已存在（source_event_id 幂等），listener 仍会看到
            "reason": "already_requested" if not stored else "requested",
        }


class GetTurnCancel:
    """listener 轮询：本轮是否被用户要求中断（每次开跑/流式中定时问）。

    `cancel` 是**对某一次执行**的指令，不是对 batch 的永久标记：只要该 batch 已经写出
    终态事件（done/error），上一次执行就已经收尾，重投进来的新一轮不该再被同一条
    cancel 杀掉。老实现只看「有没有 cancel 事件」，于是超时重投进来的每一轮都在 1.4
    秒内被杀并再写一条「已中断（用户取消）」（item 168：同一条消息被回放 4 次）。
    现在多返回 `finished`，listener 用它做「重投幂等跳过」的前置判断。
    """

    def __init__(self, conversations: ConversationRepositoryPort) -> None:
        self.conversations = conversations

    async def execute(self, *, agent_id: UUID, batch_id: str) -> dict:
        scope = await _batch_scope(
            self.conversations, agent_id=agent_id, batch_id=batch_id
        )
        if scope == "expired":
            # 过期 batch 是正常时序（旧 listener 还会拿着上一轮的 batch 轮询）：
            # 幂等返回「本轮没有任何指令」。这里**不能**报 finished=True——listener
            # 拿 finished 做「重投幂等跳过」，报了就会把刚认领的新一轮直接跳过；
            # 也不能建会话（会给外来的 / 已轮换的 batch 留空壳）。
            logger.debug(
                "turn.cancel 轮询忽略过期 batch：batch_id=%s agent_id=%s", batch_id, agent_id
            )
            return {"batch_id": batch_id, "cancelled": False, "finished": False}
        conversation = await self.conversations.get_or_create_conversation(agent_id=agent_id)
        finished = await self.conversations.has_terminal_event(
            conversation_id=conversation.id, batch_id=batch_id
        )
        cancelled = False
        if not finished:
            cancelled = await self.conversations.has_event_kind(
                conversation_id=conversation.id,
                batch_id=batch_id,
                kind=ConversationEventKind.CANCEL,
            )
        return {"batch_id": batch_id, "cancelled": cancelled, "finished": finished}


async def _batch_scope(
    conversations: ConversationRepositoryPort, *, agent_id: UUID, batch_id: str
) -> BatchScope:
    """batch 归属判定，只对「在别的 agent 名下」抛 409。

    三类分开处理（2026-12-02）：
    - `owned`：本 agent 的 batch，正常继续；
    - `foreign`：batch 在别的 agent 名下 → 409 `turn.batch_mismatch`，且不写事件。
      前端切会话时曾把上一个 agent 的 batch 带过来，以当前 agent 身份取消：
      事件写进了当前 agent 的会话，把另一个 agent 的回合标成 cancel
      （2026-11-24 的 `agent_conversation_events` id 946）。这条必须留；
    - `expired`：库里一条凭据都没有。旧 listener 轮换后还会拿着上一轮的 batch
      发回执/轮询，平台规则唤醒的 `turn-run-{run_id}` 在写出第一条事件前也属于
      这一类——都是正常时序，不是越权，调用方幂等忽略即可。

    原来的 bool 判定把后两类混成一个 409，于是正常时序也在报域错误。
    """
    scope = await conversations.batch_scope(agent_id=agent_id, batch_id=batch_id)
    if scope == "foreign":
        raise Conflict(
            "batch 不属于该 agent",
            code="turn.batch_mismatch",
            detail={"batch_id": batch_id, "agent_id": agent_id},
        )
    return scope


class GetCliSession:
    """读该 agent 在某个 CLI 上的会话号（listener 每轮开跑前问一次）。"""

    def __init__(self, conversations: ConversationRepositoryPort) -> None:
        self.conversations = conversations

    async def execute(self, *, agent_id: UUID, cli: str) -> dict:
        session_id = await self.conversations.get_cli_session(agent_id=agent_id, cli=cli)
        # 服务端关了 ACP 复用：listener 视为没有记录（下一轮 session/new）。
        # 记录本身保留，重开开关还能接上——与 `ARENA_ACP_REUSE` 的本地口径一致。
        if (
            session_id
            and cli.startswith(ACP_KEY_PREFIX)
            and not await self.conversations.get_acp_reuse_enabled(agent_id=agent_id)
        ):
            session_id = ""
        return {"cli": cli, "session_id": session_id}


class SetCliSession:
    """记录/清除 CLI 会话号（续用失败时传空串降级回全量 prompt）。

    ACP 记录（`acp:<cli>`）同时追加到 `acp:<cli>:history`，供 `/resume` 列出；
    `batch_id` 只用于把历史条目对回用户首条消息，缺了也不影响写入。
    """

    def __init__(self, conversations: ConversationRepositoryPort) -> None:
        self.conversations = conversations

    async def execute(
        self,
        *,
        agent_id: UUID,
        cli: str,
        session_id: str,
        batch_id: str = "",
        expected: str | None = None,
    ) -> dict:
        if expected is None:
            await self.conversations.set_cli_session(
                agent_id=agent_id, cli=cli, session_id=session_id
            )
        else:
            # 轮换轮的写回必须带 CAS：listener 读记录、跑完一轮、再写回之间，
            # agent 可能又登记了新的轮换请求。无条件覆盖会把 `ra/rr` 丢掉，
            # 让那次请求永远不执行。
            written = await self.conversations.compare_and_set_cli_session(
                agent_id=agent_id,
                cli=cli,
                expected=expected,
                session_id=session_id,
            )
            if not written:
                return {
                    "cli": cli,
                    "session_id": session_id,
                    "applied": False,
                    "reason": "记录已被并发更新，未覆盖",
                }
        if (
            session_id
            and cli.startswith(ACP_KEY_PREFIX)
            and not cli.endswith(":history")
        ):
            # cli 这里带 `acp:` 前缀（listener 写的是记录键），历史键按裸 cli 拼。
            # `acp:<cli>:history` 本身也是 `acp:` 开头，但值是历史列表不是记录，
            # 不能再套一层（否则会凭空多写一个 `acp:<cli>:history:history` 空键）。
            key = history_key(cli[len(ACP_KEY_PREFIX) :])
            history = await self.conversations.get_cli_session(
                agent_id=agent_id, cli=key
            )
            await self.conversations.set_cli_session(
                agent_id=agent_id,
                cli=key,
                session_id=upsert_history(
                    history, session_id, batch_id=batch_id, limit=HISTORY_LIMIT
                ),
            )
        return {"cli": cli, "session_id": session_id, "applied": True}


def _interruption_marks(done_payload: dict) -> dict:
    """超时中断标记：单聊物化与群聊回灌共用同一份，别让两条落库路径漂。

    值只取 `True`（缺键 = 正常收尾），前端按 `meta.partial` 标「部分完成」。
    """
    marks: dict = {}
    if done_payload.get("partial"):
        marks["partial"] = True
    if done_payload.get("timed_out"):
        marks["timed_out"] = True
    if done_payload.get("stopped"):
        # listener 被要求停止（SIGTERM / Ctrl+C / 控制台关闭）时的 partial：
        # 和超时同属「部分完成」，但原因不同，排查时不能混成一种
        marks["stopped"] = True
    return marks


def _collect_blocks(events) -> list[dict]:
    """把一个 batch 的 block 事件汇总成 `meta.blocks`。

    - 只认最后一次 `reset` 之后的事件：续用会话失败重跑时，前半截卡片不算数；
    - `thinking` 只保留最后一份快照（listener 发的是累计全文）；
    - `trade` / `quote` 按 `tool_use_id` 去重（缺 id 时退化为业务键）。
    """
    reset_sequence = -1
    for event in events:
        if _kind(event) == ConversationEventKind.RESET.value:
            reset_sequence = event.sequence

    thinking = ""
    cards: list[dict] = []
    seen: set[str] = set()

    def add_card(block: dict) -> None:
        btype = block.get("type")
        if btype not in ("trade", "quote"):
            return
        key = str(block.get("tool_use_id") or "")
        if not key:
            key = ":".join(
                str(block.get(field) or "")
                for field in ("type", "order_id", "code", "as_of")
            )
        if key in seen:
            return
        seen.add(key)
        cards.append(block)

    for event in events:
        if event.sequence <= reset_sequence:
            continue
        kind = _kind(event)
        # ACP 传输把卡片挂在 tool_result.blocks 上（CLI 传输走 block 事件），两条都收
        if kind == ConversationEventKind.TOOL_RESULT.value:
            for item in event.payload.get("blocks") or []:
                if isinstance(item, dict):
                    add_card(item)
            continue
        if kind != ConversationEventKind.BLOCK.value:
            continue
        block = event.payload.get("block")
        if not isinstance(block, dict):
            continue
        if block.get("type") == "thinking":
            value = str(block.get("text") or "")
            if value:
                thinking = value[:MAX_THINKING_CHARS]
            continue
        add_card(block)

    out: list[dict] = []
    if thinking:
        out.append({"type": "thinking", "text": thinking})
    out.extend(cards[:MAX_BLOCKS])
    return out


def reply_summaries(events) -> tuple[str | None, list[dict]]:
    """从本批事件提炼 `agent.reply` 的两个摘要字段（设计 §4.1）。

    - `thinking_summary`：最后一次 `reset` 之后最后一份思考快照，首尾保留约 500 字；
    - `tool_summary`：按工具名合并 `[{name,status,count}]`，状态取最后一帧。

    只发摘要不发全文：思考与工具流水可能很长，外部通道要的是「这轮做了什么」。
    """
    reset_sequence = -1
    for event in events:
        if _kind(event) == ConversationEventKind.RESET.value:
            reset_sequence = event.sequence

    thinking = ""
    calls: dict[str, dict] = {}
    for event in events:
        if event.sequence <= reset_sequence:
            continue
        kind = _kind(event)
        payload = getattr(event, "payload", None) or {}
        if kind == ConversationEventKind.BLOCK.value:
            block = payload.get("block")
            if isinstance(block, dict) and block.get("type") == "thinking":
                value = str(block.get("text") or "")
                if value:
                    thinking = value
            continue
        if kind not in (_TOOL_CALL, _TOOL_RESULT):
            continue
        # ACP 用 call_id、旧的 CLI 传输用 tool_use_id，两条都认
        call_id = str(payload.get("call_id") or payload.get("tool_use_id") or "")
        if not call_id:
            continue
        entry = calls.setdefault(
            call_id,
            {
                "name": str(payload.get("name") or payload.get("tool") or "tool"),
                "status": "",
            },
        )
        status = str(payload.get("status") or "")
        if status:
            entry["status"] = status

    merged: dict[str, dict] = {}
    for entry in calls.values():
        row = merged.setdefault(
            entry["name"], {"name": entry["name"], "status": entry["status"], "count": 0}
        )
        row["count"] += 1
        if entry["status"]:
            row["status"] = entry["status"]

    return _clip_middle(thinking, REPLY_THINKING_CHARS), list(
        merged.values()
    )[:REPLY_TOOL_SUMMARY_LIMIT]


def _clip_middle(text: str, limit: int) -> str | None:
    """首尾各留一半，中间用 `…` 表示省略；空串/纯空白返回 `None`。"""
    value = (text or "").strip()
    if not value:
        return None
    if len(value) <= limit:
        return value
    half = max(limit // 2, 1)
    return f"{value[:half]}…{value[-half:]}"


def _reply_mentions(room_message: dict | None) -> list[str]:
    """群聊回复的 @ 名单（UUID 字符串）；单聊回复没有 mention。"""
    if not room_message:
        return []
    return [str(item) for item in room_message.get("mentions") or []]


def _kind(event) -> str:
    return _kind_of(event.kind)


def _kind_of(kind: ConversationEventKind | str) -> str:
    """`ConversationEventKind` 与字符串都认（事件可能刚从 HTTP 体解析出来）。"""
    return getattr(kind, "value", str(kind))


def batch_tool_names(events: Sequence[object]) -> list[str]:
    """整轮已落库事件里的工具调用名：只取最后一次 `reset` 之后的事件。

    一轮可能分多次 POST 落库（先 `tool_call`，再 `done`）；只看最后一次请求会丢掉
    先前的工具调用。`reset` 是续用会话失败重跑时对前半截的作废（同 `_collect_blocks`
    口径），reset 之前的工具不算本轮。
    """
    reset_sequence = max(
        (
            int(getattr(event, "sequence", 0) or 0)
            for event in events
            if _kind(event) == ConversationEventKind.RESET.value
        ),
        default=-1,
    )
    relevant = [
        event
        for event in events
        if int(getattr(event, "sequence", 0) or 0) > reset_sequence
    ]
    return turn_tool_names(
        (
            getattr(event, "kind", ""),
            getattr(event, "payload", None) or {},
            str(getattr(event, "source_event_id", "") or ""),
        )
        for event in relevant
    )


def _call_id_of(payload: dict) -> str:
    for field in ("call_id", "tool_call_id", "tool_use_id"):
        value = str(payload.get(field) or "").strip()
        if value:
            return value
    return ""


def _run_id_of(source_event_id: str) -> str:
    """从 `{run_id}:tool_call:{native_id}` 取回 run_id（兜底结果要落在同一命名空间）。"""
    prefix, separator, _rest = source_event_id.partition(":tool_call:")
    return prefix if separator else ""


def _unfinished_tool_calls(timeline: list[tuple[int, str, dict, str]]) -> list[tuple[str, str]]:
    """返回 `(call_id, run_id)`：最后一次 reset 之后建了卡、却没有配对终态的调用。"""
    reset_sequence = max(
        (sequence for sequence, kind, _payload, _source in timeline if kind == _RESET),
        default=-1,
    )
    calls: dict[str, str] = {}
    finished: set[str] = set()
    for sequence, kind, payload, source in sorted(timeline, key=lambda item: item[0]):
        if sequence <= reset_sequence:
            continue
        call_id = _call_id_of(payload)
        if not call_id:
            continue
        if kind == _TOOL_CALL:
            calls.setdefault(call_id, _run_id_of(source))
        elif kind == _TOOL_RESULT:
            finished.add(call_id)
    return [(call_id, run_id) for call_id, run_id in calls.items() if call_id not in finished]


def _missing_tool_result(call_id: str) -> dict:
    return {
        "call_id": call_id,
        "status": "error",
        # 语义是「没见过结果」，不是「调用失败」：`unreported` 让前端能把两种画开
        "unreported": True,
        "content": MISSING_TOOL_RESULT_TEXT,
        "truncated": False,
        "bytes": len(MISSING_TOOL_RESULT_TEXT.encode("utf-8")),
    }


def _event_payload(event) -> dict:
    return {
        "sequence": event.sequence,
        "kind": event.kind.value,
        "payload": event.payload,
        "source_event_id": event.source_event_id,
        "created_at": to_beijing_iso(event.created_at) if event.created_at else None,
    }