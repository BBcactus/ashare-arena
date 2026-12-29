"""相对强度 RS 用例（item 176）：单票查询 + 全市场/板块榜单。

口径（与 `docs/relative-strength.md`、`domain/relative_strength.py` 逐字一致）：

- 窗口 = 交易日数（接口 1..250，文档给 20/60 两档）；
- 个股收益 `close_T / close_anchor - 1`，锚点取「≤ 锚点日的最后一根收盘」（停牌前向填充）；
- 基准 `sector` = 所属行业板块成分**等权**收益，`hs300/sh/sz/cyb/kc50/bj50` = 指数区间收益；
- `rs = stock_return - benchmark_return`（百分点差），`rs_percentile` = 同窗口同基准有效样
  本的经验 CDF，`rank` = RS 降序位次。

为什么单票也走「全市场一次取数」：分位与位次必须相对全市场才有意义，个股、板块成分、
全市场分位是同一份截面算出来的三样东西；为省一次几十毫秒的查询拆成两套口径不划算。
停牌股（不在当日截面里）才回退到它自己的最后一根日线，并标 `stale=true`。
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import ClassVar

from app.marketdata.domain.models import PRICE, RATIO
from app.marketdata.domain.ports import RelativeStrengthPort
from app.marketdata.domain.relative_strength import (
    WindowCloses,
    WindowClosesSnapshot,
    equal_weight_return,
    excess_return,
    normalize_windows,
    percentile_ranks,
    period_return,
    pick_primary_board,
    rank_positions,
)
from app.shared.kernel.errors import InvalidArgument, NotFound
from app.shared.kernel.result import ToolResult, missing, ok
from app.shared.kernel.time import MARKET_CLOSE, combine_cn, to_cn

#: 指数基准代码 → 展示名（`index_meta` 有名字就用库里的）。
INDEX_BENCHMARKS: dict[str, str] = {
    "hs300": "沪深300",
    "sh": "上证指数",
    "sz": "深证成指",
    "cyb": "创业板指",
    "kc50": "科创50",
    "bj50": "北证50",
}
BENCHMARK_SECTOR = "sector"
BENCHMARKS: tuple[str, ...] = (BENCHMARK_SECTOR, *INDEX_BENCHMARKS)
DEFAULT_BENCHMARK = "hs300"
DEFAULT_WINDOW = 20
RANKING_DIRECTIONS = ("asc", "desc")

_EVIDENCE = (
    "本地库 kline_daily 不复权收盘 + sector_member/sector_meta 行业归属 + index_kline 指数收盘；"
    "连续竞价且实时源新鲜时 close_T 与指数基准改用实时价（东财 clist 全市场批量 + 指数实时报价），"
    "锚点仍取历史日线，盘后/实时源不可用回退日线；区间收益 close_T/close_anchor-1，"
    "板块基准为成分等权，RS=个股收益-基准收益"
)


@dataclass(slots=True)
class _BenchmarkPlan:
    """一次请求用到的基准素材（行业归属表 / 指数收益 / 板块等权收益）。"""

    kind: str
    board_sizes: dict[str, int] = field(default_factory=dict)
    boards_by_code: dict[str, list[str]] = field(default_factory=dict)
    board_names: dict[str, str] = field(default_factory=dict)
    explicit_board: str | None = None
    explicit_name: str | None = None
    explicit_members: frozenset[str] | None = None
    index_code: str | None = None
    index_name: str | None = None
    index_return: RATIO | None = None
    index_snapshot: WindowClosesSnapshot | None = None
    board_returns: dict[str, tuple[RATIO | None, int, int]] = field(default_factory=dict)


@dataclass(slots=True)
class _Scored:
    """一只票在某个窗口/基准下的全部出参（序列化前的内部结构）。"""

    code: str
    name: str | None
    close_now: PRICE
    anchor_close: PRICE | None
    trade_date: date
    ingested_at: datetime
    board_code: str | None
    board_name: str | None
    stock_return: RATIO | None
    benchmark_return: RATIO | None
    benchmark_sample: int | None
    benchmark_missing: int | None
    rs: RATIO | None
    stale: bool = False
    realtime: bool = False
    rs_percentile: RATIO | None = None
    rank: int | None = None


class GetRelativeStrength:
    """`GET /api/v1/market/relative-strength/{code}` 的用例。"""

    GAP_FIELDS: ClassVar[dict[str, str]] = {
        "rs": "窗口内日线不足或无行业归属时为空，见 gap 与 notes",
        "anchor_close": "锚点日（含）之前没有日线时为空",
        "benchmark_return": "板块成分全无有效收益、或指数该窗口缺数据时为空",
    }

    def __init__(self, port: RelativeStrengthPort) -> None:
        self._port = port

    async def execute(
        self,
        code: str,
        *,
        window: int = DEFAULT_WINDOW,
        benchmark: str = DEFAULT_BENCHMARK,
        sector: str | None = None,
    ) -> ToolResult:
        window = _window(window)
        benchmark = _benchmark(benchmark)
        plan = await _load_plan(self._port, window, benchmark, sector)
        if plan.explicit_members is not None and code not in plan.explicit_members:
            raise InvalidArgument(f"{code} 不属于板块 {plan.explicit_board}")

        snapshot = await self._port.market_window_closes((window,))
        if window not in snapshot.anchors:
            return missing(
                f"relative_strength.insufficient_history: 本地库交易日历不足 {window} 个交易日",
                evidence=_EVIDENCE,
            )
        scored = _score(snapshot, window, plan)
        by_code = {item.code: item for item in scored}
        stale = False
        anchor_date = snapshot.anchors[window]
        item = by_code.get(code)
        if item is None:
            # 当日截面里没有它：停牌/退市，按它自己最后一根日线前推窗口。
            fallback = await self._port.stock_window_closes(code, (window,))
            if fallback is None or not fallback.rows:
                return missing(
                    f"relative_strength.no_data: 本地库没有 {code} 的日线",
                    evidence=_EVIDENCE,
                )
            item = _score_outside(fallback.rows[0], window, plan)
            stale = True
            # 锚点以它自己的交易日起算，不能用全市场的锚点冒充
            anchor_date = fallback.anchors.get(window, anchor_date)
        else:
            stale = item.stale
            item.rs_percentile = _percentiles(scored).get(code)
            item.rank = _ranks(scored).get(code)

        fact = {
            "code": item.code,
            "name": item.name,
            "window": window,
            "trade_date": item.trade_date,
            "anchor_date": anchor_date,
            "close": item.close_now,
            "anchor_close": item.anchor_close,
            "stock_return": item.stock_return,
            "benchmark": benchmark,
            "benchmark_label": _benchmark_label(benchmark, plan),
            "benchmark_return": item.benchmark_return,
            "benchmark_sample": item.benchmark_sample,
            "benchmark_missing": item.benchmark_missing,
            "sector_code": item.board_code,
            "sector_name": item.board_name,
            "rs": item.rs,
            "rs_percentile": item.rs_percentile,
            "rank": item.rank,
            "population": sum(1 for s in scored if s.rs is not None and not s.stale),
            "stale": stale,
            "realtime": item.realtime,
        }
        if plan.index_snapshot is not None:
            fact["benchmark_trade_date"] = plan.index_snapshot.trade_date
            fact["benchmark_anchor_date"] = plan.index_snapshot.anchors.get(window)
        return ToolResult(
            fact=fact,
            gap=_gap_of(item, stale, benchmark, realtime=item.realtime),
            evidence=_EVIDENCE,
            as_of=(
                to_cn(item.ingested_at)
                if item.realtime
                else _as_of(item.trade_date, [item.ingested_at])
            ),
            extra={"notes": _notes(benchmark, plan, stale=stale, realtime=item.realtime)},
        )


class GetRelativeStrengthRanking:
    """`GET /api/v1/market/relative-strength-ranking` 的用例（全市场或单板块）。"""

    GAP_FIELDS: ClassVar[dict[str, str]] = {
        "items[].rs": "该股窗口内日线不足或无行业归属时为空",
        "valid_count": "有效 RS 只数，其余进 missing_count",
    }

    def __init__(self, port: RelativeStrengthPort) -> None:
        self._port = port

    async def execute(
        self,
        *,
        window: int = DEFAULT_WINDOW,
        benchmark: str = DEFAULT_BENCHMARK,
        sector: str | None = None,
        direction: str = "desc",
    ) -> ToolResult:
        window = _window(window)
        benchmark = _benchmark(benchmark)
        if direction not in RANKING_DIRECTIONS:
            raise InvalidArgument(f"direction 只能是 asc/desc，收到 {direction}")
        plan = await _load_plan(self._port, window, benchmark, sector)
        snapshot = await self._port.market_window_closes((window,))
        if window not in snapshot.anchors:
            return missing(
                f"relative_strength.insufficient_history: 本地库交易日历不足 {window} 个交易日",
                evidence=_EVIDENCE,
            )

        scored = _score(snapshot, window, plan)
        if plan.explicit_members is not None:
            scored = [item for item in scored if item.code in plan.explicit_members]
        percentiles = _percentiles(scored)
        ranks = _ranks(scored)
        for item in scored:
            item.rs_percentile = percentiles.get(item.code)
            item.rank = ranks.get(item.code)

        valid = [item for item in scored if item.rs is not None and not item.stale]
        if not valid:
            return missing(
                "relative_strength.empty: 该口径下没有可比的 RS（窗口内日线不足或板块无成分）",
                evidence=_EVIDENCE,
            )
        reverse = direction == "desc"
        ordered = sorted(
            scored,
            key=lambda item: (
                item.stale or item.rs is None,
                -(item.rs or Decimal(0)) if reverse else (item.rs or Decimal(0)),
                item.code,
            ),
        )
        fact = {
            "window": window,
            "benchmark": benchmark,
            "benchmark_label": _benchmark_label(benchmark, plan),
            "sector_code": plan.explicit_board,
            "sector_name": plan.explicit_name,
            "trade_date": snapshot.trade_date,
            "anchor_date": snapshot.anchors[window],
            "universe_count": len(scored),
            "valid_count": len(valid),
            "missing_count": len(scored) - len(valid),
            "population": len(valid),
            "direction": direction,
            "realtime": snapshot.realtime,
            "items": [_item_payload(item) for item in ordered],
        }
        if plan.index_snapshot is not None:
            fact["benchmark_trade_date"] = plan.index_snapshot.trade_date
            fact["benchmark_anchor_date"] = plan.index_snapshot.anchors.get(window)
        return ok(
            fact,
            evidence=_EVIDENCE,
            as_of=(
                snapshot.as_of
                if snapshot.realtime and snapshot.as_of is not None
                else _as_of(snapshot.trade_date, [row.ingested_at for row in snapshot.rows])
            ),
            notes=_notes(benchmark, plan, stale=False, realtime=snapshot.realtime),
        )


async def _load_plan(
    port: RelativeStrengthPort, window: int, benchmark: str, sector: str | None
) -> _BenchmarkPlan:
    """准备基准：指数收益，或行业归属表 + 指定板块成分。"""
    if benchmark != BENCHMARK_SECTOR:
        plan = _BenchmarkPlan(
            kind="index",
            index_code=benchmark,
            index_name=INDEX_BENCHMARKS.get(benchmark, benchmark),
        )
        snapshot = await port.index_window_closes(benchmark, (window,))
        if snapshot is None or not snapshot.rows:
            return plan
        row = snapshot.rows[0]
        plan.index_snapshot = snapshot
        plan.index_name = row.name or plan.index_name
        plan.index_return = period_return(row.close_now, row.closes.get(window))
        return plan

    plan = _BenchmarkPlan(kind="sector")
    for member in await port.industry_memberships():
        board = member["board_code"]
        plan.boards_by_code.setdefault(member["code"], []).append(board)
        plan.board_sizes[board] = plan.board_sizes.get(board, 0) + 1
        plan.board_names[board] = member["board_name"]
    if sector:
        meta = await port.sector_meta_row(sector)
        if meta is None:
            raise NotFound(f"板块 {sector} 不存在")
        plan.explicit_board = meta["board_code"]
        plan.explicit_name = meta["board_name"]
        plan.explicit_members = frozenset(await port.sector_member_codes(sector))
        plan.board_names[sector] = meta["board_name"]
    return plan


def _window(raw: int) -> int:
    try:
        return normalize_windows((raw,))[0]
    except ValueError as exc:  # 1..250 之外的窗口
        raise InvalidArgument(str(exc)) from exc


def _benchmark(raw: str) -> str:
    if raw not in BENCHMARKS:
        raise InvalidArgument(f"benchmark 只能是 {'/'.join(BENCHMARKS)}，收到 {raw}")
    return raw


def _board_of(code: str, plan: _BenchmarkPlan) -> tuple[str | None, str | None]:
    if plan.explicit_board is not None:
        return plan.explicit_board, plan.explicit_name
    board = pick_primary_board(plan.boards_by_code.get(code, ()), plan.board_sizes)
    return board, plan.board_names.get(board) if board else None


def _score(snapshot: WindowClosesSnapshot, window: int, plan: _BenchmarkPlan) -> list[_Scored]:
    """截面 → RS 明细。板块等权在**全部成分**上算，universe 只筛输出（见用例）。"""
    returns = {
        row.code: period_return(row.close_now, row.closes.get(window)) for row in snapshot.rows
    }
    # 实时截面里没有实时价的停牌股不参与板块等权（它自己的 close_T 还是上一交易日），
    # 否则一个停牌 10% 的样本会把行业基准带偏。
    if snapshot.realtime:
        stale_codes = {row.code for row in snapshot.rows if row.stale}
        board_returns = {code: ret for code, ret in returns.items() if code not in stale_codes}
    else:
        board_returns = returns
    if plan.kind == BENCHMARK_SECTOR:
        if plan.explicit_board is not None:
            members = plan.explicit_members or frozenset()
            boards: Mapping[str, Sequence[str]] = {plan.explicit_board: sorted(members)}
        else:
            grouped: dict[str, list[str]] = {}
            for code, codes in plan.boards_by_code.items():
                for board in codes:
                    grouped.setdefault(board, []).append(code)
            boards = grouped
        plan.board_returns = {
            board: _board_return(board_returns, codes) for board, codes in boards.items()
        }

    scored: list[_Scored] = []
    for row in snapshot.rows:
        scored.append(
            _row_score(
                row,
                window,
                plan,
                returns[row.code],
                stale=row.stale,
                realtime=snapshot.realtime and not row.stale,
            )
        )
    return scored


def _board_return(
    returns: Mapping[str, RATIO | None], codes: Iterable[str]
) -> tuple[RATIO | None, int, int]:
    """板块等权收益 + (参与平均的成员数, 缺收益的成员数)。"""
    values = [returns.get(code) for code in codes]
    sample = sum(1 for value in values if value is not None)
    return equal_weight_return(values), sample, len(values) - sample


def _row_score(
    row: WindowCloses,
    window: int,
    plan: _BenchmarkPlan,
    stock_return: RATIO | None,
    *,
    stale: bool = False,
    realtime: bool = False,
) -> _Scored:
    board, board_name = _board_of(row.code, plan)
    if plan.kind == BENCHMARK_SECTOR:
        bench, sample, missing_count = (
            plan.board_returns.get(board, (None, 0, 0)) if board else (None, 0, 0)
        )
    else:
        bench, sample, missing_count = plan.index_return, None, None
    return _Scored(
        code=row.code,
        name=row.name,
        close_now=row.close_now,
        anchor_close=row.closes.get(window),
        trade_date=row.trade_date,
        ingested_at=row.ingested_at,
        board_code=board,
        board_name=board_name,
        stock_return=stock_return,
        benchmark_return=bench,
        benchmark_sample=sample,
        benchmark_missing=missing_count,
        rs=excess_return(stock_return, bench),
        stale=stale,
        realtime=realtime,
    )


def _score_outside(row: WindowCloses, window: int, plan: _BenchmarkPlan) -> _Scored:
    """当日截面里没有这只票（停牌/退市）时的兜底：按它自己的最后一根日线算。"""
    stock_return = period_return(row.close_now, row.closes.get(window))
    item = _row_score(row, window, plan, stock_return, stale=True)
    if plan.kind == BENCHMARK_SECTOR and item.board_code not in plan.board_returns:
        # 停牌股不在截面里，它的行业等权还没算过；不拿自己的收益冒充板块收益。
        item.benchmark_return = None
        item.benchmark_sample, item.benchmark_missing = 0, 0
        item.rs = excess_return(stock_return, None)
    return item


def _percentiles(scored: Sequence[_Scored]) -> dict[str, RATIO]:
    """分位只在可比的票上算：实时截面里的 stale（无实时价）不进分母。"""
    return percentile_ranks({item.code: item.rs for item in scored if not item.stale})


def _ranks(scored: Sequence[_Scored]) -> dict[str, int]:
    return rank_positions({item.code: item.rs for item in scored if not item.stale})


def _item_payload(item: _Scored) -> dict[str, object]:
    return {
        "code": item.code,
        "name": item.name,
        "sector_code": item.board_code,
        "sector_name": item.board_name,
        "close": item.close_now,
        "anchor_close": item.anchor_close,
        "stock_return": item.stock_return,
        "benchmark_return": item.benchmark_return,
        "rs": item.rs,
        "rs_percentile": item.rs_percentile,
        "rank": item.rank,
        "stale": item.stale,
    }


def _benchmark_label(benchmark: str, plan: _BenchmarkPlan) -> str:
    if benchmark == BENCHMARK_SECTOR:
        return f"{plan.explicit_name or '所属行业'}等权"
    return plan.index_name or INDEX_BENCHMARKS.get(benchmark, benchmark)


def _gap_of(item: _Scored, stale: bool, benchmark: str, *, realtime: bool) -> str | None:
    if item.stock_return is None:
        return "relative_strength.insufficient_history: 窗口锚点日前没有日线（新股/长期停牌）"
    if item.rs is None:
        if benchmark == BENCHMARK_SECTOR:
            return "relative_strength.no_benchmark: 该股没有行业板块归属或板块成分无有效收益"
        return "relative_strength.no_benchmark: 指数在该窗口没有日线"
    if stale:
        if realtime:
            return (
                "relative_strength.stale: 该股无可用实时价（停牌/上游未返回），"
                "收益按最后一根日线算，不参与分位/位次"
            )
        return (
            "relative_strength.stale: 该股当日无成交（停牌），收益按最后一个交易日算，"
            "不参与分位/位次"
        )
    return None


def _notes(benchmark: str, plan: _BenchmarkPlan, *, stale: bool, realtime: bool) -> list[str]:
    notes = [
        "窗口按交易日数（kline_daily 的 distinct 交易日历），不是自然日",
        "锚点收盘取 ≤ 锚点日的最后一根日线，停牌股前向填充",
        "RS = 个股区间收益 − 基准区间收益，单位是百分点差（0.05 = 跑赢 5 个百分点）",
    ]
    if realtime:
        notes.append(
            "盘中实时口径：close_T 取连续竞价内的实时价，指数基准取实时点位；锚点仍是历史"
            "日线。无实时价的停牌股按最后一根日线算并标 stale，不参与板块等权、分位与位次"
        )
    else:
        notes.append(
            "日线口径：close_T 是本地库最新交易日收盘（盘中 kline 尚未落库时即上一交易日收盘）"
        )
    if benchmark == BENCHMARK_SECTOR:
        notes.append(
            "所属板块按行业板块成分数最多的一级行业判定（最细行业可能只有 1 只股票，"
            "基准会退化成个股自己）；成分股等权，停牌/窗口不足的成员不参与平均"
        )
    else:
        notes.append(f"指数基准 {plan.index_code}：来自 index_kline 自身的区间收益")
    if stale:
        notes.append(
            "该股当前没有可用实时价（停牌/上游未返回），rs_percentile 与 rank 为空"
            if realtime
            else "该股当日没有日线（停牌/退市），rs_percentile 与 rank 为空"
        )
    return notes


def _as_of(day: date, ingested: Sequence[datetime]) -> datetime:
    """事实时点 = max(收盘时刻, 最后入库时刻)：盘后算的事实，入库才代表可看见。"""
    if not ingested:
        return combine_cn(day, MARKET_CLOSE)
    return max(combine_cn(day, MARKET_CLOSE), max(ingested))
