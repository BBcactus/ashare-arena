"""飞书出站（S3）：卡片拼装、dispatcher 认领/退避/死信、token 缓存与降级。

全部走假适配器，不连真实飞书、不连数据库。
"""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest

from app.notification.application.channels import PlanChannelDeliveries
from app.notification.application.outbound import DeliveryResult, DispatchDeliveries
from app.notification.domain.channels import FEISHU_CHANNEL, ChannelBinding
from app.notification.domain.delivery import (
    CARD_CONTENT_CHARS,
    RETRY_DELAYS_SECONDS,
    build_reply_card,
    card_fallback_text,
    effective_reply_mode,
    outbound_gate,
    reply_card,
    retry_delay_seconds,
)
from app.notification.infrastructure.feishu_outbound import (
    FeishuApiError,
    FeishuClient,
    FeishuReplySender,
)
from app.shared.events.domain.catalog import AGENT_REPLY_TYPE
from app.shared.events.domain.models import DeliveryItem, EventRecord, NewDelivery

NOW = datetime(2026, 12, 4, 10, 0, tzinfo=UTC)


# --------------------------------------------------------------------------- 域函数


def test_reply_mode_falls_back_to_mirror_for_unknown_value() -> None:
    binding = ChannelBinding(
        id=1,
        owner_user_id=uuid4(),
        channel=FEISHU_CHANNEL,
        external_type="chat",
        external_id="oc_1",
        target_kind="agent",
        target_id=uuid4(),
        reply_mode="bogus",
    )
    assert effective_reply_mode(binding) == "mirror"


def test_outbound_gate_off_and_disabled_and_mention_only() -> None:
    base = {
        "id": 1,
        "owner_user_id": uuid4(),
        "channel": FEISHU_CHANNEL,
        "external_type": "chat",
        "external_id": "oc_1",
        "target_kind": "agent",
        "target_id": uuid4(),
    }
    assert outbound_gate(ChannelBinding(**{**base, "enabled": False})) == "binding_disabled"
    assert outbound_gate(ChannelBinding(**{**base, "reply_mode": "off"})) == "binding_off"
    mention = ChannelBinding(**{**base, "reply_mode": "mention_only"})
    assert outbound_gate(mention) == "mention_only"
    assert outbound_gate(mention, mentions=[{"user_id": "u1"}]) is None
    assert outbound_gate(ChannelBinding(**base)) is None


def test_retry_delay_follows_configured_ladder_and_clamps() -> None:
    assert [retry_delay_seconds(n) for n in (1, 2, 3, 4, 5, 6)] == [
        5,
        30,
        120,
        600,
        1800,
        1800,
    ]
    assert RETRY_DELAYS_SECONDS[-1] == 1800


def test_reply_card_truncates_thinking_and_tool_items() -> None:
    card = reply_card(
        {
            "content": "最终回复",
            "thinking_summary": "想" * 1000,
            "tool_summary": [{"name": f"tool{i}", "status": "ok"} for i in range(30)],
            "mentions": [{"user_id": "u1"}],
            "agent_name": "阿蟹",
        },
        title="群 · 阿蟹",
    )
    assert card["content"] == "最终回复"
    assert card["title"] == "群 · 阿蟹"
    assert len(card["thinking_summary"]) == 501  # 500 + 省略号
    assert len(card["tool_summary"]) == 20
    assert card["mentions"] == [{"user_id": "u1"}]


def test_build_reply_card_has_collapsed_panels_and_fallback_text() -> None:
    card = build_reply_card(
        {
            "title": "群 · 阿蟹",
            "content": "结论：不动",
            "thinking_summary": "先看量能",
            "tool_summary": [{"name": "quote", "status": "ok", "count": 3}],
        }
    )
    assert card["schema"] == "2.0"
    body = card["body"]["elements"]
    # 第一段是最终回复，后面两个折叠面板（默认收起）
    assert body[0]["content"] == "结论：不动"
    panels = [el for el in body if el["tag"] == "collapsible_panel"]
    assert len(panels) == 2
    assert all(panel["expanded"] is False for panel in panels)
    assert "思考过程" in panels[0]["header"]["title"]["content"]
    assert "工具调用" in panels[1]["header"]["title"]["content"]
    text = card_fallback_text(card)
    assert "结论：不动" in text
    # 降级只发最终回复，不把折叠面板内容铺成正文
    assert "先看量能" not in text


def test_build_reply_card_truncates_long_content() -> None:
    card = build_reply_card({"content": "长" * (CARD_CONTENT_CHARS + 100)})
    content = card["body"]["elements"][0]["content"]
    assert content.startswith("长" * CARD_CONTENT_CHARS)
    assert "完整内容见控制台" in content
    assert len(content) < CARD_CONTENT_CHARS + 100


# --------------------------------------------------------------------- planner 分支


class _FakeChannelRepo:
    def __init__(self, binding: ChannelBinding | None) -> None:
        self._binding = binding
        self.calls: list[tuple[str, str, UUID]] = []

    async def outbound_binding(
        self, *, channel: str, target_kind: str, target_id: UUID
    ) -> ChannelBinding | None:
        self.calls.append((channel, target_kind, target_id))
        return self._binding


class _FakeStore:
    def __init__(self, *, session: Any = None) -> None:
        self.session = session
        self.deliveries: list[NewDelivery] = []

    async def add_deliveries(self, items: list[NewDelivery]) -> list[int]:
        self.deliveries.extend(items)
        return list(range(1, len(items) + 1))


class _FakeNotificationRepo:
    def __init__(self, session: Any = None) -> None:
        self.session = session

    async def agent_contact(self, agent_id: UUID) -> UUID | None:
        return None

    async def agent_id_for_account(self, account_id: UUID) -> UUID | None:
        return None

    async def active_user_ids(self) -> list[UUID]:
        return []


def _binding(**overrides: Any) -> ChannelBinding:
    base: dict[str, Any] = {
        "id": 1,
        "owner_user_id": uuid4(),
        "channel": FEISHU_CHANNEL,
        "external_type": "chat",
        "external_id": "oc_chat_1",
        "target_kind": "agent",
        "target_id": UUID("00000000-0000-0000-0000-000000000001"),
    }
    base.update(overrides)
    return ChannelBinding(**base)


def _reply_event(*, mentions: list[dict[str, Any]] | None = None) -> EventRecord:
    return EventRecord(
        id=1,
        type=AGENT_REPLY_TYPE,
        severity=2,
        subject_type="agent",
        subject_id="00000000-0000-0000-0000-000000000001",
        payload={
            "agent_id": "00000000-0000-0000-0000-000000000001",
            "agent_name": "阿蟹",
            "message_id": "m-1",
            "content": "结论：不动",
            "content_format": "markdown",
            "mentions": mentions or [],
            "thinking_summary": "先看量能",
            "tool_summary": [{"name": "quote", "status": "ok"}],
        },
        dedupe_key=uuid4().hex,
        origin="agent:test",
        trace_id="t-1",
        as_of=NOW,
        created_at=NOW,
    )


async def _plan(binding: ChannelBinding | None, event: EventRecord) -> _FakeStore:
    channel_repo = _FakeChannelRepo(binding)
    planner = PlanChannelDeliveries(
        repo_factory=_FakeNotificationRepo,
        channel_repo_factory=lambda _session: channel_repo,
    )
    store = _FakeStore(session=object())
    await planner.execute(store, event)
    return store


async def test_planner_writes_feishu_row_with_card_payload() -> None:
    store = await _plan(_binding(), _reply_event())
    feishu = [d for d in store.deliveries if d.consumer_kind == FEISHU_CHANNEL]
    assert len(feishu) == 1
    row = feishu[0]
    assert row.consumer_id == "oc_chat_1"
    assert row.status == "delivered"
    assert row.mode == "targeted"
    assert row.payload["receive_id_type"] == "chat_id"
    assert row.payload["format"] == "card"
    assert row.payload["card"]["content"] == "结论：不动"
    assert row.payload["card"]["title"] == "阿蟹 的回复"


async def test_planner_mention_only_skips_without_mentions() -> None:
    store = await _plan(_binding(reply_mode="mention_only"), _reply_event())
    row = next(d for d in store.deliveries if d.consumer_kind == FEISHU_CHANNEL)
    assert row.status == "skipped"
    assert row.gate == "mention_only"


async def test_planner_off_skips_and_no_binding_writes_nothing() -> None:
    off = await _plan(_binding(reply_mode="off"), _reply_event())
    row = next(d for d in off.deliveries if d.consumer_kind == FEISHU_CHANNEL)
    assert (row.status, row.gate) == ("skipped", "binding_off")

    none = await _plan(None, _reply_event())
    assert [d for d in none.deliveries if d.consumer_kind == FEISHU_CHANNEL] == []


async def test_planner_binding_query_failure_keeps_internal_rows() -> None:
    class _BoomRepo:
        async def outbound_binding(self, **_: Any) -> ChannelBinding | None:
            raise RuntimeError("table missing")

    planner = PlanChannelDeliveries(
        repo_factory=_FakeNotificationRepo,
        channel_repo_factory=lambda _session: _BoomRepo(),
    )
    store = _FakeStore(session=object())
    await planner.execute(store, _reply_event())
    assert [d for d in store.deliveries if d.consumer_kind == FEISHU_CHANNEL] == []


# -------------------------------------------------------------------- dispatcher


class _ClaimStore:
    def __init__(self, items: list[DeliveryItem]) -> None:
        self.items = items
        self.finished: list[dict[str, Any]] = []
        self.claim_kwargs: dict[str, Any] = {}

    async def claim_deliveries(self, **kwargs: Any) -> list[DeliveryItem]:
        self.claim_kwargs = kwargs
        return list(self.items)

    async def finish_delivery(self, delivery_id: int, **kwargs: Any) -> bool:
        self.finished.append({"id": delivery_id, **kwargs})
        return True


def _item(*, attempts: int = 1, max_attempts: int = 5) -> DeliveryItem:
    return DeliveryItem(
        id=11,
        event_id=7,
        consumer_kind=FEISHU_CHANNEL,
        consumer_id="oc_chat_1",
        mode="targeted",
        payload={"receive_id_type": "chat_id", "card": {"content": "结论：不动"}},
        attempts=attempts,
        max_attempts=max_attempts,
    )


def _dispatcher(store: _ClaimStore, handler: Any, **kwargs: Any) -> DispatchDeliveries:
    @asynccontextmanager
    async def _factory() -> Any:
        yield store

    return DispatchDeliveries(
        handlers={FEISHU_CHANNEL: handler},
        store_factory=_factory,
        clock=lambda: NOW,
        **kwargs,
    )


async def test_dispatcher_claims_due_feishu_rows_and_acks_success() -> None:
    store = _ClaimStore([_item()])

    async def _handler(item: DeliveryItem) -> DeliveryResult:
        return DeliveryResult.success("om_1")

    report = await _dispatcher(store, _handler).execute()
    assert tuple(store.claim_kwargs["kinds"]) == (FEISHU_CHANNEL,)
    assert store.claim_kwargs["now"] == NOW
    assert (report.claimed, report.acked, report.retried, report.expired) == (1, 1, 0, 0)
    finished = store.finished[0]
    assert finished["status"] == "acked"
    assert finished["external_ref"] == "om_1"


async def test_dispatcher_retries_with_backoff_then_expires() -> None:
    retry_store = _ClaimStore([_item(attempts=1, max_attempts=5)])

    async def _fail(_item: DeliveryItem) -> DeliveryResult:
        return DeliveryResult.failure("boom")

    report = await _dispatcher(retry_store, _fail).execute()
    finished = retry_store.finished[0]
    assert finished["status"] == "failed"
    assert finished["outcome"] is None
    assert finished["next_attempt_at"] == NOW.replace(second=5)
    assert report.retried == 1 and report.expired == 0

    dead_store = _ClaimStore([_item(attempts=5, max_attempts=5)])
    report = await _dispatcher(dead_store, _fail).execute()
    finished = dead_store.finished[0]
    assert finished["status"] == "failed"
    assert finished["outcome"] == "expired"
    assert finished["next_attempt_at"] is None
    assert report.expired == 1


async def test_dispatcher_turns_handler_exception_into_failure() -> None:
    store = _ClaimStore([_item(attempts=5, max_attempts=5)])

    async def _boom(_item: DeliveryItem) -> DeliveryResult:
        raise RuntimeError("network down")

    report = await _dispatcher(store, _boom).execute()
    assert report.expired == 1
    assert "network down" in (store.finished[0]["last_error"] or "")


async def test_dispatcher_skips_rows_without_handler_and_missing_lease() -> None:
    store = _ClaimStore([_item()])

    @asynccontextmanager
    async def _factory() -> Any:
        yield store

    async def _other(_item: DeliveryItem) -> DeliveryResult:  # 只为让 handlers 非空
        return DeliveryResult.success()

    report = await DispatchDeliveries(
        handlers={"webhook": _other}, store_factory=_factory, clock=lambda: NOW
    ).execute()
    assert report.retried == 1
    assert store.finished[0]["next_attempt_at"] == NOW.replace(second=5)
    assert "未注册" in (store.finished[0]["last_error"] or "")

    class _NoLeaseStore(_ClaimStore):
        async def finish_delivery(self, delivery_id: int, **kwargs: Any) -> bool:
            return False

    lost = _NoLeaseStore([_item()])

    async def _ok(_item: DeliveryItem) -> DeliveryResult:
        return DeliveryResult.success("om_1")

    report = await _dispatcher(lost, _ok).execute()
    assert report.lease_lost == 1
    assert report.acked == 0


# ---------------------------------------------------------------- Feishu 客户端


def _client(handler: Any) -> FeishuClient:
    return FeishuClient(
        app_id="cli_a",
        app_secret="secret",
        base_url="https://open.feishu.cn",
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        clock=lambda: NOW,
    )


def _json(payload: dict[str, Any], status: int = 200) -> httpx.Response:
    return httpx.Response(status, content=json.dumps(payload).encode())


async def test_token_is_cached_across_sends() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        if request.url.path.endswith("tenant_access_token/internal"):
            return _json({"code": 0, "tenant_access_token": "t-1", "expire": 7200})
        assert request.headers["Authorization"] == "Bearer t-1"
        return _json({"code": 0, "data": {"message_id": f"om_{len(seen)}"}})

    client = _client(handler)
    first = await client.send_card(
        receive_id="oc_1", receive_id_type="chat_id", card={"x": 1}
    )
    second = await client.send_text(receive_id="oc_1", receive_id_type="chat_id", text="hi")
    assert first == "om_2" and second == "om_3"
    assert seen.count("/open-apis/auth/v3/tenant_access_token/internal") == 1


async def test_api_error_classifies_card_rejection() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("tenant_access_token/internal"):
            return _json({"code": 0, "tenant_access_token": "t", "expire": 7200})
        return _json({"code": 230001, "msg": "invalid card"}, status=400)

    client = _client(handler)
    with pytest.raises(FeishuApiError) as excinfo:
        await client.send_card(receive_id="oc_1", receive_id_type="chat_id", card={})
    assert excinfo.value.is_card_rejection


async def test_sender_degrades_to_text_when_card_rejected() -> None:
    sent: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("tenant_access_token/internal"):
            return _json({"code": 0, "tenant_access_token": "t", "expire": 7200})
        body = json.loads(request.content)
        sent.append(body["msg_type"])
        if body["msg_type"] == "interactive":
            return _json({"code": 230001, "msg": "bad card"}, status=400)
        return _json({"code": 0, "data": {"message_id": "om_text"}})

    sender = FeishuReplySender(client=_client(handler), clock=lambda: NOW)
    result = await sender(_item())
    assert result.ok and result.degraded
    assert result.external_ref == "om_text"
    assert sent == ["interactive", "text"]


async def test_sender_does_not_degrade_on_auth_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("tenant_access_token/internal"):
            return _json({"code": 0, "tenant_access_token": "t", "expire": 7200})
        return _json({"code": 99991663, "msg": "token invalid"}, status=401)

    sender = FeishuReplySender(client=_client(handler), clock=lambda: NOW)
    result = await sender(_item())
    assert not result.ok
    assert "99991663" in (result.error or "")


# ------------------------------------------------------------- 通知文本分支（S4）


def _notification_item(*, payload: dict[str, Any] | None = None) -> DeliveryItem:
    return DeliveryItem(
        id=21,
        event_id=9,
        consumer_kind=FEISHU_CHANNEL,
        consumer_id="ou_owner",
        mode="targeted",
        payload=payload
        if payload is not None
        else {
            "receive_id_type": "open_id",
            "title": "止损提醒",
            "body": "600000 触及止损",
        },
        attempts=1,
        max_attempts=5,
    )


async def test_sender_sends_notification_as_text_message() -> None:
    """通知走 `text` 消息（不是卡片），收件人是绑定的 open_id。"""
    sent: list[tuple[str, dict[str, Any]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("tenant_access_token/internal"):
            return _json({"code": 0, "tenant_access_token": "t", "expire": 7200})
        sent.append((str(request.url), json.loads(request.content)))
        return _json({"code": 0, "data": {"message_id": "om_notice"}})

    sender = FeishuReplySender(client=_client(handler), clock=lambda: NOW)
    result = await sender(_notification_item())

    assert result.ok and not result.degraded
    assert result.external_ref == "om_notice"
    url, body = sent[0]
    assert body["msg_type"] == "text"
    assert body["receive_id"] == "ou_owner"
    assert json.loads(body["content"])["text"] == "止损提醒\n\n600000 触及止损"
    assert "receive_id_type=open_id" in url


async def test_sender_notification_failure_is_retryable() -> None:
    """通知文本发送失败回 failure（不带降级），退避重试交给 dispatcher。"""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("tenant_access_token/internal"):
            return _json({"code": 0, "tenant_access_token": "t", "expire": 7200})
        return _json({"code": 99991400, "msg": "rate limit"}, status=429)

    sender = FeishuReplySender(client=_client(handler), clock=lambda: NOW)
    result = await sender(_notification_item())

    assert not result.ok
    assert not result.degraded
    assert "99991400" in (result.error or "")


async def test_sender_rejects_payload_without_card_or_notification_text() -> None:
    """既不是回复卡片、也没有 title/body：不往飞书发空消息，直接失败。"""

    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("未知载荷不应发起 HTTP 请求")

    sender = FeishuReplySender(client=_client(handler), clock=lambda: NOW)
    result = await sender(_notification_item(payload={"receive_id_type": "open_id"}))

    assert not result.ok
    assert "通知文本" in (result.error or "")
