"""腾讯行情适配器：五档盘口（东财不返回五档，这是唯一的盘口来源之一）。

接口：`https://qt.gtimg.cn/q=sh600000`，返回 **GBK** 编码文本，字段以 `~` 分隔。
数量单位是「手」，入库统一换算成「股」（×100）；`ts` 用于撮合计算盘口年龄（>10s 不撮）。
新浪 `hq.sinajs.cn` 可作兜底（后续补）。
"""
from __future__ import annotations

import logging
from datetime import datetime
from decimal import Decimal

import httpx

from app.marketdata.domain.models import Depth, DepthLevel
from app.shared.infra.cache import TTLCache
from app.shared.infra.raw_store import RawStore
from app.shared.kernel.errors import DataUnavailable
from app.shared.kernel.time import CN_TZ, now_utc
from app.shared.kernel.trading_rules import normalize_code

logger = logging.getLogger(__name__)

TENCENT_BASE = "https://qt.gtimg.cn/q="


def tencent_symbol(code: str) -> str:
    """6 位代码 → 腾讯符号：沪 sh / 深 sz / 北 bj。"""
    c = normalize_code(code)
    if c.startswith("6"):
        return f"sh{c}"
    if c.startswith(("4", "8", "920")):
        return f"bj{c}"
    return f"sz{c}"


def _dec(value: str) -> Decimal | None:
    text = value.strip()
    if text in ("", "-", "--"):
        return None
    try:
        return Decimal(text)
    except ArithmeticError:
        return None


class TencentAdapter:
    """五档盘口实现（`DepthPort`）。"""

    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        raw_store: RawStore | None = None,
        cache: TTLCache | None = None,
        timeout: float = 6.0,
    ) -> None:
        self._client = client
        self._raw = raw_store
        self._cache = cache or TTLCache()
        self._timeout = timeout

    async def get_depth(self, code: str) -> Depth:
        c = normalize_code(code)
        # 盘口是撮合输入，不做长缓存（避免拿到过期盘口）；1s 防抖即可
        return await self._cache.get_or_set(
            f"depth:{c}", 1.0, lambda: self._fetch_depth(c)
        )

    async def _fetch_depth(self, code: str) -> Depth:
        symbol = tencent_symbol(code)
        try:
            resp = await self._client.get(
                f"{TENCENT_BASE}{symbol}",
                headers={"User-Agent": "Mozilla/5.0", "Referer": "https://gu.qq.com/"},
                timeout=self._timeout,
            )
            resp.raise_for_status()
        except httpx.HTTPError as exc:
            raise DataUnavailable(f"腾讯盘口请求失败: {symbol}（{exc}）") from exc

        text = resp.content.decode("gbk", errors="replace")
        await self._save_raw(symbol, text)
        return self.parse_depth(text, code=code)

    async def _save_raw(self, symbol: str, text: str) -> None:
        if self._raw is None:
            return
        try:
            await self._raw.save("tencent", "depth", request={"symbol": symbol}, payload=text)
        except OSError as exc:
            logger.error("raw store write failed: %s", exc)

    @staticmethod
    def parse_depth(text: str, *, code: str) -> Depth:
        """解析 `v_sh600000="..."` 文本。字段位置见腾讯行情公开格式。"""
        if '="' not in text:
            raise DataUnavailable(f"腾讯盘口返回格式异常: {code}")
        body = text.split('="', 1)[1]
        body = body.rstrip('";\r\n')
        parts = body.split("~")
        if len(parts) < 35:
            raise DataUnavailable(f"腾讯盘口字段不足（{len(parts)}）: {code}")

        bids: list[DepthLevel] = []
        asks: list[DepthLevel] = []
        for i in range(5):
            bid_price = _dec(parts[9 + i * 2])
            bid_qty = _dec(parts[10 + i * 2])
            if bid_price is not None and bid_qty is not None:
                bids.append(DepthLevel(price=bid_price, qty=int(bid_qty) * 100))
            ask_price = _dec(parts[19 + i * 2])
            ask_qty = _dec(parts[20 + i * 2])
            if ask_price is not None and ask_qty is not None:
                asks.append(DepthLevel(price=ask_price, qty=int(ask_qty) * 100))
        if not bids and not asks:
            raise DataUnavailable(f"腾讯盘口五档为空: {code}")

        ts = TencentAdapter._parse_ts(parts[30]) if len(parts) > 30 else None
        return Depth(
            code=normalize_code(parts[2] or code),
            bids=tuple(bids),
            asks=tuple(asks),
            ts=ts or now_utc(),
            ingested_at=now_utc(),
        )

    @staticmethod
    def _parse_ts(raw: str) -> datetime | None:
        text = raw.strip()
        if len(text) != 14 or not text.isdigit():
            return None
        try:
            return datetime.strptime(text, "%Y%m%d%H%M%S").replace(tzinfo=CN_TZ)
        except ValueError:
            return None
