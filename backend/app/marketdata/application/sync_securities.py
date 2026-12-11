"""证券主数据 + 流通股本落库用例：`securities`（上市日 / 股本 / 名称等）。

一次东财 `clist` 翻页同时拿到代码、名称、细分行业、上市日、流通市值和最新价，所以主数据与
股本由同一个用例、同一次请求写入，不再分成两条路径。

写入口径（item 193）：
- **只补空、不覆盖**：`listed_date` 仅在库内为 NULL 时写；已有非空值一律不动，上游不一致只报告；
- **新代码拿到真实上市日才入库**：待上市/申购中的票（上游 `f26` 为空）不入库，写进 gap；
- **拿不到就留空**：绝不用 kline 首日或「今天」充数——缺口的兜底顺序仍在
  `infrastructure/listing.py`（securities → kline 最早日 → 东财 F10），这里不重复造。
"""
from __future__ import annotations

import logging
from datetime import date

from app.marketdata.application.sync_stock_status_history import SyncStockStatusHistory
from app.marketdata.domain.gap import EXPECTED_SKIP_GAP_KIND
from app.marketdata.domain.models import StockStatusObservation
from app.marketdata.domain.ports import SecurityMasterPort, SyncRepository
from app.shared.kernel.errors import DataUnavailable
from app.shared.kernel.result import ToolResult, missing
from app.shared.kernel.time import now_cn, now_utc, trade_date_of

logger = logging.getLogger(__name__)

#: 覆盖度低于这个比例就当缺口报（正常只会差几只停牌/待上市票）。
MIN_COVERAGE = 0.9

#: 写进日志与 evidence 的来源标签，方便回查是哪一列、哪个字段落进去的。
LISTED_SOURCE = "eastmoney.clist.f26"


class SyncSecurities:
    """全市场证券主数据 → `securities`（新代码 INSERT；已有行刷新维度 + 只补 NULL + 刷股本）。"""

    def __init__(
        self,
        port: SecurityMasterPort,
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
            rows = await self._port.get_security_master()
        except DataUnavailable as exc:
            return missing(f"证券主数据取数失败：{exc}", as_of=ingested_at)
        if not rows:
            return missing("证券主数据返回空（非交易日或上游限流）", as_of=ingested_at)

        result = await self._repo.sync_security_master(
            rows, as_of_date=target, ingested_at=ingested_at
        )
        history = await self._history.execute(
            tuple(
                StockStatusObservation(code=row.code, name=row.name, is_st=bool(row.is_st))
                for row in rows
            ),
            trade_date=target,
            observed_at=ingested_at,
            ingested_at=ingested_at,
        )
        await self._repo.commit()

        for code, listed_date in (*result.inserted, *result.listed_filled):
            logger.info(
                "证券上市日写入 code=%s listed_date=%s source=%s", code, listed_date, LISTED_SOURCE
            )
        for code, db_value, upstream_value in result.listed_conflicts:
            logger.warning(
                "证券上市日不一致，按规则不覆盖 code=%s db=%s upstream=%s source=%s",
                code,
                db_value,
                upstream_value,
                LISTED_SOURCE,
            )

        # 覆盖率分子包含新 INSERT 行（见 `SecuritySyncResult.float_updated` 注释）：
        # 空库首次全量不能因为「全是 INSERT、没有 UPDATE」被误判成 gap。
        coverage = result.float_updated / len(rows)
        null_after = result.listed_null_before - len(result.listed_filled)
        gaps: list[str] = []
        if result.skipped_no_date:
            codes = ", ".join(result.skipped_no_date[:5])
            gaps.append(
                f"{len(result.skipped_no_date)} 只上游有、库内没有且没上市日（待上市/申购中）：{codes}"
                "，本次不入库，上市后再同步"
            )
        if result.listed_conflicts:
            codes = ", ".join(code for code, _, _ in result.listed_conflicts[:5])
            gaps.append(
                f"{len(result.listed_conflicts)} 只库内上市日与上游不一致（{codes}）："
                "已有值不覆盖，需人工核对"
            )
        if coverage < MIN_COVERAGE:
            gaps.append(f"流通股本只落到 {result.float_updated}/{len(rows)} 只（{coverage:.1%}）")

        # 缺口分两类，别混成一个 `all_sources_failed`：
        # - 覆盖不足是真实失败（本周该重试），记 `insufficient_rows`（warn）；
        # - 待上市新股 / 上市日冲突是上游常态，重试不会变，标 expected_skip，
        #   `_record_gaps` 不落缺口（item 500：否则每天新增一条永远 resolve 不掉的异常）。
        extra: dict[str, str] = {}
        if coverage < MIN_COVERAGE:
            extra["error_type"] = "insufficient_rows"
        elif gaps:
            extra["gap_kind"] = EXPECTED_SKIP_GAP_KIND

        # 直接构造 ToolResult：`ok()` 不接受 gap，传进去会掉进 extra 里静默丢掉（踩过）
        return ToolResult(
            fact={
                "trade_date": target.isoformat(),
                "upstream": len(rows),
                # `updated` 保留旧字段名：15:15 任务的历史返回与运维习惯都按它看股本刷新数
                "updated": result.float_updated,
                "coverage": round(coverage, 4),
                "inserted": len(result.inserted),
                "inserted_codes": [code for code, _ in result.inserted][:20],
                "listed_filled": [code for code, _ in result.listed_filled][:20],
                "listed_null_before": result.listed_null_before,
                "listed_null_after": null_after,
                "listed_conflicts": [code for code, _, _ in result.listed_conflicts][:20],
                "skipped_no_date": list(result.skipped_no_date)[:20],
                # 维度刷新计数：改名/市场/板块/ST 真正变化了几行（重跑同一份上游数据应全是 0）
                "changed_name": result.changed_name,
                "changed_market": result.changed_market,
                "changed_board": result.changed_board,
                "changed_st": result.changed_st,
                "history": {
                    "bootstrapped": history.bootstrapped,
                    "opened": history.opened,
                    "closed": history.closed,
                    "updated": history.updated,
                    "unchanged": history.unchanged,
                    "skipped_unknown": list(history.skipped_unknown)[:20],
                },
                # 周更调度据此判断「本轮是否完整」：**只有覆盖不足算未完成**（这是真实失败，
                # 本周内该重试）；`skipped_no_date`（待上市/申购中）是上游的常态，几乎每周都会
                # 有几只，把它当 partial 会把整周每个交易日都拖进全量重拉。上市日冲突是
                # 永久性核对项，重试也不会变，不算 partial。
                "partial": coverage < MIN_COVERAGE,
            },
            gap="；".join(gaps) or None,
            evidence=(
                "东财 clist/get（f26 上市日；f21 流通市值 ÷ f2 最新价 = 流通股本）；"
                "上市日只补 NULL，已有非空值不覆盖；拿不到不用 kline/今天顶替"
            ),
            as_of=ingested_at,
            extra=extra,
        )
