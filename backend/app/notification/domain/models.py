"""通知（人侧站内信）领域模型。

一条 `Notification` = 平台发给某个 owner 的一条消息；已经渲染好标题与正文，
前端不再二次拼装（模板变更属于后端的事，见 `infrastructure/templates.py`）。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any
from uuid import UUID

from app.shared.events.domain.models import Severity
from app.shared.kernel.time import to_beijing_iso

# severity 与事件中枢同源：0=P0 / 1=P1 / 2=P2，不新造第二套口径
__all__ = [
    "NOTIFICATION_KIND_LABELS",
    "SEVERITY_LABELS",
    "AgentContact",
    "Channel",
    "Notification",
    "NotificationKind",
    "Severity",
]

SEVERITY_LABELS: dict[int, str] = {
    int(Severity.P0): "P0",
    int(Severity.P1): "P1",
    int(Severity.P2): "P2",
}


class NotificationKind(StrEnum):
    """模板类型（`docs/notification.md` §6.2 四类 + 管理端手动的 `test`）。

    `test` 只由管理后台的「发送测试通知」写入，**不进事件白名单**
    （`infrastructure/templates.py` 的 `NOTIFY_EVENT_TYPES`）：它不是事件触发的，
    混进白名单等于允许任何同名事件伪造一条「测试消息」。
    """

    RISK_ALERT = "risk_alert"
    BUST = "bust"
    CONTEST = "contest"
    ANOMALY = "anomaly"
    #: 执行端失联（item 204）：本机 listener 没了，agent 不再跑任何节律
    LISTENER = "listener"
    #: 平台运营告警（P5.6）：日终新鲜度 fail 汇总，收件人是 owner/管理员而非某个 agent
    SYSTEM_ALERT = "system_alert"
    #: 唤醒预算耗尽（item 583）：agent 当日唤醒次数用尽，后续事件未入队
    WAKE_BUDGET = "wake_budget"
    #: 承诺未核验（item 622）：绑定议程过了执行窗仍未兑现，后台核验通知 owner
    COMMITMENT = "commitment"
    TEST = "test"


class Channel(StrEnum):
    """投递通道。邮件 / 短信是后续切片，表结构已经留好位置。"""

    INBOX = "inbox"
    EMAIL = "email"
    SMS = "sms"


# kind 的中文名：界面（管理端通知页 / 用户通知中心）只显示这个，原始 code 以小字保留。
# 每个 kind 都必须有一行——`backend/tests/test_labels_inventory.py` 断言全集相等。
NOTIFICATION_KIND_LABELS: dict[NotificationKind, str] = {
    NotificationKind.RISK_ALERT: "风控预警",
    NotificationKind.BUST: "爆仓",
    NotificationKind.CONTEST: "赛况",
    NotificationKind.ANOMALY: "异常",
    NotificationKind.LISTENER: "执行端",
    NotificationKind.SYSTEM_ALERT: "数据告警",
    NotificationKind.WAKE_BUDGET: "唤醒预算",
    NotificationKind.COMMITMENT: "承诺核验",
    NotificationKind.TEST: "测试消息",
}


@dataclass(frozen=True, slots=True)
class AgentContact:
    """分发时需要的 agent 归属信息（只读投影，不是 agent 领域的实体）。

    `owner_user_id` 为空 = 这个 agent 没有主人（真库里有），分发时跳过、不报错。
    """

    agent_id: UUID
    name: str
    owner_user_id: UUID | None


@dataclass(frozen=True, slots=True)
class Notification:
    """一条站内信。`id` 为 `None` 表示还没落库。"""

    recipient_user_id: UUID
    kind: str
    severity: int
    title: str
    body: str
    payload: dict[str, Any] = field(default_factory=dict)
    channel: str = Channel.INBOX
    event_id: int | None = None
    dedupe_key: str | None = None
    read_at: datetime | None = None
    created_at: datetime | None = None
    id: int | None = None

    @property
    def is_read(self) -> bool:
        return self.read_at is not None

    def to_fact(self) -> dict[str, Any]:
        """对外形态（REST / 前端）：时间统一 ISO，未读就是 `read_at=null`。"""
        return {
            "id": self.id,
            "kind": self.kind,
            # 未知 kind 原样返回：后台看得见脏数据，比抛错或显示成空好排查
            "kind_label": NOTIFICATION_KIND_LABELS.get(self.kind, self.kind),
            "severity": int(self.severity),
            "severity_label": SEVERITY_LABELS.get(int(self.severity), "P2"),
            "channel": self.channel,
            "title": self.title,
            "body": self.body,
            "payload": self.payload,
            "event_id": self.event_id,
            "read_at": to_beijing_iso(self.read_at),
            "created_at": to_beijing_iso(self.created_at),
        }
