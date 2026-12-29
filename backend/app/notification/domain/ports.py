"""通知仓储端口（domain 层，零框架依赖）。

`infrastructure/repository.py` 用 PostgreSQL 实现；application 用例与事件分发只依赖本协议，
测试用内存 Fake 替换。
"""
from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any, Protocol
from uuid import UUID

from app.notification.domain.channels import (
    ChannelBinding,
    ChannelIdentity,
    ChannelLinkCode,
)
from app.notification.domain.models import AgentContact, Notification


class NotificationPort(Protocol):
    """站内信读写 + 分发所需的归属查询。"""

    # -- 写 ---------------------------------------------------------------

    async def add(self, notification: Notification) -> Notification | None:
        """插入一条通知；`dedupe_key` 冲突时返回 `None`（幂等，不抛错）。"""

    async def mark_read(
        self, user_id: UUID, notification_id: int, *, now: datetime
    ) -> Notification | None:
        """置为已读；已读再点返回原行（`read_at` 不变）。不属于该用户返回 `None`。"""

    async def mark_all_read(self, user_id: UUID, *, now: datetime) -> int:
        """把该用户全部未读置已读，返回本次更新条数。"""

    # -- 读 ---------------------------------------------------------------

    async def list_for_user(
        self,
        user_id: UUID,
        *,
        unread_only: bool = False,
        kind: str | None = None,
        page: int = 1,
        page_size: int = 20,
    ) -> tuple[list[Notification], int]:
        """某一页通知 + 总数（总数不受 page 影响）。"""

    async def unread_counts(self, user_id: UUID) -> dict[int, int]:
        """未读数按 severity 分组：`{0: 2, 1: 8}`；没读到的严重度不补 0。"""

    # -- 分发用 -----------------------------------------------------------

    async def agent_contact(self, agent_id: UUID) -> AgentContact | None:
        """agent 的显示名 + owner（跨域只读投影）。"""

    async def agent_id_for_account(self, account_id: UUID) -> UUID | None:
        """账户 → 当前在用它的 agent（风控事件不带 agent_id 时兜底解析）。

        先看 `capital_account.owner_agent_id`（比赛账户 / 显式归属），
        再看 `agent_account_binding` 里未撤销的绑定。
        """

    async def active_user_ids(self) -> list[UUID]:
        """平台运营告警的收件人：所有 `status="active"` 的 user_account（owner）。

        这类告警（如日终新鲜度 fail）没有 agent/account 语义，走不了 `notify_owner`
        的归属解析；收件人是「平台主人」，不是某个 agent 的 owner。
        """


class AdminNotificationPort(NotificationPort, Protocol):
    """管理端只读检索 + 测试消息写入（`docs/admin-console.md` §3.4）。

    管理端跨收件人看，所以不复用 `list_for_user`：后者的第一个 where 就钉死了
    `recipient_user_id`，把它放开会让用户侧用例有机会忘传归属条件。
    """

    async def list_admin(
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
    ) -> tuple[list[Notification], int]:
        """全站通知某页 + 总数（条件同上，`read=True` 只要已读）。"""

    async def admin_stats(
        self,
        *,
        since: datetime | None = None,
        until: datetime | None = None,
    ) -> dict[str, Any]:
        """`{total, unread, by_kind, by_severity, by_channel}`；键统一为字符串。"""

    async def usernames(self, user_ids: Sequence[UUID]) -> dict[UUID, str]:
        """`user_account.id → username` 投影；查不到的不补假名。"""

    async def user_id_for_username(self, username: str) -> UUID | None:
        """按 `user_account.username` 反查 id（管理端「发给自己」兜底用）。"""


class ChannelPort(Protocol):
    """飞书入站适配器的只读查询端口（S2，设计 §3.2 / §4.6）。

    只读：绑定与身份由 owner 侧配置（Phase 1 手工写库/owner API），入站链路**永不**
    自行创建绑定——否则「谁发消息谁成为主人」，等于绕过归属校验。
    跨域信息（agent / chat_room / chat_room_member）走只读投影，同 `NotificationPort`。
    """

    async def bindings_for(
        self, *, channel: str, external_type: str, external_id: str
    ) -> list[ChannelBinding]:
        """某个外部会话/用户的全部绑定行（含 disabled，由应用层判定）。

        返回列表而不是单行：同一 chat 绑了两个目标属于配置错误，隐式取第一条
        会让消息悄悄投错地方，应用层要能看见并使用 `inbound_rejected` 拒收。
        """

    async def outbound_binding(
        self, *, channel: str, target_kind: str, target_id: UUID
    ) -> ChannelBinding | None:
        """某个平台目标（agent / room）的激活出站绑定；没有返回 `None`。

        部分唯一索引保证至多一行；「单选激活」是设计 §4.6 的硬约束，调用方
        不需要在多行之间做选择。
        """

    async def notification_binding(
        self, *, channel: str, user_id: UUID
    ) -> ChannelBinding | None:
        """该用户的激活通知绑定（`external_type=user`、`target_kind=user`、
        `notify=true`、`enabled=true`、direction 含 outbound）；没有返回 `None`。

        设计 §4.8 的派生口径：通知走「按用户绑定」，不是「按 agent/room 绑定」。
        `ux_channel_binding_active_outbound(target_kind,target_id)` 保证同一用户
        至多一条启用的通知绑定，调用方不需要在多行之间做选择。
        """

    async def identity_for(
        self, *, channel: str, external_user_id: str
    ) -> ChannelIdentity | None:
        """外部用户 → 平台用户；未映射返回 `None`（不猜、不自动建）。"""

    async def identities_for(
        self, *, channel: str, external_user_ids: Sequence[str]
    ) -> dict[str, ChannelIdentity]:
        """批量身份映射（群聊 @ 多人时避免逐条查询）；未映射的不出现在结果里。"""

    async def agent_owner(self, agent_id: UUID) -> UUID | None:
        """agent 的 owner；agent 不存在返回 `None`（跨域只读投影）。"""

    async def room_owner(self, room_id: int) -> UUID | None:
        """未解散房间的 owner；房间不存在/已解散返回 `None`（跨域只读投影）。"""

    async def room_agent_ids(self, room_id: int) -> list[UUID]:
        """房间成员 agent 列表（`@all` 展开用）。"""

    async def agents_owned_in_room(
        self, *, room_id: int, user_ids: Sequence[UUID]
    ) -> list[UUID]:
        """这些用户拥有、且在房间里的 agent（群聊 @ 某人的 agent 时用）。"""


class ChannelPairingPort(ChannelPort, Protocol):
    """入站配对码分支需要的读写能力（S5，设计 §4.4）。

    独立于只读 `ChannelPort`：普通入站判定永远不写库，只有"消息本身是配对码"
    这一条分支能建身份/绑定。把写方法放在这里，而不是并进 `ChannelPort`，是为了
    让「入站只读」这条不变量在类型上成立。
    """

    async def link_code(self, code: str) -> ChannelLinkCode | None:
        """按主键取码；不存在返回 `None`（单表查询，不联表）。"""

    async def consume_link_code(
        self, *, code: str, provider: str, now: datetime
    ) -> ChannelLinkCode | None:
        """原子消费（未过期、未消费）；并发下只有一个调用能拿到行。"""

    async def set_link_code_binding(self, *, code: str, binding_id: int) -> None:
        """回填配对成功建立的绑定 id。"""

    async def agent_name(self, agent_id: UUID) -> str | None:
        """agent 显示名（配对成功回执用）；不存在返回 `None`。"""

    async def enabled_external_binding(
        self, *, channel: str, external_type: str, external_id: str
    ) -> ChannelBinding | None:
        """该外部会话当前启用中的绑定（一个会话只能喂一个目标）。"""

    async def outbound_binding(
        self, *, channel: str, target_kind: str, target_id: UUID
    ) -> ChannelBinding | None:
        """该 agent 当前的启用出站绑定（多 IM 单选）。"""

    async def trust_identity(
        self, *, channel: str, external_user_id: str, user_id: UUID, source: str
    ) -> ChannelIdentity:
        """把外部账号映射到 `user_id` 并置 trusted（已存在则改源改信任）。"""

    async def create_binding(
        self,
        *,
        owner_user_id: UUID,
        channel: str,
        external_type: str,
        external_id: str,
        external_name: str | None,
        target_kind: str,
        target_id: str,
        direction: str,
        reply_mode: str,
        enabled: bool,
        created_by: str,
        source: str = "manual",
    ) -> ChannelBinding:
        """落一条绑定行（业务校验在 application）。"""
