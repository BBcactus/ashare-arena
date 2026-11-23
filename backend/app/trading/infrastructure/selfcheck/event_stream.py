"""事件流探针：`event` 还在进、`wake_queue` 没有积压成山、死信没有堆起来。

只读几句 SQL；不清理死信、不重放（那是另一个切片的事）。
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.shared.events.domain.liveness import (
    RUN_HARD_CAP_SECONDS,
    RUN_HEARTBEAT_GRACE_SECONDS,
)
from app.shared.events.infrastructure.sql_store import SqlEventStore
from app.shared.infra.db import session_scope
from app.shared.kernel.time import now_cn, now_utc, to_beijing_iso
from app.trading.domain.selfcheck import CheckResult, CheckStatus

# 单机模拟盘的唤醒队列正常秒级清空：积压过百说明消费侧（listener / 唤醒循环）卡住了。
EVENT_BACKLOG_WARN = 100
# 死信是个位数时可以人工看；10 条以上通常意味着同一批 agent 连续失败，需要先停手排查。
EVENT_DEAD_LETTER_WARN = 10
EVENT_QUERY_TIMEOUT_SECONDS = 5.0


def _orphan_note(
    *, orphan_wakes: int, orphan_policy: int, orphan_runs: int
) -> str:
    """三类孤儿里任意一类 > 0 就给一句可执行的清理提示。"""
    segments = []
    if orphan_wakes:
        segments.append(f"{orphan_wakes} 条唤醒")
    if orphan_policy:
        segments.append(f"{orphan_policy} 条订阅")
    if orphan_runs:
        segments.append(f"{orphan_runs} 条运行账")
    if not segments:
        return ""
    return f"其中 {'、'.join(segments)} 是孤儿（agent 已删），可跑 POST /wakes/reap 清理"


def evaluate_event_stream(
    *,
    backlog: int,
    dead: int,
    stale_runs: int = 0,
    orphan_wakes: int = 0,
    orphan_policy: int = 0,
    orphan_runs: int = 0,
) -> tuple[CheckStatus, str]:
    """按积压 / 死信条数给结论。阈值单独抽出来，边界值才好测。

    积压判据**只排除 `wake_queue` 孤儿**（`agent` 行已不存在的残留唤醒）：孤儿不是
    「系统处理不过来」，而是数据残留，拉响 warn 只会把真积压淹在噪声里。订阅
    （`wake_policy`）和运行账（`run_record`）的孤儿不占队列，不影响积压判据。
    死信判据不受影响。

    `stale_runs` 是**当前存活判据下该被代关的 run 数**（心跳过期 / 超硬上限）。正常
    跑 40 分钟的长任务心跳新鲜，不算 stale——判据按心跳而不是按运行时长，否则会一直
    报 warn。> 0 说明 reaper 没在跑或 listener 集体没了。
    """
    effective_backlog = max(backlog - orphan_wakes, 0)
    over_backlog = effective_backlog > EVENT_BACKLOG_WARN
    over_dead = dead > EVENT_DEAD_LETTER_WARN
    over_stale = stale_runs > 0
    note = _orphan_note(
        orphan_wakes=orphan_wakes,
        orphan_policy=orphan_policy,
        orphan_runs=orphan_runs,
    )
    if over_backlog or over_dead or over_stale:
        parts = [f"积压 {effective_backlog} 条"]
        if over_backlog:
            parts[0] += f"（>{EVENT_BACKLOG_WARN}）"
        dead_text = f"死信 {dead} 条"
        if over_dead:
            dead_text += f"（>{EVENT_DEAD_LETTER_WARN}）"
        parts.append(dead_text)
        if over_stale:
            parts.append(f"待回收运行 {stale_runs} 条（心跳已过期）")
        if note:
            parts.append(note)
        return "warn", "，".join(parts)
    detail = f"积压 {effective_backlog} 条，死信 {dead} 条"
    if note:
        detail = f"{detail}；{note}"
    return "ok", detail


class EventStreamSelfCheck:
    """event / wake_queue 查询抛异常 → fail；积压或死信超阈值 → warn。"""

    name = "event_stream"
    label = "事件流"

    def __init__(
        self,
        *,
        session_factory: Callable[
            [], AbstractAsyncContextManager[AsyncSession]
        ] = session_scope,
        timeout_seconds: float = EVENT_QUERY_TIMEOUT_SECONDS,
    ) -> None:
        self._session_factory = session_factory
        self._timeout = timeout_seconds

    async def run(self) -> CheckResult:
        try:
            async with asyncio.timeout(self._timeout):
                async with self._session_factory() as session:
                    latest = (
                        await session.execute(text("SELECT max(created_at) FROM event"))
                    ).scalar_one_or_none()
                    backlog = int(
                        (
                            await session.execute(
                                text(
                                    "SELECT count(*) FROM wake_queue "
                                    "WHERE status IN ('queued', 'claimed', 'running')"
                                )
                            )
                        ).scalar_one()
                    )
                    dead = int(
                        (
                            await session.execute(
                                text("SELECT count(*) FROM wake_queue WHERE status = 'dead'")
                            )
                        ).scalar_one()
                    )
                    # 孤儿：`agent` 行已经不存在（跨域没加 FK，硬删/库还原会留下残行）。
                    # 判据与 `SqlEventStore._orphan_where()` 同口径：不看软删。
                    orphans = int(
                        (
                            await session.execute(
                                text(
                                    "SELECT count(*) FROM wake_queue w "
                                    "WHERE NOT EXISTS (SELECT 1 FROM agent a WHERE a.id = w.agent_id)"
                                )
                            )
                        ).scalar_one()
                    )
                    # 订阅与运行账的孤儿：不占队列，但会让「谁订阅了 X」后台数出幽灵行
                    orphan_policy = int(
                        (
                            await session.execute(
                                text(
                                    "SELECT count(*) FROM wake_policy p "
                                    "WHERE NOT EXISTS (SELECT 1 FROM agent a WHERE a.id = p.agent_id)"
                                )
                            )
                        ).scalar_one()
                    )
                    orphan_runs = int(
                        (
                            await session.execute(
                                text(
                                    "SELECT count(*) FROM run_record r "
                                    "WHERE NOT EXISTS (SELECT 1 FROM agent a WHERE a.id = r.agent_id)"
                                )
                            )
                        ).scalar_one()
                    )
                    # 当前存活判据下该被代关的 run：与 ReapTimeouts 共用同一条判据
                    # （同一个 store 方法），不另写一份会漂的 SQL。
                    now = now_utc()
                    stale_runs = len(
                        await SqlEventStore(session).list_reapable_runs(
                            now=now,
                            grace_before=now
                            - timedelta(seconds=RUN_HEARTBEAT_GRACE_SECONDS),
                            hard_cap_before=now
                            - timedelta(seconds=RUN_HARD_CAP_SECONDS),
                        )
                    )
        except Exception as exc:  # noqa: BLE001 - 查询失败归到「事件流不可用」，只留类型名
            return CheckResult(
                name=self.name,
                label=self.label,
                status="fail",
                detail=f"事件流查询失败（{type(exc).__name__}）",
            )

        status, detail = evaluate_event_stream(
            backlog=backlog,
            dead=dead,
            stale_runs=stale_runs,
            orphan_wakes=orphans,
            orphan_policy=orphan_policy,
            orphan_runs=orphan_runs,
        )
        metrics: dict[str, Any] = {
            "backlog": backlog,
            # 扣掉孤儿后的「真积压」：结论按它判，明细也按它显示
            "backlog_effective": max(backlog - orphans, 0),
            "orphan_wakes": orphans,
            "orphan_policy": orphan_policy,
            "orphan_runs": orphan_runs,
            "dead": dead,
            # 心跳判据下该收的 run 数：> 0 说明 reaper 没在跑或 listener 集体失联
            "stale_runs": stale_runs,
        }
        if latest is not None:
            metrics["latest_event_at"] = to_beijing_iso(latest)
            metrics["idle_minutes"] = max(
                0, round((now_cn() - _aware(latest)).total_seconds() / 60)
            )
        return CheckResult(
            name=self.name,
            label=self.label,
            status=status,
            detail=detail,
            metrics=metrics,
        )


def _aware(value: datetime) -> datetime:
    """库里取出的 `created_at` 正常带时区；万一是 naive，按东八区解释再比。"""
    return value if value.tzinfo is not None else value.replace(tzinfo=now_cn().tzinfo)
