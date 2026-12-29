"""腾讯行情适配器：五档盘口（东财不返回五档，这是唯一的盘口来源之一）。

接口：`https://qt.gtimg.cn/q=sh600000`，返回 **GBK** 编码文本，字段以 `~` 分隔。
数量单位是「手」，入库统一换算成「股」（×100）；`ts` 用于撮合计算盘口年龄（>10s 不撮）。
新浪 `hq.sinajs.cn` 可作兜底（后续补）。
"""
from __future__ import annotations

import logging
import time as _time
from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import date, datetime, time, timedelta
from decimal import Decimal

import httpx

from app.marketdata.domain import index_catalog
from app.marketdata.domain.models import DailyBar, Depth, DepthLevel, IndexQuote, Kline, Quote
from app.marketdata.domain.quote_stream import (
    GAP_UPSTREAM_FAILED,
    STREAM_DEFAULT_TIMEOUT_SECONDS,
    QuoteStreamBatch,
    StreamGap,
)
from app.marketdata.infrastructure.circuit import SourceCoolingDown
from app.marketdata.infrastructure.ratelimit import UpstreamRateLimited
from app.shared.infra.cache import TTLCache
from app.shared.infra.raw_store import RawStore
from app.shared.kernel.errors import DataUnavailable, InvalidArgument, SourceNotApplicable
from app.shared.kernel.time import CN_TZ, combine_cn, now_utc
from app.shared.kernel.trading_rules import normalize_code

logger = logging.getLogger(__name__)

TENCENT_BASE = "https://qt.gtimg.cn/q="
#: 日线主备双 host：`web.ifzq.gtimg.cn` 对部分出口直接 501（2026-11-30 实测），
#: `proxy.finance.qq.com/ifzqgtimg/...` 是同一套接口的另一个入口，对该出口 200。
#: 主失败自动切备，切过后粘住 `TENCENT_HOST_STICKY` 秒再回头探主（避免每次请求都先撞 501）。
TENCENT_KLINE_HOSTS: tuple[str, ...] = (
    "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get",
    "https://proxy.finance.qq.com/ifzqgtimg/appstock/app/fqkline/get",
)
TENCENT_HOST_STICKY = 600.0
TENCENT_KLINE = TENCENT_KLINE_HOSTS[0]  # 兼容旧引用

# 指数内码 → 腾讯符号（上证/深成/创业板/科创50/北证50/沪深300）
INDEX_SYMBOLS = {
    "sh": "sh000001",
    "sz": "sz399001",
    "cyb": "sz399006",
    "kc50": "sh000688",
    "bj50": "bj899050",
    "hs300": "sh000300",
}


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


class TencentFetchError(DataUnavailable):
    """腾讯批量流请求的显式失败（超时/限流/熔断/HTTP 状态/断连），带类别与状态码。"""

    def __init__(self, message: str, *, kind: str, status: int | None = None) -> None:
        super().__init__(message)
        self.kind = kind
        self.status = status


class TencentAdapter:
    """五档盘口实现（`DepthPort`）。"""

    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        raw_store: RawStore | None = None,
        cache: TTLCache | None = None,
        timeout: float = 6.0,
        stream_timeout: float = STREAM_DEFAULT_TIMEOUT_SECONDS,
        stream_raw_enabled: bool = False,
        clock: Callable[[], float] = _time.monotonic,
    ) -> None:
        self._client = client
        self._raw = raw_store
        self._cache = cache if cache is not None else TTLCache()
        self._timeout = timeout
        self._stream_timeout = stream_timeout
        self._stream_raw_enabled = stream_raw_enabled
        self._clock = clock
        # 日线主备 host 的粘滞状态（0 = 主）
        self._kline_host = 0
        self._kline_switched_at = 0.0

    async def get_depth(self, code: str) -> Depth:
        c = normalize_code(code)
        # 盘口是撮合输入，不做长缓存（避免拿到过期盘口）；1s 防抖即可
        return await self._cache.get_or_set(
            f"depth:{c}", 1.0, lambda: self._fetch_depth(c)
        )

    async def _fetch_depth(self, code: str) -> Depth:
        symbol = tencent_symbol(code)
        text = await self._fetch_text(symbol, what="盘口")
        await self._save_raw(symbol, text)
        return self.parse_depth(text, code=code)

    async def get_depths(self, codes: list[str]) -> dict[str, Depth]:
        """批量五档：与批量行情共用同一份 `qt.gtimg.cn` 响应，单请求最多 ~50 只。

        盘中快照采集用：一次 HTTP 拿多只盘口，避免 N 只 N 次请求打爆上游
        （与批量行情走同一个 `qt.gtimg.cn` 端点，响应里本就带五档）。盘口不进缓存
        （撮合输入要新鲜），每次调用即重新拉取。
        """
        normalized = list(dict.fromkeys(normalize_code(c) for c in codes))
        if not normalized:
            return {}
        result: dict[str, Depth] = {}
        for start in range(0, len(normalized), 50):
            chunk = normalized[start : start + 50]
            result.update(await self._fetch_depths_chunk(chunk))
        return result

    async def _fetch_depths_chunk(self, codes: list[str]) -> dict[str, Depth]:
        symbols = ",".join(tencent_symbol(c) for c in codes)
        text = await self._fetch_text(symbols, what="批量盘口")
        await self._save_raw(symbols, text)
        result: dict[str, Depth] = {}
        for line in text.split(";"):
            if '="' not in line:
                continue
            try:
                depth = self.parse_depth(line, code="")
            except (DataUnavailable, InvalidArgument):
                # 单只回落空/代码缺失不拖垮整批
                continue
            result[depth.code] = depth
        return result

    async def get_quote_stream(self, codes: list[str]) -> QuoteStreamBatch:
        """3 秒行情流（M1）：一次 `qt.gtimg.cn` 批量请求同时解析 tick 与买卖五档。

        - 单请求最多 50 只，超出自动分块；同一响应只解析一次，tick/五档口径不分叉；
        - 单块超时/限流/熔断/非 200/断连作为 `upstream_failed` gap 记下并继续其他块，
          不抛给调用方（整批失败时返回空 batch + gaps，由用例层落进帧）；
        - 个股畸形行记 gap 跳过，不影响同批其他代码；缺字段不补 0；
        - 默认不把每拍完整响应当 raw 追加落盘（3s 拍 × 每日约 4700 拍 ≈ 70–180MB/日），
          仅当显式 `stream_raw_enabled=true` 时才写 `raw_store`，不影响快照的 raw 行为。
        """
        normalized: list[str] = []
        seen: set[str] = set()
        for raw in codes:
            try:
                code = normalize_code(raw)
            except InvalidArgument:
                continue
            if code not in seen:
                seen.add(code)
                normalized.append(code)
        if not normalized:
            return QuoteStreamBatch()
        quotes: dict[str, Quote] = {}
        depths: dict[str, Depth] = {}
        gaps: list[StreamGap] = []
        for start in range(0, len(normalized), 50):
            chunk = normalized[start : start + 50]
            try:
                batch = await self._fetch_quote_stream_chunk(chunk)
            except TencentFetchError as exc:
                detail = f"chunk:{start + 1}..{start + len(chunk)}:{exc.kind}"
                if exc.status is not None:
                    detail = f"{detail}:{exc.status}"
                gaps.append(StreamGap(None, GAP_UPSTREAM_FAILED, detail))
                logger.warning("腾讯行情流分块失败 %s: %s", detail, exc)
                continue
            quotes.update(batch.quotes)
            depths.update(batch.depths)
            gaps.extend(batch.gaps)
        return QuoteStreamBatch(quotes=quotes, depths=depths, gaps=tuple(gaps))

    async def _fetch_quote_stream_chunk(self, codes: list[str]) -> QuoteStreamBatch:
        symbols = ",".join(tencent_symbol(c) for c in codes)
        text = await self._fetch_stream_text(symbols)
        if self._stream_raw_enabled:
            await self._save_raw(symbols, text)
        return self._parse_stream_text(text)

    async def _fetch_stream_text(self, symbols: str) -> str:
        """批量流行情取文：2s 超时 + 显式失败分类（不吞 429/非 200/超时）。"""
        url = f"{TENCENT_BASE}{symbols}"
        try:
            resp = await self._client.get(
                url,
                headers={"User-Agent": "Mozilla/5.0", "Referer": "https://gu.qq.com/"},
                timeout=self._stream_timeout,
            )
        except UpstreamRateLimited as exc:
            raise TencentFetchError(
                f"腾讯行情流被限速: {symbols}", kind="rate_limited"
            ) from exc
        except SourceCoolingDown as exc:
            raise TencentFetchError(
                f"腾讯行情流熔断冷却中: {symbols}", kind="cooling_down"
            ) from exc
        except httpx.TimeoutException as exc:
            raise TencentFetchError(f"腾讯行情流请求超时: {symbols}", kind="timeout") from exc
        except httpx.HTTPError as exc:
            raise TencentFetchError(
                f"腾讯行情流请求失败: {symbols}（{exc}）", kind="network"
            ) from exc
        status = resp.status_code
        if status == 429:
            raise TencentFetchError(
                f"腾讯行情流限流 HTTP 429: {symbols}", kind="http_429", status=status
            )
        if status != 200:
            raise TencentFetchError(
                f"腾讯行情流 HTTP {status}: {symbols}", kind="http_status", status=status
            )
        return resp.content.decode("gbk", errors="replace")

    def _parse_stream_text(self, text: str) -> QuoteStreamBatch:
        """同一响应解析 tick + 五档；按代码各自保留上游 `as_of`（parts[30]）。"""
        ingested = now_utc()
        quotes: dict[str, Quote] = {}
        depths: dict[str, Depth] = {}
        gaps: list[StreamGap] = []
        for line in text.split(";"):
            if '="' not in line:
                continue
            body = line.split('="', 1)[1].rstrip('";\r\n')
            parts = body.split("~")
            code: str | None = None
            if len(parts) > 2:
                try:
                    code = normalize_code(parts[2])
                except InvalidArgument:
                    code = None
            if code is None:
                gaps.append(StreamGap(None, GAP_UPSTREAM_FAILED, "malformed_line"))
                continue
            ts = self._parse_ts(parts[30]) if len(parts) > 30 else None
            if ts is None:
                gaps.append(StreamGap(code, GAP_UPSTREAM_FAILED, "malformed_ts"))
                continue
            quote: Quote | None
            try:
                quote = self.parse_quote(f'v_{code}="{body}"', ingested_at=ingested)
            except (DataUnavailable, InvalidArgument):
                quote = None
            if quote is not None:
                if quote.as_of != ts:
                    quote = replace(quote, as_of=ts)
                quotes[code] = quote
            depth: Depth | None
            try:
                depth = self.parse_depth(f'v_{code}="{body}"', code=code)
            except (DataUnavailable, InvalidArgument):
                depth = None
            if depth is not None:
                depth = replace(depth, ts=ts, ingested_at=ingested)
                depths[code] = depth
            if quote is None and depth is None:
                gaps.append(StreamGap(code, GAP_UPSTREAM_FAILED, "malformed_quote_and_depth"))
        return QuoteStreamBatch(quotes=quotes, depths=depths, gaps=tuple(gaps))

    async def _fetch_text(self, symbols: str, *, what: str) -> str:
        """腾讯行情接口共用的取文逻辑（GBK 解码）。"""
        try:
            resp = await self._client.get(
                f"{TENCENT_BASE}{symbols}",
                headers={"User-Agent": "Mozilla/5.0", "Referer": "https://gu.qq.com/"},
                timeout=self._timeout,
            )
            resp.raise_for_status()
        except httpx.HTTPError as exc:
            raise DataUnavailable(f"腾讯{what}请求失败: {symbols}（{exc}）") from exc
        return resp.content.decode("gbk", errors="replace")

    # ---------------------------------------------------------------- 指数日线
    async def get_index_kline(
        self, index: str, count: int = 120, adjust: str = "none", *, period: str = "1d"
    ) -> list[Kline]:
        key = index.strip().lower()
        symbol = INDEX_SYMBOLS.get(key)
        if symbol is None:
            raise SourceNotApplicable(f"腾讯不支持的指数 {index}，仅支持 {sorted(INDEX_SYMBOLS)}")
        if period != "1d":
            raise DataUnavailable(f"腾讯兜底只提供日线，收到 period={period}")
        rows = await self._fetch_kline_rows(symbol, end=None, count=min(count, 640))
        return [self.parse_kline_row(row, code=key, ingested_at=now_utc()) for row in rows][-count:]

    async def get_index_kline_all(self, index: str, *, adjust: str = "none") -> list[Kline]:
        """向前翻页抓全历史（源站单次最多约 640 根），封顶 40 页。"""
        key = index.strip().lower()
        symbol = INDEX_SYMBOLS.get(key)
        if symbol is None:
            raise SourceNotApplicable(f"腾讯不支持的指数 {index}，仅支持 {sorted(INDEX_SYMBOLS)}")
        seen: dict[str, list] = {}
        end: str | None = None
        for _ in range(40):
            rows = await self._fetch_kline_rows(symbol, end=end, count=640)
            new = [row for row in rows if row[0] not in seen]
            if not new:
                break
            for row in new:
                seen[row[0]] = row
            if len(rows) < 640:
                break
            end = min(row[0] for row in rows)
        if not seen:
            raise DataUnavailable(f"腾讯指数日线为空: {key}")
        ingested = now_utc()
        return [
            self.parse_kline_row(seen[day], code=key, ingested_at=ingested)
            for day in sorted(seen)
        ]

    async def get_kline_daily(
        self, code: str, count: int = 120, adjust: str = "qfq", *, period: str = "1d"
    ) -> list[Kline]:
        """个股日线兜底（东财 kline/get 不可用时）。腾讯一次最多 ~640 根。"""
        if period != "1d":
            raise DataUnavailable(f"腾讯兜底只提供日线，收到 period={period}")
        symbol = tencent_symbol(code)
        fq = "" if adjust in ("none", "") else "qfq"
        rows = await self._fetch_kline_rows(symbol, end=None, count=min(count, 640), fq=fq)
        ingested = now_utc()
        return [
            self.parse_kline_row(row, code=normalize_code(code), ingested_at=ingested)
            for row in rows
        ][-count:]

    async def get_daily_kline(
        self, code: str, beg: date, end: date
    ) -> Sequence[DailyBar]:
        """个股日线区间回补（`DailyKlinePort`）：**不复权原价**，无成交额。

        腾讯单页最多约 640 根，按 `end` 向前翻页直到覆盖 `beg`（封顶 40 页）；
        `fq=""` 显式取不复权，主列口径与 `kline_daily` 一致。上游不返回成交额，
        `amount` 一律 `None`（缺数据不当 0，见设计稿 D5）。
        """
        if beg > end:
            raise InvalidArgument("beg 不能晚于 end")
        symbol = tencent_symbol(code)
        # 上游 `end` 的边界口径（含/不含当日）未在文档中约定：统一多要一天再按
        # [beg, end] 过滤，避免漏掉 end 当天，也避免多写的行落库。
        cursor = (end + timedelta(days=1)).isoformat()
        seen: dict[str, list] = {}
        for _ in range(40):
            rows = await self._fetch_kline_rows(symbol, end=cursor, count=640, fq="")
            new = [row for row in rows if row[0] not in seen]
            if not new:
                break
            for row in new:
                seen[row[0]] = row
            earliest = min(date.fromisoformat(str(row[0])) for row in rows)
            if earliest <= beg or len(rows) < 640:
                break
            cursor = earliest.isoformat()
        ingested = now_utc()
        result = [
            self.parse_daily_bar(seen[day], code=normalize_code(code), ingested_at=ingested)
            for day in sorted(seen)
            if beg <= date.fromisoformat(day) <= end
        ]
        return result

    async def _fetch_kline_rows(
        self, symbol: str, *, end: str | None, count: int, fq: str = ""
    ) -> list[list]:
        param = f"{symbol},day,,{end or ''},{count},{fq}"
        errors: list[str] = []
        for host in self._host_order():
            try:
                rows = await self._fetch_rows_from(host, symbol, param)
            except DataUnavailable as exc:
                errors.append(f"{host.split('/')[2]}: {exc}")
                logger.warning(
                    "event=upstream.host_failed source=tencent host=%s err=%s", host, exc
                )
                continue
            if TENCENT_KLINE_HOSTS[self._kline_host] != host:
                self._kline_host = TENCENT_KLINE_HOSTS.index(host)
                self._kline_switched_at = self._clock()
                logger.warning(
                    "event=upstream.host_switched source=tencent host=%s sticky=%.0fs",
                    host,
                    TENCENT_HOST_STICKY,
                )
            return rows
        raise DataUnavailable(f"腾讯 K 线主备均不可用: {symbol}（{'；'.join(errors)}）")

    def _host_order(self) -> list[str]:
        """当前 host 打头，其余作备；粘滞期过了就回头先探主。"""
        if self._kline_host and self._clock() - self._kline_switched_at > TENCENT_HOST_STICKY:
            self._kline_host = 0
        current = TENCENT_KLINE_HOSTS[self._kline_host]
        return [current, *(h for h in TENCENT_KLINE_HOSTS if h != current)]

    async def _fetch_rows_from(self, host: str, symbol: str, param: str) -> list[list]:
        try:
            resp = await self._client.get(
                host,
                params={"param": param},
                headers={"User-Agent": "Mozilla/5.0", "Referer": "https://gu.qq.com/"},
                timeout=self._timeout,
            )
            resp.raise_for_status()
        except httpx.HTTPError as exc:
            raise DataUnavailable(f"腾讯 K 线请求失败: {symbol}（{exc}）") from exc
        try:
            payload = resp.json()
        except ValueError as exc:
            raise DataUnavailable(f"腾讯 K 线返回非 JSON: {symbol}") from exc
        data = (payload.get("data") or {}).get(symbol) or {}
        rows = data.get("day") or data.get("qfqday") or []
        if not rows:
            raise DataUnavailable(f"腾讯 K 线无数据: {symbol}")
        return rows

    @staticmethod
    def parse_kline_row(row: list, *, code: str, ingested_at: datetime) -> Kline:
        """腾讯一行：`[date, open, close, high, low, volume(手)]`（后两项可能没有成交额）。"""
        if len(row) < 6:
            raise DataUnavailable(f"腾讯 K 线字段不足: {row!r}")
        trade_date = date.fromisoformat(str(row[0]))
        return Kline(
            code=code,
            trade_date=trade_date,
            open=_dec(str(row[1])) or Decimal(0),
            close=_dec(str(row[2])) or Decimal(0),
            high=_dec(str(row[3])) or Decimal(0),
            low=_dec(str(row[4])) or Decimal(0),
            volume=int(_dec(str(row[5])) or 0) * 100,
            amount=None,  # 腾讯日线不返回成交额：缺数据不当 0
            as_of=combine_cn(trade_date, time(15, 0)),
            ingested_at=ingested_at,
            source="tencent",
        )

    @staticmethod
    def parse_daily_bar(row: list, *, code: str, ingested_at: datetime) -> DailyBar:
        """腾讯一行 → `DailyBar`：不复权原价，成交额固定 `None`。"""
        if len(row) < 6:
            raise DataUnavailable(f"腾讯日线字段不足: {row!r}")
        trade_date = date.fromisoformat(str(row[0]))
        return DailyBar(
            code=code,
            trade_date=trade_date,
            open=_dec(str(row[1])) or Decimal(0),
            close=_dec(str(row[2])) or Decimal(0),
            high=_dec(str(row[3])) or Decimal(0),
            low=_dec(str(row[4])) or Decimal(0),
            volume=int(_dec(str(row[5])) or 0) * 100,
            amount=None,  # 腾讯日线不返回成交额：缺数据不当 0
            change_pct=None,  # 上游不给涨跌幅，不从相邻收盘价反推（D5）
            as_of=combine_cn(trade_date, time(15, 0)),
            ingested_at=ingested_at,
            source="tencent",
        )

    async def index_quotes(self) -> list[dict]:
        """指数使用带市场前缀的专用符号，避免 000001 被当作深市个股。"""
        text = await self._fetch_text(",".join(INDEX_SYMBOLS.values()), what="指数快照")
        rows = []
        symbols = {symbol: key for key, symbol in INDEX_SYMBOLS.items()}
        for line in text.split(";"):
            symbol, _, body = line.strip().partition('="')
            key = symbols.get(symbol.removeprefix("v_"))
            fields = body.rstrip('"').split("~")
            if not key or len(fields) < 33:
                continue
            ts = self._parse_ts(fields[30])
            price, pct = _dec(fields[3]), _dec(fields[32])
            if ts is not None and price is not None and price > 0:
                rows.append({"key": key, "name": fields[1], "price": float(price),
                             "change_pct": float(pct / 100) if pct is not None else None,
                             "as_of": ts.isoformat(), "source": "tencent"})
        return rows

    async def get_index_quotes(self, secids: list[str]) -> dict[str, IndexQuote]:
        """按东财 secid 取指数实时报价（`INDEX_QUOTE` 能力，routed 模式用）。

        腾讯只覆盖 `INDEX_SYMBOLS` 里的 6 个指数；其余 secid 抛
        `SourceNotApplicable` 而不是失败，路由会跳过且不冷却这个源。
        成交额/昨收等字段腾讯快照不提供，按「拿不到」返回 None，不填 0。
        """
        wanted = [s.strip() for s in secids if s and s.strip()]
        if not wanted:
            return {}
        supported: dict[str, str] = {}
        for secid in dict.fromkeys(wanted):
            defn = index_catalog.find_index(secid)
            if defn is not None and defn.key in INDEX_SYMBOLS:
                supported[defn.key] = secid
        if not supported:
            raise SourceNotApplicable(
                f"腾讯不支持这些指数：{wanted}，仅支持 {sorted(INDEX_SYMBOLS)}"
            )
        rows = {row["key"]: row for row in await self.index_quotes()}
        ingested = now_utc()
        result: dict[str, IndexQuote] = {}
        for key, secid in supported.items():
            row = rows.get(key)
            if row is None:
                continue
            result[secid] = IndexQuote(
                secid=secid,
                code=key,
                name=row["name"],
                price=Decimal(str(row["price"])),
                change_pct=(
                    Decimal(str(row["change_pct"]))
                    if row.get("change_pct") is not None
                    else None
                ),
                prev_close=None,
                high=None,
                low=None,
                amount=None,
                as_of=datetime.fromisoformat(row["as_of"]),
                ingested_at=ingested,
                source="tencent",
            )
        if not result:
            raise DataUnavailable("腾讯指数快照返回空")
        return result

    async def fetch_index_quotes(self, secids: list[str]) -> dict[str, IndexQuote]:
        """直取上游、不读本适配器缓存：语义同 `get_index_quotes`。

        给 `infrastructure/index_quotes.py` 的进程级缓存用（10s TTL 只由那一层
        拥有）；腾讯这条链路本来就不做本地缓存，所以直接委托。
        """
        return await self.get_index_quotes(secids)

    async def get_quote(self, code: str) -> Quote:
        """单只实时行情（东财不可用时的兜底源）。"""
        c = normalize_code(code)
        return await self._cache.get_or_set(
            f"tq:{c}", 3.0, lambda: self._fetch_quote(c)
        )

    async def get_quotes(self, codes: list[str]) -> dict[str, Quote]:
        """批量行情：腾讯单请求最多 ~50 只，超出自动分批。"""
        normalized = list(dict.fromkeys(normalize_code(c) for c in codes if normalize_code(c)))
        if not normalized:
            return {}
        result: dict[str, Quote] = {}
        for start in range(0, len(normalized), 50):
            chunk = normalized[start : start + 50]
            result.update(await self._fetch_quotes_chunk(chunk))
        if not result:
            raise DataUnavailable(f"腾讯批量行情无数据: {normalized[:5]}…")
        return result

    async def _fetch_quotes_chunk(self, codes: list[str]) -> dict[str, Quote]:
        symbols = ",".join(tencent_symbol(c) for c in codes)
        text = await self._fetch_text(symbols, what="批量行情")
        await self._save_raw(symbols, text)
        ingested = now_utc()
        result: dict[str, Quote] = {}
        for line in text.split(";"):
            if '="' not in line:
                continue
            try:
                quote = self.parse_quote(line, ingested_at=ingested)
            except DataUnavailable:
                continue
            result[quote.code] = quote
        return result

    async def _fetch_quote(self, code: str) -> Quote:
        quotes = await self._fetch_quotes_chunk([code])
        quote = quotes.get(normalize_code(code))
        if quote is None:
            raise DataUnavailable(f"腾讯行情无 {code} 数据")
        return quote

    @staticmethod
    def parse_quote(text: str, *, ingested_at: datetime | None = None) -> Quote:
        """解析腾讯 `v_sh600000="1~浦发银行~600000~10.70~10.57~..."`。"""
        if '="' not in text:
            raise DataUnavailable("腾讯行情返回格式异常")
        body = text.split('=\"', 1)[1].rstrip('\";')
        parts = body.split("~")
        if len(parts) < 39:
            raise DataUnavailable(f"腾讯行情字段不足（{len(parts)}）")
        code = normalize_code(parts[2])
        price = _dec(parts[3])
        prev_close = _dec(parts[4])
        if price is None or prev_close is None or price <= 0 or prev_close <= 0:
            raise DataUnavailable(f"腾讯行情无有效价格: {code}")
        change_pct = _dec(parts[32])
        if change_pct is None:
            change_pct = (price / prev_close - 1) * 100
        amount_wan = _dec(parts[37]) or Decimal(0)
        raw_volume = _dec(parts[6]) or Decimal(0)
        # 腾讯 f6 单位：主板/创业/北交是「手」，科创板（688）直接是「股」
        volume = int(raw_volume) if code.startswith("68") else int(raw_volume) * 100
        ts = TencentAdapter._parse_ts(parts[30]) if len(parts) > 30 else None
        from app.shared.kernel.trading_rules import limit_prices  # 局部导入避免循环

        limit_up, limit_down = limit_prices(prev_close, code, parts[1])
        return Quote(
            code=code,
            name=parts[1].strip(),
            price=price,
            change_pct=(change_pct / Decimal(100)).quantize(Decimal("0.0001")),
            prev_close=prev_close,
            limit_up=limit_up,
            limit_down=limit_down,
            volume=volume,
            amount=amount_wan * Decimal(10000),
            open=_dec(parts[5]),
            high=_dec(parts[33]),
            low=_dec(parts[34]),
            as_of=ts or (ingested_at or now_utc()),
            ingested_at=ingested_at or now_utc(),
            source="tencent",
        )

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

        # 价与量必须同时 > 0：买卖一量 0 视为该侧为空（M0 观测到 0.6% 的 688 单边空），
        # 不把 0 价/0 量当成有效档位，也不补零；某侧首档缺失后该侧截断（保持连续档位）。
        # 量单位：腾讯五档原始单位是「手」，所有代码（含 688）统一 ×100 换算成股
        #（2026-12-24 与新浪对拍：sh688002 ask1=29 手 ↔ 2905 股，sh688012 bid1=24 手 ↔ 2414 股）。
        bids: list[DepthLevel] = []
        asks: list[DepthLevel] = []
        bids_done = False
        asks_done = False
        for i in range(5):
            if not bids_done:
                bid_price = _dec(parts[9 + i * 2])
                bid_qty = _dec(parts[10 + i * 2])
                if (
                    bid_price is not None
                    and bid_qty is not None
                    and bid_price > 0
                    and bid_qty > 0
                ):
                    bids.append(DepthLevel(price=bid_price, qty=int(bid_qty) * 100))
                else:
                    bids_done = True
            if not asks_done:
                ask_price = _dec(parts[19 + i * 2])
                ask_qty = _dec(parts[20 + i * 2])
                if (
                    ask_price is not None
                    and ask_qty is not None
                    and ask_price > 0
                    and ask_qty > 0
                ):
                    asks.append(DepthLevel(price=ask_price, qty=int(ask_qty) * 100))
                else:
                    asks_done = True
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
