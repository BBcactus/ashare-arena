"""腾讯集合竞价**过程**适配器 —— `AuctionProcessSourcePort` 的备源实现。

接口：`https://qt.gtimg.cn/q=sh600000,sz000001,...`（**GBK** 文本，`~` 分隔，必须带
`Referer: https://gu.qq.com/`）。与新浪的差别（2026-12-10 09:14–09:26 实测
`backend/data/raw/auction_probe/20261210/`）：

- **现价 `[3]` 直接就是虚拟匹配价**（窗口内 `买一价[9] = 卖一价[19] = 现价[3]`），
  不像新浪那样只在 6/7 里藏着；
- **数量单位是「手」**：`买一量[10]` 是手，×100 才是股。实测 600000 09:22 腾讯 1000 手
  = 新浪 100000 股；688981 09:22 是 347 手 = 34700 股 vs 新浪 34667 股——手到股有
  ±50 股的四舍五入误差，**不要拿它跟新浪精确对拍**；
- 源时间戳在 `[30]`（`20261210092454`），窗口内逐帧前进。

`今开[5]` 在 09:25 定盘那一秒之前一直是 0，之后才变成开盘价——用它区分「窗口内」与
「已定盘」：定盘后成交量在 `[6]`（手，竞价成交量），窗口内虚拟匹配量在 `[10]`（手）。
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal

import httpx

from app.marketdata.domain.models import AuctionFrame
from app.marketdata.infrastructure.tencent import (
    TENCENT_BASE,
    TencentAdapter,
    _dec,
    tencent_symbol,
)
from app.shared.infra.raw_store import RawStore
from app.shared.kernel.errors import DataUnavailable
from app.shared.kernel.time import CN_TZ, now_utc
from app.shared.kernel.trading_rules import normalize_code

logger = logging.getLogger(__name__)

DEFAULT_HEADERS = {
    "User-Agent": "Mozilla/5.0",
    "Referer": "https://gu.qq.com/",
}

#: `qt.gtimg.cn` 单次最多约 50 只（与 `TencentAdapter.get_depths` 同口径）。
BATCH_SIZE = 50

#: 并发上限：备源只做降级，别把它也打出限流。
MAX_CONCURRENCY = 4

#: 至少要有到「源时间戳」(30) 的字段；实测 80+ 个，不足就是脏行/上游改版。
_MIN_PARTS = 40

#: 手 → 股。
_SHARES_PER_LOT = 100

#: 涨跌幅保留 4 位（ratio，0.0512 = +5.12%）。
_PCT_QUANT = Decimal("0.0001")


def _price(value: str) -> Decimal | None:
    """价：<=0 是「没有盘口」而不是「价格是 0」。"""
    parsed = _dec(value)
    if parsed is None or parsed <= 0:
        return None
    return parsed


def _lots_to_shares(value: str) -> int | None:
    """手 → 股（×100）；0/负/脏值当「没有」返回 None。**688 也是手**，不特判。"""
    parsed = _dec(value)
    if parsed is None or parsed <= 0:
        return None
    return int(parsed) * _SHARES_PER_LOT


def parse_auction_process_line(
    line: str, *, captured_at: datetime
) -> tuple[str, AuctionFrame] | None:
    """解析一条 `v_sh600000="..."` → `(code, AuctionFrame)`；脏行/无盘口返回 None。"""
    if '="' not in line:
        return None
    body = line.strip().split('="', 1)[1].rstrip(";").rstrip('"')
    parts = body.split("~")
    if len(parts) < _MIN_PARTS:
        return None
    try:
        code = normalize_code(parts[2])
    except (ArithmeticError, ValueError):  # 脏代码直接跳过
        return None

    price = _price(parts[3])
    if price is None:
        return None
    open_price = _price(parts[5])
    prev_close = _price(parts[4])
    bid1_price = _price(parts[9])
    ask1_price = _price(parts[19])
    bid1_volume = _lots_to_shares(parts[10])
    ask1_volume = _lots_to_shares(parts[20])
    if bid1_price is None and ask1_price is None and open_price is None:
        # 窗口外的静默段（腾讯给全 0 且现价是昨收）没有可记录的状态，跳过。
        return None

    # 定盘前 [6] 是全天成交量（窗口内为 0），定盘后才是竞价成交量（手）。
    settled = open_price is not None
    match_volume = _lots_to_shares(parts[6]) if settled else bid1_volume

    change_pct: Decimal | None = None
    if prev_close is not None:
        change_pct = (price / prev_close - 1).quantize(_PCT_QUANT, rounding=ROUND_HALF_UP)

    frame = AuctionFrame(
        code=code,
        trade_date=captured_at.astimezone(CN_TZ).date(),
        captured_at=captured_at,
        source_ts=TencentAdapter._parse_ts(parts[30]) if len(parts) > 30 else None,
        match_price=price,
        match_volume=match_volume,
        # 腾讯不给「匹配额」字段（窗口内 [38] 额为空/0），不拿价×量估一个。
        match_amount=None,
        unmatched_volume=None,
        unmatched_side=None,
        bid1_price=bid1_price,
        bid1_volume=bid1_volume,
        ask1_price=ask1_price,
        ask1_volume=ask1_volume,
        prev_close=prev_close,
        change_pct=change_pct,
        source="tencent",
    )
    return code, frame


def parse_auction_process_text(text: str, *, captured_at: datetime) -> list[AuctionFrame]:
    """解析整批响应（`;` 分隔多条）；按代码升序去重返回。"""
    frames: dict[str, AuctionFrame] = {}
    for line in text.split(";"):
        parsed = parse_auction_process_line(line, captured_at=captured_at)
        if parsed is not None:
            frames[parsed[0]] = parsed[1]
    return [frames[code] for code in sorted(frames)]


class TencentAuctionProcessAdapter:
    """腾讯竞价过程适配器（`AUCTION_PROCESS` 备源）。"""

    DEFAULT_HEADERS = DEFAULT_HEADERS

    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        codes: Sequence[str] | None = None,
        raw_store: RawStore | None = None,
        timeout: float = 6.0,
        concurrency: int = MAX_CONCURRENCY,
        batch_size: int = BATCH_SIZE,
    ) -> None:
        self._client = client
        self._codes = list(codes) if codes is not None else None
        self._raw_store = raw_store
        self._timeout = timeout
        self._semaphore = asyncio.Semaphore(max(1, concurrency))
        self._batch_size = max(1, batch_size)

    async def _resolve_codes(self) -> list[str]:
        if self._codes is not None:
            return [normalize_code(code) for code in self._codes]
        # 与新浪同口径：默认全市场在市代码，避免备源与主源覆盖面不一致。
        from app.marketdata.infrastructure.sina_auction import _active_security_codes

        return [normalize_code(code) for code in await _active_security_codes()]

    def _batches(self, codes: Sequence[str]) -> list[list[str]]:
        size = self._batch_size
        return [list(codes[i : i + size]) for i in range(0, len(codes), size)]

    async def _fetch_batch(self, batch: Sequence[str]) -> list[AuctionFrame]:
        symbols = ",".join(tencent_symbol(code) for code in batch)
        async with self._semaphore:
            response = await self._client.get(
                f"{TENCENT_BASE}{symbols}",
                headers=self.DEFAULT_HEADERS,
                timeout=self._timeout,
            )
            response.raise_for_status()
        text = response.content.decode("gbk", "replace")
        if self._raw_store is not None:
            await self._raw_store.save(
                "tencent", "auction_process", request={"symbols": symbols}, payload=text
            )
        captured_at = now_utc().replace(microsecond=0)
        return parse_auction_process_text(text, captured_at=captured_at)

    async def fetch_auction_process(self, codes: Sequence[str] | None = None) -> list[AuctionFrame]:
        """抓一帧竞价过程（一票一条）。`codes=None` 时拉全市场（约 120 个请求）。"""
        if codes is None:
            resolved = await self._resolve_codes()
        else:
            resolved = [normalize_code(code) for code in codes]
        if not resolved:
            raise DataUnavailable("腾讯竞价过程没有可查询的代码（securities 表为空？）")
        batches = self._batches(resolved)
        started = now_utc()
        results = await asyncio.gather(
            *(self._fetch_batch(batch) for batch in batches), return_exceptions=True
        )
        frames: dict[str, AuctionFrame] = {}
        for batch, result in zip(batches, results, strict=True):
            if isinstance(result, BaseException):
                logger.warning(
                    "腾讯竞价过程批次失败 start=%s end=%s err=%s",
                    batch[0],
                    batch[-1],
                    result,
                )
                continue
            for frame in result:
                frames[frame.code] = frame
        if not frames:
            raise DataUnavailable(
                f"腾讯竞价过程无有效数据（{len(batches)} 批全部失败或全无盘口，"
                f"started={started.isoformat()}）"
            )
        return [frames[code] for code in sorted(frames)]


__all__ = [
    "BATCH_SIZE",
    "MAX_CONCURRENCY",
    "TencentAuctionProcessAdapter",
    "parse_auction_process_line",
    "parse_auction_process_text",
]
