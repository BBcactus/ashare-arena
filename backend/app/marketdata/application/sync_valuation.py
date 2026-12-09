"""日频估值/量比/市值落库用例（S2，`fact_valuation`）。

数据源是东财 `ulist.np/get` 的**当日快照**（`f9` PE(TTM) / `f23` PB / `f10` 量比 /
`f20` 总市值 / `f21` 流通市值，单位元）。口径与设计 §4.1 一致：

- universe = 当日 `kline_daily` 全体代码；库空/日线任务失败时退到
  `securities.status='active'`，不因日线缺失整轮空转；
- 单日覆盖率（与 universe 的交集）门槛：≥95% 正常；80%–95% 记 `insufficient_rows`
  缺口（看板 warn）；<80% 记 `all_sources_failed` 缺口（看板 fail）；
- 单批重试后仍失败：写 `market_data_gap`（`error_type='batch_failed'`），
  写出成功批次的数据；**不把失败批次当 0 或空值写库**；
- 幂等：`(code, trade_date)` 主键 + `COALESCE(existing, excluded)`，同日重跑只补
  NULL，不覆盖已采到的值；
- 上游只有「当前时点」值，**拒绝把今天的快照写到历史交易日**；历史回填只能从上线
  日起逐日攒，见 `scripts/backfill_valuation.py`。

为什么不在 `sync_runner` 里加一个 `--what valuation`：`run_sync` 的 `_record_gaps`
会在 `result.ok` 时立刻把目标日缺口 resolve 掉，而这里需要「部分批次失败也要留一条
聚合缺口」。采集器自己记缺口还省掉一层包装，调度器直接调本用例（同 `CollectAuction`）。
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from datetime import date, datetime
from typing import Protocol

from app.marketdata.application.sync_extras import stock_only_codes
from app.marketdata.domain.gap import GapRecorderPort
from app.marketdata.domain.models import ValuationBatch, ValuationRow
from app.marketdata.domain.ports import SyncRepository
from app.marketdata.domain.source_health import current_source
from app.marketdata.domain.trading_days import is_trading_day
from app.shared.kernel.errors import DataUnavailable, InvalidArgument
from app.shared.kernel.result import ToolResult, missing
from app.shared.kernel.time import now_cn, now_utc, trade_date_of

logger = logging.getLogger(__name__)

#: 缺口表里的数据点（`datasource.ENDPOINTS` 的端点 id，不是任务名）。
VALUATION_DATA_POINT = "valuation"
#: 单日覆盖率门槛（设计 §4.1）：低于正常门槛记 warn，低于下限记 fail。
VALUATION_COVERAGE_OK = 0.95
VALUATION_COVERAGE_FAIL = 0.80


class ValuationPort(Protocol):
    """批量估值端口（东财 `EastmoneyAdapter.get_valuations`）。"""

    async def get_valuations(self, codes: Sequence[str]) -> ValuationBatch: ...


class SyncValuation:
    """把当日全市场估值快照写进 `fact_valuation`（交易日 15:18 一次）。"""

    def __init__(
        self,
        port: ValuationPort | None,
        repo: SyncRepository,
        *,
        gap_recorder: GapRecorderPort | None = None,
    ) -> None:
        self._port = port
        self._repo = repo
        self._gap_recorder = gap_recorder

    async def execute(
        self,
        *,
        trade_date: date | None = None,
        codes: Sequence[str] | None = None,
        now: datetime | None = None,
    ) -> ToolResult:
        moment = now or now_cn()
        target = trade_date or trade_date_of(moment)
        if target != trade_date_of(moment):
            # ulist 只有「当前时点」值：把今天的快照盖到历史交易日就是伪造事实。
            return missing(
                f"估值只有上游当日快照，不能把 {trade_date_of(moment)} 的值写到 {target}；"
                "历史回填见 scripts/backfill_valuation.py（仅上线后，且只对有 raw 快照的日期有效）",
                evidence="东财 ulist.np/get（当日快照）",
                as_of=moment,
            )
        if not is_trading_day(target):
            # 周末/节假日 ulist 返回的是上一交易日收盘快照；写到休市日就是伪造成交日。
            return missing(
                f"{target} 非交易日，不采集估值（上游会返回上一交易日快照）",
                evidence="东财 ulist.np/get（当日快照）",
                as_of=moment,
            )
        if self._port is None:
            await self._record_gap(
                target,
                moment,
                error_type="all_sources_failed",
                coverage=0.0,
                detail={"reason": "valuation_port_unavailable"},
            )
            return missing(
                "估值数据源不可用（marketdata 主源不是东财或未装配 get_valuations）",
                evidence="东财 ulist.np/get",
                as_of=moment,
            )

        universe_source = "kline_daily"
        requested = list(codes) if codes is not None else await self._repo.kline_codes_on(target)
        if not requested:
            universe_source = "securities"
            requested = await self._repo.active_security_codes()
        wanted, dropped = stock_only_codes(requested)
        if not wanted:
            return missing(
                f"{target} 没有可采集估值的股票（kline_daily 与 securities 都为空）",
                evidence=f"universe={universe_source}",
                as_of=moment,
            )

        ingested_at = now_utc()
        try:
            batch = await self._port.get_valuations(wanted)
        except asyncio.CancelledError:
            raise  # 取消不吞：调度器要靠它把本轮记成 error
        except (DataUnavailable, InvalidArgument) as exc:
            logger.warning("sync:valuation 取数失败：%s", exc)
            await self._record_gap(
                target,
                ingested_at,
                error_type="all_sources_failed",
                coverage=0.0,
                detail={
                    "reason": "fetch_failed",
                    "error": str(exc),
                    "requested": len(wanted),
                    "universe_source": universe_source,
                },
            )
            return missing(
                f"估值取数失败：{exc}",
                evidence="东财 ulist.np/get（f9/f23/f10/f20/f21）",
                as_of=ingested_at,
            )

        rows: list[ValuationRow] = [row for row in batch.rows if row.has_any_value()]
        coverage = len(rows) / len(wanted) if wanted else 0.0
        covered = {row.code for row in rows}
        missing_codes = [code for code in wanted if code not in covered]
        field_coverage = {
            "pe_ttm": sum(1 for row in rows if row.pe_ttm is not None),
            "pb": sum(1 for row in rows if row.pb is not None),
            "volume_ratio": sum(1 for row in rows if row.volume_ratio is not None),
            "total_cap": sum(1 for row in rows if row.total_cap is not None),
            "float_cap": sum(1 for row in rows if row.float_cap is not None),
        }

        if rows:
            written = await self._repo.upsert_valuations(
                target, rows, ingested_at=ingested_at, source="eastmoney"
            )
            await self._repo.commit()
        else:
            written = 0

        gaps: list[str] = []
        if dropped:
            gaps.append(f"跳过 {len(dropped)} 个非个股目标")
        if batch.failed_batches:
            gaps.append(
                f"{batch.failed_batches} 批重试后仍失败（{len(batch.failed_codes)} 只），"
                "已写成功批次的估值"
            )
        if coverage < VALUATION_COVERAGE_OK:
            gaps.append(
                f"单日估值覆盖率 {len(rows)}/{len(wanted)}（{coverage:.1%}），"
                f"低于 {VALUATION_COVERAGE_OK:.0%} 门槛；未覆盖代码多为退市/停牌"
            )

        await self._settle_gap(
            target,
            ingested_at,
            coverage=coverage,
            failed_batches=batch.failed_batches,
            failed_codes=batch.failed_codes,
            empty_codes=batch.empty_codes,
            requested=len(wanted),
            written=written,
            universe_source=universe_source,
        )

        fact = {
            "trade_date": target.isoformat(),
            "universe_source": universe_source,
            "requested": len(wanted),
            "written": written,
            "coverage": round(coverage, 4),
            "fields": field_coverage,
            "failed_batches": batch.failed_batches,
            "failed_codes": list(batch.failed_codes[:20]),
            "missing_count": len(missing_codes),
            "missing": missing_codes[:20],
            "skipped": len(dropped),
        }
        if not rows:
            return missing(
                f"{target} 估值上游未返回任何有效行",
                evidence="东财 ulist.np/get（f9/f23/f10/f20/f21）",
                as_of=ingested_at,
            )
        return ToolResult(
            fact=fact,
            gap="；".join(gaps) or None,
            evidence=(
                "东财 ulist.np/get（f9=PE(TTM) / f23=PB / f10=量比 / "
                "f20=总市值(元) / f21=流通市值(元)）；"
                f"source={current_source() or 'eastmoney'}"
            ),
            as_of=ingested_at,
        )

    async def _settle_gap(
        self,
        target: date,
        moment: datetime,
        *,
        coverage: float,
        failed_batches: int,
        failed_codes: Sequence[str],
        empty_codes: Sequence[str],
        requested: int,
        written: int,
        universe_source: str,
    ) -> None:
        """按覆盖率/批次失败写或收口 `market_data_gap`。

        error_type 的选择刻意复用看板的严重度规则：`all_sources_failed` 是 fail，
        其余都是 warn（`insufficient_rows` / `batch_failed`）。这样 <80% 的「几乎整轮
        缺失」会亮红灯，80–95% 的少量缺口只是 warn，不用改看板逻辑。
        """
        if self._gap_recorder is None:
            return
        detail = {
            "requested": requested,
            "written": written,
            "coverage": round(coverage, 4),
            "failed_batches": failed_batches,
            "failed_codes": list(failed_codes[:50]),
            "empty_codes": list(empty_codes[:50]),
            "universe_source": universe_source,
            "served_from": "scheduled_sync",
        }
        if coverage < VALUATION_COVERAGE_FAIL:
            await self._record_gap(
                target,
                moment,
                error_type="all_sources_failed",
                coverage=coverage,
                detail={**detail, "reason": "coverage_below_80"},
            )
            return
        if failed_batches:
            await self._record_gap(
                target,
                moment,
                error_type="batch_failed",
                coverage=coverage,
                detail={**detail, "reason": "batch_failed"},
            )
            return
        if coverage < VALUATION_COVERAGE_OK:
            await self._record_gap(
                target,
                moment,
                error_type="insufficient_rows",
                coverage=coverage,
                detail={**detail, "reason": "coverage_below_95"},
            )
            return
        # 干净的一轮：把该数据点此前的未解决缺口收口（同日重跑成功也算恢复）。
        try:
            await self._gap_recorder.resolve(
                trade_date=target, data_point=VALUATION_DATA_POINT, now=moment
            )
        except Exception:
            logger.warning("收口估值缺口失败（%s）", target, exc_info=True)

    async def _record_gap(
        self,
        target: date,
        moment: datetime,
        *,
        error_type: str,
        coverage: float,
        detail: dict[str, object],
    ) -> None:
        if self._gap_recorder is None:
            return
        try:
            await self._gap_recorder.record(
                trade_date=target,
                data_point=VALUATION_DATA_POINT,
                error_type=error_type,
                source="eastmoney",
                detail={
                    **detail,
                    "coverage": round(coverage, 4),
                    "endpoint_id": "ulist.np/get",
                },
                now=moment,
            )
        except Exception:
            logger.warning("记录估值缺口失败（%s）", target, exc_info=True)
