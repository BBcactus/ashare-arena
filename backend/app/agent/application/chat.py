"""对话用例（`docs/agent-bridge.md` §四 · `docs/frontend-pages.md` §四）。

前端「对话」栏 = Agent Bridge 的一个 **UI 端点**，与唤醒共用同一套事件中枢：
- 用户发指令 → 落 `chat_message(user)` + 投 `human.directive`（P0、定向）→ agent 被唤醒；
- agent 回复 → 落 `chat_message(agent)`（本地 listener / CLI 回灌）；
- 系统提示（拒单、熔断、超时）→ 落 `chat_message(system)`。

对话只负责「留痕 + 触发」，不在这里做业务判断（判断归 agent）。
"""
from __future__ import annotations

from app.agent.domain.models import MAX_CHAT_CHARS, ChatMessage, ChatRole
from app.agent.domain.ports import AgentRepositoryPort
from app.shared.events.application.publish import PublishEvent
from app.shared.events.domain.models import NewEvent
from app.shared.kernel.errors import InvalidArgument


def batch_id_for(client_message_id: str) -> str:
    """一条用户消息对应一个 turn：客户端 id 决定 batch，重试落在同一 batch。"""
    return f"turn-{client_message_id}"


def _message(message: ChatMessage) -> dict:
    return {
        "id": message.id,
        "role": message.role.value,
        "content": message.content,
        "trace_id": message.trace_id,
        "batch_id": message.batch_id,
        "client_message_id": message.client_message_id,
        "meta": message.meta,
        "created_at": message.created_at.isoformat() if message.created_at else None,
    }


class ListMessages:
    """取最近 N 条对话（按 id 升序返回，`after_id` 用于增量拉取）。"""

    def __init__(self, repo: AgentRepositoryPort) -> None:
        self.repo = repo

    async def execute(
        self, *, agent_id: int, after_id: int | None = None, limit: int = 50
    ) -> list[dict]:
        if limit < 1 or limit > 200:
            raise InvalidArgument("limit 必须在 1..200")
        messages = await self.repo.list_chat_messages(
            agent_id=agent_id, after_id=after_id, limit=limit
        )
        return [_message(m) for m in messages]


class SendDirective:
    """用户指令：落库 + 投 `human.directive` 定向事件（唤醒该 agent，权限 full）。"""

    def __init__(self, repo: AgentRepositoryPort, events: PublishEvent) -> None:
        self.repo = repo
        self.events = events

    async def execute(
        self,
        *,
        agent_id: int,
        content: str,
        trace_id: str | None = None,
        client_message_id: str | None = None,
    ) -> dict:
        text = (content or "").strip()
        if not text:
            raise InvalidArgument("指令不能为空")
        if len(text) > MAX_CHAT_CHARS:
            raise InvalidArgument(f"指令超过 {MAX_CHAT_CHARS} 字")
        if client_message_id is not None and not client_message_id.strip():
            raise InvalidArgument("client_message_id 不能为空字符串")

        batch_id = batch_id_for(client_message_id) if client_message_id else None
        message, created = await self.repo.ensure_chat_message(
            agent_id=agent_id,
            role=ChatRole.USER,
            content=text,
            trace_id=trace_id,
            batch_id=batch_id,
            client_message_id=client_message_id,
            meta={"origin": f"human:{agent_id}"},
        )
        if not created:
            # 同一 client_message_id 重发：不重复投事件、不重复唤醒
            return {
                "message": _message(message),
                "event_id": None,
                "woken_agents": [],
                "batch_id": batch_id,
                "deduped": True,
            }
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
                },
                dedupe_key=f"directive:{message.id}",
                origin=f"human:{agent_id}",
                trace_id=trace_id,
            )
        )
        return {
            "message": _message(message),
            "event_id": receipt.event.id,
            "woken_agents": receipt.woken_agents,
            "batch_id": batch_id,
            "deduped": False,
        }


class AppendAgentReply:
    """agent 侧回灌一条消息（listener 完成一轮后调用；也可用于系统提示）。"""

    def __init__(self, repo: AgentRepositoryPort) -> None:
        self.repo = repo

    async def execute(
        self,
        *,
        agent_id: int,
        content: str,
        role: ChatRole = ChatRole.AGENT,
        trace_id: str | None = None,
        meta: dict | None = None,
    ) -> dict:
        text = (content or "").strip()
        if not text:
            raise InvalidArgument("消息内容不能为空")
        if len(text) > MAX_CHAT_CHARS:
            raise InvalidArgument(f"消息超过 {MAX_CHAT_CHARS} 字")
        message = await self.repo.create_chat_message(
            agent_id=agent_id, role=role, content=text, trace_id=trace_id, meta=meta
        )
        return _message(message)
