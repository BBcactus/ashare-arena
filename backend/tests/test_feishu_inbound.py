"""飞书入站（S2）：验签 / 解密 / 归一化 / 身份与绑定判定 / origin 不变量。

设计见 `docs/design/event-driven-channels-feishu.md` §3.2–§3.4。不连库、不连飞书：
签名与密文都在测试里现造，`ChannelPort` 用内存 Fake。
"""
from __future__ import annotations

import hashlib
import json
import os
from base64 import b64encode
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from app.agent.application.chat import SendDirective
from app.agent.application.rooms import SendRoomMessage
from app.notification.application.feishu_inbound import HandleFeishuInbound
from app.notification.domain.channels import (
    ChannelBinding,
    ChannelIdentity,
    ChannelNotConfigured,
    ChannelSignatureRejected,
    InboundMention,
    InboundMessage,
    InboundRejected,
)
from app.notification.infrastructure.feishu_callback import (
    FeishuAppConfig,
    FeishuCallbackAdapter,
    FeishuChallenge,
    FeishuIgnored,
    decode_callback,
    signature_of,
)
from app.shared.events.domain.models import AccessLevel, access_for_origin
from tests.test_rooms import FakeEvents, FakeRoomRepo
from tests.test_turn_stream import FakeChatRepo, FakeEventPublisher

NOW = datetime(2026, 12, 4, 10, 0, 0, tzinfo=UTC)
VERIFICATION_TOKEN = "vt-test-token"
ENCRYPT_KEY = "ek-test-key"
APP_ID = "cli_test_app"
OWNER_ID = uuid4()
OTHER_OWNER_ID = uuid4()
USER_ID = uuid4()
AGENT_ID = uuid4()
OPEN_ID = "ou_sender"
PEER_OPEN_ID = "ou_peer"

BACKEND = Path(__file__).resolve().parents[1]


# --------------------------------------------------------------------------- 夹具


def _config(**overrides) -> FeishuAppConfig:
    values = {
        "app_id": APP_ID,
        "verification_token": VERIFICATION_TOKEN,
        "encrypt_key": ENCRYPT_KEY,
        "signature_tolerance_seconds": 300,
    }
    values.update(overrides)
    return FeishuAppConfig(**values)  # type: ignore[arg-type]


def _signed_headers(body: bytes, *, key: str = ENCRYPT_KEY, ts: datetime | None = None) -> dict[str, str]:
    timestamp = str(int((ts or NOW).timestamp()))
    nonce = "nonce-1"
    return {
        "X-Lark-Request-Timestamp": timestamp,
        "X-Lark-Request-Nonce": nonce,
        "X-Lark-Signature": signature_of(
            timestamp=timestamp, nonce=nonce, encrypt_key=key, body=body.decode()
        ),
    }


def _encrypt(plain: bytes, *, key: str = ENCRYPT_KEY) -> str:
    derived = hashlib.sha256(key.encode()).digest()
    iv = os.urandom(16)
    pad = 16 - len(plain) % 16
    encryptor = Cipher(algorithms.AES(derived), modes.CBC(iv)).encryptor()
    body = encryptor.update(plain + bytes([pad]) * pad) + encryptor.finalize()
    return b64encode(iv + body).decode()


def _message_payload(
    *,
    text: str = "看下今天的银行",
    chat_type: str = "p2p",
    message_type: str = "text",
    sender_type: str = "user",
    mentions: list[dict] | None = None,
    content: str | None = None,
) -> dict:
    return {
        "schema": "2.0",
        "header": {
            "event_id": "ev_1",
            "event_type": "im.message.receive_v1",
            "create_time": str(int(NOW.timestamp() * 1000)),
            "token": VERIFICATION_TOKEN,
            "app_id": APP_ID,
        },
        "event": {
            "sender": {
                "sender_id": {"open_id": OPEN_ID},
                "sender_type": sender_type,
            },
            "message": {
                "message_id": "om_1",
                "chat_id": "oc_1",
                "chat_type": chat_type,
                "message_type": message_type,
                "content": content if content is not None else json.dumps({"text": text}),
                "mentions": mentions or [],
            },
        },
    }


class FakeChannelRepo:
    """内存版 `ChannelPort`。"""

    def __init__(
        self,
        *,
        bindings: list[ChannelBinding] | None = None,
        identities: list[ChannelIdentity] | None = None,
        agent_owners: dict | None = None,
        room_owners: dict | None = None,
        room_members: dict | None = None,
    ) -> None:
        self.bindings = bindings or []
        self.identities = {item.external_user_id: item for item in identities or []}
        self.agent_owners = agent_owners or {}
        self.room_owners = room_owners or {}
        self.room_members = room_members or {}

    async def bindings_for(self, *, channel: str, external_type: str, external_id: str):
        return [
            b
            for b in self.bindings
            if b.channel == channel
            and b.external_type == external_type
            and b.external_id == external_id
        ]

    async def identity_for(self, *, channel: str, external_user_id: str):
        return self.identities.get(external_user_id)

    async def identities_for(self, *, channel: str, external_user_ids):
        return {
            eid: self.identities[eid]
            for eid in external_user_ids
            if eid in self.identities
        }

    async def agent_owner(self, agent_id):
        return self.agent_owners.get(agent_id)

    async def room_owner(self, room_id):
        return self.room_owners.get(room_id)

    async def room_agent_ids(self, room_id):
        return list(self.room_members.get(room_id, []))

    async def agents_owned_in_room(self, *, room_id, user_ids):
        owners = set(user_ids)
        return [
            agent_id
            for agent_id in self.room_members.get(room_id, [])
            if self.agent_owners.get(agent_id) in owners
        ]


def _directive_repo(**kwargs) -> FakeChannelRepo:
    return FakeChannelRepo(
        bindings=[
            ChannelBinding(
                id=1,
                owner_user_id=OWNER_ID,
                channel="feishu",
                external_type="chat",
                external_id="oc_1",
                target_kind="agent",
                target_id=str(AGENT_ID),
            )
        ],
        identities=[
            ChannelIdentity(external_user_id=OPEN_ID, user_id=USER_ID, trusted=True)
        ],
        agent_owners={AGENT_ID: OWNER_ID},
        **kwargs,
    )


# --------------------------------------------------------------------------- 验签


def _callback_body(payload: dict) -> bytes:
    return json.dumps(payload).encode()


def _challenge_payload() -> dict:
    """URL 校验体：飞书会在 body 里带 `token`（verification_token）。"""
    return {"type": "url_verification", "challenge": "c-1", "token": VERIFICATION_TOKEN}


def test_plaintext_callback_with_valid_signature_is_accepted() -> None:
    body = _callback_body(_challenge_payload())
    decoded = FeishuCallbackAdapter(_config()).receive(
        raw_body=body, headers=_signed_headers(body), now=NOW
    )
    assert isinstance(decoded, FeishuChallenge)
    assert decoded.challenge == "c-1"


def test_wrong_signature_is_rejected() -> None:
    body = _callback_body(_challenge_payload())
    headers = _signed_headers(body)
    headers["X-Lark-Signature"] = "0" * 64
    with pytest.raises(ChannelSignatureRejected):
        FeishuCallbackAdapter(_config()).receive(raw_body=body, headers=headers, now=NOW)


def test_missing_signature_headers_are_rejected_when_encrypt_key_set() -> None:
    body = _callback_body(_challenge_payload())
    with pytest.raises(ChannelSignatureRejected):
        FeishuCallbackAdapter(_config()).receive(raw_body=body, headers={}, now=NOW)


def test_stale_timestamp_is_rejected() -> None:
    body = _callback_body(_challenge_payload())
    stale = NOW - timedelta(minutes=6)
    headers = _signed_headers(body, ts=stale)
    with pytest.raises(ChannelSignatureRejected):
        FeishuCallbackAdapter(_config()).receive(raw_body=body, headers=headers, now=NOW)


def test_encrypted_payload_is_decrypted_and_verified() -> None:
    payload = _message_payload()
    encrypted = _encrypt(json.dumps(payload).encode())
    body = _callback_body({"encrypt": encrypted})
    decoded = FeishuCallbackAdapter(_config()).receive(
        raw_body=body, headers=_signed_headers(body), now=NOW
    )
    assert isinstance(decoded, InboundMessage)
    assert decoded.external_message_id == "om_1"


def test_encrypted_payload_without_encrypt_key_is_rejected() -> None:
    payload = _message_payload()
    encrypted = _encrypt(json.dumps(payload).encode())
    body = _callback_body({"encrypt": encrypted})
    with pytest.raises(ChannelSignatureRejected):
        FeishuCallbackAdapter(_config(encrypt_key="")).receive(
            raw_body=body, headers={}, now=NOW
        )


def test_verification_token_mismatch_is_rejected() -> None:
    payload = {"type": "url_verification", "challenge": "c-1", "token": "other-token"}
    body = _callback_body(payload)
    with pytest.raises(ChannelSignatureRejected):
        FeishuCallbackAdapter(_config()).receive(
            raw_body=body, headers=_signed_headers(body), now=NOW
        )


def test_unconfigured_app_refuses_everything() -> None:
    body = _callback_body(_challenge_payload())
    with pytest.raises(ChannelNotConfigured):
        FeishuCallbackAdapter(FeishuAppConfig()).receive(
            raw_body=body, headers=_signed_headers(body), now=NOW
        )


# --------------------------------------------------------------------------- 归一化


def test_bot_sender_is_ignored() -> None:
    decoded = decode_callback(_message_payload(sender_type="app"))
    assert isinstance(decoded, FeishuIgnored)
    assert decoded.reason == "bot_message"


def test_non_text_message_is_ignored() -> None:
    decoded = decode_callback(_message_payload(message_type="image"))
    assert isinstance(decoded, FeishuIgnored)
    assert decoded.reason == "attachment_unsupported"


def test_mentions_are_rewritten_and_structured() -> None:
    payload = _message_payload(
        chat_type="group",
        text="@_user_1 @_user_2 看下银行",
        mentions=[
            {"key": "@_user_1", "name": "阿戊", "id": {"open_id": PEER_OPEN_ID}},
            {"key": "@_user_2", "name": "小北", "id": {"open_id": "ou_peer_2"}},
        ],
    )
    decoded = decode_callback(payload)
    assert isinstance(decoded, InboundMessage)
    assert decoded.text == "@阿戊 @小北 看下银行"
    assert [m.name for m in decoded.mentions] == ["阿戊", "小北"]
    assert decoded.chat_type == "group"
    assert decoded.is_all_mention is False


def test_all_mention_is_flagged() -> None:
    payload = _message_payload(
        chat_type="group",
        text="@_all 集合",
        mentions=[{"key": "@_all", "name": "所有人", "id": {}}],
    )
    decoded = decode_callback(payload)
    assert isinstance(decoded, InboundMessage)
    assert decoded.is_all_mention is True
    assert decoded.text == "@all 集合"


# --------------------------------------------------------------------------- 身份 / 绑定判定


def _message(**overrides) -> InboundMessage:
    values = {
        "channel": "feishu",
        "external_message_id": "om_1",
        "chat_id": "oc_1",
        "chat_type": "p2p",
        "sender_external_id": OPEN_ID,
        "sender_type": "user",
        "message_type": "text",
        "text": "看下银行",
    }
    values.update(overrides)
    return InboundMessage(**values)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_p2p_message_maps_to_directive_with_feishu_origin() -> None:
    plan = await HandleFeishuInbound(_directive_repo()).execute(_message())
    assert plan.action == "directive"
    assert plan.agent_id == AGENT_ID
    assert plan.client_message_id == "feishu:om_1"
    assert plan.origin == f"feishu:{OPEN_ID}"
    assert plan.user_id == USER_ID
    assert plan.owner_user_id == OWNER_ID
    assert plan.event_meta["external"]["message_id"] == "om_1"


@pytest.mark.asyncio
async def test_unknown_identity_is_rejected() -> None:
    plan = HandleFeishuInbound(FakeChannelRepo()).execute(_message())
    with pytest.raises(InboundRejected) as excinfo:
        await plan
    assert excinfo.value.http_status == 403
    assert excinfo.value.detail["reason"] == "identity_unknown"


@pytest.mark.asyncio
async def test_untrusted_identity_is_rejected() -> None:
    repo = FakeChannelRepo(
        identities=[
            ChannelIdentity(external_user_id=OPEN_ID, user_id=USER_ID, trusted=False)
        ]
    )
    with pytest.raises(InboundRejected) as excinfo:
        await HandleFeishuInbound(repo).execute(_message())
    assert excinfo.value.detail["reason"] == "identity_untrusted"


@pytest.mark.asyncio
async def test_unbound_chat_is_rejected_not_attributed_to_owner() -> None:
    repo = FakeChannelRepo(
        identities=[
            ChannelIdentity(external_user_id=OPEN_ID, user_id=USER_ID, trusted=True)
        ],
        agent_owners={AGENT_ID: OWNER_ID},
    )
    with pytest.raises(InboundRejected) as excinfo:
        await HandleFeishuInbound(repo).execute(_message())
    assert excinfo.value.detail["reason"] == "chat_unbound"


@pytest.mark.asyncio
async def test_binding_owner_mismatch_is_rejected() -> None:
    repo = FakeChannelRepo(
        bindings=[
            ChannelBinding(
                id=1,
                owner_user_id=OTHER_OWNER_ID,
                channel="feishu",
                external_type="chat",
                external_id="oc_1",
                target_kind="agent",
                target_id=str(AGENT_ID),
            )
        ],
        identities=[
            ChannelIdentity(external_user_id=OPEN_ID, user_id=USER_ID, trusted=True)
        ],
        agent_owners={AGENT_ID: OWNER_ID},
    )
    with pytest.raises(InboundRejected) as excinfo:
        await HandleFeishuInbound(repo).execute(_message())
    assert excinfo.value.detail["reason"] == "owner_mismatch"


@pytest.mark.asyncio
async def test_bot_message_from_use_case_is_ignored() -> None:
    plan = await HandleFeishuInbound(FakeChannelRepo()).execute(
        _message(sender_type="app")
    )
    assert plan.action == "ignore"
    assert plan.reason == "bot_message"


def _room_repo(*, allow_all: bool = False) -> FakeChannelRepo:
    return FakeChannelRepo(
        bindings=[
            ChannelBinding(
                id=2,
                owner_user_id=OWNER_ID,
                channel="feishu",
                external_type="chat",
                external_id="oc_1",
                target_kind="room",
                target_id="7",
                metadata={"allow_all_mention": allow_all},
            )
        ],
        identities=[
            ChannelIdentity(external_user_id=OPEN_ID, user_id=USER_ID, trusted=True),
            # 被 @ 的人就是 agent 的主人（agents_owned_in_room 按 owner 过滤）
            ChannelIdentity(external_user_id=PEER_OPEN_ID, user_id=OWNER_ID, trusted=True),
        ],
        agent_owners={AGENT_ID: OWNER_ID},
        room_owners={7: OWNER_ID},
        room_members={7: [AGENT_ID]},
    )


@pytest.mark.asyncio
async def test_group_mentions_resolve_to_room_agents() -> None:
    repo = _room_repo()
    plan = await HandleFeishuInbound(repo).execute(
        _message(
            chat_type="group",
            text="@阿戊 看下银行",
            mentions=(InboundMention(external_user_id=PEER_OPEN_ID, name="阿戊"),),
        )
    )
    assert plan.action == "room"
    assert plan.room_id == 7
    assert plan.target_agent_ids == (AGENT_ID,)


@pytest.mark.asyncio
async def test_all_mention_does_not_expand_without_flag() -> None:
    plan = await HandleFeishuInbound(_room_repo()).execute(
        _message(chat_type="group", text="@all 集合", is_all_mention=True)
    )
    assert plan.target_agent_ids == ()


@pytest.mark.asyncio
async def test_all_mention_expands_when_binding_allows() -> None:
    plan = await HandleFeishuInbound(_room_repo(allow_all=True)).execute(
        _message(chat_type="group", text="@all 集合", is_all_mention=True)
    )
    assert plan.target_agent_ids == (AGENT_ID,)


@pytest.mark.asyncio
async def test_group_without_mention_keeps_legacy_semantics() -> None:
    plan = await HandleFeishuInbound(_room_repo()).execute(
        _message(chat_type="group", text="随口一说")
    )
    assert plan.target_agent_ids is None


# --------------------------------------------------------------------------- 现有用例接线


@pytest.mark.asyncio
async def test_send_directive_carries_feishu_origin_and_meta() -> None:
    repo = FakeChatRepo()
    events = FakeEventPublisher()
    origin = f"feishu:{OPEN_ID}"
    result = await SendDirective(repo, events).execute(  # type: ignore[arg-type]
        agent_id=1,
        content="看下银行",
        client_message_id="feishu:om_1",
        origin=origin,
        event_meta={"channel": "feishu", "external": {"message_id": "om_1"}},
    )
    assert result["deduped"] is False
    assert repo.chat[0].meta["origin"] == origin
    event = events.published[0]  # type: ignore[attr-defined]
    assert event.origin == origin
    assert event.payload["channel"] == "feishu"
    # 同一条飞书消息重投：同 client_message_id，不产生第二条消息
    again = await SendDirective(repo, events).execute(  # type: ignore[arg-type]
        agent_id=1,
        content="看下银行",
        client_message_id="feishu:om_1",
        origin=origin,
    )
    assert again["deduped"] is True
    assert len(repo.chat) == 1


@pytest.mark.asyncio
async def test_send_room_message_uses_explicit_targets_and_origin() -> None:
    repo = FakeRoomRepo()
    room = await repo.create_room(owner_user_id=OWNER_ID, name="早盘", agent_ids=[1, 2])
    events = FakeEvents()
    origin = f"feishu:{OPEN_ID}"
    fact = await SendRoomMessage(repo, events).execute(
        room_id=room.id,
        owner_user_id=OWNER_ID,
        user_id=USER_ID,
        content="@all 集合",
        client_message_id="feishu:om_2",
        target_agent_ids=[1],
        origin=origin,
        event_meta={"channel": "feishu"},
    )
    assert fact["targets"] == [1]
    assert [e.origin for e in events.events] == [origin]
    assert events.events[0].payload["channel"] == "feishu"


# --------------------------------------------------------------------------- origin 权限边界


def test_feishu_origin_is_full_access() -> None:
    assert access_for_origin(f"feishu:{OPEN_ID}") is AccessLevel.FULL
    assert access_for_origin("feishu") is AccessLevel.HELD


def test_only_channel_modules_construct_feishu_origin() -> None:
    """设计 §3.3 的不变量：`feishu:` 只能由入站链路构造，别的生产者不许伪造。"""
    allowed = {
        "app/notification/api/channel_routes.py",
        "app/notification/application/feishu_inbound.py",
        "app/notification/domain/channels.py",
        "app/notification/infrastructure/feishu_callback.py",
    }
    offenders: list[str] = []
    for path in (BACKEND / "app").rglob("*.py"):
        relative = path.relative_to(BACKEND).as_posix()
        if relative in allowed:
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            code = line.strip()
            if code.startswith("#"):
                continue  # 文档性注释提到了这两个字样，不算构造
            if "feishu_origin(" in code:
                offenders.append(f"{relative} 调用了 feishu_origin()")
            if 'f"feishu:' in code or "f'feishu:" in code:
                offenders.append(f"{relative} 手拼了 feishu: origin")
    assert offenders == []
