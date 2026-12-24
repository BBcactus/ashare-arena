"""平台能力升级记录与 Agent 升级告知的用例（身份域 application）。

- `RecordCapabilityUpgrades`：心跳同事务记录真实版本变化（首次基线、幂等、A→B 含回滚）。
  每写一条真实变化发一条 `agent.capability_upgraded` 事件（`wake_agents=False`，只落库，
  不额外唤醒、不占唤醒预算）。去重按**版本变化序列**（`seq` 递增）而非 `(from, to)`
  二元组：同一状态连续重复心跳只记一次、不重复事件/告知；离开后再次回到同一转换
  （A→B→A→B）是新的变化，照常记一条并发新事件（事件 dedupe_key 带 `seq`）。
  `observed_at` 早于最新记录的乱序心跳不推进、不回退 latest，宁可不记也不造假。
- `ClaimCapabilityNotices`：某条 run 认领该 agent 未送达的升级告知，挂到本轮唤醒回执
  （`item["capability_upgrades"]`），由 listener 的 prompt 动态段在下一次正常唤醒时
  展示一次。不依赖订阅、不额外唤醒、不占预算。
- `SettleCapabilityNotices`：本轮真正成功送达（`record_delivery` outcome=completed）才
  标记 `delivered_at`，不再重放。
- `ReleaseCapabilityNotices`：本轮失败/取消/超时/未执行收尾后释放占用，下一次唤醒再告知。
- `ListCapabilityUpgrades`：用户端 / 管理端详情只读升级记录（不含基线）。
"""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from app.identity.domain.capability_upgrade import (
    COMPONENT_LISTENER,
    COMPONENT_SKILL,
    COMPONENTS,
    SOURCE_HEARTBEAT,
    CapabilityUpgradeRecord,
    clean_version,
    component_label,
    describe_upgrade,
    notice_payload,
    upgrade_payload,
)
from app.identity.infrastructure.capability_upgrade_repository import (
    MAX_LIST_ROWS,
    SqlCapabilityUpgradeRepository,
)
from app.shared.events.application.publish import PublishEvent
from app.shared.events.domain.catalog import CAPABILITY_UPGRADED_TYPE
from app.shared.events.domain.models import NewEvent
from app.shared.kernel.time import now_utc, to_beijing_iso

#: 平台内部观测来源（`agent.*` 定向只投给主角；`system` 是受信服务身份）。
_ORIGIN_SYSTEM = "system"


def capability_upgrade_dedupe_key(
    agent_id: UUID,
    component: str,
    seq: int,
    from_version: str,
    to_version: str,
) -> str:
    """与表唯一索引 `(agent, component, seq)` 同口径的事件去重键。

    带 `seq` 而不是只带 `from->to`：同一转换在不同时间再次发生（A→B→A→B 的第二次
    A→B）是新事件，不能被首次的 dedupe_key 吞掉；同一 seq 重放仍只有一条事件。
    """
    return (
        f"{CAPABILITY_UPGRADED_TYPE}:{agent_id}:{component}:{seq}:"
        f"{from_version}->{to_version}"
    )


class RecordCapabilityUpgrades:
    """心跳入口调用：观察 `listener` 与 `skill` 版本，记录真实变化并发升级事件。"""

    def __init__(
        self,
        repo: SqlCapabilityUpgradeRepository,
        publish: PublishEvent,
        *,
        source: str = SOURCE_HEARTBEAT,
    ) -> None:
        self.repo = repo
        self.publish = publish
        self.source = source

    async def execute(
        self,
        *,
        agent_id: UUID,
        listener_version: object = "",
        skill_version: object = "",
        observed_at: datetime | None = None,
    ) -> list[CapabilityUpgradeRecord]:
        at = observed_at or now_utc()
        versions = {
            COMPONENT_SKILL: clean_version(skill_version),
            COMPONENT_LISTENER: clean_version(listener_version),
        }
        changes: list[CapabilityUpgradeRecord] = []
        for component in COMPONENTS:
            version = versions[component]
            if not version:
                # 老 listener 不报该组件 / 脏版本串：不建基线也不推进，绝不猜。
                continue
            await self.repo.lock_component(agent_id=agent_id, component=component)
            latest = await self.repo.latest(agent_id=agent_id, component=component)
            if latest is None:
                # 首次观测只建基线（from_version=NULL）：不是升级，不产生告知。
                await self.repo.insert_baseline(
                    agent_id=agent_id,
                    component=component,
                    to_version=version,
                    observed_at=at,
                    source=self.source,
                )
                continue
            if at < latest.observed_at:
                # 乱序心跳（时间早于最新记录，如多 listener 迟到重放）：不推进、
                # 不回退 latest，也不写与序列时间矛盾的假记录；宁可不记也不造假。
                continue
            if latest.to_version == version:
                # 重复同版本心跳：幂等，不写记录、不发事件。
                continue
            record = await self.repo.insert_change(
                agent_id=agent_id,
                component=component,
                from_version=latest.to_version,
                to_version=version,
                seq=latest.seq + 1,
                observed_at=at,
                source=self.source,
            )
            if record is None:
                # 该 seq 刚被并发事务写过（唯一约束兜底）：不重复记录/通知。
                continue
            changes.append(record)
            await self._publish_change(record, now=at)
        return changes

    async def _publish_change(
        self, record: CapabilityUpgradeRecord, *, now: datetime
    ) -> None:
        from_version = record.from_version or ""
        assert record.from_version is not None  # 只有真实变化（非基线）才发事件
        await self.publish.execute(
            NewEvent(
                type=CAPABILITY_UPGRADED_TYPE,
                subject_type="agent",
                subject_id=str(record.agent_id),
                payload={
                    "agent_id": str(record.agent_id),
                    "component": record.component,
                    "component_label": component_label(record.component),
                    "from_version": record.from_version,
                    "to_version": record.to_version,
                    "observed_at": to_beijing_iso(record.observed_at),
                    "source": record.source,
                    "summary": describe_upgrade(
                        record.component, from_version, record.to_version
                    ),
                },
                dedupe_key=capability_upgrade_dedupe_key(
                    record.agent_id,
                    record.component,
                    record.seq,
                    record.from_version,
                    record.to_version,
                ),
                origin=_ORIGIN_SYSTEM,
                as_of=record.observed_at,
            ),
            now=now,
            commit=False,
            wake_agents=False,
        )


class ClaimCapabilityNotices:
    """一条 run 认领该 agent 未送达的升级告知（返回给 `/wakes/claim` 挂到 item）。"""

    def __init__(self, repo: SqlCapabilityUpgradeRepository) -> None:
        self.repo = repo

    async def execute(
        self, *, agent_id: UUID, run_id: int, now: datetime | None = None
    ) -> list[dict[str, object]]:
        rows = await self.repo.claim_pending(
            agent_id=agent_id, run_id=run_id, now=now or now_utc()
        )
        return [notice_payload(row) for row in rows]


class SettleCapabilityNotices:
    """本轮成功送达（`record_delivery` outcome=completed）：标记已送达，不再重放。"""

    def __init__(self, repo: SqlCapabilityUpgradeRepository) -> None:
        self.repo = repo

    async def execute(
        self, *, run_id: int, now: datetime | None = None
    ) -> int:
        return await self.repo.settle_delivered(run_id=run_id, now=now or now_utc())


class ReleaseCapabilityNotices:
    """本轮失败/取消/超时/未执行：释放占用，下一次正常唤醒重新告知。"""

    def __init__(self, repo: SqlCapabilityUpgradeRepository) -> None:
        self.repo = repo

    async def execute(self, *, run_id: int) -> int:
        return await self.repo.release_claimed(run_id=run_id)


class ListCapabilityUpgrades:
    """只读：某 agent 的升级记录（不含首次基线），用户端 / 管理端详情共用。"""

    def __init__(self, repo: SqlCapabilityUpgradeRepository) -> None:
        self.repo = repo

    async def execute(
        self, *, agent_id: UUID, limit: int = MAX_LIST_ROWS
    ) -> list[dict[str, object]]:
        rows = await self.repo.list_changes(agent_id=agent_id, limit=limit)
        return [upgrade_payload(row) for row in rows]
