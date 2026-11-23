"""全市场行情排行用例：按指定字段排序返回沪深京 A 股列表。

数字归工具：缺失字段写 gap，绝不填 0；数据源异常不抛到路由。
"""
from __future__ import annotations

from app.marketdata.domain.models import RankingItem
from app.marketdata.domain.ports import RankingPort
from app.shared.kernel.errors import DataUnavailable, InvalidArgument
from app.shared.kernel.result import ToolResult, missing, ok

SORTS = {"change_pct", "volume", "amount", "turnover_rate"}
DIRECTIONS = {"asc", "desc"}
_FIELDS = ("price", "change_pct", "volume", "amount", "turnover_rate")
_EVIDENCE = "东财 push2 clist/get（沪深京 A 股；涨跌幅/换手率 ÷100 转比例）"


class GetRanking:
    """排行仍读上游（item 117 审计结论，不是图省事）。

    想读的库其实是有的（`kline_daily` 截面有涨跌幅/量额，alpha 索引只扫 5000 行），但两个硬缺口：
    ①`kline_daily` 当日截面长期不齐——全市场 5900 只按 0.9s/只节流要 1.5 小时，日更任务单次预算只有
    15 分钟（`KLINE_TASK_BUDGET_SECONDS`），当日只能补到约 1/6，用它排行会默默缺票；
    ②换手率要流通股本，`securities` 里没有这一列。
    两件事都属于采集片的活（盘后一次全市场 clist 快照 + 股本列），补齐后再切 DB-first。
    在这里先只降轮询：前端收盘后不再 3 秒拉一次（见 `frontend/src/lib/queries.ts` 的 useMarketLive）。
    """

    def __init__(self, port: RankingPort) -> None:
        self._port = port

    async def execute(
        self,
        *,
        sort: str = "change_pct",
        direction: str = "desc",
        page: int = 1,
        page_size: int = 20,
        count: int | None = None,
    ) -> ToolResult:
        if sort not in SORTS:
            raise InvalidArgument(f"sort 仅支持 {sorted(SORTS)}")
        if direction not in DIRECTIONS:
            raise InvalidArgument("direction 仅支持 asc / desc")

        notes: list[str] = []
        if count is not None:  # 旧签名：单页取前 count 条，最大 500
            if not 1 <= count <= 500:
                raise InvalidArgument("count 必须在 1..500")
            try:
                items = await self._port.get_ranking(
                    sort=sort, direction=direction, count=count
                )
            except DataUnavailable as exc:
                return missing(str(exc), evidence=_EVIDENCE)
            total: int | None = len(items)
            page, page_size = 1, count
        else:
            if page < 1:
                raise InvalidArgument("page 必须 ≥ 1")
            if not 1 <= page_size <= 100:
                raise InvalidArgument("page_size 必须在 1..100")
            try:
                result = await self._port.get_ranking_page(
                    sort=sort, direction=direction, page=page, page_size=page_size
                )
            except DataUnavailable as exc:
                return missing(str(exc), evidence=_EVIDENCE)
            items, total = result.items, result.total
            if total is None:
                total = (page - 1) * page_size + len(items)
                notes.append("上游未返回 total，总数为当前页推算下界")

        if not items:
            return missing("该页无数据（已到末尾 / 非交易日）", evidence=_EVIDENCE)
        fact = {
            "count": len(items),
            "total": total,
            "sort": sort,
            "direction": direction,
            "page": page,
            "page_size": page_size,
            "items": [item.to_payload() for item in items],
        }
        as_of = max(item.as_of for item in items)
        gap = _missing_gap(items)
        if gap is not None:
            notes.insert(0, gap)
        if notes:
            return ToolResult(
                fact=fact, gap="；".join(notes), evidence=_EVIDENCE, as_of=as_of
            )
        return ok(fact, evidence=_EVIDENCE, as_of=as_of)


def _missing_gap(items: list[RankingItem]) -> str | None:
    """统计缺字段的条数；全都有值返回 None。"""
    parts = []
    for name in _FIELDS:
        n = sum(1 for item in items if getattr(item, name) is None)
        if n:
            parts.append(f"{name}({n})")
    if not parts:
        return None
    return f"部分记录缺字段（按条数）：{'、'.join(parts)}"
