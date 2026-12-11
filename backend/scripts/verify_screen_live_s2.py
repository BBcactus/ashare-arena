"""S2 对拍：探针内存求值 vs 扫描用例求值（只读库 + 实时快照，不写表）。

做法：
1. 从 `kline_daily` 取最近 20 个已收盘交易日，`SqlLiveScreenStore.load` 现算箱体；
2. `EastmoneyAdapter.get_live_screen_quotes` 拉全市场快照；
3. 同一批 quote + history 分别过
   - `scripts.probe_screen_live.evaluate`（S0 探针的内存实现，C1–C6）
   - `ScanLiveScreen._evaluate`（S2 正式实现，C1–C7）
4. 命中集合必须完全一致；共同命中的 price/box_high/break_pct 逐项校验。

退出码 0 = 对拍通过；1 = 有差异。盘中跑最有意义，收盘后跑用的是当日收盘快照。

用法：`cd backend && python -m scripts.verify_screen_live_s2 [--limit N]`
"""
from __future__ import annotations

import argparse
import asyncio
import json
from decimal import Decimal

import httpx

from app.analysis.application.scan_live_screen import ScanLiveScreen
from app.analysis.domain.live_patterns import LiveThresholds
from app.analysis.domain.live_screen import LiveScreenHistory
from app.analysis.infrastructure.live_screen_store import SqlLiveScreenStore
from app.marketdata.domain.models import LiveScreenQuoteBatch
from app.marketdata.infrastructure.eastmoney import EastmoneyAdapter
from app.shared.infra.db import session_scope
from app.shared.kernel.time import now_cn
from scripts.probe_screen_live import BOX_BARS, DEFAULT_THRESHOLDS, evaluate, load_trade_dates


class _Quotes:
    def __init__(self, batch: LiveScreenQuoteBatch) -> None:
        self._batch = batch

    async def execute(self, codes: tuple[str, ...]) -> LiveScreenQuoteBatch:
        return self._batch


class _Calendar:
    async def get_calendar(self):  # pragma: no cover - 直接调 _evaluate，不走闸门
        raise AssertionError("对拍脚本不经过闸门")


def _diff(probe_hits: list[dict[str, object]], scan_hits: list) -> list[str]:
    probe_codes = {str(item["code"]) for item in probe_hits}
    scan_codes = {hit.code for hit in scan_hits}
    problems: list[str] = []
    for code in sorted(probe_codes - scan_codes):
        problems.append(f"probe 命中但扫描未命中：{code}")
    for code in sorted(scan_codes - probe_codes):
        hit = next(hit for hit in scan_hits if hit.code == code)
        problems.append(f"扫描命中但 probe 未命中：{code} price={hit.price} box={hit.box_high}")
    by_code = {str(item["code"]): item for item in probe_hits}
    for hit in scan_hits:
        item = by_code.get(hit.code)
        if item is None:
            continue
        if Decimal(str(item["price"])) != hit.price:
            problems.append(f"{hit.code} price {item['price']} != {hit.price}")
        if Decimal(str(item["box_high"])) != hit.box_high:
            problems.append(f"{hit.code} box_high {item['box_high']} != {hit.box_high}")
        expected = (hit.price / hit.box_high - 1).quantize(Decimal("0.0001"))
        if hit.break_pct is not None and expected != hit.break_pct:
            problems.append(f"{hit.code} break_pct {expected} != {hit.break_pct}")
    return problems


async def main(limit: int | None) -> int:
    moment = now_cn()
    # 窗口只取「已完成」日线：盘后 kline_daily 可能已写入当日 bar，含当日会让 C1 永假
    dates = [day for day in await load_trade_dates(limit=BOX_BARS + 5) if day < moment.date()]
    if len(dates) < BOX_BARS:
        print(f"kline_daily 只有 {len(dates)} 个已完成交易日，对拍中止")
        return 1
    window = sorted(dates[:BOX_BARS])

    async with session_scope() as session:
        store = SqlLiveScreenStore(session)
        history = await store.load(window)
        latest = await store.latest_trade_date()

    if limit:
        history = LiveScreenHistory(
            rows=history.rows[:limit], trade_dates=history.trade_dates, short_bars=history.short_bars
        )
    codes = tuple(sorted(history.by_code()))

    async with httpx.AsyncClient(timeout=20) as client:
        batch = await EastmoneyAdapter(client).get_live_screen_quotes(codes)

    thresholds = LiveThresholds(
        vol_ratio_min=Decimal(str(DEFAULT_THRESHOLDS["min_volume_ratio"])),
        box_amp_min=Decimal(str(DEFAULT_THRESHOLDS["min_box_amp"])),
        box_amp_max=Decimal(str(DEFAULT_THRESHOLDS["max_box_amp"])),
        amount_min=Decimal(str(DEFAULT_THRESHOLDS["min_amount"])),
    )
    scanner = ScanLiveScreen(
        history=_HistoryPort(history),
        quotes=_Quotes(batch),
        store=_Store(),
        events=_Events(),
        calendar=_Calendar(),  # type: ignore[arg-type]
        thresholds=thresholds,
    )
    scan_hits, price_missing, ratio_missing = scanner._evaluate(batch, history, moment)
    probe = evaluate(batch, history)

    problems = _diff(probe["hit_list"], scan_hits)
    summary = {
        "window": [window[0].isoformat(), window[-1].isoformat()],
        "latest_trade_date": None if latest is None else latest.isoformat(),
        "history_rows": len(history.rows),
        "short_bars": history.short_bars,
        "requested": batch.requested,
        "quotes": len(batch.rows),
        "failed_batches": batch.failed_batches,
        "as_of": moment.isoformat(),
        "probe_hits": probe["hits"],
        "scan_hits": len(scan_hits),
        "price_missing": price_missing,
        "volume_ratio_missing": ratio_missing,
        "probe_condition_pass_counts": probe["condition_pass_counts"],
        "problems": problems,
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    if problems:
        return 1
    print("\n[OK] probe 与 S2 扫描用例命中集合与数值完全一致")
    return 0


class _HistoryPort:
    def __init__(self, history: LiveScreenHistory) -> None:
        self._history = history

    async def latest_trade_date(self):  # pragma: no cover
        return self._history.trade_dates[-1] if self._history.trade_dates else None

    async def load(self, prev_trade_dates):  # pragma: no cover
        return self._history


class _Store:
    async def upsert(self, row) -> None:  # pragma: no cover - 对拍不写库
        return None

    async def list_unpublished(self, trade_date, pattern):  # pragma: no cover
        return []

    async def mark_published(self, trade_date, pattern, codes, *, published_at=None):  # pragma: no cover
        return 0


class _Events:
    async def execute(self, event, *, now=None, commit=True):  # pragma: no cover
        return None


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--limit", type=int, default=None, help="只对拍前 N 只（调试用）")
    args = parser.parse_args()
    raise SystemExit(asyncio.run(main(args.limit)))
