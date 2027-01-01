"""东方财富集合竞价适配器（原生实现，口径见 `docs/collection-schedule.md`）。

口径（见 `docs/collection-schedule.md` 决策记录）：
- **09:25 之后到 09:30 之前**，`clist` 的「最新价 / 成交量 / 成交额」就是集合竞价结果：
  价格 = 今日开盘价，量额 = 竞价撮合量额。09:30 一开盘就混入连续竞价，采集窗口只有 5 分钟
  （由用例判窗口，适配器只管取数）。
- 涨停幅度复用 `shared.kernel.trading_rules.limit_pct`（主板 10%（含 ST）/ 创业科创 20% /
  北交 30%），不重复实现，避免和交易规则对不上。
- `match_ratio`（竞价额 / 昨日成交额）查询时现算，不落库——昨日成交额不在本请求里。
"""
from __future__ import annotations

import asyncio
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx

from app.marketdata.domain.models import AuctionFetch, AuctionTick
from app.marketdata.infrastructure.circuit import UpstreamBlocked
from app.shared.kernel.errors import DataUnavailable
from app.shared.kernel.trading_rules import limit_prices

CLIST_URL = "https://push2.eastmoney.com/api/qt/clist/get"
# 全市场 A 股：深主板 + 创业板 + 沪主板 + 科创板 + 北交所
FS_ALL = "m:0+t:6,m:0+t:80,m:1+t:2,m:1+t:23,m:0+t:81+s:2048"
FIELDS = "f12,f14,f2,f3,f5,f6,f8,f15,f16,f17,f18"
PAGE_SIZE = 100  # 东财 clist 的 pz 上限就是 100
MAX_PAGES = 80  # 全市场 5900+ 只，滚 60 页足够，留余量
# 东财 f5（成交量）的单位是「手」，本项目全库统一存「股」
HUNDRED = 100
_SLEEP = 0.05
AUCTION_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
    ),
    "Referer": "https://quote.eastmoney.com/",
    "Accept": "application/json, text/plain, */*",
}


def _num(value: Any) -> Decimal | None:
    if value is None or value in ("-", ""):
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None


def _limit_up(prev_close: Decimal | None, code: str, name: str) -> Decimal | None:
    if prev_close is None or prev_close <= 0:
        return None
    return limit_prices(prev_close, code, name)[0]


def parse_auction_row(item: dict) -> AuctionTick | None:
    """把 clist 的一行转成 `AuctionTick`；代码非 6 位数字或价格无效返回 None。"""
    code = str(item.get("f12") or "").strip()
    if len(code) != 6 or not code.isdigit():
        return None
    name = str(item.get("f14") or "")
    prev_close = _num(item.get("f18"))
    price = _num(item.get("f2"))
    if price is None or price <= 0:
        return None
    change_pct = _num(item.get("f3"))
    volume = _num(item.get("f5"))
    limit_up = _limit_up(prev_close, code, name)
    return AuctionTick(
        code=code,
        auction_price=price,
        prev_close=prev_close,
        # f3 是百分数（10.00 = +10%），domain 口径是比例，落库前 /100
        change_pct=(change_pct / Decimal(100)).quantize(Decimal("0.0001")) if change_pct is not None else None,
        # f5 是「手」，`auction_volume` 与 kline_daily.volume 一样存「股」（item 181：
        # 这里原先漏了 ×100，2026-11-20 / 11-24 的竞价量因此按手入库）
        auction_volume=int(volume * HUNDRED) if volume is not None else None,
        auction_amount=_num(item.get("f6")),
        limit_up=limit_up,
        is_limit=bool(limit_up is not None and price >= limit_up - Decimal("0.005")),
        match_ratio=None,
        name=name,
    )


class EastmoneyAuctionAdapter:
    """东财 clist 全市场快照：09:25 定开盘价后取一次即为竞价结果。"""

    def __init__(
        self, client: httpx.AsyncClient, *, timeout: float = 20.0, retries: int = 3
    ) -> None:
        self._client = client
        self._timeout = timeout
        self._retries = retries

    async def fetch_auction(self) -> list[AuctionTick]:
        """竞价快照的列表形态入口（探活/对拍用）。采集链路请用 `fetch_auction_batch`。"""
        return list((await self.fetch_auction_batch()).ticks)

    async def fetch_auction_batch(self) -> AuctionFetch:
        """翻页取全市场竞价快照，带完整性元数据（C 路线评审 F3）。

        旧语义「宁可少几只」把单页失败静默吞掉、残欠缺列照样按成功落库，窗口一关
        当天就再也无人补。现在失败页与触顶截断都装进 `AuctionFetch` 返回给
        `CollectAuction`：partial 不满足 stored 语义，窗口内继续补、窗口关后写
        gap/failure。首页失败仍抛 `DataUnavailable`（整轮没数据，按旧口径降级）。
        """
        total, rows = await self._fetch_page(1)
        collected = list(rows)
        required_pages = (total + PAGE_SIZE - 1) // PAGE_SIZE if total else 1
        pages = min(MAX_PAGES, required_pages)
        failed_pages = 0
        truncated = required_pages > MAX_PAGES
        for page in range(2, pages + 1):
            try:
                _, page_rows = await self._fetch_page(page)
            except DataUnavailable:
                # 单页失败不放弃整轮，但必须留痕：这一页的标的当天还没有。
                failed_pages += 1
                continue
            if not page_rows:
                # 上游 total 说有剩余却给了空页：静默少给，按截断处理。
                truncated = truncated or (total > 0 and len(collected) < total)
                break
            collected.extend(page_rows)
            await asyncio.sleep(_SLEEP)
        if total > 0 and failed_pages == 0 and not truncated:
            truncated = len(collected) < total

        parsed: list[AuctionTick] = []
        seen: set[str] = set()
        for item in collected:
            tick = parse_auction_row(item)
            if tick is None or tick.code in seen:
                continue
            seen.add(tick.code)
            parsed.append(tick)
        if not parsed:
            raise DataUnavailable("东财集合竞价无有效数据")
        return AuctionFetch(
            ticks=tuple(parsed), failed_pages=failed_pages, truncated=truncated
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
                    CLIST_URL, params=params, headers=AUCTION_HEADERS, timeout=self._timeout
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
