"""watch 事件 / 量比条件的市场数据适配器（agent infrastructure 层）。

三个端口都包 marketdata 域的公开用例，agent application 不 import marketdata
infrastructure：

- `MarketWatchVolumeRatioAdapter` → `GetVolumeRatios`（东财 ulist `f10`，multiple）；
- `MarketWatchPoolAdapter` → `GetZtPool` / `GetZbPool`（首封 / 回封 / 单票炸板；
  15:05 后 `LockedFirstSnapshot` 读库，盘中读实时源且有 60s 进程缓存）；
- `MarketWatchSealAdapter` → `GetSealSlots`（本地 `seal_snapshot` 当日五拍，
  只读库，用于封单比骤降）。

上游不可用 / 池子拿不到时，量比/封单缺失由评估器记 gap，池子按张记
`zt_unavailable` / `zb_unavailable`——**不返回「空池 / 空量比」冒充事实**
（缺数据不当 0，宁可不报也不伪造事件）；一张池子失败不丢另一张的命中。
"""
from __future__ import annotations

from collections.abc import Sequence
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from app.agent.domain.watch import (
    WatchPoolBatch,
    WatchPoolState,
    WatchSealPoint,
    WatchSectorSnapshot,
)
from app.marketdata.application.board_history import GetSealSlots
from app.marketdata.application.get_snapshot import GetZbPool, GetZtPool
from app.marketdata.application.get_volume_ratios import GetVolumeRatios
from app.marketdata.application.watch_facts import (
    GetWatchSectorFacts,
    GetWatchStockFacts,
)
from app.shared.kernel.errors import DomainError
from app.shared.kernel.time import trade_date_of


class MarketWatchVolumeRatioAdapter:
    """批量量比（multiple，2.0 = 2 倍）；拿不到的代码不进返回。"""

    def __init__(self, ratios: GetVolumeRatios) -> None:
        self._ratios = ratios

    async def get_volume_ratios(self, codes: Sequence[str]) -> dict[str, Decimal]:
        if not codes:
            return {}
        return await self._ratios.execute(list(codes))


class MarketWatchPoolAdapter:
    """涨停池 / 炸板池成员状态（按评估时刻所在的交易日取）。"""

    def __init__(self, zt_pool: GetZtPool, zb_pool: GetZbPool) -> None:
        self._zt_pool = zt_pool
        self._zb_pool = zb_pool

    async def get_pool_states(
        self, codes: Sequence[str], *, as_of: datetime
    ) -> WatchPoolBatch:
        wanted = {str(code).strip() for code in codes if str(code).strip()}
        if not wanted:
            return WatchPoolBatch()
        day = trade_date_of(as_of)
        states: dict[str, WatchPoolState] = {}
        zt_rows, zt_available = await self._rows(
            self._zt_pool, day=day, as_of=as_of
        )
        seen: dict[str, WatchPoolState] = {}
        for row in zt_rows:
            code = _text(row.get("code"))
            if code not in wanted:
                continue
            seen[code] = WatchPoolState(
                code=code,
                name=_text(row.get("name")),
                in_limit_up_pool=True,
                in_broken_pool=False,
                break_count=_int_or_none(row.get("break_count")),
            )
        zb_rows, zb_available = await self._rows(
            self._zb_pool, day=day, as_of=as_of
        )
        for row in zb_rows:
            code = _text(row.get("code"))
            if code not in wanted:
                continue
            previous = seen.get(code)
            seen[code] = WatchPoolState(
                code=code,
                name=(previous.name if previous else "") or _text(row.get("name")),
                in_limit_up_pool=bool(previous.in_limit_up_pool) if previous else False,
                in_broken_pool=True,
                break_count=previous.break_count if previous else None,
            )
        states.update(seen)
        return WatchPoolBatch(
            states=states,
            zt_unavailable=not zt_available,
            zb_unavailable=not zb_available,
        )

    async def _rows(
        self,
        pool: GetZtPool | GetZbPool,
        *,
        day: date,
        as_of: datetime,
    ) -> tuple[list[dict], bool]:
        try:
            result = await pool.execute(trade_date=day, now=as_of)
        except DomainError:
            return [], False
        if not result.ok or not isinstance(result.fact, dict):
            return [], False
        stocks = result.fact.get("stocks")
        return (list(stocks) if isinstance(stocks, list) else []), True


class MarketWatchSealAdapter:
    """当日封单快照时点（本地库，无上游调用）。"""

    def __init__(self, slots: GetSealSlots) -> None:
        self._slots = slots

    async def get_seal_slots(
        self, codes: Sequence[str], *, trade_date: date
    ) -> dict[str, list[WatchSealPoint]]:
        if not codes:
            return {}
        raw = await self._slots.execute(list(codes), trade_date=trade_date)
        out: dict[str, list[WatchSealPoint]] = {}
        for code, rows in raw.items():
            out[code] = [
                WatchSealPoint(
                    slot=_text(row.get("slot")),
                    ts=row.get("ts") if isinstance(row.get("ts"), datetime) else None,
                    seal_ratio=_decimal(row.get("seal_ratio")),
                )
                for row in rows
                if isinstance(row, dict)
            ]
        return out


def _text(value: object) -> str:
    return str(value or "").strip()


def _int_or_none(value: object) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, str)):
        try:
            return int(value.strip()) if isinstance(value, str) else value
        except ValueError:
            return None
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return None


def _decimal(value: object) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        amount = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        return None
    return amount if amount.is_finite() else None


class MarketWatchStockFactsAdapter:
    """watch 个股本地事实（MA5 所需昨收序列 / 昨日连板高度）。"""

    def __init__(self, facts: GetWatchStockFacts) -> None:
        self._facts = facts

    async def get_ma_closes(
        self, codes: Sequence[str], *, as_of: datetime
    ) -> dict[str, tuple[Decimal, ...]]:
        return await self._facts.get_ma_closes(codes, as_of=as_of)

    async def get_prev_limit_days(
        self, codes: Sequence[str], *, as_of: datetime
    ) -> dict[str, int]:
        return await self._facts.get_prev_limit_days(codes, as_of=as_of)


class MarketWatchSectorAdapter:
    """watch 板块快照（最新/上一拍 tick 聚合 + 名称）。"""

    def __init__(self, facts: GetWatchSectorFacts) -> None:
        self._facts = facts

    async def get_sector_snapshots(
        self, codes: Sequence[str], *, as_of: datetime
    ) -> dict[str, WatchSectorSnapshot]:
        raw = await self._facts.get_sector_snapshots(codes, as_of=as_of)
        out: dict[str, WatchSectorSnapshot] = {}
        for code, row in raw.items():
            stamp = row.get("as_of")
            if not isinstance(stamp, datetime):
                continue
            out[code] = WatchSectorSnapshot(
                code=code,
                name=_text(row.get("name")),
                as_of=stamp,
                main_net=_decimal(row.get("main_net")),
                main_net_prev=_decimal(row.get("main_net_prev")),
                change_pct=_decimal(row.get("change_pct")),
                main_pct=_decimal(row.get("main_pct")),
                speed_pct=_decimal(row.get("speed_pct")),
            )
        return out
