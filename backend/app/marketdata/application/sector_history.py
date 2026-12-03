"""按实际观测的历史成分重算本地板块成交额；不访问上游。"""

from datetime import date, datetime, time, timedelta

from app.marketdata.domain.ports import SyncRepository
from app.shared.kernel.errors import InvalidArgument
from app.shared.kernel.time import now_cn, now_utc, to_cn


class RebuildLocalSectorHistory:
    def __init__(self, repo: SyncRepository) -> None:
        self._repo = repo

    async def recent(self, *, days: int = 90, now: datetime | None = None) -> dict:
        moment = to_cn(now or now_cn())
        end = moment.date() if moment.time() >= time(15, 30) else moment.date() - timedelta(days=1)
        return await self.execute(end - timedelta(days=days), end, apply=True, now=moment)

    async def execute(
        self, start: date, end: date, *, apply: bool = False, now: datetime | None = None
    ) -> dict:
        moment = to_cn(now or now_cn())
        last_closed = (
            moment.date() if moment.time() >= time(15, 30) else moment.date() - timedelta(days=1)
        )
        if start > end or end > last_closed or (end - start).days > 3660:
            raise InvalidArgument("日期须为已收盘区间，起日不晚于止日，跨度最多 3660 天")
        result = await self._repo.rebuild_sector_daily_local(
            start, end, ingested_at=now_utc(), apply=apply
        )
        if apply:
            await self._repo.commit()
        return {**result, "from": start.isoformat(), "to": end.isoformat()}
