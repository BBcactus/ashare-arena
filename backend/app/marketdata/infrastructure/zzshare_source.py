"""自在量化（zzshare）备用源：全市场当日日线快照 + 个股区间日线。

第三方聚合站（https://api.zizizaizai.com，SDK 同名 `zzshare`），只当**备源**用：
主源是东财，东财被封/超时时由路由器按优先级把它排上来（`SOURCE_ROUTING_MODE=routed`）。

两条能力都只覆盖「日频」数据，不提供盘中实时：

- `DAILY_SNAPSHOT`：`GET /v3/market/kline/day?trade_date=YYYYMMDD&limit=6000`
  一次调用拿全市场当日日线（实测 5582 行 / 8.9s），是 `kline_daily` 收盘采集
  （`CollectDailyKline` 的 `snapshot` 分支）最快的兜底；
- `DAILY_KLINE`：`GET /v3/market/kline/day/{ts_code}?get_type=range&start_date&end_date`
  按票补区间，单页 1000 根、区间上限 1500 自然日。

口径说明（接入前实测，2026-12-05）：
- `candle_mode=0` = 不复权原价，与库内 `kline_daily` 主列口径一致；qfq/hfq 不用；
- `volume` 是**股**（东财 clist 给手，这里不用换算）、`turnover` 是**元**，
  所以 `amount` 能补上（腾讯日线缺成交额）；
- `quote_rate` 是百分数（1.06 表示 +1.06%），落库前按全库约定转比例；
- `is_paused=1` / 无成交 / 价格 ≤0 的票**不写 0 值**，直接跳过（缺数据由上层记 gap）。

限频：匿名 30 次/分钟、`rt_k` 等实时接口要 token（`ZZSHARE_TOKEN`）。本适配器
所有请求走内部节流（默认 2s 一次）——备用源一旦被启用就是长时间批量跑，宁可慢
也不能把匿名额度打爆。
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx

from app.marketdata.domain.models import DailyBar, DailySnapshot
from app.shared.kernel.errors import DataUnavailable, InvalidArgument
from app.shared.kernel.time import MARKET_CLOSE, combine_cn, now_cn, now_utc

logger = logging.getLogger(__name__)

BASE_URL = "https://api.zizizaizai.com"
KLINE_DAY_PATH = "/v3/market/kline/day"

PAGE_SIZE = 1000  # 单股区间单页上限（上游硬限制）
SNAPSHOT_LIMIT = 6000  # 全市场单日一页取多少（README 建议 ≤6000）
MAX_PAGES = 8
SPAN_LIMIT_DAYS = 1500  # 上游区间硬限制（自然日）
MIN_SNAPSHOT_ROWS = 1000  # 少于这个数当作上游不完整，让上层记 gap
DEFAULT_MIN_INTERVAL = 2.0  # 匿名 30 次/分钟 → 2s 一枪


def _dec(value: Any) -> Decimal | None:
    if value in (None, "", "-"):
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None


def _ratio(percent: Decimal | None) -> Decimal | None:
    """百分数 → 比例（1.06 → 0.0106），量化到 4 位与全库一致。"""
    if percent is None:
        return None
    return (percent / Decimal(100)).quantize(Decimal("0.0001"))


def ts_code_of(code: str) -> str:
    """6 位代码 → zzshare 的 `600519.SH` 形态。"""
    code = code.strip().upper()
    if "." in code:
        return code
    if len(code) != 6 or not code.isdigit():
        raise InvalidArgument(f"代码格式不对：{code!r}（要 6 位数字）")
    if code[0] in "45" or code[:2] in {"83", "87", "88", "92"}:
        return f"{code}.BJ"
    if code[0] in "69":
        return f"{code}.SH"
    return f"{code}.SZ"


def _code_of(ts_code: str | None) -> str | None:
    if not ts_code:
        return None
    code = str(ts_code).strip().split(".", 1)[0]
    return code if len(code) == 6 and code.isdigit() else None


def _parse_date(value: Any) -> date | None:
    text = str(value or "").strip().replace("-", "")
    if len(text) != 8 or not text.isdigit():
        return None
    try:
        return date(int(text[:4]), int(text[4:6]), int(text[6:]))
    except ValueError:
        return None


def parse_bar_row(
    item: dict,
    *,
    as_of: datetime,
    ingested_at: datetime,
    source: str = "zzshare",
) -> DailyBar | None:
    """把一行日线转成 `DailyBar`；无成交/价格无效返回 None。"""
    code = _code_of(item.get("ts_code") or item.get("symbol") or item.get("code"))
    trade_date = _parse_date(item.get("trade_date") or item.get("date"))
    if code is None or trade_date is None:
        return None
    close = _dec(item.get("close"))
    open_ = _dec(item.get("open"))
    high = _dec(item.get("high"))
    low = _dec(item.get("low"))
    if close is None or close <= 0:
        return None
    if open_ is None or open_ <= 0 or high is None or low is None:
        # 停牌/数据不全的日子不补零，直接用收盘价顶上仍会污染 K 线，故整行丢弃
        return None
    volume = _dec(item.get("volume"))
    if volume is None or volume <= 0:
        return None
    return DailyBar(
        code=code,
        trade_date=trade_date,
        open=open_,
        high=high,
        low=low,
        close=close,
        volume=int(volume),
        amount=_dec(item.get("turnover")),
        change_pct=_ratio(_dec(item.get("quote_rate"))),
        as_of=as_of,
        ingested_at=ingested_at,
        source=source,
    )


class ZzshareAdapter:
    """zzshare 备用源（日线快照 / 个股区间日线）。"""

    source = "zzshare"

    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        timeout: float = 20.0,
        retries: int = 2,
        min_interval: float | None = None,
        token: str | None = None,
    ) -> None:
        self._client = client
        self._timeout = timeout
        self._retries = max(1, retries)
        self._token = (token if token is not None else os.environ.get("ZZSHARE_TOKEN", "")).strip()
        self._min_interval = max(
            0.0,
            float(min_interval if min_interval is not None else os.environ.get("ZZSHARE_MIN_INTERVAL", DEFAULT_MIN_INTERVAL)),
        )
        self._lock = asyncio.Lock()
        self._last_call = 0.0

    # ---- 传输 -------------------------------------------------------------
    @property
    def _headers(self) -> dict[str, str]:
        return {"sdk-key": self._token or "anonymous"}

    async def _throttle(self) -> None:
        if self._min_interval <= 0:
            return
        async with self._lock:
            wait = self._min_interval - (time.monotonic() - self._last_call)
            if wait > 0:
                await asyncio.sleep(wait)
            self._last_call = time.monotonic()

    async def _get(self, path: str, params: dict[str, Any]) -> Any:
        last: Exception | None = None
        for attempt in range(self._retries):
            await self._throttle()
            try:
                response = await self._client.get(
                    f"{BASE_URL}{path}",
                    params=params,
                    headers=self._headers,
                    timeout=self._timeout,
                )
            except httpx.HTTPError as exc:
                last = exc
                logger.warning("zzshare 请求失败（%s %s，第 %d 次）：%s", path, params, attempt + 1, exc)
                await asyncio.sleep(1.0 * (attempt + 1))
                continue
            status = response.status_code
            if status == 401:
                raise DataUnavailable("zzshare 需要 token（该接口不开放匿名）")
            if status == 429:
                raise DataUnavailable("zzshare 限频（匿名 30 次/分钟），稍后再试")
            if status in (400, 422):
                raise InvalidArgument(f"zzshare 参数被拒：{response.text[:200]}")
            if status >= 500:
                last = DataUnavailable(f"zzshare {status}")
                await asyncio.sleep(1.0 * (attempt + 1))
                continue
            try:
                body = response.json()
            except ValueError as exc:
                raise DataUnavailable(f"zzshare 返回不是 JSON：{response.text[:120]}") from exc
            if not isinstance(body, dict):
                raise DataUnavailable("zzshare 返回了意外的响应体")
            code = body.get("code")
            if code not in (200, 20000):
                detail = str(body.get("detail") or body.get("message") or body.get("msg") or code)[:200]
                raise DataUnavailable(f"zzshare 业务失败：{detail}")
            if "data" not in body:
                raise DataUnavailable("zzshare 响应缺少 data")
            return body["data"]
        raise DataUnavailable(f"zzshare 请求失败：{last}") from last

    @staticmethod
    def _rows(data: Any) -> list[dict]:
        if isinstance(data, list):
            return [item for item in data if isinstance(item, dict)]
        if isinstance(data, dict):
            chunk = data.get("list")
            if isinstance(chunk, list):
                return [item for item in chunk if isinstance(item, dict)]
        return []

    # ---- DAILY_SNAPSHOT ---------------------------------------------------
    async def get_daily_snapshot(self, trade_date: date) -> DailySnapshot:
        """全市场当日日线快照（一次调用，必要时按 offset 翻页）。"""
        raw: list[dict] = []
        pages = 0
        offset = 0
        truncated = False
        while True:
            data = await self._get(
                KLINE_DAY_PATH,
                {
                    "trade_date": trade_date.strftime("%Y%m%d"),
                    "limit": str(SNAPSHOT_LIMIT),
                    "offset": str(offset),
                    "candle_mode": "0",
                },
            )
            pages += 1
            chunk = self._rows(data)
            raw.extend(chunk)
            if len(chunk) < SNAPSHOT_LIMIT:
                break
            if pages >= MAX_PAGES:
                truncated = True
                logger.warning("zzshare 日线快照翻页到上限 %d 页，停在 %d 行", MAX_PAGES, len(raw))
                break
            offset += len(chunk)

        now = now_cn()
        close_dt = combine_cn(trade_date, MARKET_CLOSE)
        as_of = now if trade_date == now.date() and now < close_dt else close_dt
        ingested_at = now_utc()
        bars: list[DailyBar] = []
        seen: set[str] = set()
        for item in raw:
            bar = parse_bar_row(item, as_of=as_of, ingested_at=ingested_at)
            if bar is None or bar.code in seen:
                continue
            seen.add(bar.code)
            bars.append(bar)
        if len(bars) < MIN_SNAPSHOT_ROWS:
            raise DataUnavailable(
                f"zzshare 全市场日线快照只有 {len(bars)} 行（< {MIN_SNAPSHOT_ROWS}），按不完整处理"
            )
        return DailySnapshot(
            trade_date=trade_date,
            bars=tuple(bars),
            pages=pages,
            failed_pages=(),
            truncated=truncated,
            as_of=as_of,
        )

    # ---- DAILY_KLINE ------------------------------------------------------
    async def get_daily_kline(self, code: str, beg: date, end: date) -> list[DailyBar]:
        """单只个股 [beg, end] 区间日线（不复权原价）。"""
        if beg > end:
            raise InvalidArgument(f"起始日 {beg} 晚于结束日 {end}")
        if (end - beg).days > SPAN_LIMIT_DAYS:
            raise InvalidArgument(f"区间超过 {SPAN_LIMIT_DAYS} 自然日，请分段回补")
        ts_code = ts_code_of(code)
        raw: list[dict] = []
        offset = 0
        for _ in range(MAX_PAGES):
            data = await self._get(
                f"{KLINE_DAY_PATH}/{ts_code}",
                {
                    "get_type": "range",
                    "start_date": beg.strftime("%Y%m%d"),
                    "end_date": end.strftime("%Y%m%d"),
                    "limit": str(PAGE_SIZE),
                    "offset": str(offset),
                    "candle_mode": "0",
                },
            )
            chunk = self._rows(data)
            raw.extend(chunk)
            if len(chunk) < PAGE_SIZE:
                break
            offset += len(chunk)

        ingested_at = now_utc()
        expected = ts_code.split(".", 1)[0]
        bars: list[DailyBar] = []
        for item in raw:
            trade_date = _parse_date(item.get("trade_date") or item.get("date"))
            if trade_date is None or not (beg <= trade_date <= end):
                continue
            bar = parse_bar_row(
                item,
                as_of=combine_cn(trade_date, MARKET_CLOSE),
                ingested_at=ingested_at,
            )
            if bar is None or bar.code != expected:
                continue
            bars.append(bar)
        if not bars:
            # 与腾讯保持一致：区间内没有数据返回空列表，不当作源故障（否则会误触发冷却）
            logger.info("zzshare 没有 %s 在 %s~%s 的日线", code, beg, end)
            return []
        bars.sort(key=lambda item: item.trade_date)
        return bars


__all__ = ["ZzshareAdapter", "parse_bar_row", "ts_code_of"]
