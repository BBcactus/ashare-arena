"""清理过期的盘中命中行（analysis application，S2）。

`screen_live_hit` 一天约 80 拍 × 命中数，只服务「当天 + 最近几周对拍」；保留期
由 `SCREEN_LIVE_HIT_RETENTION_DAYS`（默认 30）控制，日终 16:38 按 `trade_date`
删更早的行。只删命中事实，不动 `kline_daily` / 事件流（事件是 append-only 审计）。
"""
from __future__ import annotations

from datetime import date, timedelta

from app.analysis.infrastructure.live_screen_store import SqlLiveScreenStore
from app.shared.kernel.time import now_cn, trade_date_of

DEFAULT_RETENTION_DAYS = 30


class PurgeScreenLiveHits:
    """按交易日整段删除：重跑删 0 行，不会误删当天数据。"""

    def __init__(
        self,
        store: SqlLiveScreenStore,
        *,
        retention_days: int = DEFAULT_RETENTION_DAYS,
    ) -> None:
        if retention_days < 1:
            raise ValueError("screen_live_hit 保留期至少 1 天")
        self._store = store
        self._retention_days = retention_days

    async def execute(self, *, today: date | None = None) -> dict[str, object]:
        day = today or trade_date_of(now_cn())
        cutoff = day - timedelta(days=self._retention_days)
        deleted = await self._store.purge_before(cutoff)
        return {
            "deleted": deleted,
            "cutoff": cutoff.isoformat(),
            "retention_days": self._retention_days,
        }
