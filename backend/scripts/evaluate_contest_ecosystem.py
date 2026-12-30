"""养蛊生态评估脚本（运维/回补）：对一场或全部 running 赛事执行 Phase 4 评估。

用法（在 backend/ 下）：

    .venv/bin/python -m scripts.evaluate_contest_ecosystem --contest-id 12
    .venv/bin/python -m scripts.evaluate_contest_ecosystem --contest-id 12 --trade-date 2026-12-30
    .venv/bin/python -m scripts.evaluate_contest_ecosystem --dry-run          # 全部 running，不落库

`--dry-run` 只做计算并打印结果，不写 `contest_ecosystem_snapshot`、不 commit。
脚本不会修改 `capital_account` 的任何金额/规则/排名。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import date

from app.competition.application.contest_ecosystem import EvaluateContestEcosystem
from app.competition.domain.models import ContestStatus
from app.competition.infrastructure.ecosystem_repository import SqlContestEcosystemRepository
from app.competition.infrastructure.sql_repository import SqlContestRepository
from app.shared.infra.db import session_scope


async def evaluate(
    *,
    contest_ids: list[int] | None,
    trade_date: date | None,
    dry_run: bool,
) -> list[dict]:
    results: list[dict] = []
    async with session_scope() as session:
        repo = SqlContestRepository(session)
        ecosystem = SqlContestEcosystemRepository(session)
        if contest_ids:
            ids = contest_ids
        else:
            contests = await repo.list_contests(status=ContestStatus.RUNNING, limit=200)
            ids = [int(c.id) for c in contests if c.id is not None]
        for contest_id in ids:
            result = await EvaluateContestEcosystem(repo, ecosystem).execute(
                contest_id,
                trade_date=trade_date,
                commit=not dry_run,
                persist=not dry_run,
            )
            results.append(result)
        if dry_run:
            await session.rollback()
    return results


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="养蛊生态评估（Phase 4）")
    parser.add_argument(
        "--contest-id",
        type=int,
        action="append",
        default=None,
        help="赛事 id；可重复传多次；不传则评估全部 running 赛事",
    )
    parser.add_argument(
        "--trade-date",
        type=str,
        default=None,
        help="评估交易日 YYYY-MM-DD；默认今天（北京时间）",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="只计算并打印，不写入快照、不 commit",
    )
    args = parser.parse_args(argv)
    day = date.fromisoformat(args.trade_date) if args.trade_date else None
    sys.stdout.reconfigure(encoding="utf-8")
    results = asyncio.run(
        evaluate(contest_ids=args.contest_id, trade_date=day, dry_run=args.dry_run)
    )
    print(json.dumps(results, ensure_ascii=False, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
