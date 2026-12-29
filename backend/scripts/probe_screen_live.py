"""盘中全市场选股扫描的 S0 可行性探针（只读，不写库，一次性脚本）。

回答 `docs/design/live-market-screen.md` §7 S0 的四件事：

1. 打一个 100 只的批，确认 `f5`（量）与 `f10`（量比）同时返回，并用
   `f6 / (f5×100×price)` 校验手→股的换算（≈VWAP/现价，应落在 0.9–1.3）；
2. 全市场（≈56 批）× 连续 3 拍，量墙钟耗时与失败批数；
3. 用默认阈值（量比 ≥1.5、箱体振幅 3%–25%、成交额 ≥1000 万、非 ST）跑一遍求值，
   记录每拍命中数与全市场 `box_amp` 分布；
4. 抽查 20 只 × 最近 3 个有物化指标的交易日，把脚本重算的
   `box_high/box_low/box_amp` 与同日 `fact_indicator_daily` 物化值对拍。

用法（**交易时段、有外网的开发机**上跑；本脚本只读库）：

    python scripts/probe_screen_live.py --interval 5 --until 15:00
    python scripts/probe_screen_live.py --interval 5 --out data/raw/screen_live_probe/run1.json

脚本不合并进业务模块（设计 §7 明确一次性使用），结果贴回设计文档 S0 表下方。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import random
import sys
import time
from collections import Counter
from datetime import date, datetime
from datetime import time as dt_time
from decimal import Decimal
from pathlib import Path
from typing import Any

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import httpx
from sqlalchemy import text

from app.analysis.infrastructure.live_screen_store import (
    BOX_BARS,
    SqlLiveScreenStore,
)
from app.marketdata.domain.models import LiveScreenQuote, LiveScreenQuoteBatch
from app.marketdata.infrastructure.eastmoney import (
    LIVE_SCREEN_FIELDS,
    EastmoneyAdapter,
)
from app.shared.infra.db import session_scope
from app.shared.kernel.time import now_cn

#: 设计 §3.1 的第一版默认阈值（S0 只用来量命中量级，不改任何配置）。
DEFAULT_THRESHOLDS = {
    "min_volume_ratio": 1.5,
    "max_box_amp": 0.25,
    "min_box_amp": 0.03,
    "min_amount": 10_000_000,
}
TICKS = 3
SAMPLE_STOCKS = 20
COMPARE_DAYS = 3


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="盘中全市场选股扫描 S0 探针（只读库；交易时段运行）"
    )
    parser.add_argument(
        "--until",
        default=None,
        help="HH:MM，到这个时点后不再起新的一拍（默认跑满 3 拍）",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=5.0,
        help="相邻两拍的间隔秒数（默认 5）",
    )
    parser.add_argument(
        "--out",
        default=None,
        help="结果 JSON 路径（默认 data/raw/screen_live_probe/<时间戳>.json）",
    )
    return parser.parse_args(argv)


async def load_universe() -> list[str]:
    async with session_scope() as session:
        rows = await session.execute(
            text(
                "SELECT code FROM securities "
                "WHERE status = 'active' AND code ~ '^[0-9]{6}$' ORDER BY code"
            )
        )
        return [str(code) for code in rows.scalars().all()]


async def load_trade_dates(*, limit: int) -> list[date]:
    async with session_scope() as session:
        rows = await session.execute(
            text(
                "SELECT DISTINCT trade_date FROM kline_daily "
                "ORDER BY trade_date DESC LIMIT :limit"
            ),
            {"limit": limit},
        )
        return [row[0] for row in rows.all()]


async def probe_fields(
    adapter: EastmoneyAdapter, codes: list[str]
) -> dict[str, Any]:
    """§1：100 只一批，f5/f10 是否同时返回 + 手→股换算校验。"""
    sample = codes[:100]
    batch = await adapter.get_live_screen_quotes(sample, retry_delays=())
    rows = batch.rows
    f5_ok = sum(1 for row in rows if row.volume is not None)
    f10_ok = sum(1 for row in rows if row.volume_ratio is not None)
    vwap_ratios: list[float] = []
    for row in rows:
        if not row.volume or row.amount is None or row.price is None:
            continue
        turnover = row.volume * float(row.price)
        if turnover <= 0:
            continue
        vwap_ratios.append(float(row.amount) / turnover)
    return {
        "requested": len(sample),
        "returned": len(rows),
        "failed_batches": batch.failed_batches,
        "empty_codes": len(batch.empty_codes),
        "f5_non_null_rate": round(f5_ok / len(rows), 4) if rows else None,
        "f10_non_null_rate": round(f10_ok / len(rows), 4) if rows else None,
        "f6_over_vwap_ratio": {
            "count": len(vwap_ratios),
            "min": round(min(vwap_ratios), 4) if vwap_ratios else None,
            "median": (
                round(sorted(vwap_ratios)[len(vwap_ratios) // 2], 4)
                if vwap_ratios
                else None
            ),
            "max": round(max(vwap_ratios), 4) if vwap_ratios else None,
            "in_0_9_1_3": sum(1 for r in vwap_ratios if 0.9 <= r <= 1.3),
        },
        "sample_row": rows[0].to_payload() if rows else None,
    }


async def probe_ticks(
    adapter: EastmoneyAdapter,
    codes: list[str],
    *,
    interval: float,
    until: dt_time | None,
) -> tuple[list[dict[str, Any]], LiveScreenQuoteBatch | None]:
    """§2：全市场连续 3 拍，量墙钟与失败批；返回最后一拍的快照供 §3 求值。"""
    ticks: list[dict[str, Any]] = []
    last_batch: LiveScreenQuoteBatch | None = None
    for index in range(TICKS):
        if index and until is not None and now_cn().time() >= until:
            break
        started = time.perf_counter()
        batch = await adapter.get_live_screen_quotes(codes, retry_delays=())
        elapsed = time.perf_counter() - started
        last_batch = batch
        ticks.append(
            {
                "index": index + 1,
                "started_at": now_cn().isoformat(),
                "elapsed_seconds": round(elapsed, 3),
                "requested": batch.requested,
                "rows": len(batch.rows),
                "failed_batches": batch.failed_batches,
                "empty_codes": len(batch.empty_codes),
                "batches": (batch.requested + 99) // 100,
                "as_of_min": (
                    min(batch.as_of_stats).isoformat() if batch.as_of_stats else None
                ),
                "as_of_max": (
                    max(batch.as_of_stats).isoformat() if batch.as_of_stats else None
                ),
            }
        )
        if index < TICKS - 1:
            await asyncio.sleep(interval)
    return ticks, last_batch


def _quantiles(values: list[float]) -> dict[str, float] | None:
    if not values:
        return None
    ordered = sorted(values)

    def pick(q: float) -> float:
        position = min(len(ordered) - 1, max(0, round(q * (len(ordered) - 1))))
        return round(ordered[position], 6)

    return {
        "count": len(ordered),
        "min": pick(0.0),
        "p25": pick(0.25),
        "p50": pick(0.5),
        "p75": pick(0.75),
        "max": pick(1.0),
    }


def evaluate(
    batch: LiveScreenQuoteBatch,
    history: Any,
    *,
    thresholds: dict[str, float] = DEFAULT_THRESHOLDS,
) -> dict[str, Any]:
    """§3：默认阈值求值（内存里做，只用来量命中量级）。"""
    quotes: list[LiveScreenQuote] = list(batch.rows)
    box_by_code = history.by_code()
    box_amps: list[float] = []
    hits: list[dict[str, Any]] = []
    passes: Counter[str] = Counter()
    for quote in quotes:
        row = box_by_code.get(quote.code)
        if row is None:
            continue
        box_amps.append(float(row.box_amp))
        checks = {
            "C1_price_above_box_high": quote.price > row.box_high,
            "C2_volume_ratio": (
                quote.volume_ratio is not None
                and float(quote.volume_ratio) >= thresholds["min_volume_ratio"]
            ),
            "C3_box_amp_max": float(row.box_amp) <= thresholds["max_box_amp"],
            "C4_box_amp_min": float(row.box_amp) >= thresholds["min_box_amp"],
            "C5_amount": (
                quote.amount is not None
                and float(quote.amount) >= thresholds["min_amount"]
            ),
            "C6_not_st": not row.is_st,
        }
        for key, passed in checks.items():
            if passed:
                passes[key] += 1
        if all(checks.values()):
            hits.append(
                {
                    "code": quote.code,
                    "name": quote.name,
                    "price": str(quote.price),
                    "change_pct": (
                        None if quote.change_pct is None else str(quote.change_pct)
                    ),
                    "volume_ratio": (
                        None if quote.volume_ratio is None else str(quote.volume_ratio)
                    ),
                    "amount": None if quote.amount is None else str(quote.amount),
                    "box_high": str(row.box_high),
                    "box_low": str(row.box_low),
                    "box_amp": str(row.box_amp),
                }
            )
    return {
        "thresholds": thresholds,
        "quotes": len(quotes),
        "quotes_with_history": len(box_amps),
        "hits": len(hits),
        "hit_list": sorted(hits, key=lambda item: item["code"]),
        "condition_pass_counts": dict(passes),
        "box_amp_distribution": _quantiles(box_amps),
        "volume_ratio_missing": sum(
            1 for quote in quotes if quote.volume_ratio is None
        ),
    }


async def load_history_for_today(
    store: SqlLiveScreenStore,
) -> tuple[Any, list[date]]:
    """最近 20 个已收盘交易日（`kline_daily` 里的日线）算箱体。"""
    dates = await load_trade_dates(limit=BOX_BARS)
    if len(dates) < BOX_BARS:
        raise RuntimeError(f"kline_daily 只有 {len(dates)} 个交易日，不足 {BOX_BARS}")
    return await store.load(sorted(dates)), dates


async def compare_materialized(
    store: SqlLiveScreenStore, *, sample_size: int = SAMPLE_STOCKS
) -> dict[str, Any]:
    """§4：最近 3 个物化日 × 20 只，脚本重算 vs `fact_indicator_daily`。"""
    dates = await load_trade_dates(limit=BOX_BARS + COMPARE_DAYS + 5)
    targets = dates[:COMPARE_DAYS]
    if not targets:
        return {"targets": [], "compared": 0, "mismatches": []}
    async with session_scope() as session:
        codes = (
            await session.execute(
                text(
                    "SELECT DISTINCT code FROM fact_indicator_daily "
                    "WHERE trade_date = :trade_date ORDER BY code"
                ),
                {"trade_date": targets[0]},
            )
        ).scalars()
        universe = [str(code) for code in codes.all()]
    if not universe:
        return {
            "targets": [target.isoformat() for target in targets],
            "compared": 0,
            "mismatches": [],
            "note": "fact_indicator_daily 在最近交易日没有行",
        }
    sample = sorted(random.Random(0).sample(universe, min(sample_size, len(universe))))
    compared: list[dict[str, Any]] = []
    mismatches: list[dict[str, Any]] = []
    for target in targets:
        window = sorted(day for day in dates if day < target)[-BOX_BARS:]
        if len(window) < BOX_BARS:
            continue
        history = await store.load(window)
        async with session_scope() as session:
            rows = (
                await session.execute(
                    text(
                        "SELECT code, box_high_20, box_low_20, box_amp_20 "
                        "FROM fact_indicator_daily "
                        "WHERE trade_date = :trade_date AND code = ANY(:codes)"
                    ),
                    {"trade_date": target, "codes": sample},
                )
            ).all()
        for code, box_high, box_low, box_amp in rows:
            row = history.get(str(code))
            if row is None:
                mismatches.append({"trade_date": target.isoformat(), "code": code,
                                   "reason": "history_missing"})
                continue
            close_enough = (
                abs(row.box_high - box_high) <= Decimal("0.0001")
                and abs(row.box_low - box_low) <= Decimal("0.0001")
                and abs(row.box_amp - box_amp) <= Decimal("0.000001")
            )
            record = {
                "trade_date": target.isoformat(),
                "code": code,
                "recomputed": {
                    "box_high": str(row.box_high),
                    "box_low": str(row.box_low),
                    "box_amp": str(row.box_amp),
                },
                "materialized": {
                    "box_high": str(box_high),
                    "box_low": str(box_low),
                    "box_amp": str(box_amp),
                },
            }
            compared.append(record)
            if not close_enough:
                mismatches.append(record)
    return {
        "targets": [target.isoformat() for target in targets],
        "sample": sample,
        "compared": len(compared),
        "matched": len(compared) - len(mismatches),
        "mismatches": mismatches,
    }


def default_out_path() -> Path:
    stamp = now_cn().strftime("%Y%m%d-%H%M%S")
    return Path("data/raw/screen_live_probe") / f"{stamp}.json"


async def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    until = (
        datetime.strptime(args.until, "%H:%M").time() if args.until else None
    )
    report: dict[str, Any] = {
        "generated_at": now_cn().isoformat(),
        "fields": LIVE_SCREEN_FIELDS,
        "until": args.until,
        "interval": args.interval,
    }
    try:
        codes = await load_universe()
        report["universe"] = len(codes)
    except Exception as exc:  # noqa: BLE001 - 探针要把失败原样记进报告
        report["universe_error"] = repr(exc)
        codes = []

    async with httpx.AsyncClient(
        timeout=15.0, headers=EastmoneyAdapter.DEFAULT_HEADERS
    ) as client:
        # 必须钉边缘：裸 DNS 可能落到「握手后断连」的坏 CDN 边缘，会把「探针
        # 没钉」误报成「上游端点整段断连」（S0 误判 ulist 的根因）。脚本跑默认
        # asyncio 循环，socket 补丁生效；生产由 PinnedNetworkBackend 在连接层
        # 承担同样的钉子（uvloop 会绕过 socket 补丁）。
        adapter = EastmoneyAdapter(client, install_edge=True)
        if codes:
            try:
                report["f5_f10"] = await probe_fields(adapter, codes)
            except Exception as exc:  # noqa: BLE001
                report["f5_f10_error"] = repr(exc)
            try:
                ticks, last_batch = await probe_ticks(
                    adapter, codes, interval=args.interval, until=until
                )
                report["ticks"] = ticks
            except Exception as exc:  # noqa: BLE001
                report["ticks_error"] = repr(exc)
                last_batch = None
        else:
            last_batch = None

    try:
        async with session_scope() as session:
            store = SqlLiveScreenStore(session)
            history, history_dates = await load_history_for_today(store)
        report["history"] = {
            "trade_dates": [day.isoformat() for day in history_dates],
            "stocks_with_box": len(history),
        }
    except Exception as exc:  # noqa: BLE001
        report["history_error"] = repr(exc)
        history = None
    if history is not None and last_batch is not None:
        report["hits"] = evaluate(last_batch, history)
    try:
        async with session_scope() as session:
            report["box_compare"] = await compare_materialized(
                SqlLiveScreenStore(session)
            )
    except Exception as exc:  # noqa: BLE001
        report["box_compare_error"] = repr(exc)

    out_path = Path(args.out) if args.out else default_out_path()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2, default=str),
        encoding="utf-8",
    )
    print(json.dumps(
        {
            "out": str(out_path),
            "universe": report.get("universe"),
            "f5_f10": report.get("f5_f10"),
            "ticks": report.get("ticks"),
            "hits": (
                None
                if "hits" not in report
                else {
                    "hits": report["hits"]["hits"],
                    "quotes_with_history": report["hits"]["quotes_with_history"],
                    "box_amp": report["hits"]["box_amp_distribution"],
                }
            ),
            "box_compare": None
            if "box_compare" not in report
            else {
                "compared": report["box_compare"]["compared"],
                "matched": report["box_compare"]["matched"],
            },
            "errors": [
                key for key in report if key.endswith("_error")
            ],
        },
        ensure_ascii=False,
        indent=2,
    ))
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
