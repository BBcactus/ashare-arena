"""`SyncSectorDaily` 不得把「此刻的 clist 快照」写成历史日期。

2026-12-04 实证事故：`--what sector --date 2026-12-03` 写了 1063 行，成交额与 12-04
逐字相同（BK0475 两天都是 42,706,684,182），因为 clist 快照只有「此刻」这一份。
历史成交额/占比必须走 `scripts.backfill_sector_daily_history`（板块日 K）。
"""

from __future__ import annotations

from datetime import date
from typing import Any

import pytest

from app.marketdata.application.sync import SyncSectorDaily
from app.shared.kernel.errors import InvalidArgument


class _Port:
    async def get_sector_flow(self, kind: str) -> list[Any]:  # pragma: no cover - 不应被调用
        raise AssertionError("历史日期不应该打上游")


class _Repo:
    async def upsert_sector_daily(self, *args: Any, **kwargs: Any) -> int:  # pragma: no cover
        raise AssertionError("历史日期不应该写库")

    async def commit(self) -> None:  # pragma: no cover
        raise AssertionError("历史日期不应该 commit")


async def test_past_date_is_rejected() -> None:
    use_case = SyncSectorDaily(_Port(), _Repo())
    with pytest.raises(InvalidArgument) as excinfo:
        await use_case.execute(trade_date=date(2000, 1, 3))
    assert "backfill_sector_daily_history" in str(excinfo.value)
