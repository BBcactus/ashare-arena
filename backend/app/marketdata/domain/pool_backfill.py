"""历史涨停/炸板池补数（domain 纯逻辑：范围校验、来源白名单、连板纠偏与摘要）。

**来源边界**：东财 `push2ex` 三池只回约 15 个交易日，补不了 2026-09-17..10-15 的缺口；
当前白名单只有同花顺历史三池接口（`source="ths"`），它是**部分等价**的非原生源：

- 不含北交所（`filter=HS,GEM2STAR`），偶发漏个别沪深股；
- 不给成交额/行业（历史补数留 `None`，禁止拿当前值回填历史）；
- `high_days_value >> 16` 是「N 日 M 板」里的区间板数 M，**不是连续连板数**，
  `zt_pool.limit_days` 必须用 `kline_daily` + `board_count.count_consecutive_limit_up`
  自证并纠偏；
- 炸板次数 `open_num` / 部分日期封单额与东财口径有差；
- 不写 `task_run`，因此**不满足**评估器 `_pool_coverage` 的原生采集证据门
  （评估器若消费需 owner 单独批准 provenance 白名单，当前未实现、不绕过）。

本模块只做确定性校验与计算，不读写任何外部状态。
"""
from __future__ import annotations

import hashlib
import json
from bisect import bisect_left, bisect_right
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

from app.marketdata.domain.board_count import BoardCountResult, DailyBar, count_consecutive_limit_up
from app.marketdata.domain.models import ZbStock, ZtStock
from app.marketdata.domain.trading_days import day_flags, is_estimated
from app.shared.kernel.errors import DataUnavailable, InvalidArgument
from app.shared.kernel.time import now_cn, trade_date_of
from app.shared.kernel.trading_rules import ListingPosition

__all__ = [
    "BACKFILL_SOURCES",
    "BOARD_LOOKBACK_DAYS",
    "MAX_BACKFILL_TRADING_DAYS",
    "SUPPORTED_BACKFILL_KINDS",
    "PoolBackfillPlan",
    "PoolBackfillSourceSpec",
    "board_lookback_start",
    "build_backfill_plan",
    "build_listing_maps",
    "derive_limit_days",
    "normalize_kinds",
    "pool_rows_digest",
    "require_apply_confirmation",
    "source_spec",
    "validate_fetched_pool",
]

#: 单次补数的交易日上限（与 `limit_up_seal_60d` 的窗口上限 250 对齐，避免误跑全历史）。
MAX_BACKFILL_TRADING_DAYS = 250
#: 当前历史补数支持的池（同花顺跌停池不给连续跌停天数，不在本工具范围）。
SUPPORTED_BACKFILL_KINDS: tuple[str, ...] = ("zt", "zb")
#: 连板回溯窗口：与 `scripts/board_count_audit.py` 一致，留 200 个自然日。
BOARD_LOOKBACK_DAYS = 200


@dataclass(frozen=True, slots=True)
class PoolBackfillSourceSpec:
    """可审计来源说明：来源名、置信度、已知限制与评估器证据门边界。"""

    name: str
    label: str
    native: bool
    confidence: str
    supported_kinds: tuple[str, ...]
    evidence: str
    limitations: tuple[str, ...]
    evidence_gate: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "label": self.label,
            "native": self.native,
            "confidence": self.confidence,
            "supported_kinds": list(self.supported_kinds),
            "evidence": self.evidence,
            "limitations": list(self.limitations),
            "evidence_gate": self.evidence_gate,
        }


BACKFILL_SOURCES: dict[str, PoolBackfillSourceSpec] = {
    "ths": PoolBackfillSourceSpec(
        name="ths",
        label="同花顺历史涨停/炸板池",
        native=False,
        confidence="medium（历史接口可按日期返回完整字段，但为部分等价、非原生采集证据）",
        supported_kinds=("zt", "zb"),
        evidence=(
            "同花顺 data.10jqka.com.cn/dataapi/limit_up/{limit_up_pool,open_limit_pool}"
            " 按 date=YYYYMMDD 返回历史池；落库 source 列写 'ths'，保留可追溯来源"
        ),
        limitations=(
            "不含北交所（filter=HS,GEM2STAR），实测偶发漏个别沪深股",
            "不给成交额 amount / 行业 sector，历史补数留 None，禁止用当前实时值回填",
            "high_days_value>>16 是区间内板数，不是连续连板数；zt.limit_days 必须按日线自证纠偏",
            "break_count（open_num）与部分日期 seal_amount 和东财口径有差",
        ),
        evidence_gate=(
            "不写 task_run，不满足 limit_up_history 评估器 _pool_coverage 的原生采集证据门；"
            "评估器若消费需 owner 单独批准 provenance 白名单（本次未实现，不绕过）"
        ),
    )
}


@dataclass(frozen=True, slots=True)
class PoolBackfillPlan:
    """校验后的补数计划（纯数据，可序列化审计）。"""

    start: date
    end: date
    kinds: tuple[str, ...]
    source: str
    trading_days: tuple[date, ...]
    skipped_non_trading: tuple[date, ...]
    confirmation: str
    calendar: str = "offline"

    def to_dict(self) -> dict[str, Any]:
        return {
            "start": self.start.isoformat(),
            "end": self.end.isoformat(),
            "kinds": list(self.kinds),
            "source": self.source,
            "trading_days": [day.isoformat() for day in self.trading_days],
            "skipped_non_trading": [day.isoformat() for day in self.skipped_non_trading],
            "confirmation": self.confirmation,
            "calendar": self.calendar,
        }


def normalize_kinds(kinds: Iterable[str] | str) -> tuple[str, ...]:
    """归一池类型：只允许 zt/zb，去重并按固定顺序输出；空/未知直接拒绝。"""
    raw: Iterable[str]
    if isinstance(kinds, str):
        raw = kinds.split(",")
    else:
        raw = kinds
    wanted = {str(kind).strip().lower() for kind in raw if str(kind).strip()}
    if not wanted:
        raise InvalidArgument("必须至少指定一个池类型（--kinds zt,zb）")
    unknown = sorted(wanted - set(SUPPORTED_BACKFILL_KINDS))
    if unknown:
        raise InvalidArgument(
            f"历史补数不支持池类型 {unknown}；可选：{','.join(SUPPORTED_BACKFILL_KINDS)}"
        )
    return tuple(kind for kind in SUPPORTED_BACKFILL_KINDS if kind in wanted)


def source_spec(source: str) -> PoolBackfillSourceSpec:
    """解析来源名；未知来源不猜、不回落默认源。"""
    name = str(source or "").strip().lower()
    spec = BACKFILL_SOURCES.get(name)
    if spec is None:
        raise InvalidArgument(
            f"未知历史补数来源 {source!r}；可选：{','.join(sorted(BACKFILL_SOURCES))}"
        )
    return spec


def _current_day(today: date | None) -> date:
    return today if today is not None else trade_date_of(now_cn())


def build_backfill_plan(
    *,
    start: date | None,
    end: date | None,
    kinds: Iterable[str] | str = SUPPORTED_BACKFILL_KINDS,
    source: str = "ths",
    today: date | None = None,
    market_dates: Iterable[date] | None = None,
    require_trading_days: bool = True,
) -> PoolBackfillPlan:
    """校验日期范围/来源/池类型并展开交易日；任何不合规都抛 `InvalidArgument`。

    `market_dates` 传入库内实际有日线的交易日（`kline_daily` distinct）
    时以它为准：离线休市表 2026 年已知缺中秋（09-25）/多标国庆（10-08），
    历史交易日必须以库内真实日线为准；不传则退回离线表（预检/单测）。
    最终执行必须传 `market_dates` 并要求非空。
    """
    current = _current_day(today)
    if start is None or end is None:
        raise InvalidArgument("必须同时指定 --from 和 --to（YYYY-MM-DD），拒绝默认全历史补数")
    if start > end:
        raise InvalidArgument(f"起始日 {start} 晚于结束日 {end}")
    if end >= current:
        raise InvalidArgument(
            f"结束日 {end} 必须早于今天 {current}（只补已收盘的历史交易日）"
        )
    spec = source_spec(source)
    normalized_kinds = normalize_kinds(kinds)
    unsupported = [kind for kind in normalized_kinds if kind not in spec.supported_kinds]
    if unsupported:
        raise InvalidArgument(
            f"来源 {spec.name} 不支持池类型 {unsupported}（支持：{','.join(spec.supported_kinds)}）"
        )
    flags = day_flags(start, end)
    estimated = [day for day, trading, _ in flags if trading and is_estimated(day)]
    if estimated:
        raise InvalidArgument(
            f"日期范围含预估休市表年份（{estimated[0]} 起），交易日判定不可靠，拒绝补数"
        )
    if market_dates is None:
        trading_days = tuple(day for day, trading, _ in flags if trading)
        skipped = tuple(day for day, trading, _ in flags if not trading)
        calendar = "offline"
    else:
        day_set = {day for day in market_dates if start <= day <= end}
        trading_days = tuple(sorted(day_set))
        skipped = tuple(day for day, _, _ in flags if day not in day_set)
        calendar = "kline_daily"
    if require_trading_days and not trading_days:
        detail = "库内无交易日日线" if calendar == "kline_daily" else "没有交易日"
        raise InvalidArgument(f"{start}..{end} 内{detail}")
    if len(trading_days) > MAX_BACKFILL_TRADING_DAYS:
        raise InvalidArgument(
            f"交易日数 {len(trading_days)} 超过单次上限 {MAX_BACKFILL_TRADING_DAYS}"
        )
    confirmation = (
        f"{spec.name}:{','.join(normalized_kinds)}:{start.isoformat()}..{end.isoformat()}"
    )
    return PoolBackfillPlan(
        start=start,
        end=end,
        kinds=normalized_kinds,
        source=spec.name,
        trading_days=trading_days,
        skipped_non_trading=skipped,
        confirmation=confirmation,
        calendar=calendar,
    )


def require_apply_confirmation(plan: PoolBackfillPlan, confirmation: str | None) -> None:
    """apply 前要求逐字匹配确认串（防误写真实库）。"""
    actual = (confirmation or "").strip()
    if actual != plan.confirmation:
        raise InvalidArgument(
            f"拒绝 apply：必须显式传 --confirm '{plan.confirmation}' 逐字确认范围/来源"
        )


def validate_fetched_pool(
    kind: str, trade_date: date, stocks: Sequence[ZtStock | ZbStock]
) -> tuple[ZtStock | ZbStock, ...]:
    """校验上游返回的池：非空、类型正确、6 位数字代码且无重复。"""
    if not stocks:
        raise DataUnavailable(f"{trade_date} {kind} 历史池返回 0 行，不能作为有效名单")
    expected = ZtStock if kind == "zt" else ZbStock
    seen: set[str] = set()
    duplicates: set[str] = set()
    for stock in stocks:
        if not isinstance(stock, expected):
            raise DataUnavailable(
                f"{trade_date} {kind} 历史池行类型不符：{type(stock).__name__}"
            )
        code = str(stock.code or "").strip()
        if len(code) != 6 or not code.isdigit():
            raise DataUnavailable(f"{trade_date} {kind} 历史池代码非法：{stock.code!r}")
        if code in seen:
            duplicates.add(code)
        seen.add(code)
    if duplicates:
        sample = ",".join(sorted(duplicates)[:5])
        raise DataUnavailable(f"{trade_date} {kind} 历史池代码重复：{sample}")
    return tuple(stocks)


def build_listing_maps(
    listed: Mapping[str, date | None], market_dates: Sequence[date]
) -> dict[str, dict[date, ListingPosition]]:
    """只给「窗口内上市」的代码建立 交易日 → 上市位置 映射（老股走安全默认）。"""
    if not market_dates:
        return {}
    start = market_dates[0]
    maps: dict[str, dict[date, ListingPosition]] = {}
    for code, listed_date in listed.items():
        if listed_date is None or listed_date < start:
            continue
        maps[code] = {
            day: ListingPosition(
                trade_index=bisect_right(market_dates, day)
                - bisect_left(market_dates, listed_date),
                listed_date=listed_date,
            )
            for day in market_dates
            if day >= listed_date
        }
    return maps


def board_lookback_start(days: Iterable[date]) -> date:
    """连板回溯起始日：目标日最早一天再往前 200 个自然日。"""
    target_days = list(days)
    if not target_days:
        raise InvalidArgument("没有可用于连板回溯的目标交易日")
    return min(target_days) - timedelta(days=BOARD_LOOKBACK_DAYS)


def derive_limit_days(
    stock: ZtStock,
    bars: Iterable[DailyBar],
    *,
    trade_date: date,
    market_dates: Sequence[date],
    listing: Mapping[date, ListingPosition] | None,
) -> tuple[int, BoardCountResult]:
    """按 `kline_daily` 自证连续连板数；当日无日线/自算 0 板视为校验失败。"""
    result = count_consecutive_limit_up(
        stock.code,
        bars,
        as_of=trade_date,
        name=stock.name,
        market_dates=market_dates,
        listing=listing,
    )
    if result.count <= 0 or result.break_reason == "no_bar_on_as_of":
        detail = result.break_detail or result.break_reason or "未知原因"
        raise DataUnavailable(
            f"{trade_date} zt {stock.code} 连板数自证失败：{result.break_reason}（{detail}）"
        )
    return result.count, result


def pool_rows_digest(kind: str, stocks: Sequence[ZtStock | ZbStock]) -> str:
    """池内容摘要（sha256）：用于补数前后对账，不含写入时刻 `ingested_at`。"""
    if kind not in SUPPORTED_BACKFILL_KINDS:
        raise InvalidArgument(f"不支持的池类型：{kind}")
    rows: list[dict[str, Any]] = []
    for stock in sorted(stocks, key=lambda item: item.code):
        payload = dict(stock.to_payload())
        payload.pop("ingested_at", None)
        rows.append(payload)
    canonical = json.dumps(
        rows,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
