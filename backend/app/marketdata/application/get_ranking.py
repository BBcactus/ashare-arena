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
    def __init__(self, port: RankingPort) -> None:
        self._port = port

    async def execute(
        self, *, count: int = 100, sort: str = "change_pct", direction: str = "desc"
    ) -> ToolResult:
        if sort not in SORTS:
            raise InvalidArgument(f"sort 仅支持 {sorted(SORTS)}")
        if direction not in DIRECTIONS:
            raise InvalidArgument("direction 仅支持 asc / desc")
        if not 1 <= count <= 500:
            raise InvalidArgument("count 必须在 1..500")
        try:
            items = await self._port.get_ranking(
                sort=sort, direction=direction, count=count
            )
        except DataUnavailable as exc:
            return missing(str(exc), evidence=_EVIDENCE)
        if not items:
            return missing("全市场行情排行为空（非交易日 / 数据源未返回）", evidence=_EVIDENCE)
        fact = {
            "count": len(items),
            "sort": sort,
            "direction": direction,
            "items": [item.to_payload() for item in items],
        }
        as_of = max(item.as_of for item in items)
        gap = _missing_gap(items)
        if gap is not None:
            return ToolResult(fact=fact, gap=gap, evidence=_EVIDENCE, as_of=as_of)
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
