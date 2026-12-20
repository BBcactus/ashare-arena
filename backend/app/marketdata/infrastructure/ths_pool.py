"""同花顺三池等价源（P4b，能力 `POOL_SNAPSHOT`，部分等价）。

**为什么换源**：东财 `push2 clist` 在本机持续 TLS 断连（`RemoteProtocolError`），
涨停/炸板/跌停三池拿不到。同花顺 `data.10jqka.com.cn/dataapi/limit_up/*` 是 JSON，
三条池子一次一页，字段比东财少但口径干净。

**缺什么（`equivalence="partial"`，见目录声明）**：

| 字段 | 同花顺有没有 | 本适配器怎么补 |
|---|---|---|
| 成交额 `amount` | ❌ 行里没有 | `amount_lookup`（默认腾讯批量行情，元） |
| 行业 `sector` | ❌ `hybk` 恒 null | `sector_lookup`（默认 `securities.board`） |
| 跌停连跌天数 `days` | ❌ 跌停池不给 | `days_lookup`（默认本地 `dt_pool` 历史累计） |
| 价格 | ✅ 原始价（**不是 ×1000**） | 直取 `latest` |
| 量 | ✅ 股（**不是手**） | 直取 |
| 封单额 | ✅ 元 | 直取 `order_amount` |

单位坑（调研 §0.1.5）：东财三池价格 ×1000、量是手；同花顺价格是原始价、量是股。
**逐源归一，别 100 倍**。`high_days_value` 是位编码（低 16 位=统计天数、高 16 位=「N日M板」
里的区间内板数 M，**不是连续连板数**；`zt_pool.limit_days` 的连续连板口径要用
`kline_daily` + `board_count.count_consecutive_limit_up` 自证，历史回填必须纠偏）。

解析脆弱点：接口无版本号，字段名可能随页面改版漂移；`status_code != 0` 或 `data` 缺失
一律 `DataUnavailable`（不返回伪造空列表）。`allow_empty=True` 只对「上游明确返回 0 行」生效。

**历史回填严格模式（`strict_pages=True`，默认关）**：上游按页返回 `page.total`
（总条数）与 `page.count`（总页数），但默认路径不校验实际取到的行数。历史补数必须
确保「当日池」完整，否则会把截断/重复名单当成全量落库：严格模式要求首页 `total > 0`、
去重后行数恰等于 `total`，任何空池/缺行/重复都抛 `DataUnavailable`，交上层记 gap。
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping, Sequence
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Protocol

import httpx
from sqlalchemy import distinct, select
from sqlalchemy.exc import SQLAlchemyError

from app.marketdata.domain.models import DtStock, ZbStock, ZtStock
from app.marketdata.infrastructure.circuit import UpstreamBlocked
from app.marketdata.infrastructure.ths import ZT_REASON_FIELD, ZT_REASON_HEADERS
from app.shared.infra.calendar import TradingCalendar
from app.shared.kernel.errors import DataUnavailable, DomainError, SourceNotApplicable
from app.shared.kernel.time import CN_TZ, ZT_POOL_READY, now_utc, snapshot_as_of

logger = logging.getLogger(__name__)

POOL_URLS = {
    "zt": "https://data.10jqka.com.cn/dataapi/limit_up/limit_up_pool",
    "zb": "https://data.10jqka.com.cn/dataapi/limit_up/open_limit_pool",
    "dt": "https://data.10jqka.com.cn/dataapi/limit_up/lower_limit_pool",
}
POOL_LABELS = {"zt": "涨停", "zb": "炸板", "dt": "跌停"}
_PAGE_SIZE = 200
_MAX_PAGES = 20

#: `high_days_value` 低 16 位是统计天数、高 16 位是区间内板数（65537=0x1_0001 → 1 日 1 板）。
_DAYS_MASK = 0xFFFF
_CT_SHIFT = 16


class AmountLookup(Protocol):
    """按代码补成交额（单位：元）。"""

    async def amounts(self, codes: Sequence[str]) -> Mapping[str, Decimal]: ...


class SectorLookup(Protocol):
    """按代码补行业名。"""

    async def sectors(self, codes: Sequence[str]) -> Mapping[str, str]: ...


class DaysLookup(Protocol):
    """按代码补连续跌停天数。"""

    async def days(self, codes: Sequence[str], trade_date: date) -> Mapping[str, int]: ...


def _dec(value: Any) -> Decimal | None:
    """空 / `-` / `--` / 非数字 → None（缺数据不当 0）。"""
    if value is None:
        return None
    text = str(value).strip()
    if not text or text in {"-", "--", "None", "null"}:
        return None
    try:
        return Decimal(text)
    except ArithmeticError:
        return None


def _ratio(value: Any) -> Decimal | None:
    """百分数 → 四位比例；缺值是 None，不是 0。"""
    number = _dec(value)
    if number is None:
        return None
    return (number / Decimal(100)).quantize(Decimal("0.0001"))


def _int(value: Any) -> int | None:
    number = _dec(value)
    return int(number) if number is not None else None


def _pool_time(value: Any) -> datetime | None:
    """上游 `first_limit_up_time` 是 unix 秒。"""
    if value is None or str(value).strip() in {"", "0", "None", "null"}:
        return None
    try:
        return datetime.fromtimestamp(int(str(value)), CN_TZ).replace(microsecond=0)
    except (TypeError, ValueError, OSError):
        return None


def _days_parts(high_days_value: Any) -> tuple[int, int] | None:
    """`high_days_value` → (统计天数, 区间内板数)；null 表示无连板概念（炸板/首板缺失）。"""
    value = _int(high_days_value)
    if value is None or value <= 0:
        return None
    return value & _DAYS_MASK, value >> _CT_SHIFT


def _code(raw: Any) -> str:
    text = str(raw or "").strip()
    if not text.isdigit() or len(text) > 6:
        raise DataUnavailable(f"同花顺三池代码非法: {raw!r}")
    return text.zfill(6)


def _rows(payload: Mapping[str, Any], kind: str) -> tuple[list[dict[str, Any]], int, int]:
    """解出 (行, 总行数, 总页数)；上游明确报错抛 `DataUnavailable`。"""
    status = payload.get("status_code")
    if status not in (0, None):
        raise DataUnavailable(f"同花顺{POOL_LABELS[kind]}池返回错误：status_code={status}")
    data = payload.get("data")
    if not isinstance(data, Mapping):
        raise DataUnavailable(f"同花顺{POOL_LABELS[kind]}池缺少 data 段")
    page = data.get("page") or {}
    rows = data.get("info")
    if rows is None:
        rows = []
    if not isinstance(rows, list):
        raise DataUnavailable(f"同花顺{POOL_LABELS[kind]}池 info 不是列表")
    total = _int(page.get("total")) or 0
    pages = _int(page.get("count")) or 0
    return rows, total, pages


class TencentAmountLookup:
    """用腾讯批量行情补成交额（腾讯 `amount` 已是元，适配器内部换算过万元）。"""

    BATCH_SIZE = 50

    def __init__(self, port) -> None:
        self._port = port

    async def amounts(self, codes: Sequence[str]) -> Mapping[str, Decimal]:
        wanted = [code for code in dict.fromkeys(codes) if code]
        if not wanted:
            return {}
        amounts: dict[str, Decimal] = {}
        for start in range(0, len(wanted), self.BATCH_SIZE):
            batch = wanted[start : start + self.BATCH_SIZE]
            try:
                quotes = await self._port.get_quotes(batch)
            except DomainError as exc:
                logger.warning("同花顺三池补成交额失败（批次 %s）：%s", batch[:3], exc)
                continue
            for code, quote in quotes.items():
                if quote.amount is not None:
                    amounts[code] = quote.amount
        return amounts


class SecuritySectorLookup:
    """用 `securities.board`（细分板块/行业）补行业名。"""

    async def sectors(self, codes: Sequence[str]) -> Mapping[str, str]:
        from app.marketdata.infrastructure.models import Security
        from app.shared.infra.db import session_scope

        wanted = [code for code in dict.fromkeys(codes) if code]
        if not wanted:
            return {}
        async with session_scope() as session:
            result = await session.execute(
                select(Security.code, Security.board).where(Security.code.in_(wanted))
            )
            return {
                str(code): str(board).strip()
                for code, board in result.all()
                if board and str(board).strip()
            }


class LocalDaysLookup:
    """跌停连续天数：同花顺跌停池不给 `days`，按本地 `dt_pool` 历史累计。

    口径：调用方传入的 `trade_date` 当天就算第 1 天（当天的池子可能还没落库），
    再沿交易日历往前数，**遇到第一个没有跌停记录的交易日就停**。
    """

    def __init__(self, *, calendar: TradingCalendar | None = None) -> None:
        self._calendar = calendar

    async def days(self, codes: Sequence[str], trade_date: date) -> Mapping[str, int]:
        wanted = [code for code in dict.fromkeys(codes) if code]
        if not wanted:
            return {}
        from app.marketdata.infrastructure.models import DtPool
        from app.shared.infra.db import session_scope

        async with session_scope() as session:
            result = await session.execute(
                select(DtPool.code, DtPool.trade_date)
                .where(DtPool.code.in_(wanted), DtPool.trade_date <= trade_date)
                .order_by(DtPool.code, DtPool.trade_date.desc())
            )
            history: dict[str, set[date]] = {}
            for code, day in result.all():
                history.setdefault(str(code), set()).add(day)
            calendar = self._calendar or await self._load_calendar(session)

        counts: dict[str, int] = {}
        for code in wanted:
            days = 1
            cursor = trade_date
            recorded = history.get(code, set())
            while True:
                try:
                    cursor = calendar.prev_trading_day(cursor)
                except DomainError:
                    break
                if cursor not in recorded:
                    break
                days += 1
            counts[code] = days
        return counts

    @staticmethod
    async def _load_calendar(session) -> TradingCalendar:
        from app.marketdata.infrastructure.models import IndexKline

        result = await session.execute(
            select(distinct(IndexKline.trade_date)).where(IndexKline.code == "hs300")
        )
        return TradingCalendar.from_dates(day for (day,) in result.all())


class _EmptyAmounts:
    async def amounts(self, codes: Sequence[str]) -> Mapping[str, Decimal]:
        return {}


class _EmptySectors:
    async def sectors(self, codes: Sequence[str]) -> Mapping[str, str]:
        return {}


class _EmptyDays:
    async def days(self, codes: Sequence[str], trade_date: date) -> Mapping[str, int]:
        return {}


class ThsPoolAdapter:
    """同花顺涨停 / 炸板 / 跌停三池（`POOL_SNAPSHOT` 的部分等价实现）。

    `amount_lookup` / `sector_lookup` / `days_lookup` 缺省为真实补字段实现
    （腾讯行情 / `securities` / 本地 `dt_pool`），测试可注入假实现离线跑。
    """

    source = "ths"

    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        amount_lookup: AmountLookup | None = None,
        sector_lookup: SectorLookup | None = None,
        days_lookup: DaysLookup | None = None,
        timeout: float = 15.0,
        retries: int = 3,
        page_delay: float = 0.2,
        strict_pages: bool = False,
    ) -> None:
        from app.marketdata.infrastructure.tencent import TencentAdapter

        self._client = client
        self._amounts = amount_lookup or TencentAmountLookup(
            TencentAdapter(client, timeout=timeout)
        )
        self._sectors = sector_lookup or SecuritySectorLookup()
        self._days = days_lookup or LocalDaysLookup()
        self._timeout = timeout
        self._retries = retries
        self._page_delay = page_delay
        self._strict_pages = strict_pages

    @classmethod
    def historical(
        cls,
        client: httpx.AsyncClient,
        *,
        timeout: float = 15.0,
        retries: int = 3,
        page_delay: float = 0.2,
    ) -> ThsPoolAdapter:
        """历史回填专用：严格全量校验 + 不补任何「当前值」字段。

        历史日期不能打腾讯实时行情、不能读当前 `securities.board` / 本地 `dt_pool`
        去补成交额/行业/连跌天数——那些不是当日事实，缺就留 `None`。因此注入空
        lookup，并打开 `strict_pages` 校验首页 `total` 与去重行数一致。
        """
        return cls(
            client,
            amount_lookup=_EmptyAmounts(),
            sector_lookup=_EmptySectors(),
            days_lookup=_EmptyDays(),
            timeout=timeout,
            retries=retries,
            page_delay=page_delay,
            strict_pages=True,
        )

    # ---- 端口方法（与 EastmoneyAdapter 同签名）
    async def get_sprint_pool(self, trade_date: date | None = None) -> list[Any]:
        """同花顺没有强势股池（东财 `getTopicQSPool` 无等价源）。

        显式抛 `SourceNotApplicable` 而不是 `NotImplementedError`：路由按
        「本批不覆盖」换源，不能当成上游故障记失败（六件套第 5 条）。
        """
        raise SourceNotApplicable(
            "同花顺三池没有强势股池（POOL_SNAPSHOT.get_sprint_pool），请用东财"
        )

    async def get_zt_pool(self, trade_date: date) -> list[ZtStock]:
        rows = await self._fetch("zt", trade_date)
        if not rows:
            return []
        codes = [_code(row.get("code")) for row in rows]
        amounts, sectors = await self._supplements(codes)
        ingested = now_utc()
        as_of = snapshot_as_of(trade_date, ZT_POOL_READY)
        stocks: list[ZtStock] = []
        for row, code in zip(rows, codes, strict=True):
            parts = _days_parts(row.get("high_days_value"))
            stats_days = parts[0] if parts else 1
            boards = parts[1] if parts else 1
            seal_amount = _dec(row.get("order_amount")) or Decimal(0)
            float_cap = _dec(row.get("currency_value"))
            stocks.append(
                ZtStock(
                    code=code,
                    name=str(row.get("name") or "").strip(),
                    first_limit_time=_pool_time(row.get("first_limit_up_time")),
                    last_limit_time=_pool_time(row.get("last_limit_up_time")),
                    break_count=_int(row.get("open_num")) or 0,
                    seal_amount=seal_amount,
                    turnover_pct=_ratio(row.get("turnover_rate")) or Decimal(0),
                    limit_days=boards,
                    as_of=as_of,
                    ingested_at=ingested,
                    source="ths",
                    price=_dec(row.get("latest")),
                    change_pct=_ratio(row.get("change_rate")),
                    sector=sectors.get(code),
                    board_count=boards,
                    zt_stat=f"{stats_days}日{boards}板",
                    seal_ratio=(
                        (seal_amount / float_cap).quantize(
                            Decimal("0.0001"), rounding=ROUND_HALF_UP
                        )
                        if float_cap and float_cap > 0
                        else None
                    ),
                    float_cap=float_cap,
                    amount=amounts.get(code),
                )
            )
        return stocks

    async def get_zb_pool(self, trade_date: date) -> list[ZbStock]:
        rows = await self._fetch("zb", trade_date)
        if not rows:
            return []
        codes = [_code(row.get("code")) for row in rows]
        amounts, sectors = await self._supplements(codes)
        ingested = now_utc()
        as_of = snapshot_as_of(trade_date, ZT_POOL_READY)
        return [
            ZbStock(
                code=code,
                name=str(row.get("name") or "").strip(),
                first_limit_time=_pool_time(row.get("first_limit_up_time")),
                break_count=_int(row.get("open_num")) or 0,
                turnover_pct=_ratio(row.get("turnover_rate")) or Decimal(0),
                as_of=as_of,
                ingested_at=ingested,
                source="ths",
                price=_dec(row.get("latest")),
                change_pct=_ratio(row.get("change_rate")),
                sector=sectors.get(code),
                amount=amounts.get(code),
            )
            for row, code in zip(rows, codes, strict=True)
        ]

    async def get_dt_pool(self, trade_date: date) -> list[DtStock]:
        rows = await self._fetch("dt", trade_date)
        if not rows:
            return []
        codes = [_code(row.get("code")) for row in rows]
        sectors = await self._sectors.sectors(codes)
        days = await self._days.days(codes, trade_date)
        ingested = now_utc()
        as_of = snapshot_as_of(trade_date, ZT_POOL_READY)
        return [
            DtStock(
                code=code,
                name=str(row.get("name") or "").strip(),
                days=days.get(code, 1),
                turnover_pct=_ratio(row.get("turnover_rate")) or Decimal(0),
                as_of=as_of,
                ingested_at=ingested,
                source="ths",
                price=_dec(row.get("latest")),
                change_pct=_ratio(row.get("change_rate")),
                sector=sectors.get(code),
            )
            for row, code in zip(rows, codes, strict=True)
        ]

    # ---- 内部
    async def _supplements(
        self, codes: Sequence[str]
    ) -> tuple[Mapping[str, Decimal], Mapping[str, str]]:
        """补字段失败只丢该字段（记 warning），不让整池失败。"""
        try:
            amounts: Mapping[str, Decimal] = await self._amounts.amounts(codes)
        except (DomainError, SQLAlchemyError) as exc:
            logger.warning("同花顺三池补成交额异常：%s", exc)
            amounts = {}
        try:
            sectors: Mapping[str, str] = await self._sectors.sectors(codes)
        except (DomainError, SQLAlchemyError) as exc:
            logger.warning("同花顺三池补行业异常：%s", exc)
            sectors = {}
        return amounts, sectors

    async def _fetch(self, kind: str, trade_date: date) -> list[dict[str, Any]]:
        ingested = now_utc()
        rows: list[dict[str, Any]] = []
        pages = 1
        declared_total = 0
        for page in range(1, _MAX_PAGES + 1):
            payload = await self._get(kind, trade_date, page)
            chunk, total, page_count = _rows(payload, kind)
            if page == 1:
                declared_total = total
                pages = min(page_count or 1, _MAX_PAGES)
            rows.extend(chunk)
            logger.debug(
                "同花顺%s池 page=%s/%s rows=%s total=%s as_of=%s",
                POOL_LABELS[kind],
                page,
                pages,
                len(chunk),
                total,
                ingested,
            )
            if page >= pages or not chunk or len(rows) >= total:
                break
            if self._page_delay:
                await asyncio.sleep(self._page_delay)
        if self._strict_pages:
            self._verify_total(kind, trade_date, rows, declared_total)
        return rows

    def _verify_total(
        self,
        kind: str,
        trade_date: date,
        rows: Sequence[Mapping[str, Any]],
        total: int,
    ) -> None:
        """严格模式：空池 / 截断 / 重复都不是「可用历史」，抛 `DataUnavailable`。"""
        label = POOL_LABELS[kind]
        day = trade_date.isoformat()
        if not rows or total <= 0:
            raise DataUnavailable(
                f"同花顺{label}池 {day} 返回 {len(rows)} 行（total={total}），"
                "空池不能作为历史有效名单"
            )
        codes = [_code(row.get("code")) for row in rows]
        unique = len(set(codes))
        if len(rows) != total or unique != total:
            raise DataUnavailable(
                f"同花顺{label}池 {day} 分页不完整或代码重复：取到 {len(rows)} 行"
                f"（去重 {unique}）≠ total {total}"
            )

    async def _get(self, kind: str, trade_date: date, page: int) -> dict[str, Any]:
        params: dict[str, str | int] = {
            "page": page,
            "limit": _PAGE_SIZE,
            "field": ZT_REASON_FIELD,
            "filter": "HS,GEM2STAR",
            "order_field": "330324",
            "order_type": 0,
            "date": trade_date.strftime("%Y%m%d"),
        }
        last: Exception | None = None
        for attempt in range(self._retries):
            try:
                response = await self._client.get(
                    POOL_URLS[kind],
                    params=params,
                    headers=ZT_REASON_HEADERS,
                    timeout=self._timeout,
                )
                response.raise_for_status()
                payload = response.json()
                if not isinstance(payload, dict):
                    raise DataUnavailable(f"同花顺{POOL_LABELS[kind]}池返回不是对象")
                return payload
            except UpstreamBlocked as exc:
                # 熔断冷却 / 限速等待超时：一个字节都没发，别再退避重试
                last = exc
                break
            except (httpx.HTTPError, ValueError) as exc:
                last = exc
                if attempt < self._retries - 1:
                    await asyncio.sleep(0.6 * (attempt + 1))
        raise DataUnavailable(f"同花顺{POOL_LABELS[kind]}池请求失败：{last}")
