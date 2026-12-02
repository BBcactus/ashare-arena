"""新浪分时（1/5 分钟 K 线）适配器 —— `MinutePort` 的等价源实现。

接口：`https://quotes.sina.cn/cn/api/jsonp_v2.php/var%20_=/CN_MarketDataService.getKLineData`
返回 **JSONP**（不是纯 JSON），形如::

    /*<script>...</script>*/ var _=([{"day":"2026-12-02 13:50:00","open":"10.320",
    "high":"10.350","low":"10.320","close":"10.330","volume":"1100400",
    "amount":"11375186.0215"}, ...]);

口径（见 `docs/design/marketdata-alt-source-feasibility.md` §9 与 §0.1.5）：

- **单位**：`volume` 是「股」、`amount` 是「元」，与仓库 `MinuteBar` 的约定**完全一致**，
  这里**不做任何换算**。东财 `parse_minute_bar` 要 `×100` 是因为东财上游给的是「手」，
  新浪直接给股——照抄东财的换算会得到 100 倍误差。
- **时间语义**：`day` 是分钟区间的**结束**时刻（13:50 那根覆盖 13:45–13:50），
  与东财 `klt=5` 的「11:30 是上午最后一根」对齐，所以**不额外减 5 分钟**。
- **历史深度**：`datalen` 硬上限 1023 根（5 分钟线约 21 个交易日，1 分钟线约 4.3 日）。
  上游没有 `end` 参数，只能取「最新 N 根」，没有分页可翻。
- **周期**：这个接口只提供 `scale=1/5`；其它 `klt` 抛 `SourceNotApplicable` 让路由换源
  （不记失败、不冷却），而不是静默返回空列表。
"""

from __future__ import annotations

import json
import logging
from datetime import datetime
from decimal import Decimal

import httpx

from app.marketdata.domain.models import MinuteBar
from app.shared.infra.cache import TTLCache
from app.shared.infra.raw_store import RawStore
from app.shared.kernel.errors import DataUnavailable, InvalidArgument, SourceNotApplicable
from app.shared.kernel.time import CN_TZ, now_utc
from app.shared.kernel.trading_rules import normalize_code

logger = logging.getLogger(__name__)

SINA_MINUTE_URL = (
    "https://quotes.sina.cn/cn/api/jsonp_v2.php/var%20_=/CN_MarketDataService.getKLineData"
)

#: 上游 `datalen` 的硬上限（实测传 2000 只回 1023 根）。
MAX_BARS = 1023

#: 这个接口只有 1 分钟 / 5 分钟两档。
SUPPORTED_KLT: tuple[int, ...] = (1, 5)

#: 新浪要求带 Referer，否则返回空 body（实测）。
DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
    ),
    "Referer": "https://finance.sina.com.cn/",
}

#: 北交所代码段（920 必须在 9 之前判，否则会落到沪市）。
_BJ_PREFIXES = ("4", "8", "920")
#: 沪市代码段（6 主板 / 9 B 股 / 5 基金）。
_SH_PREFIXES = ("5", "6", "9")


def sina_symbol(code: str) -> str:
    """6 位代码 → 新浪 `hq` 风格符号（`sh600000` / `sz000001` / `bj430047`）。

    与 `tencent.tencent_symbol` 同一套市场判定（`920` 先于 `9`，否则北交所会误落沪市）。
    """
    if code.startswith(_BJ_PREFIXES):
        return f"bj{code}"
    if code.startswith(_SH_PREFIXES):
        return f"sh{code}"
    return f"sz{code}"


def _dec(value: object) -> Decimal | None:
    """空串 / `-` / `--` 一律当「拿不到」，不填 0。"""
    text = str(value).strip()
    if text in ("", "-", "--"):
        return None
    try:
        return Decimal(text)
    except (ArithmeticError, ValueError):
        return None


def parse_minute_bars(
    text: str, *, code: str, klt: int, ingested_at: datetime | None = None
) -> list[MinuteBar]:
    """把新浪 JSONP 响应解析成 `MinuteBar` 列表（按上游时间升序）。

    空响应 / 全部行都缺价 → `DataUnavailable`（不返回空列表冒充「今天没成交」）。
    """
    start = text.find("([")
    end = text.rfind("])")
    if start < 0 or end < 0:
        raise DataUnavailable(f"新浪 {code} 分时返回非 JSONP 格式")
    try:
        rows = json.loads(text[start + 1 : end + 1])
    except json.JSONDecodeError as exc:
        raise DataUnavailable(f"新浪 {code} 分时 JSON 解析失败：{exc}") from exc
    if not isinstance(rows, list):
        raise DataUnavailable(f"新浪 {code} 分时返回的不是数组")

    ingested = ingested_at or now_utc()
    bars: list[MinuteBar] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        raw_day = str(row.get("day") or "").strip()
        open_ = _dec(row.get("open"))
        high = _dec(row.get("high"))
        low = _dec(row.get("low"))
        close = _dec(row.get("close"))
        volume = _dec(row.get("volume"))
        # OHLC 缺一项这根就没有意义：跳过而不是拿 0/昨收补（缺数据不当 0）。
        if (
            not raw_day
            or open_ is None
            or high is None
            or low is None
            or close is None
            or volume is None
        ):
            continue
        try:
            bar_time = datetime.fromisoformat(raw_day).replace(tzinfo=CN_TZ)
        except ValueError:
            continue
        bars.append(
            MinuteBar(
                bar_time=bar_time,
                open=open_,
                high=high,
                low=low,
                close=close,
                # 新浪上游就是「股」，不 ×100（东财才是手）
                volume=int(volume),
                amount=_dec(row.get("amount")),
                klt=klt,
                source="sina",
                ingested_at=ingested,
            )
        )
    if not bars:
        raise DataUnavailable(f"新浪 {code} 无 {klt} 分钟 K 线")
    return bars


class SinaMinuteAdapter:
    """新浪分时适配器（`MinutePort`；默认关闭上线，见 source_catalog 的 probe-only 约定）。"""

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

    async def get_minute_bars(
        self, code: str, *, klt: int = 5, count: int = 240
    ) -> list[MinuteBar]:
        """最新 `count` 根 `klt` 分钟 K 线（升序，最后一根是当前未走完的那根）。"""
        c = normalize_code(code)
        if klt not in SUPPORTED_KLT:
            raise SourceNotApplicable(
                f"新浪分时只支持 klt∈{SUPPORTED_KLT}，收到 klt={klt}（其它周期请走东财）"
            )
        if count < 1 or count > MAX_BARS:
            raise InvalidArgument(f"count 必须在 1..{MAX_BARS}")
        try:
            response = await self._client.get(
                SINA_MINUTE_URL,
                params={
                    "symbol": sina_symbol(c),
                    "scale": str(klt),
                    "ma": "no",
                    "datalen": str(count),
                },
                headers=self.DEFAULT_HEADERS,
                timeout=self._timeout,
            )
            response.raise_for_status()
        except httpx.HTTPError as exc:
            raise DataUnavailable(f"新浪 {c} 分时请求失败：{exc}") from exc
        bars = parse_minute_bars(response.content.decode("gbk", "replace"), code=c, klt=klt)
        # 上游按升序返回；再按 count 截尾，防止上游忽略 datalen 时多给。
        return bars[-count:]


__all__ = [
    "DEFAULT_HEADERS",
    "MAX_BARS",
    "SINA_MINUTE_URL",
    "SUPPORTED_KLT",
    "SinaMinuteAdapter",
    "parse_minute_bars",
    "sina_symbol",
]
