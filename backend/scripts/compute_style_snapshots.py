"""计算 agent 风格指纹快照（自主成长 Phase 3）。

用法（在 ``backend/`` 下）：

    python -m scripts.compute_style_snapshots
    python -m scripts.compute_style_snapshots --trade-date 2026-12-30 --window-days 20
    python -m scripts.compute_style_snapshots --agent-id <uuid>

按 ``(agent_id, trade_date, window_days)`` 幂等 upsert；重复运行不会多出行。
默认处理全部 active 且未删除的 agent；交易日缺省取最近有数据的一天。
不产生任何交易建议；无可靠导师映射时不输出数值相似度。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import uuid
from datetime import date, datetime
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from app.agent.application.style_evaluation import (
    DEFAULT_WINDOW_DAYS,
    ComputeStyleSnapshots,
)
from app.shared.infra.db import dispose_engine, session_scope
from app.shared.kernel.result import jsonable


def _parse_day(text: str) -> date:
    return datetime.strptime(text, "%Y-%m-%d").date()


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="计算 agent 风格指纹快照")
    parser.add_argument("--trade-date", default=None, help="评估截止交易日 YYYY-MM-DD")
    parser.add_argument("--agent-id", default=None, help="只计算指定 agent UUID")
    parser.add_argument(
        "--window-days", type=int, default=DEFAULT_WINDOW_DAYS, help="回看窗口（交易日）"
    )
    return parser.parse_args(argv)


async def _run(*, trade_date: date | None, agent_id: uuid.UUID | None, window_days: int) -> dict:
    try:
        async with session_scope() as session:
            return await ComputeStyleSnapshots(session).run(
                trade_date=trade_date,
                agent_id=agent_id,
                window_days=window_days,
            )
    finally:
        # 查询与释放连接池在同一事件循环，避免 asyncpg 关闭噪声。
        await dispose_engine()


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    result = asyncio.run(
        _run(
            trade_date=_parse_day(args.trade_date) if args.trade_date else None,
            agent_id=uuid.UUID(args.agent_id) if args.agent_id else None,
            window_days=args.window_days,
        )
    )
    print(json.dumps(jsonable(result), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
