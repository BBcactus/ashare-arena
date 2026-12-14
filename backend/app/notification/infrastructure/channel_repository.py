"""`ChannelPort` 的 PostgreSQL 实现：飞书入站的绑定 / 身份 / 归属查询。

跨域（`agent` / `chat_room` / `chat_room_member`）一律用只读 `table()` 投影，
不 import 别人的 ORM 模型——同 `repository.py` 与 `shared/events/infrastructure` 的口径。

读方法给入站 / 投递 / 管理端只读列表用；写方法只有 S3 的 per-agent 绑定配置
（`/admin/agents/{id}/channels`）会调，其余链路仍只读。写方法不在这里做业务校验
（provider 是否配置、reply_mode 是否合法），只负责落库与「开新关旧」的原子更新。
"""
from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from uuid import UUID

from sqlalchemy import column, delete, func, select, table, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.notification.domain.channels import (
    ChannelBinding,
    ChannelIdentity,
    ChannelLinkCode,
)
from app.notification.domain.delivery_ledger import (
    RETRY_RESET_STATUS,
    RETRYABLE_STATUSES,
    ChannelDelivery,
)
from app.notification.infrastructure.models import (
    ChannelBindingRow,
    ChannelIdentityRow,
    ChannelLinkCodeRow,
)

# 只读投影：入站只关心「主人是谁」「在不在房间里」
_AGENT = table(
    "agent", column("id"), column("owner_user_id"), column("name"), column("deleted_at")
)
_ROOM = table("chat_room", column("id"), column("owner_user_id"), column("archived_at"))
_ROOM_MEMBER = table("chat_room_member", column("room_id"), column("agent_id"))
# 管理端列表要显示主人是谁，不显示裸 UUID
_USER = table("user_account", column("id"), column("username"), column("display_name"))
# 投递账本（shared/events 域）：状态页要「最近一次投递」，管理面要整行快照
_EVENT_DELIVERY = table(
    "event_delivery",
    column("id"),
    column("event_id"),
    column("consumer_kind"),
    column("consumer_id"),
    column("mode"),
    column("status"),
    column("gate"),
    column("outcome"),
    column("attempts"),
    column("max_attempts"),
    column("next_attempt_at"),
    column("lease_until"),
    column("external_ref"),
    column("last_error"),
    column("delivered_at"),
    column("claimed_at"),
    column("consumed_at"),
    column("acked_at"),
    column("created_at"),
    column("updated_at"),
)
# 事件本身（shared/events 域）：投递列表要显示「这是哪条事件」，左连接带出
_EVENT = table(
    "event",
    column("id"),
    column("type"),
    column("subject_type"),
    column("subject_id"),
)


def _binding(
    row: ChannelBindingRow, *, owner_username: str | None = None
) -> ChannelBinding:
    return ChannelBinding(
        id=row.id,
        owner_user_id=row.owner_user_id,
        channel=row.channel,
        external_type=row.external_type,
        external_id=row.external_id,
        target_kind=row.target_kind,
        target_id=row.target_id,
        direction=row.direction,
        enabled=bool(row.enabled),
        reply_mode=row.reply_mode or "mirror",
        notify=bool(row.notify),
        metadata=dict(row.metadata_ or {}),
        external_name=row.external_name,
        created_at=row.created_at,
        updated_at=row.updated_at,
        owner_username=owner_username,
        source=row.source or "manual",
    )


def _identity(row: ChannelIdentityRow, *, username: str | None = None) -> ChannelIdentity:
    return ChannelIdentity(
        external_user_id=row.external_user_id,
        user_id=row.user_id,
        trusted=bool(row.trusted),
        display_name=row.display_name,
        id=row.id,
        channel=row.channel,
        created_at=row.created_at,
        username=username,
        source=row.source or "manual",
    )


def _link_code(row: ChannelLinkCodeRow) -> ChannelLinkCode:
    return ChannelLinkCode(
        code=row.code,
        provider=row.provider,
        user_id=row.user_id,
        target_kind=row.target_kind,
        target_id=row.target_id,
        external_type=row.external_type,
        expires_at=row.expires_at,
        binding_id=row.binding_id,
        consumed_at=row.consumed_at,
        created_at=row.created_at,
    )


def _delivery(row, *, event_type: str | None = None, subject_type: str | None = None, subject_id: str | None = None) -> ChannelDelivery:
    """`event_delivery` 行 + 左连接的 `event` 列 → 只读快照。

    `table()` 投影的行是 `Row`，按列名取值；`event` 左连接不到时 type/subject 为 None。
    """
    return ChannelDelivery(
        id=row.id,
        event_id=row.event_id,
        consumer_kind=row.consumer_kind,
        consumer_id=row.consumer_id,
        mode=row.mode,
        status=row.status,
        attempts=row.attempts,
        max_attempts=row.max_attempts,
        event_type=event_type,
        subject_type=subject_type,
        subject_id=subject_id,
        gate=row.gate,
        outcome=row.outcome,
        next_attempt_at=row.next_attempt_at,
        external_ref=row.external_ref,
        last_error=row.last_error,
        delivered_at=row.delivered_at,
        claimed_at=row.claimed_at,
        consumed_at=row.consumed_at,
        acked_at=row.acked_at,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


class SqlChannelRepository:
    """一个请求 / 一个事务一个实例（构造时注入 session）。"""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    # -- 绑定 / 身份 -------------------------------------------------------

    async def bindings_for(
        self, *, channel: str, external_type: str, external_id: str
    ) -> list[ChannelBinding]:
        rows = (
            await self.session.execute(
                select(ChannelBindingRow)
                .where(
                    ChannelBindingRow.channel == channel,
                    ChannelBindingRow.external_type == external_type,
                    ChannelBindingRow.external_id == external_id,
                )
                .order_by(ChannelBindingRow.id)
            )
        ).scalars()
        return [_binding(row) for row in rows]

    async def outbound_binding(
        self, *, channel: str, target_kind: str, target_id: UUID
    ) -> ChannelBinding | None:
        """某个平台目标的激活出站绑定（`enabled` 且 direction 含 outbound）。

        部分唯一索引 `ux_channel_binding_active_outbound(target_kind,target_id)`
        保证至多一行；这里仍 `order_by(id).limit(1)`，让索引缺失时的脏数据不会
        把投递规划炸掉（取最早的一条，控制台能看到异常配置）。

        `target_id` 是文本列（跨域不建外键），UUID 统一 `str()` 比较——与
        `notification_binding` 同一口径。直接拿 UUID 对象比文本列时 asyncpg 会报
        `operator does not exist: text = uuid`（事故里飞书出站每 4 个请求挂 1 个）。
        """
        row = (
            await self.session.execute(
                select(ChannelBindingRow)
                .where(
                    ChannelBindingRow.channel == channel,
                    ChannelBindingRow.target_kind == target_kind,
                    ChannelBindingRow.target_id == str(target_id),
                    # 裸列与部分唯一索引 `ux_channel_binding_active_outbound`
                    # （`WHERE enabled AND direction IN ('outbound','both')`）的谓词
                    # 逐字一致，PG 才能证明查询谓词蕴含索引谓词；
                    # `.is_(True)` 渲染成 `IS true`，蕴含证明失败（roadmap #26）。
                    # 列 `NOT NULL DEFAULT true`，两种写法行集等价。
                    ChannelBindingRow.enabled,
                    ChannelBindingRow.direction.in_(("outbound", "both")),
                )
                .order_by(ChannelBindingRow.id)
                .limit(1)
            )
        ).scalar_one_or_none()
        return _binding(row) if row is not None else None

    async def notification_binding(
        self, *, channel: str, user_id: UUID
    ) -> ChannelBinding | None:
        """该用户的激活通知绑定（设计 §4.8）。

        四个条件缺一不可：`external_type=user`（私聊而不是群）、`target_kind=user`
        （绑定到人）、`notify=true`（勾了「接收通知」）、`enabled=true` 且 direction
        含出站（没有被新 IM 休眠）。与 `outbound_binding` 共用
        `ux_channel_binding_active_outbound` 的部分唯一索引，至多一行。

        `target_id` 是文本列（跨域不建外键），UUID 统一 `str()` 比较；脏数据用
        `order_by(id).limit(1)` 兜底，不让派生炸掉通知链路。
        """
        row = (
            await self.session.execute(
                select(ChannelBindingRow)
                .where(
                    ChannelBindingRow.channel == channel,
                    ChannelBindingRow.external_type == "user",
                    ChannelBindingRow.target_kind == "user",
                    ChannelBindingRow.target_id == str(user_id),
                    ChannelBindingRow.notify.is_(True),
                    # 同 `outbound_binding`：裸列才命中
                    # `ux_channel_binding_active_outbound`（roadmap #26）。
                    ChannelBindingRow.enabled,
                    ChannelBindingRow.direction.in_(("outbound", "both")),
                )
                .order_by(ChannelBindingRow.id)
                .limit(1)
            )
        ).scalar_one_or_none()
        return _binding(row) if row is not None else None

    async def identity_for(
        self, *, channel: str, external_user_id: str
    ) -> ChannelIdentity | None:
        row = (
            await self.session.execute(
                select(ChannelIdentityRow).where(
                    ChannelIdentityRow.channel == channel,
                    ChannelIdentityRow.external_user_id == external_user_id,
                )
            )
        ).scalar_one_or_none()
        return _identity(row) if row is not None else None

    async def identities_for(
        self, *, channel: str, external_user_ids: Sequence[str]
    ) -> dict[str, ChannelIdentity]:
        wanted = [external_id for external_id in external_user_ids if external_id]
        if not wanted:
            return {}
        rows = (
            await self.session.execute(
                select(ChannelIdentityRow).where(
                    ChannelIdentityRow.channel == channel,
                    ChannelIdentityRow.external_user_id.in_(wanted),
                )
            )
        ).scalars()
        return {row.external_user_id: _identity(row) for row in rows}

    # -- 目标归属（防绑定被改后越权）--------------------------------------

    async def agent_owner(self, agent_id: UUID) -> UUID | None:
        row = (
            await self.session.execute(
                select(_AGENT.c.owner_user_id).where(
                    _AGENT.c.id == agent_id, _AGENT.c.deleted_at.is_(None)
                )
            )
        ).first()
        return row[0] if row is not None else None

    async def agent_name(self, agent_id: UUID) -> str | None:
        """配对成功后回「已连接：<agent 名>」用；不存在返回 `None`。"""
        row = (
            await self.session.execute(
                select(_AGENT.c.name).where(
                    _AGENT.c.id == agent_id, _AGENT.c.deleted_at.is_(None)
                )
            )
        ).first()
        return row[0] if row is not None else None

    async def agent_exists(self, agent_id: UUID) -> bool:
        """agent 是否活着（`agent_owner` 分不清「不存在」与「平台公共 agent」）。"""
        row = (
            await self.session.execute(
                select(_AGENT.c.id).where(
                    _AGENT.c.id == agent_id, _AGENT.c.deleted_at.is_(None)
                )
            )
        ).first()
        return row is not None

    async def room_owner(self, room_id: int) -> UUID | None:
        row = (
            await self.session.execute(
                select(_ROOM.c.owner_user_id).where(
                    _ROOM.c.id == room_id, _ROOM.c.archived_at.is_(None)
                )
            )
        ).first()
        return row[0] if row is not None else None

    async def room_agent_ids(self, room_id: int) -> list[UUID]:
        rows = (
            await self.session.execute(
                select(_ROOM_MEMBER.c.agent_id)
                .where(_ROOM_MEMBER.c.room_id == room_id)
                .order_by(_ROOM_MEMBER.c.agent_id)
            )
        ).scalars()
        return list(rows)

    async def agents_owned_in_room(
        self, *, room_id: int, user_ids: Sequence[UUID]
    ) -> list[UUID]:
        wanted = [user_id for user_id in user_ids if user_id is not None]
        if not wanted:
            return []
        rows = (
            await self.session.execute(
                select(_AGENT.c.id)
                .join(_ROOM_MEMBER, _ROOM_MEMBER.c.agent_id == _AGENT.c.id)
                .where(
                    _ROOM_MEMBER.c.room_id == room_id,
                    _AGENT.c.owner_user_id.in_(wanted),
                    _AGENT.c.deleted_at.is_(None),
                )
                .order_by(_AGENT.c.id)
            )
        ).scalars()
        return list(rows)

    # -- 管理端只读列表（S1：/admin/channels/bindings | identities | status）--
    #
    # 只查不改：S1 没有写接口，这些方法也不返回明文凭据。分页用 limit/offset，
    # 因为管理端按创建时间倒序翻页，绑定总数是「张」级，不是「万」级。

    async def list_bindings(
        self,
        *,
        channel: str | None = None,
        target_kind: str | None = None,
        target_id: str | None = None,
        owner_user_id: UUID | None = None,
        enabled: bool | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[ChannelBinding]:
        stmt = (
            select(ChannelBindingRow, _USER.c.username)
            .outerjoin(_USER, _USER.c.id == ChannelBindingRow.owner_user_id)
            .where(
                *_binding_conditions(
                    channel=channel,
                    target_kind=target_kind,
                    target_id=target_id,
                    owner_user_id=owner_user_id,
                    enabled=enabled,
                )
            )
            .order_by(ChannelBindingRow.created_at.desc(), ChannelBindingRow.id.desc())
            .limit(limit)
            .offset(offset)
        )
        rows = (await self.session.execute(stmt)).all()
        return [_binding(row, owner_username=username) for row, username in rows]

    async def count_bindings(
        self,
        *,
        channel: str | None = None,
        target_kind: str | None = None,
        target_id: str | None = None,
        owner_user_id: UUID | None = None,
        enabled: bool | None = None,
    ) -> int:
        stmt = (
            select(func.count())
            .select_from(ChannelBindingRow)
            .where(
                *_binding_conditions(
                    channel=channel,
                    target_kind=target_kind,
                    target_id=target_id,
                    owner_user_id=owner_user_id,
                    enabled=enabled,
                )
            )
        )
        return int((await self.session.execute(stmt)).scalar() or 0)

    async def list_identities(
        self,
        *,
        channel: str | None = None,
        user_id: UUID | None = None,
        trusted: bool | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[ChannelIdentity]:
        stmt = (
            select(ChannelIdentityRow, _USER.c.username)
            .outerjoin(_USER, _USER.c.id == ChannelIdentityRow.user_id)
            .where(*_identity_conditions(channel=channel, user_id=user_id, trusted=trusted))
            .order_by(ChannelIdentityRow.created_at.desc(), ChannelIdentityRow.id.desc())
            .limit(limit)
            .offset(offset)
        )
        rows = (await self.session.execute(stmt)).all()
        return [_identity(row, username=username) for row, username in rows]

    async def count_identities(
        self,
        *,
        channel: str | None = None,
        user_id: UUID | None = None,
        trusted: bool | None = None,
    ) -> int:
        stmt = select(func.count()).select_from(ChannelIdentityRow).where(
            *_identity_conditions(channel=channel, user_id=user_id, trusted=trusted)
        )
        return int((await self.session.execute(stmt)).scalar() or 0)

    async def last_delivery_at(self, *, channel: str) -> datetime | None:
        """该 provider 最近一次外部投递走到终态（acked → consumed → delivered）的时间。

        `event_delivery` 属 shared/events 域，按跨域只读口径用 table() 投影。
        没有记录返回 None——不拿当前时间冒充「刚投递过」。
        """
        touched = func.coalesce(
            _EVENT_DELIVERY.c.acked_at,
            _EVENT_DELIVERY.c.consumed_at,
            _EVENT_DELIVERY.c.delivered_at,
        )
        stmt = select(func.max(touched)).where(_EVENT_DELIVERY.c.consumer_kind == channel)
        value = (await self.session.execute(stmt)).scalar()
        return value if isinstance(value, datetime) else None

    # -- 投递账本管理面（S6a：列表 + 单行重投）-------------------------------
    #
    # `event_delivery` 属 shared/events 域，这里按跨域只读 / 最小写口径操作：
    # 读是整行快照 + 左连接 `event` 带出类型与主体；写只有「重置一行回到
    # delivered」，不复制 dispatcher 的认领 / 回执协议（认领时 attempts 自增
    # 仍在 `SqlEventStore.claim_deliveries`）。

    async def list_deliveries(
        self,
        *,
        channel: str | None = None,
        status: str | None = None,
        event_id: int | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[ChannelDelivery]:
        conditions = _delivery_conditions(channel=channel, status=status, event_id=event_id)
        stmt = (
            select(
                _EVENT_DELIVERY,
                _EVENT.c.type,
                _EVENT.c.subject_type,
                _EVENT.c.subject_id,
            )
            .select_from(
                _EVENT_DELIVERY.outerjoin(
                    _EVENT, _EVENT.c.id == _EVENT_DELIVERY.c.event_id
                )
            )
            .where(*conditions)
            .order_by(
                _EVENT_DELIVERY.c.created_at.desc(), _EVENT_DELIVERY.c.id.desc()
            )
            .limit(limit)
            .offset(offset)
        )
        rows = (await self.session.execute(stmt)).all()
        return [
            _delivery(
                row,
                event_type=row.type,
                subject_type=row.subject_type,
                subject_id=row.subject_id,
            )
            for row in rows
        ]

    async def count_deliveries(
        self,
        *,
        channel: str | None = None,
        status: str | None = None,
        event_id: int | None = None,
    ) -> int:
        conditions = _delivery_conditions(channel=channel, status=status, event_id=event_id)
        stmt = select(func.count()).select_from(_EVENT_DELIVERY).where(*conditions)
        return int((await self.session.execute(stmt)).scalar() or 0)

    async def get_delivery(self, delivery_id: int) -> ChannelDelivery | None:
        stmt = (
            select(
                _EVENT_DELIVERY,
                _EVENT.c.type,
                _EVENT.c.subject_type,
                _EVENT.c.subject_id,
            )
            .select_from(
                _EVENT_DELIVERY.outerjoin(
                    _EVENT, _EVENT.c.id == _EVENT_DELIVERY.c.event_id
                )
            )
            .where(_EVENT_DELIVERY.c.id == delivery_id)
        )
        row = (await self.session.execute(stmt)).first()
        if row is None:
            return None
        return _delivery(
            row,
            event_type=row.type,
            subject_type=row.subject_type,
            subject_id=row.subject_id,
        )

    async def reset_delivery_for_retry(self, delivery_id: int, *, now: datetime) -> bool:
        """把失败 / 跳过的行放回 `delivered`，让下一轮 dispatcher 捡起。

        - `status` 回到 `delivered` 且 `next_attempt_at` / `lease_until` 置空：
          `claim_deliveries` 的 due 条件只认「delivered 且未到期」；
        - `attempts` 清零：认领时会再 +1，等于给这条行一份完整重试预算；
        - `outcome` 清空（`expired` 是上一轮的结论），`last_error` 保留作失败原因；
        - `delivered_at` 刷新为本次重投时间（它是「进入待投」的时间）。
        """
        stmt = (
            update(_EVENT_DELIVERY)
            .where(
                _EVENT_DELIVERY.c.id == delivery_id,
                _EVENT_DELIVERY.c.status.in_(tuple(RETRYABLE_STATUSES)),
            )
            .values(
                status=RETRY_RESET_STATUS,
                attempts=0,
                next_attempt_at=None,
                lease_until=None,
                outcome=None,
                delivered_at=now,
                updated_at=now,
            )
        )
        result = await self.session.execute(stmt)
        # UPDATE 的受影响行数只在驱动层 CursorResult 上；getattr 兼顾类型与
        # 「驱动不给 rowcount」的退化情况（退化为「没改到」）。
        return (getattr(result, "rowcount", 0) or 0) == 1

    # -- 绑定写面（S3：/admin/agents/{id}/channels）-------------------------
    #
    # 只落库，不判断业务规则。`ux_channel_binding_active_outbound` 是最后一道
    # 兜底：同一 target 并发写两条启用出站绑定会在 flush 时 IntegrityError，
    # 由用例层翻成 `ChannelBindingConflict`（409），不在这里吞掉。

    async def binding(self, binding_id: int) -> ChannelBinding | None:
        row = await self.session.get(ChannelBindingRow, binding_id)
        return _binding(row) if row is not None else None

    async def enabled_external_binding(
        self,
        *,
        channel: str,
        external_type: str,
        external_id: str,
        exclude_id: int | None = None,
    ) -> ChannelBinding | None:
        """该外部会话（open_id / chat_id）当前启用中的绑定。

        设计 §4.4：一个外部会话同一时刻只喂一个目标；冲突时用例层回 409，
        页面提示先解绑。这条查询**不限定 `direction`**——任何启用中的绑定
        （包括企微群这种 `direction='outbound'` 的只出站绑定）都算占用，
        所以用不上 `ux_channel_binding_active_inbound`（它的谓词含
        `direction IN ('inbound','both')`，补方向会缩窄行集、改变语义）；
        可用的是普通索引 `ix_channel_binding_external(channel, external_type,
        external_id)`（表很小时 planner 仍可能选 Seq Scan，属正常代价）。
        并发下靠 `uq_channel_binding_target` 兜同一 target 的
        重复，跨 target 的竞态留给运维排查（张级配置，不追求强一致）。

        `enabled` 写裸列（roadmap #26）：列 `NOT NULL DEFAULT true`，与
        `.is_(True)` 行集等价；虽然命中不了上面的部分唯一索引，但与同文件
        其余部分索引查询保持同一种规范形。
        """
        conditions = [
            ChannelBindingRow.channel == channel,
            ChannelBindingRow.external_type == external_type,
            ChannelBindingRow.external_id == external_id,
            ChannelBindingRow.enabled,
        ]
        if exclude_id is not None:
            conditions.append(ChannelBindingRow.id != exclude_id)
        row = (
            await self.session.execute(
                select(ChannelBindingRow)
                .where(*conditions)
                .order_by(ChannelBindingRow.id)
                .limit(1)
            )
        ).scalar_one_or_none()
        return _binding(row) if row is not None else None

    async def deactivate_outbound(
        self,
        *,
        target_kind: str,
        target_id: str,
        exclude_id: int | None = None,
    ) -> int:
        """休眠该目标的其它启用出站绑定（「多 IM 单选」：开新关旧）。

        返回被关掉的条数，供审计记录。`target_id` 一律按文本比较（见模块 lib
        的 UUID 口径），调用方传 `str(agent_id)`。
        """
        conditions = [
            ChannelBindingRow.target_kind == target_kind,
            ChannelBindingRow.target_id == target_id,
            # 与 `outbound_binding` 同口径：裸列 + direction 逐字匹配
            # `ux_channel_binding_active_outbound`（roadmap #26）。
            ChannelBindingRow.enabled,
            ChannelBindingRow.direction.in_(("outbound", "both")),
        ]
        if exclude_id is not None:
            conditions.append(ChannelBindingRow.id != exclude_id)
        result = await self.session.execute(
            update(ChannelBindingRow)
            .where(*conditions)
            .values(enabled=False, updated_at=func.now())
            .returning(ChannelBindingRow.id)
        )
        return len(result.scalars().all())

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
        row = ChannelBindingRow(
            owner_user_id=owner_user_id,
            channel=channel,
            external_type=external_type,
            external_id=external_id,
            external_name=external_name,
            target_kind=target_kind,
            target_id=target_id,
            direction=direction,
            reply_mode=reply_mode,
            enabled=enabled,
            created_by=created_by,
            source=source,
        )
        self.session.add(row)
        await self.session.flush()
        return _binding(row)

    async def update_binding(
        self,
        binding_id: int,
        *,
        reply_mode: str,
        enabled: bool,
        external_name: str | None,
        notify: bool | None = None,
    ) -> ChannelBinding | None:
        """改绑定行；`notify=None` 表示保留旧值（S3 调用方不传）。"""
        values: dict[str, object] = {
            "reply_mode": reply_mode,
            "enabled": enabled,
            "external_name": external_name,
            "updated_at": func.now(),
        }
        if notify is not None:
            values["notify"] = notify
        row = (
            await self.session.execute(
                update(ChannelBindingRow)
                .where(ChannelBindingRow.id == binding_id)
                .values(**values)
                .returning(ChannelBindingRow)
            )
        ).scalar_one_or_none()
        return _binding(row) if row is not None else None


    # -- 配对码 / 身份写（S5：/channels/link-codes + /admin/channels/identities）--
    #
    # 配对码是 bearer secret：这里只做落库与原子消费，不打印、不返回列表。
    # 消费用单条 UPDATE ... RETURNING，并发下只有一个请求能拿到行（设计 §4.4）。

    async def create_link_code(
        self,
        *,
        code: str,
        provider: str,
        user_id: UUID,
        target_kind: str,
        target_id: str,
        external_type: str,
        expires_at: datetime,
    ) -> ChannelLinkCode:
        row = ChannelLinkCodeRow(
            code=code,
            provider=provider,
            user_id=user_id,
            target_kind=target_kind,
            target_id=target_id,
            external_type=external_type,
            expires_at=expires_at,
        )
        self.session.add(row)
        await self.session.flush()
        return _link_code(row)

    async def link_code(self, code: str) -> ChannelLinkCode | None:
        """按主键取码（不联表：飞书回调 3 秒预算，设计 §4.4）。"""
        row = await self.session.get(ChannelLinkCodeRow, code)
        return _link_code(row) if row is not None else None

    async def revoke_link_code(self, *, code: str, user_id: UUID) -> bool:
        """撤销未使用的码：直接删行。已消费/已过期/别人的码都返回 False。"""
        removed = (
            await self.session.execute(
                delete(ChannelLinkCodeRow)
                .where(
                    ChannelLinkCodeRow.code == code,
                    ChannelLinkCodeRow.user_id == user_id,
                    ChannelLinkCodeRow.consumed_at.is_(None),
                )
                .returning(ChannelLinkCodeRow.code)
            )
        ).scalar_one_or_none()
        return removed is not None

    async def consume_link_code(
        self, *, code: str, provider: str, now: datetime
    ) -> ChannelLinkCode | None:
        """原子消费：`consumed_at IS NULL AND expires_at > now` 影响 1 行才算成功。"""
        row = (
            await self.session.execute(
                update(ChannelLinkCodeRow)
                .where(
                    ChannelLinkCodeRow.code == code,
                    ChannelLinkCodeRow.provider == provider,
                    ChannelLinkCodeRow.consumed_at.is_(None),
                    ChannelLinkCodeRow.expires_at > now,
                )
                .values(consumed_at=func.now())
                .returning(ChannelLinkCodeRow)
            )
        ).scalar_one_or_none()
        return _link_code(row) if row is not None else None

    async def set_link_code_binding(self, *, code: str, binding_id: int) -> None:
        """配对成功后回填 binding_id，便于按码撤销/排障（设计 §3.2）。"""
        await self.session.execute(
            update(ChannelLinkCodeRow)
            .where(ChannelLinkCodeRow.code == code)
            .values(binding_id=binding_id)
        )

    async def identity(self, identity_id: int) -> ChannelIdentity | None:
        row = await self.session.get(ChannelIdentityRow, identity_id)
        return _identity(row) if row is not None else None

    async def update_identity(
        self,
        identity_id: int,
        *,
        trusted: bool | None = None,
        display_name: str | None = None,
        update_name: bool = False,
    ) -> ChannelIdentity | None:
        values: dict[str, object] = {"updated_at": func.now()}
        if trusted is not None:
            values["trusted"] = trusted
        if update_name:
            values["display_name"] = display_name
        row = (
            await self.session.execute(
                update(ChannelIdentityRow)
                .where(ChannelIdentityRow.id == identity_id)
                .values(**values)
                .returning(ChannelIdentityRow)
            )
        ).scalar_one_or_none()
        return _identity(row) if row is not None else None

    async def delete_identity(self, identity_id: int) -> bool:
        removed = (
            await self.session.execute(
                delete(ChannelIdentityRow)
                .where(ChannelIdentityRow.id == identity_id)
                .returning(ChannelIdentityRow.id)
            )
        ).scalar_one_or_none()
        return removed is not None

    async def create_identity(
        self,
        *,
        channel: str,
        external_user_id: str,
        user_id: UUID,
        trusted: bool,
        display_name: str | None,
        source: str,
    ) -> ChannelIdentity:
        row = ChannelIdentityRow(
            channel=channel,
            external_user_id=external_user_id,
            user_id=user_id,
            trusted=trusted,
            display_name=display_name,
            source=source,
        )
        self.session.add(row)
        await self.session.flush()
        return _identity(row)

    async def trust_identity(
        self, *, channel: str, external_user_id: str, user_id: UUID, source: str
    ) -> ChannelIdentity:
        """配对成功：把已有身份改成可信并改源；调用方已确认 user_id 一致。"""
        row = (
            await self.session.execute(
                update(ChannelIdentityRow)
                .where(
                    ChannelIdentityRow.channel == channel,
                    ChannelIdentityRow.external_user_id == external_user_id,
                )
                .values(trusted=True, source=source, updated_at=func.now())
                .returning(ChannelIdentityRow)
            )
        ).scalar_one_or_none()
        if row is not None:
            return _identity(row)
        return await self.create_identity(
            channel=channel,
            external_user_id=external_user_id,
            user_id=user_id,
            trusted=True,
            display_name=None,
            source=source,
        )

    async def active_user_bindings_count(self, *, channel: str, external_id: str) -> int:
        """解除身份前的引用检查：启用中的「单聊」绑定仍引用这个 open_id 吗。

        复用 `enabled_external_binding` 的口径：**不限定 `direction`**，
        只出站的单聊绑定也算引用（补方向会漏计、改变「能不能删身份」的判定），
        所以命中普通索引 `ix_channel_binding_external` 而非部分唯一索引。
        `enabled` 写裸列（roadmap #26）：列 NOT NULL，与 `.is_(True)` 行集等价。
        """
        stmt = select(func.count()).select_from(ChannelBindingRow).where(
            ChannelBindingRow.channel == channel,
            ChannelBindingRow.external_type == "user",
            ChannelBindingRow.external_id == external_id,
            ChannelBindingRow.enabled,
        )
        return int((await self.session.execute(stmt)).scalar() or 0)


def _binding_conditions(
    *,
    channel: str | None,
    target_kind: str | None,
    target_id: str | None,
    owner_user_id: UUID | None,
    enabled: bool | None,
) -> list:
    conditions = []
    if channel:
        conditions.append(ChannelBindingRow.channel == channel)
    if target_kind:
        conditions.append(ChannelBindingRow.target_kind == target_kind)
    if target_id:
        conditions.append(ChannelBindingRow.target_id == target_id)
    if owner_user_id is not None:
        conditions.append(ChannelBindingRow.owner_user_id == owner_user_id)
    if enabled is not None:
        conditions.append(ChannelBindingRow.enabled == enabled)
    return conditions


def _identity_conditions(
    *, channel: str | None, user_id: UUID | None, trusted: bool | None
) -> list:
    conditions = []
    if channel:
        conditions.append(ChannelIdentityRow.channel == channel)
    if user_id is not None:
        conditions.append(ChannelIdentityRow.user_id == user_id)
    if trusted is not None:
        conditions.append(ChannelIdentityRow.trusted == trusted)
    return conditions


def _delivery_conditions(
    *, channel: str | None, status: str | None, event_id: int | None
) -> list:
    conditions = []
    if channel:
        conditions.append(_EVENT_DELIVERY.c.consumer_kind == channel)
    if status:
        conditions.append(_EVENT_DELIVERY.c.status == status)
    if event_id is not None:
        conditions.append(_EVENT_DELIVERY.c.event_id == event_id)
    return conditions

