"""事件 → 站内信分发（`docs/notification.md` §五）。

挂在事件中枢的发布路径上：事件落库之后、提交之前，**同事务**插一条站内信。

三条铁律：

1. **辅助链路不能拖垮核心链路**：整个分发包在 `session.begin_nested()`（SAVEPOINT）里，
   失败只回滚这一个 savepoint，事件照常提交。日志必须带 `exc_info=True`，否则线上查不到原因。
2. **白名单**：只有 `templates.NOTIFY_EVENT_TYPES` 里的事件才通知，不做前缀通配。
3. **收件人是 owner**：`agent.owner_user_id`（→ `user_account.id`）；没有 owner 的 agent
   （真库里有）直接跳过，不报错。

关于「谁的事件」：白名单里的风控事件有两种主体——
`risk.daily_loss_limit` / `risk.anomaly_pause` 的 `subject_type="agent"`；
`risk.stop_loss` / `risk.take_profit` 是 `subject_type="position"`（按持仓逐条报），
`contest.eliminated` 是 `subject_type="contest"`。所以不能只认 `subject_type=="agent"`：
先取载荷里的 `agent_id`，再退回主体 id，最后按 `account_id` 反查账户归属的 agent。
反查不到（无主账户）就跳过——宁可少发一条，也不发给错的人。

通知派生（设计 §4.8）：站内信行之外，还给「有通知绑定的收件人」写一行
`consumer_kind=feishu` 的待投递行；本模块仍然只写 DB，外部 HTTP 由 dispatcher
异步发出，不占事件发布事务。
"""
from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.notification.domain.channels import FEISHU_CHANNEL
from app.notification.domain.models import (
    SEVERITY_LABELS,
    Notification,
    NotificationKind,
)
from app.notification.domain.ports import ChannelPort, NotificationPort
from app.notification.infrastructure.channel_repository import SqlChannelRepository
from app.notification.infrastructure.repository import SqlNotificationRepository
from app.notification.infrastructure.templates import NOTIFY_EVENT_TYPES, render
from app.shared.events.application.publish import register_event_hook
from app.shared.events.domain.models import EventRecord, NewDelivery
from app.shared.kernel.uuid_values import optional_uuid

logger = logging.getLogger(__name__)


async def _agent_id_for(
    repo: NotificationPort, event: EventRecord
) -> UUID | None:
    """事件 → 涉及的 agent id；判定不出来返回 `None`。"""
    payload = event.payload or {}
    # 1) 载荷里的 agent_id 是权威值（`subject_id` 在主体不是 agent 时不是 agent id）
    agent_id = optional_uuid(payload.get("agent_id"))
    if agent_id is not None:
        return agent_id
    # 2) 主体就是 agent
    if event.subject_type == "agent":
        agent_id = optional_uuid(event.subject_id)
        if agent_id is not None:
            return agent_id
    # 3) 按账户反查（持仓级风控事件只带 account_id）
    account_id = optional_uuid(payload.get("account_id"))
    if account_id is not None:
        return await repo.agent_id_for_account(account_id)
    return None


async def notify_owner(
    session: AsyncSession,
    event: EventRecord,
    *,
    repo: NotificationPort | None = None,
) -> Notification | None:
    """把一条事件渲染成站内信插库；不需要通知时返回 `None`（不抛错）。

    `repo` 只为测试注入；生产走 `SqlNotificationRepository(session)`。
    """
    kind = NOTIFY_EVENT_TYPES.get(event.type)
    if kind is None:
        return None
    repo = repo or SqlNotificationRepository(session)

    agent_id = await _agent_id_for(repo, event)
    if agent_id is None:
        return None
    contact = await repo.agent_contact(agent_id)
    if contact is None or contact.owner_user_id is None:
        # 没主人（`agent=2 awu` 这种）：跳过，不报错
        return None

    payload = dict(event.payload or {})
    payload["agent_id"] = agent_id
    payload["agent_name"] = contact.name
    payload["event_type"] = event.type
    payload["event_id"] = event.id
    payload["event_severity"] = int(event.severity)
    payload["severity_label"] = SEVERITY_LABELS.get(int(event.severity), "P2")
    title, body = render(kind, payload)

    return await repo.add(
        Notification(
            recipient_user_id=contact.owner_user_id,
            kind=kind,
            severity=int(event.severity),
            title=title,
            body=body,
            payload=payload,
            event_id=event.id,
            dedupe_key=event.dedupe_key,
        )
    )


async def notify_operators(
    session: AsyncSession,
    event: EventRecord,
    *,
    repo: NotificationPort | None = None,
) -> list[Notification]:
    """运营告警 → 平台 owner/管理员站内信；不涉及 agent，也不入 wake_queue。

    目前认 `system.data_gap` 且 `payload.scope in {"freshness", "daily_health"}` 两类
    平台汇总（16:30 盘后新鲜度 `CheckDataFreshness` / 20:30 每日健康巡检
    `RunDailyDataHealth`）。这类事件没有 agent/account 语义，`notify_owner` 解析
    不出收件人，所以收件人口径是「全部 active 的 user_account」而非某个 agent 的 owner。

    与 `notify_owner` 共用 `event.dedupe_key`：同一交易日重复发布/重启重跑，按收件人
    幂等，不会刷屏。
    """
    payload = event.payload or {}
    if event.type != "system.data_gap" or payload.get("scope") not in {
        "freshness",
        "daily_health",
    }:
        return []
    repo = repo or SqlNotificationRepository(session)
    recipients = await repo.active_user_ids()
    if not recipients:
        return []

    enriched = dict(payload)
    enriched["event_type"] = event.type
    enriched["event_id"] = event.id
    enriched["event_severity"] = int(event.severity)
    enriched["severity_label"] = SEVERITY_LABELS.get(int(event.severity), "P2")
    title, body = render(NotificationKind.SYSTEM_ALERT.value, enriched)

    created: list[Notification] = []
    for user_id in recipients:
        notification = await repo.add(
            Notification(
                recipient_user_id=user_id,
                kind=NotificationKind.SYSTEM_ALERT.value,
                severity=int(event.severity),
                title=title,
                body=body,
                payload=dict(enriched),
                event_id=event.id,
                dedupe_key=event.dedupe_key,
            )
        )
        if notification is not None:
            created.append(notification)
    return created


#: 按用户查通知绑定所用的通道仓储。生产走 `SqlChannelRepository(session)`；
#: 测试 monkeypatch 本模块属性注入假仓储（派生只读，不写绑定表）。
ChannelRepoFactory = Callable[[AsyncSession], ChannelPort]
_channel_repo_factory: ChannelRepoFactory = SqlChannelRepository


async def _feishu_notification_rows(
    session: AsyncSession,
    event: EventRecord,
    created: list[Notification],
    *,
    channel_repo_factory: ChannelRepoFactory | None = None,
) -> list[NewDelivery]:
    """站内信 → 飞书待投递行（设计 §4.8 第 2 步），只写 DB，HTTP 归 dispatcher。

    口径：收件人有一条 `channel_binding(external_type=user, target_kind=user,
    notify=true, enabled=true)`（单选激活保证至多一条），就为该绑定的 `open_id`
    写一行 `consumer_kind=feishu`、`status=delivered`；没有绑定不写行——通知只落
    站内信，不是「漏推」。

    同一批里两个收件人共用一条绑定时按 open_id 去重（例如 owner 与运营者恰好
    是同一人）：一条事件对同一飞书会话只推一次。
    """
    factory = channel_repo_factory or _channel_repo_factory
    rows: list[NewDelivery] = []
    seen: set[str] = set()
    try:
        repo = factory(session)
        for item in created:
            if getattr(item, "id", None) is None:
                continue
            binding = await repo.notification_binding(
                channel=FEISHU_CHANNEL, user_id=item.recipient_user_id
            )
            if binding is None or binding.external_id in seen:
                continue
            seen.add(binding.external_id)
            rows.append(
                NewDelivery(
                    event_id=event.id,
                    consumer_kind=FEISHU_CHANNEL,
                    consumer_id=binding.external_id,
                    mode="targeted",
                    status="delivered",
                    # 绑定查询已限定 external_type=user，收件人一定是 open_id
                    payload={
                        "receive_id_type": "open_id",
                        "title": item.title,
                        "body": item.body,
                    },
                )
            )
    except Exception:
        # 绑定查询失败只丢外部行：站内信和 notification 账本行照常落
        logger.warning(
            "notification feishu delivery derivation failed for event %s",
            event.id,
            exc_info=True,
        )
        return []
    return rows


async def _record_notification_deliveries(
    store: Any, event: EventRecord, created: list[Notification]
) -> None:
    """站内信写完补投递账本行（设计 §4.8 第 1、2 步）。

    `notification` 行 `status=acked` + `external_ref=notification.id` 只是记账「站内信
    已经写过」，不是让 dispatcher 再写一遍；`feishu` 行 `status=delivered` 才是给
    dispatcher 的队列。回调 `add_deliveries` 一次写入，按
    `(event_id, consumer_kind, consumer_id, mode)` 幂等。账本写失败只告警，
    不回滚已经落库的站内信。
    """
    rows = [
        NewDelivery(
            event_id=event.id,
            consumer_kind="notification",
            consumer_id=str(item.recipient_user_id),
            mode="targeted",
            status="acked",
            external_ref=str(item.id),
            payload={"notification_id": item.id},
        )
        for item in created
        if getattr(item, "id", None) is not None
    ]
    session = getattr(store, "session", None)
    if session is not None:
        rows.extend(await _feishu_notification_rows(session, event, created))
    add = getattr(store, "add_deliveries", None)
    if not rows or add is None:
        return
    try:
        await add(rows)
    except Exception:
        logger.warning(
            "notification ledger write failed for event %s", event.id, exc_info=True
        )


async def dispatch_on_event(store: Any, event: EventRecord) -> None:
    """事件中枢的旁路钩子：savepoint 隔离，失败只记日志。

    agent 侧与运营侧各用一个 savepoint：运营通知写失败不能把 owner 的风控告警
    一起回滚。
    """
    session = getattr(store, "session", None)
    if session is None or not hasattr(session, "begin_nested"):
        return
    created: list[Notification] = []
    for handler in (notify_owner, notify_operators):
        try:
            async with session.begin_nested():
                result = await handler(session, event)
        except Exception:
            logger.warning(
                "notification dispatch failed for event %s (%s)",
                event.id,
                handler.__name__,
                exc_info=True,
            )
            continue
        if isinstance(result, list):
            created.extend(result)
        elif result is not None:
            created.append(result)
    # 账本在 savepoint 外写：站内信已提交，账本失败只告警（辅助事实）
    await _record_notification_deliveries(store, event, created)


# 事件中枢不依赖本域（shared 是最底层），注册方向反过来：由本域把钩子挂上去。
# 任何 import 到本模块的进程（main.py 的 router 注册即会 import）都自动生效。
register_event_hook(dispatch_on_event)

__all__ = [
    "dispatch_on_event",
    "notify_operators",
    "notify_owner",
    "register_event_hook",
]
