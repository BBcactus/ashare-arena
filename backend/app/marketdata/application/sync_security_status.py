"""盘前 ST 状态刷新用例（选股 S1，设计 §4.2）。

08:30 只取东财风险警示板（`fs=m:0+f:4,m:1+f:4`，约 100–200 只），把当天新戴帽的票
`securities.is_st` 翻正；完整列表时顺带把已脱帽的票清回非 ST。名称/板块/股本的
全量刷新留给 15:06 的 `security-master`（盘前只需要 ST 正确，不需要全市场 59 页）。

安全规则：上游失败或返回被截断（`complete=False`）时**只置 true、不清 false**。
否则一次上游抖动会把全市场 ST 洗成非 ST，选股静默漏排——比漏更新更严重。
"""
from __future__ import annotations

import logging
from datetime import date

from app.marketdata.application.sync_stock_status_history import SyncStockStatusHistory
from app.marketdata.domain.gap import EXPECTED_SKIP_GAP_KIND
from app.marketdata.domain.ports import SecurityStatusPort, SyncRepository
from app.marketdata.domain.source_health import current_source
from app.shared.kernel.errors import DataUnavailable
from app.shared.kernel.result import ToolResult, missing
from app.shared.kernel.time import now_cn, now_utc, trade_date_of

logger = logging.getLogger(__name__)

EVIDENCE = (
    "东财 clist/get fs=m:0+f:4,m:1+f:4（风险警示板）；ST 看名称含 ST/*ST，不看板块；"
    "列表不完整时只置 true、不清 false；历史区间按 [start_date, end_date]（两端含）记录"
)


class SyncSecurityStatus:
    """风险警示板快照 → `securities.is_st` + `dim_stock_status_history`。"""

    def __init__(
        self,
        port: SecurityStatusPort,
        repo: SyncRepository,
        history: SyncStockStatusHistory | None = None,
    ) -> None:
        self._port = port
        self._repo = repo
        self._history = history or SyncStockStatusHistory(repo)

    async def execute(self, *, trade_date: date | None = None) -> ToolResult:
        target = trade_date or trade_date_of(now_cn())
        ingested_at = now_utc()
        try:
            snapshot = await self._port.get_security_status()
        except DataUnavailable as exc:
            return missing(f"风险警示板 ST 快照取数失败：{exc}", as_of=ingested_at)
        if not snapshot.rows:
            return missing("风险警示板 ST 快照返回空（非交易日或上游限流）", as_of=ingested_at)

        result = await self._repo.sync_security_status(
            snapshot.rows,
            complete=snapshot.complete,
            as_of_date=target,
            ingested_at=ingested_at,
        )
        history = await self._history.execute(
            result.observations,
            trade_date=target,
            observed_at=ingested_at,
            ingested_at=ingested_at,
        )
        await self._repo.commit()

        gaps: list[str] = []
        if not snapshot.complete:
            total = snapshot.upstream_total if snapshot.upstream_total is not None else "未知"
            gaps.append(
                f"风险警示板列表不完整（返回 {len(snapshot.rows)} / 上游 total={total}）："
                "本次只置 ST=true，未把未出现的票清回非 ST"
            )
        if result.skipped_unknown:
            codes = ", ".join(result.skipped_unknown[:5])
            gaps.append(f"{len(result.skipped_unknown)} 只不在 securities/非 active：{codes}")
        if result.st_cleared:
            logger.info(
                "盘前 ST 复位 %s 只（列表完整），名称待 15:06 全量刷新", result.st_cleared
            )
        # 列表被截断是真实的上游失败（只置 true 不清 false），记 `insufficient_rows`；
        # 只是「不在 securities 主表」则不是缺口——这些代码（B 股/北交等）本来就不在
        # A 股股票池里，每天都会出现。标 expected_skip，`_record_gaps` 不落缺口。
        extra: dict[str, str] = {}
        if not snapshot.complete:
            extra["error_type"] = "insufficient_rows"
        elif gaps:
            extra["gap_kind"] = EXPECTED_SKIP_GAP_KIND
        return ToolResult(
            fact={
                "trade_date": target.isoformat(),
                "upstream": len(snapshot.rows),
                "complete": snapshot.complete,
                "updated": result.updated,
                "st_set_true": result.st_set_true,
                "st_cleared": result.st_cleared,
                "history": {
                    "bootstrapped": history.bootstrapped,
                    "opened": history.opened,
                    "closed": history.closed,
                    "updated": history.updated,
                    "unchanged": history.unchanged,
                    "skipped_unknown": list(history.skipped_unknown)[:20],
                },
            },
            gap="；".join(gaps) or None,
            evidence=f"{EVIDENCE}；source={current_source() or 'eastmoney'}",
            as_of=ingested_at,
            extra=extra,
        )
