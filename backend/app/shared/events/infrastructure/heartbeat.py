"""listener 心跳的 run 存活写入（`docs/agent-listener.md` §8、§12）。

listener 每 30 秒心跳时自报本机在跑的 `run_id`，服务端给这些 run 打
`last_heartbeat_at`。reaper 据此区分「还在跑」和「已经死了」——不再靠时间赌。
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app.shared.events.infrastructure.models import RunRecord as RunRecordRow


def touch_runs_stmt(*, agent_id: int, run_ids: Sequence[int], now: datetime) -> Any:
    """给 `agent_id` 名下仍 running 的 run 打心跳。

    三个条件一个都不能少：
    - `agent_id`：防越权，listener 只能报自己 agent 的 run；
    - `state == "running"`：防给已收尾的行打时间戳（那样它会永远「新鲜」）；
    - `id.in_()`：本体。
    """
    return (
        update(RunRecordRow)
        .where(
            RunRecordRow.agent_id == agent_id,
            RunRecordRow.id.in_(list(run_ids)),
            RunRecordRow.state == "running",
        )
        .values(last_heartbeat_at=now)
    )


class SqlRunHeartbeat:
    """`RunHeartbeatPort` 的 PostgreSQL 实现。"""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def touch_runs(
        self, *, agent_id: int, run_ids: Sequence[int], now: datetime
    ) -> int:
        """给 `agent_id` 名下仍 running 的 run 打心跳，返回实际更新行数。

        行数与 `run_ids` 不等说明 listener 报了个不存在（或已收尾）的 run，
        属于客户端状态漂移，值得在自检里提一句。
        """
        if not run_ids:
            return 0
        stmt = touch_runs_stmt(agent_id=agent_id, run_ids=run_ids, now=now)
        return (await self.session.execute(stmt)).rowcount or 0
