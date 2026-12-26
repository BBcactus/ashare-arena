"""新浪集合竞价适配器 —— `AuctionSourcePort` 的等价源实现。

接口：`https://hq.sinajs.cn/list=sh600000,sz000001,...`（**GBK** 文本，必须带
`Referer: https://finance.sina.com.cn/`，否则 403）。每行::

    var hq_str_sh600000="浦发银行,10.170,10.260,10.320,10.380,10.100,10.320,10.330,
                         53959508,554742907.000,<买一量>,<买一价>,...,<卖五价>,
                         2026-12-02,14:01:19,00";

字段（0 基，实测 2026-12-02 34 字段，北交所多 4 个尾部字段但前 10 位一致）：

===== ==================================================================
0     名称
1     今开（09:25 之后就是集合竞价成交价）
2     昨收
3     现价（= 集合竞价成交价）
4     最高
5     最低
6     买一价 / 7 卖一价
8     成交量（**股**）
9     成交额（**元**）
30    日期（`2026-12-02`）
31    时间（`09:25:00`）
32    状态（`00` 正常；`-3` 停牌/退市，此时现价全 0）
===== ==================================================================

口径（见 `docs/design/marketdata-alt-source-feasibility.md` §1 / §0.1.5）：

- **09:25–09:30** 之间，`现价` 就是集合竞价结果，`量/额` 就是竞价撮合量额；
  窗口判定在用例（`collect_auction.py`）里做，适配器只管取数。
- **单位**：新浪直接给「股」和「元」，与仓库 `AuctionTick` 约定一致，**不换算**。
  东财是「手」，所以东财适配器要 ×100——两处不能互相抄。
- **单次 120 只上限**（实测传 150 只只回 120 行），全市场约 5400 只 → 约 45 个请求。
- **并发 4–6**：压进 09:25–09:30 这 5 分钟窗口。`asyncio.Semaphore` 限流，
  不让一个 2700 只的市场把上游打出 403。
- 停牌/无现价（现价 ≤ 0）**直接跳过**，不拿 0 或昨收冒充——「拿不到」不能变成
  「没变化」；全部跳过时抛 `DataUnavailable`，不返回空列表。
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable, Sequence
from decimal import ROUND_HALF_UP, Decimal

import httpx

from app.marketdata.domain.models import AuctionFetch, AuctionTick
from app.marketdata.infrastructure.sina_minute import sina_symbol
from app.shared.infra.cache import TTLCache
from app.shared.infra.raw_store import RawStore
from app.shared.kernel.errors import DataUnavailable
from app.shared.kernel.time import now_utc
from app.shared.kernel.trading_rules import limit_prices, normalize_code

logger = logging.getLogger(__name__)

SINA_HQ_URL = "https://hq.sinajs.cn/list="

#: 新浪 `list=` 单次上限 120 只（实测传 150 只只回 120 行）。
BATCH_SIZE = 120

#: 并发上限：4–6 是压 09:25–09:30 窗口的实测区间，取 6。
MAX_CONCURRENCY = 6

#: 新浪 `hq_str_<symbol>="..."` 的正则。
_LINE_RE = re.compile(r'var\s+hq_str_([a-z]{2}\d{6})\s*=\s*"(.*)"\s*;?\s*$')

#: 涨停价比较的容差（与东财口径一致：价格精确到分，比较留半分）。
_LIMIT_EPS = Decimal("0.005")

#: 涨跌幅保留 4 位（ratio，0.0512 = +5.12%）。
_PCT_QUANT = Decimal("0.0001")

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
    ),
    "Referer": "https://finance.sina.com.cn/",
}

#: 代码提供方（默认查 `securities` 表；测试注入静态列表）。
CodeProvider = Callable[[], Awaitable[Sequence[str]]]


def _dec(value: object) -> Decimal | None:
    text = str(value).strip()
    if text in ("", "-", "--"):
        return None
    try:
        return Decimal(text)
    except (ArithmeticError, ValueError):
        return None


def _limit_up(prev_close: Decimal, code: str, name: str | None) -> Decimal | None:
    """涨停价（复用交易规则，不重复实现；无涨跌幅的标的返回 None）。"""
    try:
        return limit_prices(prev_close, code, name)[0]
    except Exception:
        logger.warning("竞价涨停价计算失败 code=%s prev_close=%s", code, prev_close, exc_info=True)
        return None


def parse_auction_line(line: str) -> AuctionTick | None:
    """解析一行 `var hq_str_sh600000="...";`；停牌/脏行返回 None。"""
    match = _LINE_RE.match(line.strip())
    if match is None:
        return None
    symbol, body = match.group(1), match.group(2)
    parts = body.split(",")
    # 前 10 位是名称/今开/昨收/现价/最高/最低/买一/卖一/量/额；不足就是脏行。
    if len(parts) < 10:
        return None
    try:
        code = normalize_code(symbol)
    except (ArithmeticError, ValueError):  # 脏代码直接跳过
        return None
    name = parts[0].strip() or None
    price = _dec(parts[3])
    prev_close = _dec(parts[2])
    volume = _dec(parts[8])
    amount = _dec(parts[9])
    # 停牌/退市（新浪现价 0、状态 -3）不产生竞价行，不能拿 0 冒充。
    if price is None or prev_close is None or volume is None or amount is None:
        return None
    if price <= 0 or prev_close <= 0:
        return None
    change_pct = (price / prev_close - 1).quantize(_PCT_QUANT, rounding=ROUND_HALF_UP)
    limit_up = _limit_up(prev_close, code, name)
    return AuctionTick(
        code=code,
        auction_price=price,
        prev_close=prev_close,
        change_pct=change_pct,
        # 新浪上游就是「股」，不 ×100（东财才是手）
        auction_volume=int(volume),
        auction_amount=amount,
        limit_up=limit_up,
        is_limit=limit_up is not None and price >= limit_up - _LIMIT_EPS,
        match_ratio=None,
        name=name,
    )


def parse_auction_text(text: str) -> list[AuctionTick]:
    """解析整批响应（每行一只）；按代码升序去重返回。"""
    ticks: dict[str, AuctionTick] = {}
    for line in text.splitlines():
        tick = parse_auction_line(line)
        if tick is not None:
            ticks[tick.code] = tick
    return [ticks[code] for code in sorted(ticks)]


async def _active_security_codes() -> list[str]:
    """全市场在市代码（`securities.status == 'active'`）。

    基础设施层直接查库是既有范式（见 `source_health.py`）；不在 application 层
    多包一层，避免为「拿一列代码」新增用例。
    """
    from sqlalchemy import select

    from app.marketdata.infrastructure.models import Security
    from app.shared.infra.db import session_scope

    async with session_scope() as session:
        result = await session.execute(
            select(Security.code).where(Security.status == "active").order_by(Security.code)
        )
        return [str(code) for code in result.scalars()]


class SinaAuctionAdapter:
    """新浪集合竞价适配器（默认关闭上线，probe-only shadow）。"""

    DEFAULT_HEADERS = DEFAULT_HEADERS

    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        codes: Sequence[str] | None = None,
        code_provider: CodeProvider | None = None,
        raw_store: RawStore | None = None,
        cache: TTLCache | None = None,
        timeout: float = 10.0,
        concurrency: int = MAX_CONCURRENCY,
        batch_size: int = BATCH_SIZE,
    ) -> None:
        self._client = client
        self._codes = list(codes) if codes is not None else None
        self._provider = code_provider
        self._raw_store = raw_store
        self._cache = cache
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

    async def _fetch_batch(self, batch: Sequence[str]) -> list[AuctionTick]:
        # 上游认的是带市场前缀的符号（sh600000），`codes` 是 6 位纯代码。
        url = SINA_HQ_URL + ",".join(sina_symbol(code) for code in batch)
        async with self._semaphore:
            response = await self._client.get(
                url, headers=self.DEFAULT_HEADERS, timeout=self._timeout
            )
            response.raise_for_status()
        return parse_auction_text(response.content.decode("gbk", "replace"))

    async def fetch_auction(self, codes: Sequence[str] | None = None) -> list[AuctionTick]:
        """集合竞价快照的列表形态入口（探活窄接口用）。采集链路请用 `fetch_auction_batch`。"""
        return list((await self.fetch_auction_batch(codes)).ticks)

    async def fetch_auction_batch(
        self, codes: Sequence[str] | None = None
    ) -> AuctionFetch:
        """集合竞价快照 + 完整性元数据（C 路线评审 F3 同口径）。

        `codes` 为 None 时拉全市场（约 45 个请求，并发 ≤ 6）；传了只拉这几只
        （探活用的窄接口，避免休市日或每次探活都全市场白拉）。
        批级失败记进 `failed_pages`（一批 = 一「页」）——旧实现把失败批次静默
        吞成 warning、残缺列照当完整快照，与东财源同一问题。
        """
        if codes is None:
            resolved = await self._resolve_codes()
        else:
            resolved = [normalize_code(code) for code in codes]
        if not resolved:
            raise DataUnavailable("新浪竞价没有可查询的代码（securities 表为空？）")
        batches = self._batches(resolved)
        started = now_utc()
        results = await asyncio.gather(
            *(self._fetch_batch(batch) for batch in batches), return_exceptions=True
        )
        ticks: dict[str, AuctionTick] = {}
        failures = 0
        for batch, result in zip(batches, results, strict=True):
            if isinstance(result, BaseException):
                failures += 1
                logger.warning(
                    "新浪竞价批次失败 start=%s end=%s err=%s",
                    batch[0],
                    batch[-1],
                    result,
                )
                continue
            for tick in result:
                ticks[tick.code] = tick
        if not ticks:
            raise DataUnavailable(
                f"新浪集合竞价无有效数据（{len(batches)} 批全部失败或全为停牌，"
                f"started={started.isoformat()}）"
            )
        return AuctionFetch(
            ticks=tuple(ticks[code] for code in sorted(ticks)),
            failed_pages=failures,
            truncated=False,
        )


__all__ = [
    "BATCH_SIZE",
    "DEFAULT_HEADERS",
    "MAX_CONCURRENCY",
    "SINA_HQ_URL",
    "SinaAuctionAdapter",
    "parse_auction_line",
    "parse_auction_text",
]
