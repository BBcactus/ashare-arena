"""流通股本落库用例：`securities.float_shares`（换手率的分母）。

为什么单独一个用例：股本既不在日线里、也不在任何榜单里——它是主数据的一列，但采集方式属于
行情（东财 clist 的流通市值 ÷ 最新价），生命周期也和主数据初始化不同：主数据靠一次性导入，
这一列靠每日刷新（送转、解禁之后分母会变）。

**只 UPDATE、不 INSERT**：这一跑拿得到股本，拿不到 `market / board / listed_date`。插一行半成品
主数据比不插更糟——kline 采集会把它当成「这只票已经有主数据了」，缺口就从「少一行」变成
「少一行但看不出来」。库里没有的代码写进 gap，等人工补主数据。
"""
from __future__ import annotations

from datetime import date

from app.marketdata.domain.ports import ShareCapitalPort, SyncRepository
from app.shared.kernel.errors import DataUnavailable
from app.shared.kernel.result import ToolResult, missing
from app.shared.kernel.time import now_cn, now_utc, trade_date_of

#: 覆盖度低于这个比例就当缺口报（正常只会差几只退市票，见 SyncStockFlows 的同款阈值）。
MIN_COVERAGE = 0.9


class SyncShareCapital:
    """全市场流通股本 → `securities.float_shares` / `float_shares_as_of`。"""

    def __init__(self, port: ShareCapitalPort, repo: SyncRepository) -> None:
        self._port = port
        self._repo = repo

    async def execute(self, *, trade_date: date | None = None) -> ToolResult:
        target = trade_date or trade_date_of(now_cn())
        ingested_at = now_utc()
        try:
            rows = await self._port.get_share_capital()
        except DataUnavailable as exc:
            return missing(f"流通股本取数失败：{exc}", as_of=ingested_at)
        if not rows:
            return missing("流通股本返回空（非交易日或上游限流）", as_of=ingested_at)
        updated, unknown = await self._repo.update_float_shares(
            rows, as_of_date=target, ingested_at=ingested_at
        )
        await self._repo.commit()
        coverage = updated / len(rows) if rows else 0.0
        gaps: list[str] = []
        if unknown:
            gaps.append(
                f"{len(unknown)} 只不在 securities 主数据里（{', '.join(unknown[:5])}）"
                "：股本没法落库，这些票的换手率会一直是空，需要补主数据"
            )
        if coverage < MIN_COVERAGE:
            gaps.append(f"流通股本只落到 {updated}/{len(rows)} 只（{coverage:.1%}）")
        # 直接构造 ToolResult：`ok()` 不接受 gap，传进去会掉进 extra 里静默丢掉（踩过）
        return ToolResult(
            fact={
                "trade_date": target.isoformat(),
                "upstream": len(rows),
                "updated": updated,
                "coverage": round(coverage, 4),
                "unknown": unknown[:20],
            },
            gap="；".join(gaps) or None,
            evidence="东财 clist/get（f21 流通市值 ÷ f2 最新价 = 流通股本）",
            as_of=ingested_at,
        )
