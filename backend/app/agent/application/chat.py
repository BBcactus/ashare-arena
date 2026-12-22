"""对话用例（`docs/agent-bridge.md` §四 · `docs/frontend-pages.md` §四）。

前端「对话」栏 = Agent Bridge 的一个 **UI 端点**，与唤醒共用同一套事件中枢：
- 用户发指令 → 落 `chat_message(user)` + 投 `human.directive`（P0、定向）→ agent 被唤醒；
- agent 回复 → 落 `chat_message(agent)`（本地 listener / CLI 回灌）；
- 系统提示（拒单、熔断、超时）→ 落 `chat_message(system)`。

对话只负责「留痕 + 触发」，不在这里做业务判断（判断归 agent）。
"""
from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from uuid import UUID

from app.agent.application.attachments import (
    AttachmentStore,
    chat_scope,
    lock_upload_keys,
    validate_uploads,
)
from app.agent.application.content_guard import ensure_plain_text
from app.agent.domain.models import (
    RECALL_WINDOW_SECONDS,
    ChatMessage,
    ChatRole,
    ConversationEventKind,
    RecallActor,
    direct_message_recallable,
)
from app.agent.domain.ports import AgentRepositoryPort, ConversationRepositoryPort
from app.shared.events.application.publish import PublishEvent
from app.shared.events.domain.models import NewEvent
from app.shared.kernel.errors import DomainError, InvalidArgument, NotFound
from app.shared.kernel.time import to_beijing_iso


class ChatRecallExpired(DomainError):
    """超过撤回窗口（`docs/chat-ui.md` §4.4）：2 分钟外的消息不能撤。"""

    code = "chat.recall_expired"
    http_status = 400


def batch_id_for(client_message_id: str) -> str:
    """一条用户消息对应一个 turn：客户端 id 决定 batch，重试落在同一 batch。"""
    return f"turn-{client_message_id}"


def checked_origin(origin: str) -> str:
    """规整事件 origin：去空白、非空、不含空白或控制字符。

    origin 直接决定 `access_for_origin` 的权限档（FULL / HELD），所以不允许夹带
    任意文本；具体**构造哪个前缀**由 api 层负责（`feishu:` 的唯一构造点是
    `notification/application/feishu_inbound.py`），这里只做通用格式兜底。
    """
    value = (origin or "").strip()
    if not value:
        raise InvalidArgument("origin 不能为空")
    if any(character.isspace() or ord(character) < 0x20 for character in value):
        raise InvalidArgument("origin 不能包含空白或控制字符")
    return value


def _message(message: ChatMessage) -> dict:
    return {
        "id": message.id,
        "role": message.role.value,
        "content": message.content,
        "trace_id": message.trace_id,
        "batch_id": message.batch_id,
        "client_message_id": message.client_message_id,
        "meta": message.meta,
        "attachments": [item.to_payload() for item in message.attachments],
        "created_at": to_beijing_iso(message.created_at) if message.created_at else None,
        # 撤回只打标记：正文照旧返回（审计），前端按这个字段渲染「已撤回」占位
        "recalled_at": to_beijing_iso(message.recalled_at) if message.recalled_at else None,
    }


ATTACHMENT_PLACEHOLDER = "[附件]"

#: 发消息回执的文案（前端渲染成状态行，不是正文）
ACK_PENDING = "已投递，等待 agent 认领"


def _attachment_brief(items) -> list[dict]:
    """给事件 payload 用的附件摘要：listener 会把它整段打进 prompt，agent 才知道用户传了什么。"""
    return [
        {"name": item.name, "kind": item.kind, "size_bytes": item.size_bytes, "mime": item.mime}
        for item in items
    ]


#: 对话历史单页上限：读侧是展示用的游标分页，和 rooms 消息一致，不放 200（那是全量拉场景）
CHAT_MESSAGES_MAX_LIMIT = 50
CHAT_MESSAGES_DEFAULT_LIMIT = 30


class ListMessages:
    """取一页对话（按 id 升序返回）。

    三个入口同一个用例：无游标=最新一页；`after_id`=增量（轮询）；`before_id`=向上翻历史
    （item 223，前端滚到顶时每次 30 条）。信封与 `GET /rooms/{id}/messages` 对齐：
    `{items, count, has_more}`，`has_more` 指「这个方向还有更早的」。
    """

    def __init__(self, repo: AgentRepositoryPort) -> None:
        self.repo = repo

    async def execute(
        self,
        *,
        agent_id: UUID,
        after_id: int | None = None,
        before_id: int | None = None,
        limit: int = CHAT_MESSAGES_DEFAULT_LIMIT,
    ) -> dict:
        if after_id is not None and before_id is not None:
            raise InvalidArgument("after_id 与 before_id 不能同时传")
        if limit < 1 or limit > CHAT_MESSAGES_MAX_LIMIT:
            raise InvalidArgument(f"limit 必须在 1..{CHAT_MESSAGES_MAX_LIMIT}")
        messages = await self.repo.list_chat_messages(
            agent_id=agent_id, after_id=after_id, before_id=before_id, limit=limit + 1
        )
        has_more = len(messages) > limit
        if has_more:
            # 多取一条只为判断「还有没有」，返回的这一页永远是最靠近游标的 limit 条
            messages = messages[1:] if before_id is not None else messages[-limit:]
        items = [_message(m) for m in messages]
        return {"items": items, "count": len(items), "has_more": has_more}


class GetActiveTurn:
    """该 agent 当前正在跑的一轮（没有就 `batch_id=null`）。

    前端用它决定「要不要订阅 turn 事件流」：规则唤醒没有用户消息，派生不出 batch，
    但这一轮同样有思考 / 工具调用事件。**只有 `run_record.state=running` 才返回**——
    跑完立刻回 null，已结束的历史轮次不重放（否则每次进页面都要拉一遍旧流）。
    只看服务端事实，不按消息时间猜「是不是还在跑」。
    """

    def __init__(self, repo: AgentRepositoryPort) -> None:
        self.repo = repo

    async def execute(self, *, agent_id: UUID) -> dict:
        turn = await self.repo.latest_running_turn(agent_id)
        if turn is None:
            return {
                "batch_id": None,
                "session_id": None,
                "origin": None,
                "started_at": None,
                "turn_index": None,
            }
        return {
            "batch_id": turn.batch_id,
            "session_id": turn.session_id,
            "origin": turn.origin,
            "started_at": to_beijing_iso(turn.started_at),
            "turn_index": turn.turn_index,
        }


class ListPendingDirectives:
    """还没被处理的用户指令（listener 合并发送用）。

    owner 离线时照常能发消息：消息落在 `chat_message` 里等唤醒。agent 回来后的**第一轮**
    把这一批合并成一次 prompt（见 `docs/agent-bridge.md` §4），而不是一条消息起一轮
    CLI——不合并的话「离线发 5 条」= 回来跑 5 轮，每轮都要重灌四段上下文。
    """

    def __init__(self, repo: AgentRepositoryPort) -> None:
        self.repo = repo

    async def execute(
        self, *, agent_id: UUID, after_id: int | None = None, limit: int = 50
    ) -> list[dict]:
        if limit < 1 or limit > 200:
            raise InvalidArgument("limit 必须在 1..200")
        messages = await self.repo.list_pending_directives(
            agent_id=agent_id, after_id=after_id, limit=limit
        )
        return [_message(m) for m in messages]


class SendDirective:
    """用户指令：落库 + 投 `human.directive` 定向事件（唤醒该 agent，权限 full）。"""

    def __init__(
        self,
        repo: AgentRepositoryPort,
        events: PublishEvent,
        store: AttachmentStore | None = None,
        conversations: ConversationRepositoryPort | None = None,
    ) -> None:
        self.repo = repo
        self.events = events
        self.store = store or AttachmentStore()
        # 不传就不写回执（旧调用方 / 单测）：回执是「让前端 1 秒内有状态」，不是投递前提
        self.conversations = conversations

    async def execute(
        self,
        *,
        agent_id: UUID,
        content: str,
        trace_id: str | None = None,
        client_message_id: str | None = None,
        attachments: list[dict] | None = None,
        origin: str | None = None,
        event_meta: dict | None = None,
    ) -> dict:
        text = (content or "").strip()
        if not text and not attachments:
            raise InvalidArgument("指令不能为空")
        if client_message_id is not None and not client_message_id.strip():
            raise InvalidArgument("client_message_id 不能为空字符串")
        # 外部通道（飞书入站）由调用方显式给 origin；不传就是控制台的 `human:{agent_id}`
        message_origin = checked_origin(origin or f"human:{agent_id}")
        extra = dict(event_meta or {})
        # 斜杠指令由 `/chat/commands` 解析成会话操作，绝不透传给 CLI：claude 与 codex
        # 的斜杠命令集不同，透传会让同一个入口在两个执行端行为不一致。
        if text.startswith("/"):
            raise InvalidArgument(
                "斜杠指令不走消息通道，请使用 /new 或 /resume",
                code="chat.command_not_message",
            )
        # 正文先过不可见字符检查再落附件：校验失败不留半条消息，也不留孤儿文件
        if text:
            ensure_plain_text(text, field="指令")
        # 先锁附件 key 再校验存在性：与孤儿清理互斥，直到调用方 commit（见 lock_upload_keys）
        await lock_upload_keys(self.repo, attachments)
        # 先校验附件再落消息：校验失败不留半条消息
        files = validate_uploads(
            scope=chat_scope(agent_id), uploads=list(attachments or []), store=self.store
        )
        if not text:
            text = ATTACHMENT_PLACEHOLDER

        batch_id = batch_id_for(client_message_id) if client_message_id else None
        message, created = await self.repo.ensure_chat_message(
            agent_id=agent_id,
            role=ChatRole.USER,
            content=text,
            trace_id=trace_id,
            batch_id=batch_id,
            client_message_id=client_message_id,
            meta={"origin": message_origin, **extra},
        )
        if not created:
            # 同一 client_message_id 重发：不重复投事件、不重复唤醒（附件跟着已有消息走）
            existing = await self.repo.chat_attachments(message_ids=[message.id])
            return {
                "message": _message(replace(message, attachments=existing.get(message.id, []))),
                "event_id": None,
                "woken_agents": [],
                "batch_id": batch_id,
                "deduped": True,
            }
        if files:
            stored = await self.repo.add_chat_attachments(message_id=message.id, items=files)
            message = replace(message, attachments=stored)
        receipt = await self.events.execute(
            NewEvent(
                type="human.directive",
                subject_type="agent",
                subject_id=str(agent_id),
                payload={
                    "target_agent_id": agent_id,
                    "message_id": message.id,
                    "content": text,
                    "batch_id": batch_id,
                    "client_message_id": client_message_id,
                    "attachments": _attachment_brief(message.attachments),
                    **extra,
                },
                dedupe_key=f"directive:{message.id}",
                origin=message_origin,
                trace_id=trace_id,
            )
        )
        await self._ack(agent_id=agent_id, batch_id=batch_id)
        return {
            "message": _message(message),
            "event_id": receipt.event.id,
            "woken_agents": receipt.woken_agents,
            "batch_id": batch_id,
            "deduped": False,
        }

    async def _ack(self, *, agent_id: UUID, batch_id: str | None) -> None:
        """发消息即回执：往本轮 batch 写一条 `progress`。

        「发出去」到「listener 认领」之间服务端原本一条事件都没有，前端只能本地计时，
        看起来像卡住。这条 progress 让状态条立刻有内容；listener 认领时会发 `reset`，
        状态自然切到「开始跑」。没有 batch（老入口不发 client_message_id）就跳过。
        """
        if not batch_id or self.conversations is None:
            return
        conversation = await self.conversations.get_or_create_conversation(
            agent_id=agent_id
        )
        # source_event_id 固定 → 同一 client_message_id 重发不会堆出多条回执
        await self.conversations.append_events(
            conversation_id=conversation.id,
            batch_id=batch_id,
            events=[
                (
                    ConversationEventKind.PROGRESS,
                    {"message": ACK_PENDING},
                    f"{batch_id}:ack",
                )
            ],
        )


class AppendAgentReply:
    """agent 侧回灌一条消息（listener 完成一轮后调用；也可用于系统提示）。"""

    def __init__(self, repo: AgentRepositoryPort) -> None:
        self.repo = repo

    async def execute(
        self,
        *,
        agent_id: UUID,
        content: str,
        role: ChatRole = ChatRole.AGENT,
        trace_id: str | None = None,
        meta: dict | None = None,
    ) -> dict:
        text = (content or "").strip()
        if not text:
            raise InvalidArgument("消息内容不能为空")
        ensure_plain_text(text)
        message = await self.repo.create_chat_message(
            agent_id=agent_id, role=role, content=text, trace_id=trace_id, meta=meta
        )
        return _message(message)


class ListDmInbox:
    """DM 会话摘要 + 未读数：每个 agent 最后一条消息与「我还没读的条数」。

    未读口径与群聊一致：**该 agent 发来的**（`role='agent'`）且 `id > 已读游标`；
    没有游标记录时游标视为 0，即历史消息全部算未读。
    """

    def __init__(self, repo: AgentRepositoryPort) -> None:
        self.repo = repo

    async def execute(self, *, principal_id: UUID, agent_ids: list[UUID]) -> dict:
        latest = await self.repo.latest_chat_messages(agent_ids=agent_ids)
        unread = await self.repo.unread_dm_counts(
            principal_id=principal_id, agent_ids=agent_ids
        )
        items = [
            {
                "agent_id": agent_id,
                "last_message": (
                    {
                        "id": message.id,
                        "role": message.role.value,
                        "content": (message.content or "")[:200],
                        "created_at": (
                            to_beijing_iso(message.created_at)
                            if message.created_at
                            else None
                        ),
                        # 摘要也是读侧：撤回后列表不显示正文（与群聊 last_message.recalled 同口径）
                        "recalled": message.recalled_at is not None,
                    }
                    if (message := latest.get(agent_id)) is not None
                    else None
                ),
                "unread": unread.get(agent_id, 0),
            }
            for agent_id in agent_ids
        ]
        return {
            "items": items,
            "count": len(items),
            "total_unread": sum(item["unread"] for item in items),
        }


class MarkDmRead:
    """DM 已读：推进某个 agent 的私聊游标（只前进不后退，重复调用幂等）。"""

    def __init__(self, repo: AgentRepositoryPort) -> None:
        self.repo = repo

    async def execute(
        self,
        *,
        principal_id: UUID,
        agent_id: UUID,
        last_read_id: int,
        allowed_agent_ids: set[UUID],
    ) -> dict:
        # 只能推进自己名下 agent 的游标：别人的 agent 一律 404（防枚举）
        if agent_id not in allowed_agent_ids:
            raise NotFound("Agent 不存在", code="agent.not_found")
        cursor = await self.repo.set_dm_read_cursor(
            principal_id=principal_id, agent_id=agent_id, last_read_id=last_read_id
        )
        return {"agent_id": agent_id, "last_read_id": cursor, "unread": 0}


class RecallDirectMessage:
    """撤回单聊消息（`docs/chat-ui.md` §4.4）：自己发的 / 自己名下 agent 发的，2 分钟内可撤。

    - 正文**保留**做审计，只打 `recalled_at / recalled_by / recalled_reason`，读侧渲染占位；
    - 同一事务里先取消未派发的 chat_queue 项（软取消），再标记消息撤回；加了锁的顺序
      与 EditChatQueueItem.execute() 一致，避免并发编辑撞死锁；
    - 已撤回的重复调用**幂等**（返回首次的 `recalled_at`，不覆盖首个操作者）；
    - 窗口固定 2 分钟（`RECALL_WINDOW_SECONDS`），超窗口 400 `chat.recall_expired`。
    """

    def __init__(self, repo: AgentRepositoryPort, digests=None) -> None:
        self.repo = repo
        # 可选：摘要仓储。撤回后要重写已生成的摘要，不能只在生成时过滤。
        self.digests = digests

    async def execute(
        self,
        *,
        message_id: int,
        actor: RecallActor,
        now: datetime | None = None,
    ) -> dict:
        message = await self.repo.get_chat_message(message_id=message_id)
        # 越权与不存在同一个答案（404）：不让人拿 id 探别人会话里有哪些消息
        if message is None or not direct_message_recallable(message, actor):
            raise NotFound("消息不存在", code="chat.message_not_found")
        if message.recalled_at is not None:
            # 幂等重撤：仍尝试取消新出现的未派发队列项（例如重试/重投后又排了一次）。
            cancelled = await self.repo.cancel_undispatched_chat_queue_items(
                message_id=message_id, at=now or datetime.now(UTC)
            )
            return {
                "message_id": message_id,
                "recalled_at": to_beijing_iso(message.recalled_at),
                "cancelled_queue_item_ids": cancelled,
            }
        moment = now or datetime.now(UTC)
        if message.created_at is not None:
            age = (moment - message.created_at).total_seconds()
            if age > RECALL_WINDOW_SECONDS:
                raise ChatRecallExpired(f"超过 {RECALL_WINDOW_SECONDS} 秒的消息不能撤回")
        # 行锁写入顺序必须是「队列行 → 源消息行」：EditChatQueueItem.execute() 在
        # agent 咨询锁之后也是先写队列项、再写源消息，这一相对顺序保持一致。
        # 反过来（先写消息、后取消队列项）会与编辑路径在队列项/源消息两行上
        # 锁序相反，并发撤回+编辑撞 PG 死锁中止。
        # 注意：撤回路径不拿 agent 咨询锁，只约束这两类行的行锁顺序。
        cancelled = await self.repo.cancel_undispatched_chat_queue_items(
            message_id=message_id, at=moment
        )
        await self.repo.recall_chat_message(
            message_id=message_id, at=moment, recalled_by=actor.audit_label
        )
        # 撤回是纠错：还没派发的队列项一并软取消，别让 agent 之后仍收到这条。
        # 已 claimed/sent 的项不动（撤回不能假装打断正在派发的一轮）。
        if self.digests is not None:
            await self.digests.redact_private_message(
                agent_id=message.agent_id, seq=message_id, now=moment
            )
        return {
            "message_id": message_id,
            "recalled_at": to_beijing_iso(moment),
            "cancelled_queue_item_ids": cancelled,
        }
