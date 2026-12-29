"""渠道配置面的只读用例（设计 §9 S1）。

四个端点各一个用例，全部**只读**：

- `ListChannelApps`：provider 状态 + 掩码凭据 + 回调 URL（env 分支）；
- `ListChannelBindings` / `ListChannelIdentities`：两张表的只读分页列表；
- `ChannelStatus`：环境是否齐全、dispatcher 是否挂载、最近投递时间。

写接口是 S2/S3（凭据入库、绑定增删改），此文件不出现任何 `commit` / `add`。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.notification.application.channel_apps import describe_app, resolve
from app.notification.application.channel_bindings import mask_external_id
from app.notification.domain.channels import (
    CHANNEL_PROVIDERS,
    FEISHU_CHANNEL,
    ChannelBinding,
    ChannelIdentity,
    ProviderSpec,
    provider_spec,
)
from app.notification.domain.delivery_ledger import (
    DELIVERY_CONSUMER_KINDS,
    DELIVERY_STATUSES,
    ChannelDelivery,
)
from app.notification.infrastructure.channel_repository import SqlChannelRepository
from app.shared.kernel.errors import Conflict, InvalidArgument, NotFound
from app.shared.kernel.pagination import attach_pagination, clamp
from app.shared.kernel.time import now_utc

__all__ = [
    "ChannelStatus",
    "ListChannelApps",
    "ListChannelBindings",
    "ListChannelIdentities",
    "ListDeliveries",
    "RetryDelivery",
]


def _consumer_kind_filter(consumer_kind: str | None) -> str | None:
    """投递列表按 `provider`（= `consumer_kind`）过滤；未知值 422 而非返回空页。"""
    if consumer_kind is None or consumer_kind == "":
        return None
    if consumer_kind not in DELIVERY_CONSUMER_KINDS:
        raise InvalidArgument(
            f"未知投递消费者: {consumer_kind}",
            code="channel.unknown_consumer",
            detail={"consumer_kind": consumer_kind},
        )
    return consumer_kind


def _status_filter(status: str | None) -> str | None:
    """状态过滤只接受状态机里出现过的值；拼错就是 422，不静默返回空页。"""
    if status is None or status == "":
        return None
    if status not in DELIVERY_STATUSES:
        raise InvalidArgument(
            f"未知投递状态: {status}",
            code="channel.unknown_delivery_status",
            detail={"status": status},
        )
    return status


def _provider_filter(provider: str | None) -> str | None:
    """provider 与 `channel` 同值域；未知值在这里就 422，不把垃圾条件带进 SQL。"""
    if provider is None:
        return None
    return provider_spec(provider).provider


def _binding_item(binding: ChannelBinding) -> dict[str, Any]:
    return {
        "id": binding.id,
        "provider": binding.channel,
        "owner_user_id": str(binding.owner_user_id),
        "owner_username": binding.owner_username,
        "external_type": binding.external_type,
        "external_id": binding.external_id,
        "external_name": binding.external_name,
        "target_kind": binding.target_kind,
        "target_id": binding.target_id,
        "direction": binding.direction,
        "reply_mode": binding.reply_mode,
        "notify": binding.notify,
        "enabled": binding.enabled,
        "created_at": binding.created_at,
        "updated_at": binding.updated_at,
    }


def _identity_item(identity: ChannelIdentity) -> dict[str, Any]:
    return {
        "id": identity.id,
        "provider": identity.channel,
        "external_user_id": identity.external_user_id,
        "external_name": identity.display_name,
        "user_id": str(identity.user_id),
        "username": identity.username,
        "trusted": identity.trusted,
        "source": identity.source,
        "created_at": identity.created_at,
    }


@dataclass(frozen=True, slots=True)
class ListChannelApps:
    """provider 应用状态；凭据只出掩码与「字段是否已配」。"""

    session: AsyncSession | None
    callback_base: str
    callback_base_is_internal: bool
    config: Settings | None = None

    async def execute(self) -> dict[str, Any]:
        items = []
        for provider in CHANNEL_PROVIDERS:
            spec: ProviderSpec = provider_spec(provider)
            app = await resolve(self.session, provider, config=self.config)
            items.append(
                describe_app(
                    app,
                    callback_url=f"{self.callback_base}{spec.callback_path}",
                    callback_url_is_internal=self.callback_base_is_internal,
                )
            )
        return {
            "items": items,
            "count": len(items),
            "callback_base": self.callback_base,
            "callback_base_is_internal": self.callback_base_is_internal,
        }


@dataclass(frozen=True, slots=True)
class ListChannelBindings:
    session: AsyncSession
    provider: str | None = None
    target_kind: str | None = None
    target_id: str | None = None
    owner_user_id: UUID | None = None
    enabled: bool | None = None
    page: int = 1
    page_size: int = 50

    async def execute(self) -> dict[str, Any]:
        page, page_size = clamp(self.page, self.page_size)
        channel = _provider_filter(self.provider)
        repo = SqlChannelRepository(self.session)
        items = await repo.list_bindings(
            channel=channel,
            target_kind=self.target_kind,
            target_id=self.target_id,
            owner_user_id=self.owner_user_id,
            enabled=self.enabled,
            limit=page_size,
            offset=(page - 1) * page_size,
        )
        total = await repo.count_bindings(
            channel=channel,
            target_kind=self.target_kind,
            target_id=self.target_id,
            owner_user_id=self.owner_user_id,
            enabled=self.enabled,
        )
        fact: dict[str, Any] = {"items": [_binding_item(item) for item in items]}
        return attach_pagination(fact, key="items", page=page, page_size=page_size, total=total)


@dataclass(frozen=True, slots=True)
class ListChannelIdentities:
    session: AsyncSession
    provider: str | None = None
    user_id: UUID | None = None
    trusted: bool | None = None
    page: int = 1
    page_size: int = 50

    async def execute(self) -> dict[str, Any]:
        page, page_size = clamp(self.page, self.page_size)
        channel = _provider_filter(self.provider)
        repo = SqlChannelRepository(self.session)
        items = await repo.list_identities(
            channel=channel,
            user_id=self.user_id,
            trusted=self.trusted,
            limit=page_size,
            offset=(page - 1) * page_size,
        )
        total = await repo.count_identities(
            channel=channel, user_id=self.user_id, trusted=self.trusted
        )
        fact: dict[str, Any] = {"items": [_identity_item(item) for item in items]}
        return attach_pagination(fact, key="items", page=page, page_size=page_size, total=total)


def _delivery_item(delivery: ChannelDelivery) -> dict[str, Any]:
    """投递行对外快照。

    `consumer_id` 是外部会话标识（飞书 `open_id` / `chat_id`），与绑定 / 身份
    列表同一套掩码（前 4 后 4）；平台内部消费者（`user` / `room` /
    `notification`）的 id 不是秘密，原样返回。`payload` 不回——它含卡片正文，
    管理面要的是「投给谁、什么状态、为什么没到」，不是消息内容。
    """
    consumer_id = delivery.consumer_id
    if delivery.consumer_kind == FEISHU_CHANNEL:
        consumer_id = mask_external_id(consumer_id)
    return {
        "id": delivery.id,
        "event_id": delivery.event_id,
        "event_type": delivery.event_type,
        "subject_type": delivery.subject_type,
        "subject_id": delivery.subject_id,
        "provider": delivery.consumer_kind,
        "consumer_kind": delivery.consumer_kind,
        "consumer_id": consumer_id,
        "mode": delivery.mode,
        "status": delivery.status,
        "gate": delivery.gate,
        "outcome": delivery.outcome,
        "attempts": delivery.attempts,
        "max_attempts": delivery.max_attempts,
        "next_attempt_at": delivery.next_attempt_at,
        "external_ref": delivery.external_ref,
        "last_error": delivery.last_error,
        "delivered_at": delivery.delivered_at,
        "claimed_at": delivery.claimed_at,
        "consumed_at": delivery.consumed_at,
        "acked_at": delivery.acked_at,
        "created_at": delivery.created_at,
        "updated_at": delivery.updated_at,
        "retryable": delivery.retryable,
    }


@dataclass(frozen=True, slots=True)
class ListDeliveries:
    """投递账本只读分页列表（设计 §6.1 投递 tab）。

    过滤 `provider`（= `consumer_kind`）/ `status` / `event_id`，按创建时间倒序。
    这是**按行**的账本视图；按事件聚合的视图在事件中心
    （`GET /admin/events/{event_id}/delivery`），两者不重复。
    """

    session: AsyncSession
    provider: str | None = None
    status: str | None = None
    event_id: int | None = None
    page: int = 1
    page_size: int = 50

    async def execute(self) -> dict[str, Any]:
        page, page_size = clamp(self.page, self.page_size)
        channel = _consumer_kind_filter(self.provider)
        delivery_status = _status_filter(self.status)
        repo = SqlChannelRepository(self.session)
        items = await repo.list_deliveries(
            channel=channel,
            status=delivery_status,
            event_id=self.event_id,
            limit=page_size,
            offset=(page - 1) * page_size,
        )
        total = await repo.count_deliveries(
            channel=channel, status=delivery_status, event_id=self.event_id
        )
        fact: dict[str, Any] = {"items": [_delivery_item(item) for item in items]}
        return attach_pagination(fact, key="items", page=page, page_size=page_size, total=total)


@dataclass(frozen=True, slots=True)
class RetryDelivery:
    """把失败 / 跳过的投递行放回待投队列，由下一轮 dispatcher 重发。

    只重置账本行状态，**不直接发送**：安全校验（绑定是否仍启用、凭据是否齐）
    与发送协议都还走 dispatcher 既有链路，所以重投不会绕过出站闸门。
    已成功（`acked` / `consumed` / `claimed` / `delivered`）的行重投 409，
    避免把已经送达的消息重复推送。
    """

    session: AsyncSession

    async def execute(self, delivery_id: int) -> tuple[ChannelDelivery, ChannelDelivery]:
        """返回 (重投前, 重投后)，审计要记下「从哪个状态放回来的」。"""
        repo = SqlChannelRepository(self.session)
        delivery = await repo.get_delivery(delivery_id)
        if delivery is None:
            raise NotFound(
                "投递记录不存在",
                code="delivery_not_found",
                detail={"delivery_id": delivery_id},
            )
        if not delivery.retryable:
            raise Conflict(
                "该投递已成功或仍在进行中，不能重投",
                code="delivery_not_retryable",
                detail={"delivery_id": delivery_id, "status": delivery.status},
            )
        reset = await repo.reset_delivery_for_retry(delivery_id, now=now_utc())
        if not reset:
            # 查与改之间被 dispatcher 认领走了：按「不可重投」处理，不吞并发。
            raise Conflict(
                "投递状态已变化，不能重投",
                code="delivery_not_retryable",
                detail={"delivery_id": delivery_id},
            )
        after = await repo.get_delivery(delivery_id)
        assert after is not None
        return delivery, after


@dataclass(frozen=True, slots=True)
class ChannelStatus:
    """渠道健康聚合：**只报事实，缺的显式进 gap**。

    - `dispatch.mounted` 与 `main.py` 的 delivery-dispatch 条件同口径：
      `resolve()` 解析出的飞书应用 `configured`（database 优先、env 兜底）。
    - `last_inbound_at` 目前没有独立账本（入站只落审计与消息表），S1 返回 None
      并在 `gap` 里说明；S5 的投递/审计面板再补。
    """

    session: AsyncSession
    callback_base: str
    callback_base_is_internal: bool
    dispatch_interval_seconds: float
    dispatch_batch_size: int
    config: Settings | None = None

    async def execute(self) -> dict[str, Any]:
        repo = SqlChannelRepository(self.session)
        apps = []
        last_delivery: datetime | None = None
        feishu_configured = False
        for provider in CHANNEL_PROVIDERS:
            spec = provider_spec(provider)
            app = await resolve(self.session, provider, config=self.config)
            delivered_at = await repo.last_delivery_at(channel=provider)
            if provider == FEISHU_CHANNEL:
                last_delivery = delivered_at
                feishu_configured = app.configured
            apps.append(
                describe_app(
                    app,
                    callback_url=f"{self.callback_base}{spec.callback_path}",
                    callback_url_is_internal=self.callback_base_is_internal,
                )
            )
        return {
            "providers": apps,
            "dispatch": {
                # 与 main.py 同口径：resolver 解析出 configured 才挂 delivery-dispatch
                "consumer": "feishu",
                "mounted": feishu_configured,
                "interval_seconds": self.dispatch_interval_seconds,
                "batch_size": self.dispatch_batch_size,
            },
            "counts": {
                "bindings": await repo.count_bindings(),
                "identities": await repo.count_identities(),
            },
            "last_inbound_at": None,
            "last_delivery_at": last_delivery,
            "gap": (
                "last_inbound_at 暂无独立账本（入站事件落在审计与消息表），此处恒为 null；"
                "S5 投递面板接入后再给。"
            ),
            "as_of": datetime.now(UTC),
        }
