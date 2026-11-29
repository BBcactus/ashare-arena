"""计划状态历史：把 `audit_log` 里的状态变更拼成一条时间线（`docs/my-agent.md` §8）。

为什么读审计而不是新建历史表：改计划本来就属于「改变状态的操作」，项目已经规定
一律记审计（`docs/observability.md`）；再建一张 `plan_history` 等于同一个事实两份来源，
还得处理两处写入不一致。审计行已经带 `subject_id`（plan_id）、`created_at`、`detail`、
`actor_type/actor_id` 和 trace，缺的只是 `from/to/reason`——本片补在 `detail` 里。

执行过程：写审计时把 `X-Arena-Session`（`wake:{id}`）记进 `detail.session_id`，
读的时候按 session 回查 `run_record`，就能从「计划什么时候变的」跳到「哪一轮醒着时变的」。
回查用 `list_runs` 取该 agent 最近 N 轮；更早的轮次仍保留 `session_id`（可直接查 run），
只是 `run` 字段为空——不按时间窗硬猜，避免把变更安到错误的轮次上。
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any
from uuid import UUID

from app.agent.domain.models import PlanStatusChange
from app.agent.domain.ports import AgentRepositoryPort
from app.shared.events.domain.models import RunRecord
from app.shared.events.domain.ports import EventStorePort
from app.shared.kernel.time import to_beijing_iso

#: 回查 run 的窗口：足够覆盖最近几天的唤醒，又不至于把整张 run_record 拉出来
RUN_LOOKBACK = 100


def history_item(
    change: PlanStatusChange, run: RunRecord | None = None
) -> dict[str, Any]:
    return {
        "from": change.from_status,
        "to": change.to_status,
        "at": to_beijing_iso(change.at),
        "reason": change.reason,
        "actor_type": change.actor_type,
        "actor_id": change.actor_id,
        "session_id": change.session_id,
        "run": (
            None
            if run is None
            else {
                "session_id": run.session_id,
                "state": run.state,
                "outcome": run.outcome,
                "origin": run.origin,
                "access": run.access,
                "started_at": to_beijing_iso(run.started_at),
                "ended_at": (
                    to_beijing_iso(run.ended_at) if run.ended_at is not None else None
                ),
            }
        ),
    }


async def load_plan_history(
    agents: AgentRepositoryPort,
    *,
    agent_id: UUID,
    plan_ids: Sequence[str],
    events: EventStorePort | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """按 plan_id 分组返回状态历史（每组按时间升序）。"""
    if not plan_ids:
        return {}
    changes = await agents.list_plan_status_changes(plan_ids)
    runs: dict[str, RunRecord] = {}
    if events is not None and changes:
        runs = {
            run.session_id: run
            for run in await events.list_runs(agent_id, limit=RUN_LOOKBACK)
        }
    grouped: dict[str, list[dict[str, Any]]] = {plan_id: [] for plan_id in plan_ids}
    for change in changes:
        run = runs.get(change.session_id) if change.session_id else None
        grouped.setdefault(change.plan_id, []).append(history_item(change, run))
    return grouped
