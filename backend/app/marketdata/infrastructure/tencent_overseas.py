"""腾讯外盘（美股 / 港股指数）日线适配器 —— `get_overseas_kline` 的等价源实现。

接口：`https://web.ifzq.gtimg.cn/appstock/app/{us,hk}fqkline/get?param=<symbol>,day,,,<count>,qfq`
返回 JSON：`{"code":0,"data":{"usDJI":{"day":[[...],...],"qt":{...}}}}`（港股同理，
`day` 也可能是 `qfqday`）。

覆盖范围（实测 2026-12-02）：`usDJI / usNDX / usINX / hkHSI / hkHSCEI`。
日经（`100.N225`）、韩国（`100.KS11`）、德国（`100.GDAXI`）、英国（`100.FTSE`）
腾讯这个接口不提供（`v_pv_none_match="1"`），一律 `SourceNotApplicable`，
由路由回落到东财——**不做「返回空列表」这种静默降级**。

口径（见 `docs/design/marketdata-alt-source-feasibility.md` §8 / §0.1.5）：

- 行结构：`[date, open, close, high, low, index5, {}, index7, index8, ...]`
  （**注意 2/3 位是 close/high，不是 open/high**，照位置抄不会错位）。
- **美股指数**：`index5` 是成交量（**股**），`index8` 是 `volume × 点位 × 1000`
  （合成量，不是货币额），所以 `amount=None`。
- **港股指数**：上游**没有成交量字段**，`index5` 是成交额（**元**），`index8` 是同一笔
  金额的「万元」。所以港股 `amount=index5`、`volume=None`——写 0 会把「上游没这个字段」
  说成「当天零成交」，违反「缺数据不当 0」。`overseas_kline.volume` 列本身可空。
- `count` 单请求上限 1000 根（实测传 1000 回 1000），没有分页。
"""

from __future__ import annotations

import json
import logging
from datetime import date, datetime
from datetime import time as dt_time
from decimal import Decimal
from typing import Any

import httpx

from app.marketdata.domain import index_catalog
from app.marketdata.domain.models import Kline
from app.shared.infra.cache import TTLCache
from app.shared.infra.raw_store import RawStore
from app.shared.kernel.errors import DataUnavailable, InvalidArgument, SourceNotApplicable
from app.shared.kernel.time import combine_cn, now_utc

logger = logging.getLogger(__name__)

#: 主备双 host（与 `tencent.TENCENT_KLINE_HOSTS` 同一套原因：部分出口对主 host 501）。
TENCENT_OVERSEAS_HOSTS: tuple[str, ...] = (
    "https://web.ifzq.gtimg.cn/appstock/app",
    "https://proxy.finance.qq.com/ifzqgtimg/appstock/app",
)

#: 东财 secid → 腾讯符号。只有这几个是**真正等价**的；不在表里的一律
#: `SourceNotApplicable`（日经/韩国/德国/英国没有等价源，保留东财）。
TENCENT_OVERSEAS_SECIDS: dict[str, str] = {
    "100.DJIA": "usDJI",  # 道琼斯工业指数
    "100.NDX": "usNDX",  # 纳斯达克 100
    "100.SPX": "usINX",  # 标普 500
    "100.HSI": "hkHSI",  # 恒生指数
    "100.HSCEI": "hkHSCEI",  # 恒生中国企业指数
}

#: 腾讯单个请求最多回 1000 根（实测传 1000 回 1000，传更多也只回 1000）。
MAX_COUNT = 1000

#: 腾讯要求带 Referer，否则大概率 403。
DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
    ),
    "Referer": "https://gu.qq.com/",
}


def _dec(value: object) -> Decimal | None:
    text = str(value).strip()
    if text in ("", "-", "--"):
        return None
    try:
        return Decimal(text)
    except (ArithmeticError, ValueError):
        return None


def _as_of(secid: str, trade_date: date) -> datetime:
    """该交易日在该市场的收盘时刻（北京时间）；目录里没配收盘时刻就按 A 股 15:00 兜底。"""
    defn = index_catalog.find_index(secid)
    if defn is not None:
        moment = index_catalog.close_moment(defn, trade_date)
        if moment is not None:
            return moment
    return combine_cn(trade_date, dt_time(15, 0))


def parse_overseas_kline_row(
    row: Any, *, secid: str, symbol: str, ingested_at: datetime
) -> Kline | None:
    """解析一根腾讯外盘日线；脏行返回 None（由调用方决定是否整体失败）。"""
    if not isinstance(row, (list, tuple)) or len(row) < 6:
        return None
    raw_date = str(row[0]).strip()
    open_, close = _dec(row[1]), _dec(row[2])
    high, low = _dec(row[3]), _dec(row[4])
    amount_or_volume = _dec(row[5])
    if (
        not raw_date
        or open_ is None
        or high is None
        or low is None
        or close is None
        or amount_or_volume is None
    ):
        return None
    try:
        trade_date = date.fromisoformat(raw_date)
    except ValueError:
        return None

    if symbol.startswith("hk"):
        # 港股指数：上游只给成交额（元），没有成交量 → volume 留 None 而不是 0。
        volume: int | None = None
        amount: Decimal | None = amount_or_volume
    else:
        # 美股指数：index5 是成交量（股）；index8 是合成量，不是货币额。
        volume = int(amount_or_volume)
        amount = None

    return Kline(
        code=secid,
        trade_date=trade_date,
        open=open_,
        high=high,
        low=low,
        close=close,
        volume=volume,  # type: ignore[arg-type]  # 港股指数上游无成交量，列可空
        amount=amount,
        as_of=_as_of(secid, trade_date),
        ingested_at=ingested_at,
        source="tencent",
    )


def parse_overseas_kline(
    payload: Any, *, secid: str, symbol: str, ingested_at: datetime
) -> list[Kline]:
    """从腾讯响应里取 `data.<symbol>.day`（或 `qfqday`）并解析成 `Kline` 列表。"""
    data = (payload or {}).get("data") if isinstance(payload, dict) else None
    node = (data or {}).get(symbol) if isinstance(data, dict) else None
    rows = None
    if isinstance(node, dict):
        rows = node.get("day") or node.get("qfqday")
    if not rows:
        raise DataUnavailable(f"腾讯 {secid}({symbol}) 无日线数据")
    bars = [
        bar
        for bar in (
            parse_overseas_kline_row(row, secid=secid, symbol=symbol, ingested_at=ingested_at)
            for row in rows
        )
        if bar is not None
    ]
    if not bars:
        raise DataUnavailable(f"腾讯 {secid}({symbol}) 日线全部不可解析")
    return bars


class TencentOverseasAdapter:
    """腾讯外盘日线适配器（`get_overseas_kline`；默认关闭上线）。"""

    DEFAULT_HEADERS = DEFAULT_HEADERS

    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        raw_store: RawStore | None = None,
        cache: TTLCache | None = None,
        timeout: float = 8.0,
    ) -> None:
        self._client = client
        self._raw_store = raw_store
        self._cache = cache
        self._timeout = timeout
        self._host_index = 0

    def _hosts(self, symbol: str) -> list[tuple[int, str]]:
        """按「上次成功的 host 优先」返回 `(绝对下标, url)` 列表。"""
        market = "hk" if symbol.startswith("hk") else "us"
        total = len(TENCENT_OVERSEAS_HOSTS)
        return [
            (index, f"{TENCENT_OVERSEAS_HOSTS[index]}/{market}fqkline/get")
            for index in ((self._host_index + offset) % total for offset in range(total))
        ]

    async def _fetch(self, secid: str, symbol: str, count: int) -> list[Kline]:
        params = {"param": f"{symbol},day,,,{count},qfq"}
        last_error: Exception | None = None
        for index, url in self._hosts(symbol):
            try:
                response = await self._client.get(
                    url, params=params, headers=self.DEFAULT_HEADERS, timeout=self._timeout
                )
                response.raise_for_status()
                payload = json.loads(response.content.decode("utf-8", "replace"))
            except (httpx.HTTPError, json.JSONDecodeError) as exc:
                last_error = exc
                logger.warning("腾讯外盘主备 host 失败 secid=%s host=%s err=%s", secid, url, exc)
                continue
            # 主 host 通了就粘住，避免每次请求都先撞 501。
            self._host_index = index
            return parse_overseas_kline(payload, secid=secid, symbol=symbol, ingested_at=now_utc())
        raise DataUnavailable(f"腾讯 {secid}({symbol}) 日线请求失败：{last_error}")

    async def get_overseas_kline(self, secid: str, *, count: int = 520) -> list[Kline]:
        """外盘指数日线（升序，最多 `count` 根）。"""
        key = (secid or "").strip().upper()
        symbol = TENCENT_OVERSEAS_SECIDS.get(key)
        if symbol is None:
            raise SourceNotApplicable(
                f"腾讯没有 {secid} 的等价日线源（仅支持 {sorted(TENCENT_OVERSEAS_SECIDS)}）"
            )
        if count < 1 or count > MAX_COUNT:
            raise InvalidArgument(f"count 必须在 1..{MAX_COUNT}")
        return await self._fetch(key, symbol, count)


__all__ = [
    "DEFAULT_HEADERS",
    "MAX_COUNT",
    "TENCENT_OVERSEAS_HOSTS",
    "TENCENT_OVERSEAS_SECIDS",
    "TencentOverseasAdapter",
    "parse_overseas_kline",
    "parse_overseas_kline_row",
]
