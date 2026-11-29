"""listener 心跳的 run 存活写入（`docs/agent-listener.md` §8、§12）。

listener 每 30 秒心跳时自报本机在跑的 `run_id`，服务端给这些 run 打
`last_heartbeat_at`。reaper 据此区分「还在跑」和「已经死了」——不再靠时间赌。

item 111 / S3 起，心跳还带每个 run 的**累计 token**（`run_tokens`），落
`run_record.token_live`：一轮 20 分钟的研究在收尾前 owner 也能看到烧了多少。
这一列只作进度展示，不写 `token_billed`——预算分子以 `wake.done` 报账为准，
心跳半截数字不该被当成账。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import case, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.shared.events.infrastructure.models import RunRecord as RunRecordRow


def touch_runs_stmt(
    *,
    agent_id: UUID,
    run_ids: Sequence[int],
    now: datetime,
    tokens: Mapping[int, int] | None = None,
) -> Any:
    """给 `agent_id` 名下仍 running 的 run 打心跳。

    三个条件一个都不能少：
    - `agent_id`：防越权，listener 只能报自己 agent 的 run；
    - `state == "running"`：防给已收尾的行打时间戳（那样它会永远「新鲜」）；
    - `id.in_()`：本体。

    `tokens` 非空时同一条 UPDATE 里按 run 写 `token_live`（CASE 投影，避免
    「先时间戳、再逐个 token」两段写出现半成功）。不在 `tokens` 里的 run 保持原值。
    """
    values: dict[str, Any] = {"last_heartbeat_at": now}
    if tokens:
        values["token_live"] = case(
            {int(run_id): int(value) for run_id, value in tokens.items()},
            value=RunRecordRow.id,
            else_=RunRecordRow.token_live,
        )
    return (
        update(RunRecordRow)
        .where(
            RunRecordRow.agent_id == agent_id,
            RunRecordRow.id.in_(list(run_ids)),
            RunRecordRow.state == "running",
        )
        .values(**values)
    )


class SqlRunHeartbeat:
    """`RunHeartbeatPort` 的 PostgreSQL 实现。"""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def touch_runs(
        self,
        *,
        agent_id: UUID,
        run_ids: Sequence[int],
        now: datetime,
        tokens: Mapping[int, int] | None = None,
    ) -> int:
        """给 `agent_id` 名下仍 running 的 run 打心跳，返回实际更新行数。

        行数与 `run_ids` 不等说明 listener 报了个不存在（或已收尾）的 run，
        属于客户端状态漂移，值得在自检里提一句。
        """
        if not run_ids:
            return 0
        stmt = touch_runs_stmt(agent_id=agent_id, run_ids=run_ids, now=now, tokens=tokens)
        return (await self.session.execute(stmt)).rowcount or 0
