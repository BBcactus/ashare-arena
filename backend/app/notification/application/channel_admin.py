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
from app.notification.domain.channels import (
    CHANNEL_PROVIDERS,
    FEISHU_CHANNEL,
    ChannelBinding,
    ChannelIdentity,
    ProviderSpec,
    provider_spec,
)
from app.notification.infrastructure.channel_repository import SqlChannelRepository
from app.shared.kernel.pagination import attach_pagination, clamp

__all__ = [
    "ChannelStatus",
    "ListChannelApps",
    "ListChannelBindings",
    "ListChannelIdentities",
]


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
