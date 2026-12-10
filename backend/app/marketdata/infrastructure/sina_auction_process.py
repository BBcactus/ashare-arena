"""新浪集合竞价**过程**适配器 —— `AuctionProcessSourcePort` 的主源实现。

与 `sina_auction.py` 打同一个端点（`https://hq.sinajs.cn/list=`，GBK，必须带
`Referer: https://finance.sina.com.cn/`），区别只在**读哪几个字段**：

- `sina_auction.py` 读 `现价/量/额`（下标 3/8/9），只在 09:25 定盘之后有意义；
- 本模块读 **虚拟匹配价/量和五档**（下标 6/7/10/11/20/21），这是竞价窗口内唯一有值的部分。

2026-12-10 09:14–09:26 实测（`backend/data/raw/auction_probe/20261210/`，600000/000001…）：

- 竞价窗口内 `现价`(3) 与 `成交量`(8) **恒为 0**，09:25 定盘那一秒才变成开盘价与竞价成交量；
- 虚拟匹配价在 `竞买价`(6) = `竞卖价`(7) = `买一价`(11)，虚拟匹配量在 `买一量`(10)，单位**股**；
- 源时间戳在 `30`（`2026-12-10`）+ `31`（`09:24:54`），逐帧前进——窗口内它才是「源活没活」的证据。

**窗口内只认「竞买价 == 竞卖价」为虚拟匹配价**：窗口外这两个字段是「买一价/卖一价」
（顺序同 `sina_auction.py` 的 6/7），拿买一价冒充匹配价会写进假的 `match_price`。
**09:25 定盘（`现价` > 0）之后改走现价 + 成交量**：那时 `现价` 就是开盘价（最终竞价成交价）、
`成交量`(8) 是竞价成交量，而 6/7 已经回到真实买卖盘口（实测 09:25:00 600000：
`现价=今开=10.340`、`量=748700` 股、买一 10.32/1300）。`现价` 为 0 时不报错、也不拿 0
当匹配价——缺数据一律 `None`（见 `AuctionFrame`）。

未匹配量（`unmatched_volume`）本适配器**不推**：两个量只有在「买一价=卖一价=匹配价且两侧量
不等」时才可推（设计稿 §3.2），窗口内新浪两侧量恒相等，推不出就该留 NULL 而不是估一个数。
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal

import httpx

from app.marketdata.domain.models import AuctionFrame
from app.marketdata.infrastructure.sina_auction import (
    _LINE_RE,
    BATCH_SIZE,
    DEFAULT_HEADERS,
    MAX_CONCURRENCY,
    SINA_HQ_URL,
    CodeProvider,
    _active_security_codes,
    _dec,
)
from app.marketdata.infrastructure.sina_minute import sina_symbol
from app.shared.infra.raw_store import RawStore
from app.shared.kernel.errors import DataUnavailable
from app.shared.kernel.time import CN_TZ, now_utc
from app.shared.kernel.trading_rules import normalize_code

logger = logging.getLogger(__name__)

#: 涨跌幅保留 4 位（ratio，0.0512 = +5.12%），与 `Quote` / `AuctionTick` 同口径。
_PCT_QUANT = Decimal("0.0001")

#: 至少要有到「状态」(32) 的字段，否则是脏行/上游改版。
_MIN_PARTS = 33

#: 停牌 / 退市状态位（与 `sina_auction.py` 的 SSR 口径一致）。
_SUSPENDED_STATUS = "-3"


def _source_ts(parts: list[str]) -> datetime | None:
    """`[30]` 日期 + `[31]` 时间 → 带时区的源时间戳；解析不了返回 None。"""
    raw_date = parts[30].strip()
    raw_time = parts[31].strip()
    if not raw_date or not raw_time:
        return None
    try:
        return datetime.fromisoformat(f"{raw_date}T{raw_time}").replace(tzinfo=CN_TZ)
    except ValueError:
        return None


def _volume(value: str) -> int | None:
    """量：新浪本来就是**股**，不 ×100；0/负/脏值当「没有」返回 None。"""
    parsed = _dec(value)
    if parsed is None or parsed <= 0:
        return None
    return int(parsed)


def _price(value: str) -> Decimal | None:
    """价：<=0 是「没有盘口」而不是「价格是 0」。"""
    parsed = _dec(value)
    if parsed is None or parsed <= 0:
        return None
    return parsed


def parse_auction_process_line(
    line: str, *, captured_at: datetime
) -> tuple[str, AuctionFrame] | None:
    """解析一行 hq 响应 → `(code, AuctionFrame)`；脏行/停牌/无盘口返回 None。"""
    match = _LINE_RE.match(line.strip())
    if match is None:
        return None
    symbol, body = match.group(1), match.group(2)
    parts = body.split(",")
    if len(parts) < _MIN_PARTS:
        return None
    try:
        code = normalize_code(symbol)
    except (ArithmeticError, ValueError):  # 脏代码直接跳过
        return None
    if parts[32].strip() == _SUSPENDED_STATUS:
        return None

    bid1_price = _price(parts[11])
    ask1_price = _price(parts[21])
    bid1_volume = _volume(parts[10])
    ask1_volume = _volume(parts[20])
    prev_close = _price(parts[2])
    price = _price(parts[3])
    # 两条分支给的值类型不同（定盘后一定有价，窗口内可能推不出），先声明再赋值
    match_price: Decimal | None
    match_volume: int | None
    if price is not None:
        # 09:25 定盘之后：现价就是开盘价（= 最终竞价成交价），量是竞价成交量（股）。
        # 实测 09:25:00 那一秒：price=open=10.340、volume=748700、买一已回到真实盘口，
        # 此时 6/7 不再是虚拟匹配价的对，所以定盘后必须改走现价/成交量。
        match_price = price
        match_volume = _volume(parts[8])
    else:
        # 竞价窗口内：6/7 是虚拟匹配价的对（两者恒相等），量在买一量(10)，单位股。
        bid_quote = _price(parts[6])
        ask_quote = _price(parts[7])
        match_price = bid_quote if bid_quote is not None and bid_quote == ask_quote else None
        # 匹配价没有时，买一量也就不再是「虚拟匹配量」，不能顺手套上去。
        match_volume = bid1_volume if match_price is not None else None

    if match_price is None and bid1_price is None and ask1_price is None:
        # 窗口外静默段（新浪给全 0）没有可记录的状态，跳过而不是写一帧全 NULL。
        return None

    change_pct: Decimal | None = None
    if match_price is not None and prev_close is not None:
        change_pct = (match_price / prev_close - 1).quantize(_PCT_QUANT, rounding=ROUND_HALF_UP)

    frame = AuctionFrame(
        code=code,
        trade_date=captured_at.astimezone(CN_TZ).date(),
        captured_at=captured_at,
        source_ts=_source_ts(parts),
        match_price=match_price,
        match_volume=match_volume,
        # 新浪不给「匹配额」字段（下标 9 是全天成交额，窗口内为 0），不拿价×量估一个。
        match_amount=None,
        unmatched_volume=None,
        unmatched_side=None,
        bid1_price=bid1_price,
        bid1_volume=bid1_volume,
        ask1_price=ask1_price,
        ask1_volume=ask1_volume,
        prev_close=prev_close,
        change_pct=change_pct,
        source="sina",
    )
    return code, frame


def parse_auction_process_text(text: str, *, captured_at: datetime) -> list[AuctionFrame]:
    """解析整批响应（每行一只）；按代码升序去重返回。"""
    frames: dict[str, AuctionFrame] = {}
    for line in text.splitlines():
        parsed = parse_auction_process_line(line, captured_at=captured_at)
        if parsed is not None:
            frames[parsed[0]] = parsed[1]
    return [frames[code] for code in sorted(frames)]


class SinaAuctionProcessAdapter:
    """新浪竞价过程适配器（`AUCTION_PROCESS` 主源）。

    构造函数约定与其它适配器一致（第一个位置参数是 `httpx.AsyncClient`，
    `raw_store` / `cache` / `timeout` 可选），`registry._build_generic` 才能自动注入。
    """

    DEFAULT_HEADERS = DEFAULT_HEADERS

    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        codes: Sequence[str] | None = None,
        code_provider: CodeProvider | None = None,
        raw_store: RawStore | None = None,
        timeout: float = 10.0,
        concurrency: int = MAX_CONCURRENCY,
        batch_size: int = BATCH_SIZE,
    ) -> None:
        self._client = client
        self._codes = list(codes) if codes is not None else None
        self._provider = code_provider
        self._raw_store = raw_store
        self._timeout = timeout
        self._semaphore = asyncio.Semaphore(max(1, concurrency))
        self._batch_size = max(1, batch_size)

    async def _resolve_codes(self) -> list[str]:
        if self._codes is not None:
            return [normalize_code(code) for code in self._codes]
        provider = self._provider or _active_security_codes
        return [normalize_code(code) for code in await provider()]

    def _batches(self, codes: Sequence[str]) -> list[list[str]]:
        size = self._batch_size
        return [list(codes[i : i + size]) for i in range(0, len(codes), size)]

    async def _fetch_batch(self, batch: Sequence[str]) -> list[AuctionFrame]:
        # 上游认带市场前缀的符号（sh600000），`codes` 是 6 位纯代码。
        url = SINA_HQ_URL + ",".join(sina_symbol(code) for code in batch)
        async with self._semaphore:
            response = await self._client.get(
                url, headers=self.DEFAULT_HEADERS, timeout=self._timeout
            )
            response.raise_for_status()
        text = response.content.decode("gbk", "replace")
        if self._raw_store is not None:
            await self._raw_store.save(
                "sina", "auction_process", request={"symbols": ",".join(batch)}, payload=text
            )
        captured_at = now_utc().replace(microsecond=0)
        return parse_auction_process_text(text, captured_at=captured_at)

    async def fetch_auction_process(self, codes: Sequence[str] | None = None) -> list[AuctionFrame]:
        """抓一帧竞价过程（一票一条）。`codes=None` 时拉全市场（约 45 个请求）。"""
        if codes is None:
            resolved = await self._resolve_codes()
        else:
            resolved = [normalize_code(code) for code in codes]
        if not resolved:
            raise DataUnavailable("新浪竞价过程没有可查询的代码（securities 表为空？）")
        batches = self._batches(resolved)
        started = now_utc()
        results = await asyncio.gather(
            *(self._fetch_batch(batch) for batch in batches), return_exceptions=True
        )
        frames: dict[str, AuctionFrame] = {}
        for batch, result in zip(batches, results, strict=True):
            if isinstance(result, BaseException):
                logger.warning(
                    "新浪竞价过程批次失败 start=%s end=%s err=%s",
                    batch[0],
                    batch[-1],
                    result,
                )
                continue
            for frame in result:
                frames[frame.code] = frame
        if not frames:
            raise DataUnavailable(
                f"新浪竞价过程无有效数据（{len(batches)} 批全部失败或全无盘口，"
                f"started={started.isoformat()}）"
            )
        return [frames[code] for code in sorted(frames)]


__all__ = [
    "SinaAuctionProcessAdapter",
    "parse_auction_process_line",
    "parse_auction_process_text",
]
