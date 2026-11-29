"""管理端通知用例：全站检索 / 统计 / 通道状态 / 发送测试消息。

（`docs/admin-console.md` §3.4「通知测试」、`docs/notification.md` §五）

三条边界：

1. **测试消息不伪装成真实事件**：`kind` 只接受 `test`，正文第一句就说清是测试。
   放开成 `risk_alert` 会让收件人以为自己真触发了风控——一条「测试」造成一次误操作，
   比不发更糟。
2. **发给自己靠反查，不硬编 id**：`AdminPrincipal` 没有 `user_account.id`，
   按管理员用户名匹配 `user_account.username`；匹配不到就 422 让调用方显式传收件人，
   不猜「大概第一个用户」。
3. **通道状态说实话**：只有站内信 enabled；邮件 / 短信 / webhook 的 `configured`
   读配置里真实存在的键，没有就是 false，不给后台一个「以为在发邮件」的假象。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from uuid import UUID

from app.core.config import Settings, settings
from app.notification.domain.models import (
    NOTIFICATION_KIND_LABELS,
    SEVERITY_LABELS,
    Channel,
    Notification,
    NotificationKind,
)
from app.notification.domain.ports import AdminNotificationPort
from app.notification.infrastructure.templates import render
from app.shared.events.domain.models import Severity
from app.shared.kernel.errors import Conflict, InvalidArgument
from app.shared.kernel.pagination import clamp, page_meta
from app.shared.kernel.time import now_utc, to_cn

TEST_KIND_INVALID = "notification.test_kind_invalid"
SEVERITY_INVALID = "notification.severity_invalid"
RECIPIENT_UNRESOLVED = "notification.recipient_unresolved"
TEST_WRITE_LOST = "notification.test_write_lost"

# 过滤 / 统计都认这些 kind；`test` 也列进来，管理员能单独筛出自检消息
KNOWN_KINDS: tuple[str, ...] = tuple(kind.value for kind in NotificationKind)
KNOWN_CHANNELS: tuple[str, ...] = tuple(channel.value for channel in Channel)


@dataclass(slots=True)
class ListAdminNotifications:
    """全站通知分页；`page` 越界时按最后一页回数据（与用户侧同一口径）。"""

    repo: AdminNotificationPort

    async def execute(
        self,
        *,
        recipient_user_id: UUID | None = None,
        kind: str | None = None,
        severity: int | None = None,
        read: bool | None = None,
        channel: str | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        page: int = 1,
        page_size: int = 50,
    ) -> dict[str, Any]:
        page, page_size = clamp(page, page_size)
        items, total = await self.repo.list_admin(
            recipient_user_id=recipient_user_id,
            kind=kind,
            severity=severity,
            read=read,
            channel=channel,
            since=since,
            until=until,
            page=page,
            page_size=page_size,
        )
        meta = page_meta(page, page_size, total)
        if meta["page"] != page:
            items, _ = await self.repo.list_admin(
                recipient_user_id=recipient_user_id,
                kind=kind,
                severity=severity,
                read=read,
                channel=channel,
                since=since,
                until=until,
                page=meta["page"],
                page_size=page_size,
            )
        usernames = await self.repo.usernames([item.recipient_user_id for item in items])
        return {
            "items": [
                {
                    **item.to_fact(),
                    # 表格里只显示 id 没法排查问题：`recipient_user_id` 是给排障/关联用的，
                    # `recipient_username` 才是人看的
                    "recipient_user_id": item.recipient_user_id,
                    "recipient_username": usernames.get(item.recipient_user_id),
                }
                for item in items
            ],
            **meta,
        }


@dataclass(slots=True)
class NotificationStats:
    """全站通知计数：total / unread + 按 kind / severity / channel 分组。"""

    repo: AdminNotificationPort

    async def execute(
        self,
        *,
        since: datetime | None = None,
        until: datetime | None = None,
    ) -> dict[str, Any]:
        raw = await self.repo.admin_stats(since=since, until=until)
        return {
            "total": int(raw.get("total", 0)),
            "unread": int(raw.get("unread", 0)),
            "by_kind": _counts(raw.get("by_kind")),
            "by_severity": _counts(raw.get("by_severity")),
            "by_channel": _counts(raw.get("by_channel")),
            # 全部 kind 的中文名（不只是有数据的那些）：前端拿它渲染筛选按钮，
            # 不用在页面里再抄一份 kind 清单
            "kind_labels": {
                kind.value: label for kind, label in NOTIFICATION_KIND_LABELS.items()
            },
        }


def _counts(raw: Any) -> dict[str, int]:
    if not isinstance(raw, dict):
        return {}
    return {str(key): int(value) for key, value in raw.items()}


@dataclass(slots=True)
class SendTestNotification:
    """管理端手动发一条自检消息；`recipient_user_id` 不传 = 发给当前管理员。"""

    repo: AdminNotificationPort

    async def execute(
        self,
        *,
        admin_username: str,
        recipient_user_id: UUID | None = None,
        kind: str = NotificationKind.TEST,
        severity: int = int(Severity.P2),
        now: datetime | None = None,
    ) -> dict[str, Any]:
        if kind != NotificationKind.TEST:
            raise InvalidArgument(
                "测试通知只能是 test 类型；测试消息不能伪装成真实风控 / 赛况",
                code=TEST_KIND_INVALID,
                detail={"kind": kind, "allowed": [NotificationKind.TEST.value]},
            )
        if severity not in SEVERITY_LABELS:
            raise InvalidArgument(
                "severity 只能是 0 / 1 / 2",
                code=SEVERITY_INVALID,
                detail={"severity": severity},
            )

        if recipient_user_id is None:
            recipient_user_id = await self.repo.user_id_for_username(admin_username)
            if recipient_user_id is None:
                raise InvalidArgument(
                    "当前管理员没有同名用户账号，无法默认发给自己；请显式传 recipient_user_id",
                    code=RECIPIENT_UNRESOLVED,
                    detail={"admin_username": admin_username},
                )

        sent_at = to_cn(now or now_utc())
        payload: dict[str, Any] = {
            "event_type": "notification.test",
            "test": True,
            "sent_by": admin_username,
            "sent_at": sent_at.strftime("%Y-%m-%d %H:%M:%S"),
        }
        title, body = render(kind, payload)
        row = await self.repo.add(
            Notification(
                recipient_user_id=recipient_user_id,
                kind=kind,
                severity=severity,
                title=title,
                body=body,
                payload=payload,
                channel=Channel.INBOX,
            )
        )
        if row is None:
            # 没有 dedupe_key 时 SQL 实现不会走到这里；真走到了说明写库被悄悄吞掉，
            # 不能回 200 让管理员以为链路已通
            raise Conflict("测试通知写入失败（被去重丢弃）", code=TEST_WRITE_LOST)
        return {
            "id": row.id,
            "recipient_user_id": row.recipient_user_id,
            "kind": row.kind,
            "severity": int(row.severity),
            "channel": row.channel,
            "title": row.title,
        }


@dataclass(frozen=True, slots=True)
class ChannelSpec:
    """一条投递通道的「现在能不能用」。

    `config_keys` 是 `app/core/config.py` 里**已经存在**的键；一个都没有 → 未配置。
    不为了这个页面新加配置项：写了 `smtp_host: str = ""` 并不能让邮件发出去。
    """

    name: str
    enabled: bool
    description: str
    config_keys: tuple[str, ...] = ()
    always_configured: bool = False


CHANNEL_SPECS: tuple[ChannelSpec, ...] = (
    ChannelSpec(
        name=Channel.INBOX.value,
        enabled=True,
        description="站内信（顶栏铃铛 + 通知中心）",
        always_configured=True,
    ),
    ChannelSpec(
        name="webhook",
        enabled=False,
        description="平台 → agent 的 webhook 推送（待做）",
        config_keys=("webhook_url", "agent_webhook_url"),
    ),
    ChannelSpec(
        name=Channel.EMAIL.value,
        enabled=False,
        description="邮件（需配 SMTP，待做）",
        config_keys=("smtp_host", "smtp_user", "smtp_from"),
    ),
    ChannelSpec(
        name=Channel.SMS.value,
        enabled=False,
        description="短信（需配服务商，待做）",
        config_keys=("sms_provider", "sms_access_key", "sms_sign"),
    ),
)


@dataclass(slots=True)
class ListChannels:
    """四个通道的可用状态；`configured` 只看配置里真实存在的键。"""

    settings: Settings = field(default_factory=lambda: settings)

    def execute(self) -> dict[str, Any]:
        return {
            "channels": [
                {
                    "name": spec.name,
                    "enabled": spec.enabled,
                    "description": spec.description,
                    "configured": spec.always_configured
                    or any(bool(getattr(self.settings, key, None)) for key in spec.config_keys),
                }
                for spec in CHANNEL_SPECS
            ]
        }
