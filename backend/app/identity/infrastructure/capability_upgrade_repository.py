"""`agent_capability_upgrade` 的 PostgreSQL 仓储（身份域）。

只碰本域表 + 以 `table()` 只读投影查 `run_record.state`（判断认领 run 是否还在跑，
以决定未送达告知是否可以被新的 run 接管），不 import `shared.events` 的 ORM。

记录身份按**变化序列**：每 (agent, component) 基线 `seq=0`，之后每次真实变化
`seq = latest.seq + 1`；唯一口径是 `(agent_id, component, seq)`，因此 A→B→A→B
第二次 A→B 不会撞 `(from, to)` 唯一键，而同一状态连续重复心跳在应用层被跳过。
"""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from sqlalchemy import column, func, or_, select, table, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.identity.domain.capability_upgrade import (
    CapabilityUpgradeRecord,
)
from app.identity.infrastructure.models import AgentCapabilityUpgrade

#: 跨域只读投影：认领占用的 run 是否仍在 `running`（不在跑/已不存在 → 可被新 run 接管）。
_RUN_RECORD = table("run_record", column("id"), column("state"))

#: 单次认领附带的升级告知上限（防御异常积压把 prompt 撑大；正常 0–2 条）。
MAX_CLAIM_BATCH = 10

#: 单 agent 只读列表上限。
MAX_LIST_ROWS = 100


def _record(row: AgentCapabilityUpgrade) -> CapabilityUpgradeRecord:
    return CapabilityUpgradeRecord(
        id=row.id,
        agent_id=row.agent_id,
        component=row.component,
        from_version=row.from_version,
        to_version=row.to_version,
        observed_at=row.observed_at,
        seq=row.seq,
        source=row.source,
        claimed_run_id=row.claimed_run_id,
        claimed_at=row.claimed_at,
        delivered_at=row.delivered_at,
    )


class SqlCapabilityUpgradeRepository:
    """能力升级记录读写。事务由调用方（心跳 / 认领 / 收尾）统一提交。"""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def lock_component(self, *, agent_id: UUID, component: str) -> None:
        """同一 (agent, component) 的「读最新 → 写变化」串行化。

        `pg_advisory_xact_lock` 数据库级事务锁（多 worker 共享），持有到事务提交；
        多 listener / 并发心跳不会同时看到同一个 `latest` 而各写一行抖动记录。
        """
        key = f"capability-upgrade:{agent_id}:{component}"
        await self.session.execute(
            select(func.pg_advisory_xact_lock(func.hashtextextended(key, 0)))
        )

    async def latest(
        self, *, agent_id: UUID, component: str
    ) -> CapabilityUpgradeRecord | None:
        row = (
            await self.session.execute(
                select(AgentCapabilityUpgrade)
                .where(
                    AgentCapabilityUpgrade.agent_id == agent_id,
                    AgentCapabilityUpgrade.component == component,
                )
                # 最新 = 序列最大（不是 observed_at 最大：乱序旧心跳被应用层挡掉，
                # 同序号由唯一索引兜底，id 仅作同 seq 的历史回退）。
                .order_by(
                    AgentCapabilityUpgrade.seq.desc(),
                    AgentCapabilityUpgrade.id.desc(),
                )
                .limit(1)
            )
        ).scalar_one_or_none()
        return _record(row) if row is not None else None

    async def insert_baseline(
        self,
        *,
        agent_id: UUID,
        component: str,
        to_version: str,
        observed_at: datetime,
        source: str,
    ) -> int | None:
        """首次观测：只建基线（`from_version=NULL`），不算升级、不产生告知。

        `seq=0`；`ON CONFLICT DO NOTHING` 覆盖部分唯一索引
        `uq_agent_capability_upgrade_baseline` 与 `uq_agent_capability_upgrade_seq`
        （并发下只有一条基线落库）。
        """
        stmt = (
            pg_insert(AgentCapabilityUpgrade)
            .values(
                agent_id=agent_id,
                component=component,
                seq=0,
                from_version=None,
                to_version=to_version,
                observed_at=observed_at,
                source=source,
            )
            .on_conflict_do_nothing()
            .returning(AgentCapabilityUpgrade.id)
        )
        return (await self.session.execute(stmt)).scalar_one_or_none()

    async def insert_change(
        self,
        *,
        agent_id: UUID,
        component: str,
        from_version: str,
        to_version: str,
        seq: int,
        observed_at: datetime,
        source: str,
    ) -> CapabilityUpgradeRecord | None:
        """真实版本变化 A→B（含回滚）：写一条（`seq > 0`，按序列唯一）。

        唯一约束是 `uq_agent_capability_upgrade_seq (agent_id, component, seq)`：
        同一状态连续重复心跳由应用层跳过；离开后再次回到同一转换（A→B→A→B）拿到
        新 `seq`、照常写新记录。返回 None 仅表示该 seq 刚被并发事务写过（极端兜底），
        调用方不得再发事件或告知。
        """
        stmt = (
            pg_insert(AgentCapabilityUpgrade)
            .values(
                agent_id=agent_id,
                component=component,
                seq=seq,
                from_version=from_version,
                to_version=to_version,
                observed_at=observed_at,
                source=source,
            )
            .on_conflict_do_nothing()
            .returning(AgentCapabilityUpgrade.id)
        )
        new_id = (await self.session.execute(stmt)).scalar_one_or_none()
        if new_id is None:
            return None
        return CapabilityUpgradeRecord(
            id=new_id,
            agent_id=agent_id,
            component=component,
            from_version=from_version,
            to_version=to_version,
            observed_at=observed_at,
            seq=seq,
            source=source,
        )

    async def list_changes(
        self, *, agent_id: UUID, limit: int = MAX_LIST_ROWS
    ) -> list[CapabilityUpgradeRecord]:
        """只列真实升级（`from_version` 非空），新的在前；基线不进只读列表。"""
        rows = (
            await self.session.execute(
                select(AgentCapabilityUpgrade)
                .where(
                    AgentCapabilityUpgrade.agent_id == agent_id,
                    AgentCapabilityUpgrade.from_version.is_not(None),
                )
                .order_by(
                    AgentCapabilityUpgrade.observed_at.desc(),
                    AgentCapabilityUpgrade.id.desc(),
                )
                .limit(min(max(limit, 1), MAX_LIST_ROWS))
            )
        ).scalars()
        return [_record(row) for row in rows]

    async def claim_pending(
        self, *, agent_id: UUID, run_id: int, now: datetime
    ) -> list[CapabilityUpgradeRecord]:
        """给这条 run 认领未送达的升级告知（一次最多 `MAX_CLAIM_BATCH` 条）。

        只认领该 agent 的、真实升级（非基线）、尚未送达、且未被「仍在 running 的
        其它 run」占用的记录。被已关闭（失败/取消/超时/重排）run 占用的记录可被
        新的 run 直接接管 —— 所以未送达告知不会丢，也不会被多条 run 重复附上。
        """
        in_use = (
            select(_RUN_RECORD.c.id)
            .where(AgentCapabilityUpgrade.claimed_run_id == _RUN_RECORD.c.id)
            .where(_RUN_RECORD.c.state == "running")
            .exists()
        )
        ids = (
            await self.session.execute(
                select(AgentCapabilityUpgrade.id)
                .where(
                    AgentCapabilityUpgrade.agent_id == agent_id,
                    AgentCapabilityUpgrade.from_version.is_not(None),
                    AgentCapabilityUpgrade.delivered_at.is_(None),
                    or_(
                        AgentCapabilityUpgrade.claimed_run_id.is_(None),
                        ~in_use,
                    ),
                )
                .order_by(AgentCapabilityUpgrade.id.asc())
                .limit(MAX_CLAIM_BATCH)
                .with_for_update(skip_locked=True)
            )
        ).scalars().all()
        if not ids:
            return []
        rows = (
            await self.session.execute(
                update(AgentCapabilityUpgrade)
                .where(
                    AgentCapabilityUpgrade.id.in_(ids),
                    AgentCapabilityUpgrade.delivered_at.is_(None),
                )
                .values(claimed_run_id=run_id, claimed_at=now)
                .returning(AgentCapabilityUpgrade)
            )
        ).scalars().all()
        ordered = sorted(rows, key=lambda row: row.id)
        return [_record(row) for row in ordered]

    async def settle_delivered(self, *, run_id: int, now: datetime) -> int:
        """本轮成功送达（`record_delivery` outcome=completed）：标记已送达，不再重放。"""
        result = await self.session.execute(
            update(AgentCapabilityUpgrade)
            .where(
                AgentCapabilityUpgrade.claimed_run_id == run_id,
                AgentCapabilityUpgrade.delivered_at.is_(None),
                AgentCapabilityUpgrade.from_version.is_not(None),
            )
            .values(delivered_at=now)
        )
        # `Result` 的 rowcount 在类型存根上不属于基类（同 commitment_repository）
        return int(getattr(result, "rowcount", 0) or 0)

    async def release_claimed(self, *, run_id: int) -> int:
        """本轮明确失败/取消/超时/未执行收尾：释放占用，下一次唤醒重新告知。"""
        result = await self.session.execute(
            update(AgentCapabilityUpgrade)
            .where(
                AgentCapabilityUpgrade.claimed_run_id == run_id,
                AgentCapabilityUpgrade.delivered_at.is_(None),
            )
            .values(claimed_run_id=None, claimed_at=None)
        )
        return int(getattr(result, "rowcount", 0) or 0)
