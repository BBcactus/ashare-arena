"""历史涨停/炸板池补数用例（默认只读演练；只补库内空档，不冒充原生采集证据）。

口径：
- 默认已有行（该日该池行数 > 0）**不覆盖**，只对库内为 0 的 (交易日, 池) 抓取；
  `overwrite=True` 时对区间内全部 (交易日, 池) 先删该日该池旧行再写入（用于替换
  不可信的 legacy 数据）；
- 抓取必须全部成功且通过严格校验（非空、无重复、代码合法）才谈写入；任一失败
  整体不写（all-or-nothing）；
- 同花顺 `limit_days` 是区间板数不是连续连板数：`zt` 写入前用 `kline_daily` +
  `board_count.count_consecutive_limit_up` 自证纠偏，自证失败整体不写；
- `apply=False`（默认）只读盘点 + 抓取 + 校验 + 摘要，绝不调用 `upsert_pools` /
  `commit`；
- `apply=True` 必须传逐字匹配的确认串；写入串行 upsert 后单次 `commit()`，中途
  异常直接抛出交由外层事务边界回滚（不吞异常、不半写）；
- **绝不写 `task_run`**：同花顺历史源不是原生东财采集，评估器 `_pool_coverage`
  证据门保持不变；评估器若消费需 owner 单独批准 provenance 白名单。
"""
from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import replace
from datetime import date
from typing import Any

from app.marketdata.domain.board_count import DailyBar
from app.marketdata.domain.models import ZbStock, ZtStock
from app.marketdata.domain.pool_backfill import (
    board_lookback_start,
    build_backfill_plan,
    build_listing_maps,
    derive_limit_days,
    normalize_kinds,
    pool_rows_digest,
    require_apply_confirmation,
    source_spec,
    validate_fetched_pool,
)
from app.marketdata.domain.ports import PoolBackfillRepository, PoolHistoryPort
from app.shared.kernel.errors import DataUnavailable, DomainError
from app.shared.kernel.result import ToolResult, ok
from app.shared.kernel.time import now_utc

logger = logging.getLogger(__name__)


class BackfillPools:
    """按区间补历史涨停/炸板池空档（默认 dry-run，不写库）。"""

    def __init__(self, source: PoolHistoryPort, repo: PoolBackfillRepository) -> None:
        self._source = source
        self._repo = repo

    async def execute(
        self,
        *,
        start: date | None,
        end: date | None,
        kinds: Sequence[str] | str = ("zt", "zb"),
        source: str = "ths",
        apply: bool = False,
        confirmation: str | None = None,
        today: date | None = None,
        drop_unverified: bool = False,
        overwrite: bool = False,
    ) -> ToolResult:
        normalized_kinds = normalize_kinds(kinds)
        preview = build_backfill_plan(
            start=start,
            end=end,
            kinds=normalized_kinds,
            source=source,
            today=today,
            require_trading_days=False,
        )
        if apply:
            require_apply_confirmation(preview, confirmation)
        # 历史交易日以库内 kline_daily 实际日期为准（离线休市表 2026 有缺漏）
        market_dates = await self._repo.market_dates_between(preview.start, preview.end)
        plan = build_backfill_plan(
            start=preview.start,
            end=preview.end,
            kinds=normalized_kinds,
            source=preview.source,
            today=today,
            market_dates=market_dates,
        )
        spec = source_spec(plan.source)
        executed_at = now_utc()
        evidence = (
            f"历史池补数 source={spec.name}（{spec.label}；非原生东财采集）；"
            "交易日取 kline_daily 实际日线日期；"
            + ("覆盖已有行（先删该日该池再写）；" if overwrite else "只补空档、已有行不覆盖；")
            + "不写 task_run；zt.limit_days 由 kline_daily 自证"
        )

        coverage = await self._repo.pool_counts_by_date(plan.kinds, plan.trading_days)
        existing: list[dict[str, Any]] = []
        targets: list[tuple[date, str]] = []
        for day in plan.trading_days:
            day_counts = coverage.get(day) or {}
            counts = {kind: int(day_counts.get(kind, 0)) for kind in plan.kinds}
            missing = [kind for kind in plan.kinds if counts[kind] == 0]
            existing.append(
                {
                    "trade_date": day.isoformat(),
                    "counts": counts,
                    "missing": missing,
                }
            )
            if overwrite:
                targets.extend((day, kind) for kind in plan.kinds)
            else:
                targets.extend((day, kind) for kind in plan.kinds if counts[kind] == 0)

        base_fact: dict[str, Any] = {
            "mode": "apply" if apply else "dry_run",
            "overwrite": overwrite,
            "source": spec.to_dict(),
            "plan": plan.to_dict(),
            "existing": existing,
            "targets": [
                {"trade_date": day.isoformat(), "kind": kind} for day, kind in targets
            ],
            "fetched": [],
            "failures": [],
            "verify_failures": [],
            "dropped_unverified": [],
            "limit_days_check": {
                "compared": 0,
                "mismatched": 0,
                "samples": [],
            },
            "written": [],
            "deleted": [],
            "would_write": [],
            "applied": False,
        }
        if not targets:
            fact = {**base_fact, "note": "区间内没有库内空档，未抓取、未写库"}
            return ok(
                fact,
                evidence=evidence,
                as_of=executed_at,
                evidence_gate=spec.evidence_gate,
            )

        fetched: dict[tuple[date, str], tuple[ZtStock | ZbStock, ...]] = {}
        failures: list[dict[str, str]] = []
        for day, kind in targets:
            try:
                raw = (
                    await self._source.get_zt_pool(day)
                    if kind == "zt"
                    else await self._source.get_zb_pool(day)
                )
                stocks = validate_fetched_pool(kind, day, raw)
            except DomainError as exc:
                logger.warning("历史池抓取失败 %s %s：%s", day, kind, exc)
                failures.append(
                    {"trade_date": day.isoformat(), "kind": kind, "error": str(exc)}
                )
                continue
            fetched[(day, kind)] = stocks

        if failures:
            fetch_ok = [
                self._fetch_summary(day, kind, fetched[(day, kind)])
                for day, kind in targets
                if (day, kind) in fetched
            ]
            reason = "；".join(
                f"{item['trade_date']} {item['kind']}：{item['error']}" for item in failures
            )
            fact = {
                **base_fact,
                "fetched": fetch_ok,
                "failures": failures,
                "aborted": "fetch_failed",
                "note": "抓取未全部成功，按 all-or-nothing 未写库",
            }
            return ToolResult(
                fact=fact,
                gap=f"历史池抓取未全部成功，未写库：{reason}",
                evidence=evidence,
                as_of=executed_at,
                extra={"evidence_gate": spec.evidence_gate},
            )

        verified: dict[tuple[date, str], tuple[ZtStock | ZbStock, ...]] = {}
        limit_check: dict[str, Any] = {"compared": 0, "mismatched": 0, "samples": []}
        verify_failures: list[dict[str, str]] = []
        zt_entries = [(day, fetched[(day, "zt")]) for day, kind in targets if kind == "zt"]
        if zt_entries:
            zt_days = [day for day, _ in zt_entries]
            zt_codes = sorted(
                {stock.code for _, stocks in zt_entries for stock in stocks}
            )
            lookback = board_lookback_start(zt_days)
            bar_end = max(zt_days)
            raw_bars = await self._repo.kline_board_bars(zt_codes, lookback, bar_end)
            market_dates = await self._repo.market_dates_between(lookback, bar_end)
            listed: dict[str, date | None] = dict(await self._repo.listed_dates(zt_codes))
            missing_listed = [code for code in zt_codes if listed.get(code) is None]
            if missing_listed:
                earliest = await self._repo.earliest_kline_dates(missing_listed)
                for code, first_day in earliest.items():
                    listed[code] = first_day
            bars_by_code: dict[str, list[DailyBar]] = {
                code: [
                    DailyBar(trade_date=day, close=close, change_pct=change_pct)
                    for day, close, change_pct in rows
                    if close is not None
                ]
                for code, rows in raw_bars.items()
            }
            listing_maps = build_listing_maps(listed, market_dates)

            for day, stocks in zt_entries:
                corrected: list[ZtStock | ZbStock] = []
                for stock in stocks:
                    assert isinstance(stock, ZtStock)
                    try:
                        count, result = derive_limit_days(
                            stock,
                            bars_by_code.get(stock.code, []),
                            trade_date=day,
                            market_dates=market_dates,
                            listing=listing_maps.get(stock.code),
                        )
                    except DataUnavailable as exc:
                        record = {
                            "trade_date": day.isoformat(),
                            "kind": "zt",
                            "code": stock.code,
                            "name": stock.name,
                            "error": str(exc),
                        }
                        verify_failures.append(record)
                        if drop_unverified:
                            base_fact["dropped_unverified"].append(record)
                        continue
                    limit_check["compared"] += 1
                    if count != stock.limit_days:
                        limit_check["mismatched"] += 1
                        if len(limit_check["samples"]) < 10:
                            limit_check["samples"].append(
                                {
                                    "trade_date": day.isoformat(),
                                    "code": stock.code,
                                    "name": stock.name,
                                    "zt_stat": stock.zt_stat,
                                    "ths_boards": stock.limit_days,
                                    "derived_limit_days": count,
                                    "break_reason": result.break_reason,
                                }
                            )
                    corrected.append(replace(stock, limit_days=count, board_count=count))
                verified[(day, "zt")] = tuple(corrected)

        for day, kind in targets:
            if kind == "zb":
                verified[(day, "zb")] = fetched[(day, "zb")]
            elif (day, kind) not in verified:
                # 已记入 verify_failures 的池：不放回，后续整体中止
                continue

        if verify_failures and not drop_unverified:
            reason = "；".join(
                f"{item['trade_date']} {item['code']}：{item['error']}"
                for item in verify_failures
            )
            fact = {
                **base_fact,
                "fetched": [
                    self._fetch_summary(day, kind, fetched[(day, kind)])
                    for day, kind in targets
                ],
                "verify_failures": verify_failures,
                "dropped_unverified": base_fact["dropped_unverified"],
                "limit_days_check": limit_check,
                "aborted": "verify_failed",
                "note": "zt 连板数自证未全部通过，未写库",
            }
            return ToolResult(
                fact=fact,
                gap=f"zt 连板数自证失败，未写库：{reason}",
                evidence=evidence,
                as_of=executed_at,
                extra={"evidence_gate": spec.evidence_gate},
            )

        fetched_report = [
            self._fetch_summary(day, kind, verified[(day, kind)])
            for day, kind in targets
        ]
        write_plan = [
            {
                "trade_date": day.isoformat(),
                "kind": kind,
                "rows": len(verified[(day, kind)]),
            }
            for day, kind in targets
        ]
        fact = {
            **base_fact,
            "fetched": fetched_report,
            "limit_days_check": limit_check,
            "would_write": write_plan,
        }

        if not apply:
            fact = {
                **fact,
                "note": "dry-run：未调用 upsert_pools/commit，未写库；未写 task_run",
            }
            return ok(
                fact,
                evidence=evidence,
                as_of=executed_at,
                evidence_gate=spec.evidence_gate,
            )

        ingested_at = now_utc()
        written: list[dict[str, Any]] = []
        try:
            for day, kind in targets:
                if overwrite:
                    removed = await self._repo.delete_pools(kind, day)
                    fact["deleted"].append(
                        {"trade_date": day.isoformat(), "kind": kind, "rows": int(removed)}
                    )
                count = await self._repo.upsert_pools(
                    kind,
                    day,
                    verified[(day, kind)],
                    ingested_at=ingested_at,
                    source=plan.source,
                )
                written.append(
                    {"trade_date": day.isoformat(), "kind": kind, "rows": int(count)}
                )
            await self._repo.commit()
        except Exception:
            logger.exception("历史池补数写库失败，事务将由外层回滚（已写批次不回显）")
            raise

        fact = {
            **fact,
            "applied": True,
            "written": written,
            "ingested_at": ingested_at,
            "note": (
                "已写入 source 列并 commit；未写 task_run（不冒充原生采集证据；"
                "评估器 _pool_coverage 仅对整日全部行都来自 owner 批准的回填来源"
                "（当前 ths）的日期按 provenance 白名单认可）"
            ),
        }
        return ok(
            fact,
            evidence=evidence,
            as_of=ingested_at,
            evidence_gate=spec.evidence_gate,
        )

    @staticmethod
    def _fetch_summary(
        day: date, kind: str, stocks: Sequence[ZtStock | ZbStock]
    ) -> dict[str, Any]:
        return {
            "trade_date": day.isoformat(),
            "kind": kind,
            "rows": len(stocks),
            "digest": pool_rows_digest(kind, stocks),
        }
