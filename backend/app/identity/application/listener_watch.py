"""执行端失联巡检（item 204）：心跳停了太久 → 判失联并在事件中枢留痕、喊 owner。

**为什么要有**：2026-11-25 00:02:55，agent 4（awu-beta）的 listener 静默死亡——日志里
既没有 traceback 也没有退出行，进程就这么没了，平台只有「在线/离线」这一层观测，
没人发现，直到 owner 手工重装。在线判定只服务展示，不负责喊人，所以这里补一条巡检。

四条设计取舍：

1. **不落新表**。失联与否由 `bridge_channel.last_seen_at` + 阈值即时算出
   （`presence.classify_listener`，与 `/my/agents` 同一个函数），再存一份就是同一事实
   两个真源，必然漂移。历史记录交给事件中枢：append-only、可查、可回放。
2. **一轮失联只喊一次**。`dedupe_key` 用「失联起点」（= 最后心跳时刻）拼，同一次失联
   里巡检每分钟跑一遍也只落一条事件（`event.dedupe_key` 唯一索引挡住），站内信沿用
   同一个 key（`notification.dispatch`）也就只发一条。执行端回来了、下次又死了 → 最后
   心跳变了 → 新的 episode，新的告警。
3. **平台不能远程拉起本机进程**。真正的「自动恢复」是本机 `run.cmd` 的看门狗循环
   （`agent.listener.installer` 生成）；平台这侧只能判定、留痕、喊人，所以文案里
   不写「已重启」，只说「已告警 / 需要人工处理」。
4. **巡检自己不能把主进程带崩**。调度器已经兜了一层异常（`DataScheduler._run_interval`），
   但这里还是逐 agent try/except：一个 agent 的脏数据不该让整轮巡检停摆。
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, Protocol
from uuid import UUID

from app.identity.application.presence import (
    DEFAULT_KIND,
    STATE_LOST,
    classify_listener,
    lost_after_seconds,
    manual_after_seconds,
)
from app.shared.events.domain.models import NewEvent
from app.shared.events.domain.ports import EventStorePort
from app.shared.kernel.time import now_utc, to_beijing_iso

logger = logging.getLogger(__name__)

#: 事件类型（`docs/event-catalog.md` 是唯一事实来源，改这里先改文档）
LISTENER_LOST_TYPE = "system.listener_lost"
#: 事件来源：调度器产出的规则事件（不是 agent 行为，也不是人）
ORIGIN_SCHEDULER = "scheduler"


class ListenerChannelPort(Protocol):
    """巡检只需要「某种 kind 的全部通道行」+ commit；不引入整个身份仓储。"""

    async def list_channels_by_kind(self, *, kind: str) -> dict[int, Any]: ...

    async def commit(self) -> None: ...


def lost_dedupe_key(agent_id: UUID, last_seen_at: datetime) -> str:
    """失联 episode 的幂等键：`system.listener_lost:<agent>:<最后心跳 ISO>`。

    不带巡检轮次的时间：同一轮失联每轮都会重算，带上时间就等于每轮都发一条。
    最后心跳是天然的 episode 标识——它变了说明执行端中间回来过。
    """
    return f"{LISTENER_LOST_TYPE}:{agent_id}:{last_seen_at.isoformat()}"


class WatchListeners:
    """后台巡检用例：一轮 = 读全部 listener 通道 → 判失联 → 落事件。

    注册在 `DataScheduler` 的 interval job 上（`main.py` 的 `"listener-watch"`），
    间隔与阈值都走 `Settings`（`listener_watch_interval_seconds` / `listener_lost_threshold_seconds`）。
    """

    def __init__(
        self,
        repo: ListenerChannelPort,
        store: EventStorePort,
        *,
        now: datetime | None = None,
        lost_after: float | None = None,
        manual_after: float | None = None,
    ) -> None:
        self._repo = repo
        self._store = store
        self._now = now
        self._lost_after = lost_after
        self._manual_after = manual_after

    async def execute(self) -> dict[str, int]:
        """返回本轮统计（调度器会把它写进 `task_run` 结果，后台可查）。"""
        at = self._now or now_utc()
        lost_after = self._lost_after if self._lost_after is not None else lost_after_seconds()
        manual_after = (
            self._manual_after if self._manual_after is not None else manual_after_seconds()
        )
        rows = await self._repo.list_channels_by_kind(kind=DEFAULT_KIND)
        stats = {"checked": 0, "lost": 0, "manual": 0, "alerted": 0, "failed": 0}
        for agent_id, row in rows.items():
            stats["checked"] += 1
            try:
                liveness = classify_listener(
                    getattr(row, "last_seen_at", None),
                    now=at,
                    lost_after_seconds=lost_after,
                    manual_after_seconds=manual_after,
                )
                if liveness.state != STATE_LOST:
                    continue
                stats["lost"] += 1
                if liveness.need_manual:
                    stats["manual"] += 1
                last_seen = row.last_seen_at
                _, created = await self._store.append(
                    NewEvent(
                        type=LISTENER_LOST_TYPE,
                        subject_type="agent",
                        subject_id=str(agent_id),
                        payload={
                            "agent_id": agent_id,
                            "last_seen_at": to_beijing_iso(last_seen),
                            "silent_seconds": liveness.silent_seconds,
                            "lost_after_seconds": int(lost_after),
                            "need_manual": liveness.need_manual,
                        },
                        dedupe_key=lost_dedupe_key(agent_id, last_seen),
                        origin=ORIGIN_SCHEDULER,
                        as_of=at,
                    )
                )
                if created:
                    stats["alerted"] += 1
                    logger.warning(
                        "执行端失联：agent %s 最后心跳 %s（静默 %s 秒）",
                        agent_id,
                        to_beijing_iso(last_seen),
                        liveness.silent_seconds,
                    )
            except Exception:
                stats["failed"] += 1
                logger.warning("巡检 agent %s 失败", agent_id, exc_info=True)
        await self._repo.commit()
        return stats


__all__ = [
    "LISTENER_LOST_TYPE",
    "ORIGIN_SCHEDULER",
    "ListenerChannelPort",
    "WatchListeners",
    "lost_dedupe_key",
]
