"""按每日成分快照补算本地板块水位。默认 dry-run；--apply 才写入。

不联网，不拿当前成分倒填过去，不覆盖 sector_daily 官方口径。
python -m scripts.backfill_sector_local_history --from 2026-11-01 --to 2026-12-02
"""

import argparse
import asyncio
import json
from datetime import date

from app.marketdata.application.sector_history import RebuildLocalSectorHistory
from app.marketdata.infrastructure.sync_repository import SqlSyncRepository
from app.shared.infra.db import session_scope


async def run(start: date, end: date, apply: bool) -> dict:
    async with session_scope() as session:
        return await RebuildLocalSectorHistory(SqlSyncRepository(session)).execute(
            start, end, apply=apply
        )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--from", dest="start", type=date.fromisoformat, required=True)
    parser.add_argument("--to", dest="end", type=date.fromisoformat, required=True)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    print(
        json.dumps(
            asyncio.run(run(args.start, args.end, args.apply)), ensure_ascii=False, default=str
        )
    )


if __name__ == "__main__":
    main()
