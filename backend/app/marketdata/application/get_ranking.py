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
#: 端口没声明 `source_note` 时的兜底证据口径（东财适配器就是这个）。
_UPSTREAM_EVIDENCE = "东财 push2 clist/get（沪深京 A 股；涨跌幅/换手率 ÷100 转比例）"


class GetRanking:
    """全市场行情排行。走库还是走上游，由注入的端口决定（item 172）。

    - 盘后 15:30 之后：`LockedFirstRanking` → `DbRankingAdapter`，读 `kline_daily` 当日截面 +
      `securities.float_shares`，换手率在库内算（item 117 时这里还读上游，因为当时两件硬缺口都在：
      当日截面补不齐、`securities` 没有流通股本；两件都补齐了才切过来）；
    - 盘中：东财实时源。盘中那半根日线不是终值，读库会把「当时的价」当收盘价；
    - 换手率口径不在这里算（`domain/turnover.py` 一处实现），上游给的 f8 也只在盘中用。

    `evidence` 跟着实际走的那条路走（`source_note`），别在结果里写死上游。
    """

    def __init__(self, port: RankingPort) -> None:
        self._port = port

    def _evidence(self) -> str:
        return getattr(self._port, "source_note", _UPSTREAM_EVIDENCE)

    async def execute(
        self,
        *,
        sort: str = "change_pct",
        direction: str = "desc",
        page: int = 1,
        page_size: int = 20,
        count: int | None = None,
    ) -> ToolResult:
        evidence = self._evidence()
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
                return missing(str(exc), evidence=evidence)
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
                return missing(str(exc), evidence=evidence)
            items, total = result.items, result.total
            if total is None:
                total = (page - 1) * page_size + len(items)
                notes.append("上游未返回 total，总数为当前页推算下界")

        if not items:
            return missing("该页无数据（已到末尾 / 非交易日）", evidence=evidence)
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
                fact=fact, gap="；".join(notes), evidence=evidence, as_of=as_of
            )
        return ok(fact, evidence=evidence, as_of=as_of)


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
