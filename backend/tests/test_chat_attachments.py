"""单聊附件（`SendDirective` 侧）：两步式校验、占位正文、幂等重发。"""
from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace

import pytest

from app.agent.application.attachments import AttachmentStore
from app.agent.application.chat import ATTACHMENT_PLACEHOLDER, SendDirective
from app.agent.domain.models import ChatAttachment, ChatMessage, ChatRole
from app.shared.kernel.errors import InvalidArgument
from tests.identity_fixtures import agent_uuid

NOW = datetime(2026, 11, 23, 10, 0, 0)


class FakeRepo:
    def __init__(self) -> None:
        self.messages: list[ChatMessage] = []
        self.attachments: dict[int, list[ChatAttachment]] = {}
        self._next_message = 1
        self._next_attachment = 1

    async def ensure_chat_message(
        self,
        *,
        agent_id: int,
        role: ChatRole | str,
        content: str,
        batch_id: str | None = None,
        client_message_id: str | None = None,
        trace_id: str | None = None,
        meta: dict | None = None,
    ) -> tuple[ChatMessage, bool]:
        for message in self.messages:
            if client_message_id is not None and message.client_message_id == client_message_id:
                return message, False
        message = ChatMessage(
            id=self._next_message,
            agent_id=agent_id,
            role=ChatRole(str(role)),
            content=content,
            trace_id=trace_id,
            batch_id=batch_id,
            client_message_id=client_message_id,
            meta=meta or {},
            created_at=NOW,
        )
        self._next_message += 1
        self.messages.append(message)
        return message, True

    async def add_chat_attachments(
        self, *, message_id: int, items: list[dict]
    ) -> list[ChatAttachment]:
        created = []
        for item in items:
            created.append(
                ChatAttachment(
                    id=self._next_attachment,
                    message_id=message_id,
                    kind=item["kind"],
                    name=item["name"],
                    size_bytes=item["size_bytes"],
                    mime=item["mime"],
                    storage_key=item["storage_key"],
                    created_at=NOW,
                )
            )
            self._next_attachment += 1
        self.attachments.setdefault(message_id, []).extend(created)
        return created

    async def chat_attachments(self, *, message_ids: list[int]) -> dict[int, list[ChatAttachment]]:
        return {mid: self.attachments[mid] for mid in message_ids if mid in self.attachments}


class FakeEvents:
    def __init__(self) -> None:
        self.events = []

    async def execute(self, event):
        self.events.append(event)
        receipt = SimpleNamespace(
            event=SimpleNamespace(id=len(self.events)),
            woken_agents=[event.subject_id],
        )
        return receipt


def _upload(tmp_path, *, scope: str = f"chat_{agent_uuid(7)}", name: str = "图.png") -> dict:
    return AttachmentStore(root=tmp_path).save(
        scope=scope, filename=name, mime="image/png", data=b"png"
    )


@pytest.mark.asyncio
async def test_attachment_only_message_gets_placeholder_and_brief(tmp_path) -> None:
    repo, events = FakeRepo(), FakeEvents()
    item = _upload(tmp_path)
    fact = await SendDirective(repo, events, AttachmentStore(root=tmp_path)).execute(
        agent_id=agent_uuid(7), content="", client_message_id="c-1", attachments=[item]
    )
    assert fact["deduped"] is False
    assert fact["message"]["content"] == ATTACHMENT_PLACEHOLDER
    assert len(fact["message"]["attachments"]) == 1
    assert fact["message"]["attachments"][0]["url"].startswith("/api/v1/chat/attachments/")
    payload = events.events[0].payload
    assert payload["attachments"][0]["name"] == "图.png"
    assert payload["attachments"][0]["kind"] == "image"


@pytest.mark.asyncio
async def test_resend_keeps_attachments_and_does_not_rewake(tmp_path) -> None:
    repo, events = FakeRepo(), FakeEvents()
    use = SendDirective(repo, events, AttachmentStore(root=tmp_path))
    first = await use.execute(
        agent_id=agent_uuid(7), content="看这张图", client_message_id="c-2", attachments=[_upload(tmp_path)]
    )
    second = await use.execute(
        agent_id=agent_uuid(7), content="看这张图", client_message_id="c-2", attachments=[_upload(tmp_path)]
    )
    assert second["deduped"] is True
    assert second["event_id"] is None
    assert second["woken_agents"] == []
    assert len(events.events) == 1
    assert second["message"]["id"] == first["message"]["id"]
    assert len(second["message"]["attachments"]) == 1  # 附件跟着已有消息走，不重复挂


@pytest.mark.asyncio
async def test_attachment_scope_must_match_agent(tmp_path) -> None:
    repo, events = FakeRepo(), FakeEvents()
    foreign = _upload(tmp_path, scope=f"chat_{agent_uuid(9)}")
    with pytest.raises(InvalidArgument):
        await SendDirective(repo, events, AttachmentStore(root=tmp_path)).execute(
            agent_id=agent_uuid(7), content="x", attachments=[foreign]
        )
    assert repo.messages == []  # 校验失败不留半条消息
    assert events.events == []


@pytest.mark.asyncio
async def test_missing_file_rejected_before_persisting(tmp_path) -> None:
    repo, events = FakeRepo(), FakeEvents()
    ghost = {"storage_key": f"chat_{agent_uuid(7)}/{'0' * 32}.png", "name": "x.png", "size_bytes": 3, "mime": "image/png"}
    with pytest.raises(InvalidArgument):
        await SendDirective(repo, events, AttachmentStore(root=tmp_path)).execute(
            agent_id=agent_uuid(7), content="", attachments=[ghost]
        )
    assert repo.messages == []


@pytest.mark.asyncio
async def test_empty_message_without_attachment_is_rejected(tmp_path) -> None:
    with pytest.raises(InvalidArgument):
        await SendDirective(FakeRepo(), FakeEvents(), AttachmentStore(root=tmp_path)).execute(
            agent_id=agent_uuid(7), content="   "
        )
