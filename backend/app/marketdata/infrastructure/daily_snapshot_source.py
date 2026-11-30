"""东方财富全市场当日日线快照适配器（收盘后一次 `clist` 拉全市场）。

为什么单独一个适配器，而不是复用 `auction_source`：
- 两者都走 `push2.eastmoney.com/api/qt/clist/get`，但口径不同——竞价快照要的是
  09:25 的撮合价，日线快照要的是收盘后的最终 OHLC + 量额；字段解析、过滤规则都不同。
- 分页/重试/限速逻辑与竞价一致，因此复用同一组 `CLIST_URL` / `FS_ALL` / headers，
  避免两处 endpoint 常量漂移。

口径（见 `docs/data-bootstrap.md`）：
- `f2` 收盘价、`f17` 今开、`f15` 最高、`f16` 最低；`f5` 成交量（**手**，入库 ×100 成股）、
  `f6` 成交额（元）；`f3` 涨跌幅（百分数，domain 统一存比例，入库 ÷100）。
- **只返回当日确有成交的票**：`volume <= 0` 或价格缺失/为 0 的行直接丢弃，
  停牌/无成交不伪造 0 值（缺口由用例写 `gap`）。
- 单页失败不放弃整轮（记录 `failed_pages`），但第一页失败拿不到 `total` 直接抛；
  整轮最多 `max_seconds`，防止上游半死时把定时任务拖过下一次调度。
"""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx

from app.marketdata.domain.models import DailyBar, DailySnapshot
from app.marketdata.infrastructure.auction_source import (
    AUCTION_HEADERS,
    CLIST_URL,
    FIELDS,
    FS_ALL,
    MAX_PAGES,
    PAGE_SIZE,
)
from app.marketdata.infrastructure.circuit import UpstreamBlocked
from app.shared.kernel.errors import DataUnavailable
from app.shared.kernel.time import MARKET_CLOSE, combine_cn, now_cn, to_cn

logger = logging.getLogger(__name__)

#: 整轮上限：60 页 ×（正常 ~0.12s + 0.05s 间隔）约 11s；留足余量，但绝不无限拖
SNAPSHOT_MAX_SECONDS = 120.0
#: 页间间隔：与竞价快照一致，别把上游打成并发风暴
PAGE_DELAY = 0.05


def _dec(value: Any) -> Decimal | None:
    if value is None or value in ("-", ""):
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None


def parse_daily_snapshot_row(
    item: dict,
    *,
    trade_date: date,
    as_of: datetime,
    ingested_at: datetime,
) -> DailyBar | None:
    """把 `clist` 一行转成 `DailyBar`；非 6 位代码、无成交、价格无效返回 None。"""
    code = str(item.get("f12") or "").strip()
    if len(code) != 6 or not code.isdigit():
        return None
    close = _dec(item.get("f2"))
    open_ = _dec(item.get("f17"))
    high = _dec(item.get("f15"))
    low = _dec(item.get("f16"))
    volume_hands = _dec(item.get("f5"))
    if (
        close is None
        or close <= 0
        or open_ is None
        or open_ <= 0
        or high is None
        or high <= 0
        or low is None
        or low <= 0
    ):
        return None
    # 当日无成交（停牌）不写 0 值：缺数据必须由上层记 gap
    if volume_hands is None or volume_hands <= 0:
        return None
    change = _dec(item.get("f3"))
    return DailyBar(
        code=code,
        trade_date=trade_date,
        open=open_,
        high=high,
        low=low,
        close=close,
        volume=int(volume_hands) * 100,  # 东财给手，库内统一存股
        amount=_dec(item.get("f6")),
        change_pct=(
            None
            if change is None
            else (change / Decimal(100)).quantize(Decimal("0.0001"))
        ),
        as_of=as_of,
        ingested_at=ingested_at,
        source="eastmoney",
    )


class EastmoneyDailySnapshotAdapter:
    """东财 `clist` 全市场当日日线快照（收盘后调用一次）。"""

    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        timeout: float = 20.0,
        retries: int = 3,
        max_seconds: float = SNAPSHOT_MAX_SECONDS,
        page_delay: float = PAGE_DELAY,
    ) -> None:
        self._client = client
        self._timeout = timeout
        self._retries = max(1, retries)
        self._max_seconds = max(1.0, max_seconds)
        self._page_delay = max(0.0, page_delay)

    async def get_daily_snapshot(self, trade_date: date) -> DailySnapshot:
        started = time.monotonic()
        # 第一页失败拿不到 total，无法知道后面还有多少页 —— 直接抛，由用例降级 gap
        total, first = await self._fetch_page(1)
        pages = min(MAX_PAGES, max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE))
        raw: list[dict] = list(first)
        failed: list[int] = []
        truncated = False

        for page in range(2, pages + 1):
            if time.monotonic() - started >= self._max_seconds:
                truncated = True
                logger.warning(
                    "日线快照超过 %.0fs 上限，停在 %d/%d 页（已取 %d 行）",
                    self._max_seconds,
                    page - 1,
                    pages,
                    len(raw),
                )
                break
            try:
                _, rows = await self._fetch_page(page)
            except DataUnavailable as exc:
                # 单页失败不丢整轮：先落已拿到的，缺口由 failed_pages 如实上报
                logger.warning("日线快照第 %d/%d 页失败，跳过：%s", page, pages, exc)
                failed.append(page)
                continue
            if not rows:
                break
            raw.extend(rows)
            if self._page_delay:
                await asyncio.sleep(self._page_delay)

        now = now_cn()
        close_dt = combine_cn(trade_date, MARKET_CLOSE)
        as_of = now if trade_date == to_cn(now).date() and now < close_dt else close_dt
        bars: list[DailyBar] = []
        seen: set[str] = set()
        for item in raw:
            bar = parse_daily_snapshot_row(
                item, trade_date=trade_date, as_of=as_of, ingested_at=now
            )
            if bar is None or bar.code in seen:
                continue
            seen.add(bar.code)
            bars.append(bar)
        if not bars:
            raise DataUnavailable("东财全市场日线快照无有效数据")
        return DailySnapshot(
            trade_date=trade_date,
            bars=tuple(bars),
            pages=pages,
            failed_pages=tuple(failed),
            truncated=truncated,
            as_of=as_of,
        )

    async def _fetch_page(self, page: int) -> tuple[int, list[dict]]:
        params = {
            "pn": str(page),
            "pz": str(PAGE_SIZE),
            "po": "1",
            "np": "1",
            "fltt": "2",
            "invt": "2",
            "fid": "f6",
            "fs": FS_ALL,
            "fields": FIELDS,
        }
        last: Exception | None = None
        for attempt in range(self._retries):
            try:
                response = await self._client.get(
                    CLIST_URL,
                    params=params,
                    headers=AUCTION_HEADERS,
                    timeout=self._timeout,
                )
                response.raise_for_status()
                data = (response.json() or {}).get("data") or {}
                diff = data.get("diff") or []
                if isinstance(diff, dict):  # 上游偶发返回 dict 形态
                    diff = list(diff.values())
                return int(data.get("total") or 0), list(diff)
            except UpstreamBlocked as exc:
                # 熔断冷却 / 限速等待超时：一个字节都没发，别再退避重试
                last = exc
                break
            except (httpx.HTTPError, ValueError) as exc:
                last = exc
                if attempt < self._retries - 1:
                    await asyncio.sleep(0.6 * (attempt + 1))
        raise DataUnavailable(f"东财 clist 第 {page} 页请求失败：{last}")
