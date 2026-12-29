"""新浪兜底源：东财 push2 被限流/封禁时，至少保住「行业板块涨跌榜」。

接口：`https://vip.stock.finance.sina.com.cn/q/view/newSinaHy.php?param=block`
返回 **GBK** 编码的 JS 变量赋值，每个板块一行：
`"new_blhy":"new_blhy,玻璃行业,19,12.52,-0.18,-1.469,439409034,5743071909,sh600176,1.509,26.900,0.400,中国巨石"`
字段：代码 / 名称 / 家数 / 均价 / 均涨跌额 / 涨跌幅% / 成交量(股) / 成交额(元) /
领涨股代码 / 领涨股涨跌幅% / 领涨股最新价 / 领涨股涨跌额 / 领涨股名称。

注意：新浪**没有主力净流入、涨停家数、概念板块**，这些字段只能留空并让上层看见 gap。
"""
from __future__ import annotations

import logging
from decimal import ROUND_HALF_UP, Decimal

import httpx

from app.marketdata.domain.models import Kline, SectorFlow
from app.shared.infra.cache import TTLCache
from app.shared.infra.raw_store import RawStore
from app.shared.kernel.errors import DataUnavailable, SourceNotApplicable
from app.shared.kernel.time import combine_cn, now_cn, now_utc

logger = logging.getLogger(__name__)

SINA_HY_URL = "https://vip.stock.finance.sina.com.cn/q/view/newSinaHy.php?param=block"
SINA_KLINE_URL = (
    "https://quotes.sina.cn/cn/api/jsonp_v2.php/var%20_=/CN_MarketDataService.getKLineData"
)
SINA_INDEX_SYMBOLS = {
    "sh": "sh000001",
    "sz": "sz399001",
    "cyb": "sz399006",
    "kc50": "sh000688",
    "bj50": "bj899050",
    "hs300": "sh000300",
}


def _dec(value: str) -> Decimal | None:
    text = value.strip()
    if text in ("", "-", "--"):
        return None
    try:
        return Decimal(text)
    except ArithmeticError:
        return None


class SinaSectorAdapter:
    """行业板块兜底实现（只覆盖 `get_sector_flow("industry")`）。"""

    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        raw_store: RawStore | None = None,
        cache: TTLCache | None = None,
        timeout: float = 8.0,
    ) -> None:
        self._client = client
        self._raw = raw_store
        self._cache = cache if cache is not None else TTLCache()
        self._timeout = timeout

    async def get_sector_flow(self, kind: str = "industry") -> list[SectorFlow]:
        if kind != "industry":
            raise DataUnavailable(f"新浪兜底只支持行业板块，kind={kind}")
        return await self._cache.get_or_set(
            f"sina_sector_flow:{kind}", 30.0, self._fetch_sector_flow
        )

    async def _fetch_sector_flow(self) -> list[SectorFlow]:
        try:
            resp = await self._client.get(
                SINA_HY_URL,
                headers={"User-Agent": "Mozilla/5.0", "Referer": "https://finance.sina.com.cn/"},
                timeout=self._timeout,
            )
            resp.raise_for_status()
        except httpx.HTTPError as exc:
            raise DataUnavailable(f"新浪行业板块请求失败: {exc}") from exc
        text = resp.content.decode("gbk", errors="replace")
        if self._raw is not None:
            try:
                await self._raw.save("sina", "sector_flow", request={"kind": "industry"}, payload=text)
            except OSError as exc:  # 落盘失败不影响解析
                logger.error("raw store write failed: %s", exc)
        return self.parse_sector_flow(text)

    @staticmethod
    def parse_sector_flow(text: str) -> list[SectorFlow]:
        if "=" not in text:
            raise DataUnavailable("新浪行业板块返回格式异常")
        body = text.split("=", 1)[1].strip().rstrip(";")
        try:
            import json

            payload = json.loads(body)
        except ValueError as exc:
            raise DataUnavailable(f"新浪行业板块 JSON 解析失败: {exc}") from exc
        now = now_cn()
        ingested = now_utc()
        sectors: list[SectorFlow] = []
        for key, row in payload.items():
            parts = str(row).split(",")
            if len(parts) < 8:
                continue
            change_pct = _dec(parts[5])
            sectors.append(
                SectorFlow(
                    sector_code=str(key),
                    sector_name=parts[1],
                    net_inflow=Decimal(0),  # 新浪不提供主力净流入，留 0 并在 level 标记缺口
                    level={
                        "net_inflow_pct": None,
                        "member_count": int(parts[2]) if parts[2].isdigit() else None,
                        "leader_code": parts[8] if len(parts) > 8 else None,
                        "leader_name": parts[12] if len(parts) > 12 else None,
                        "leader_change_pct": str(_dec(parts[9])) if len(parts) > 9 and _dec(parts[9]) is not None else None,
                        "gap": "net_inflow_missing",
                    },
                    kind="industry",
                    change_pct=(
                        (change_pct / Decimal(100)).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
                        if change_pct is not None
                        else Decimal(0)
                    ),
                    amount=_dec(parts[7]) or Decimal(0),
                    as_of=now,
                    ingested_at=ingested,
                    source="sina",
                )
            )
        if not sectors:
            raise DataUnavailable("新浪行业板块为空")
        return sectors


class SinaKlineAdapter:
    """指数日线兜底（腾讯没有北证 50 的历史，新浪有）。

    接口：`CN_MarketDataService.getKLineData`，JSONP 包裹，`datalen` 上限 1023 根。
    注：新浪日线不返回成交额（缺数据不当 0），`volume` 是股。
    """

    def __init__(self, client: httpx.AsyncClient, *, timeout: float = 8.0) -> None:
        self._client = client
        self._timeout = timeout

    async def get_index_kline(
        self, index: str, count: int = 120, adjust: str = "none", *, period: str = "1d"
    ) -> list[Kline]:
        bars = await self.get_index_kline_all(index, adjust=adjust)
        return bars[-count:]

    async def get_index_kline_all(self, index: str, *, adjust: str = "none") -> list[Kline]:
        key = index.strip().lower()
        symbol = SINA_INDEX_SYMBOLS.get(key)
        if symbol is None:
            raise SourceNotApplicable(
                f"新浪不支持的指数 {index}，仅支持 {sorted(SINA_INDEX_SYMBOLS)}"
            )
        try:
            resp = await self._client.get(
                SINA_KLINE_URL,
                params={"symbol": symbol, "scale": 240, "ma": "no", "datalen": 1023},
                headers={"User-Agent": "Mozilla/5.0", "Referer": "https://finance.sina.com.cn/"},
                timeout=self._timeout,
            )
            resp.raise_for_status()
        except httpx.HTTPError as exc:
            raise DataUnavailable(f"新浪指数日线请求失败: {symbol}（{exc}）") from exc
        return self.parse_index_kline(resp.text, code=key)

    @staticmethod
    def parse_index_kline(text: str, *, code: str) -> list[Kline]:
        import json
        from datetime import date, time

        start = text.find("([")
        end = text.rfind("])")
        if start < 0 or end < 0:
            raise DataUnavailable("新浪指数日线返回格式异常")
        try:
            rows = json.loads(text[start + 1 : end + 1])
        except ValueError as exc:
            raise DataUnavailable(f"新浪指数日线 JSON 解析失败: {exc}") from exc
        ingested = now_utc()
        bars: list[Kline] = []
        for row in rows:
            trade_date = date.fromisoformat(row["day"])
            bars.append(
                Kline(
                    code=code,
                    trade_date=trade_date,
                    open=Decimal(row["open"]),
                    close=Decimal(row["close"]),
                    high=Decimal(row["high"]),
                    low=Decimal(row["low"]),
                    volume=int(Decimal(row["volume"])),
                    amount=None,
                    as_of=combine_cn(trade_date, time(15, 0)),
                    ingested_at=ingested,
                    source="sina",
                )
            )
        if not bars:
            raise DataUnavailable(f"新浪指数日线为空: {code}")
        return bars
