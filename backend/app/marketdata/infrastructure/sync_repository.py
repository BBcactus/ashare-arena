"""marketdata 落库仓储：把数据源的快照/榜单按 upsert 语义写进 PG。

约定：
- 所有写操作都是 **幂等 upsert**（主键冲突即更新），重复跑同一交易日不会产生重复行；
- `ingested_at` 每次写入刷新，`trade_date` 保留事实日期，双时间戳口径见 `docs/time-semantics.md`；
- 龙虎榜是「一天一版」的榜单，用 **先删后插** 保证席位被撤回时不留脏数据；
- 不做业务计算（share/涨跌幅等由用例算好传入），仓储只管落库。
"""
from __future__ import annotations

import logging
from collections import defaultdict
from collections.abc import Mapping, Sequence
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, cast

from sqlalchemy import (
    Table,
    and_,
    bindparam,
    case,
    delete,
    exists,
    func,
    or_,
    select,
    text,
    true,
    tuple_,
    update,
)
from sqlalchemy.dialects.postgresql import distinct_on, insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.marketdata.application.sector_flow_local import (
    WATER_SHARE_QUANT,
    is_dynamic_board,
    share_crowd,
)
from app.marketdata.domain.gap import LHB_DATA_POINT, PARTIAL_GAP_CODE
from app.marketdata.domain.models import (
    AuctionFrame,
    AuctionTick,
    DailyBar,
    DtStock,
    FlowTick,
    Kline,
    LhbAliasProfileRow,
    LhbDetail,
    LhbSeatEvent,
    NewsItem,
    SectorFlow,
    SectorFlowPoint,
    SecurityMaster,
    SecurityStatusSyncResult,
    SecuritySyncResult,
    StockStatusHistoryResult,
    StockStatusObservation,
    ZbStock,
    ZtStock,
    margin_amounts_look_yuan,
    target_day_details,
)
from app.marketdata.domain.quote_partitions import (
    QUOTE_PARTITION_TABLES,
    QuotePartition,
    partition_day,
    partition_name,
)
from app.marketdata.domain.sector_metrics import rank_pct_series, share_delta
from app.marketdata.domain.sentiment import normalize_premium_ratio
from app.marketdata.domain.trading_days import previous_trading_day
from app.marketdata.domain.turnover import turnover_rate
from app.marketdata.domain.volume_unit import is_volume_unit_suspect
from app.marketdata.infrastructure.models import (
    AuctionDaily,
    DtPool,
    EmotionDaily,
    FactValuation,
    IndexKline,
    IndexMeta,
    KlineDaily,
    KlineMinute,
    LhbAliasProfile,
    LhbAliasSeat,
    LhbMarketStat,
    LhbOrg,
    LhbRecord,
    LhbSeatAlias,
    LhbSeatStats,
    LhbStockStat,
    MarginTradeDaily,
    MarketDataGap,
    MarketIntraday,
    News,
    OverseasKline,
    PoolFlow,
    QuoteBook,
    QuoteTick,
    SealSnapshot,
    SectorDaily,
    SectorDailyLocal,
    SectorFlowDaily,
    SectorFlowRecon,
    SectorFlowTick,
    SectorMember,
    SectorMemberSnapshot,
    SectorMemberSnapshotBatch,
    SectorMeta,
    Security,
    SprintPool,
    StockFlow,
    StockStatusHistory,
    StockTheme,
    ThemeDaily,
    ZbPool,
    ZtPool,
    ZtReason,
)
from app.marketdata.infrastructure.models import (
    AuctionFrame as AuctionFrameRow,
)
from app.marketdata.infrastructure.models import (
    LhbSeat as LhbSeatRow,
)
from app.marketdata.infrastructure.provenance import resolve_source
from app.shared.kernel.errors import InvalidArgument
from app.shared.kernel.pagination import page_meta
from app.shared.kernel.time import now_utc, to_cn
from app.shared.kernel.trading_rules import normalize_code

logger = logging.getLogger(__name__)

_POOL_TABLES = {"zt": ZtPool, "zb": ZbPool, "dt": DtPool}

#: `sector_daily` 的全部 kind（sw1/sw2 只在申万口径回补任务里出现）。
_SECTOR_DAILY_KINDS: tuple[str, ...] = ("industry", "concept", "sw1", "sw2")

# 资讯全量检索上限（库里 ~1.8 万行，去重后才能算准 total；见 GetNews）
NEWS_SEARCH_MAX_ROWS = 20000
# 同题 key 的空白归一化：Python `re.sub(r"\s+")` 的 Unicode 口径。
# PG 的 `\s` 只认 ASCII 空白，标题里的全角空格（U+3000）/不换行空格（U+00A0）
# 会让同题 key 分叉，`DISTINCT ON` 的 total 就会比旧的内存归并多 1 条。
NEWS_TITLE_SPACE_RE = (
    "[\\s\x1c-\x1f\x85   -     　]+"
)
# 分天统计最多返回的最近天数
NEWS_STATS_DAYS = 90
# 题材榜返回的题材数（按出现条数降序）
NEWS_TOPIC_LIMIT = 15


def _escape_like(value: str) -> str:
    """转义 ILIKE 通配符：先转 `\\` 再转 `%` / `_`，否则用户搜 `_` 会匹配任意单字符。"""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


# asyncpg 单条语句最多 32767 个参数（index_kline 10 列 → 3000 行就爆），按 1000 行分批
_CHUNK = 1000
# 单条语句的绑定参数预算：硬上限是 32767，留 2767 个余量按 30000 算，
# 多列宽表（如 Securities 12 列）按「列数 × 行数」反推每块行数，不靠 _CHUNK 的默认值。
_MAX_BIND_PARAMS = 30000

# 封单快照 upsert 时要刷新的列（主键 trade_date+slot+code 不动）
_SEAL_UPDATE_COLUMNS = (
    "name",
    "price",
    "seal_amount",
    "float_cap",
    "seal_ratio",
    "break_count",
    "first_limit_time",
    "board_count",
    "ts",
    "late",
    "source",
    "ingested_at",
)


def _chunks[T](rows: list[T], size: int = _CHUNK):
    for start in range(0, len(rows), size):
        yield rows[start : start + size]


# 顺带日席位差量 DELETE 的两组 tuple IN 会在 PG 里展开成宽 OR：绑定槽与表达式项都
# 随「记录数 × (1 + 席位数)」增长。按绑定数上限与 tuple 数量上限（解析栈）各留一半预算，
# 逐块反推每块能放多少记录——_CHUNK=1000 只适用于 INSERT，套在 4 列 NOT IN 上会炸。
_LHB_DELETE_TUPLE_BUDGET = 1000
_LHB_DELETE_BIND_BUDGET = _MAX_BIND_PARAMS // 2


def _chunks_lhb_stray_keys(
    keys: list[tuple[date, str]], seat_ranks: dict[tuple[date, str], list[tuple[str, int]]]
):
    """按「IN 2 槽/键 + NOT IN 4 槽/席位」动态分块，保证每条 DELETE 不撞参数/解析栈上限。

    tuple 表达式展开后的项数也要设上限：即使绑定槽没到 32767，1000×10 的 4 列
    `NOT IN` 已能让 PG 报 `stack depth limit exceeded`（评审 PR #303 P1 真库复现）。
    这里把绑定数与 tuple 数都压到半预算，席位数变化时每块记录数自动收缩。
    """
    start = 0
    while start < len(keys):
        slots = 0
        tuples = 0
        end = start
        while end < len(keys):
            key = keys[end]
            n_seats = len(seat_ranks[key])
            key_slots = 2 + 4 * n_seats  # IN 的 2 列 + NOT IN 的 4 列 × 席位数
            key_tuples = 1 + n_seats  # IN 的 1 个 tuple + NOT IN 的 N 个 tuple
            if end > start and (
                slots + key_slots > _LHB_DELETE_BIND_BUDGET
                or tuples + key_tuples > _LHB_DELETE_TUPLE_BUDGET
            ):
                break
            slots += key_slots
            tuples += key_tuples
            end += 1
        yield keys[start:end]
        start = end


def _dedupe_by(seq: Sequence, key, *, label: str) -> list:
    """按目标表冲突键去重（保留第一条），跨 chunk 之前就做。

    同一条 `INSERT ... VALUES (...) ON CONFLICT` 里出现两个相同冲突键时，Postgres
    会直接 `CardinalityViolationError` 并把整条语句回滚（issue #241：上游对同一板块
    返回两行，992 个板块一行都没写进去）。这里在构造语句前归一，并按「保留第一条」
    的确定规则丢弃重复行；丢弃数量写 warning，避免变成静默少写。
    """
    seen: set = set()
    unique: list = []
    for item in seq:
        marker = key(item)
        if marker in seen:
            continue
        seen.add(marker)
        unique.append(item)
    dropped = len(seq) - len(unique)
    if dropped:
        logger.warning(
            "%s：上游 %d 行含 %d 行重复主键，按「保留第一条」去重后 %d 行",
            label,
            len(seq),
            dropped,
            len(unique),
        )
    return unique


def _lhb_record_key(detail) -> str:
    """`lhb_record` / `lhb_seat` 主键的 `trade_id` 段：上游没给 TRADE_ID 时退化为 `code:reason`。

    去重、写入、精确删除三处必须用同一个口径——「按 `(trade_date, trade_id)` 精确删」
    一旦和写入键算得不一样，就会删不到要替换的那行、转头撞主键。
    别把这里的键和 eastmoney 的 `#dt:` 指纹混成一件事（第 11 轮评审 P3 订正）：本函数产出的
    `code:reason` 退化键**会落库**（`lhb_record.trade_id` / `lhb_seat.trade_id`），而 `#dt:`
    只是 `get_dragon_tiger` 缺 TRADE_ID 时进程内折叠用的行内容指纹，不写进任何表。
    退化键里的 `detail.code` 是上游原码（第 3 轮 R3 成文不变量）：适配器出口的 code
    必须已是 `_norm_code` 幂等的归一分区形态，否则同票 `600000`/`sh600000` 会算出两个
    退化键、拆成两行互删不到——与 eastmoney 分组键同一假设（同一指的是 code 归一假设，不是同一把键），
    一并按 roadmap 三·六 11③ 的只读统计复核。
    """
    return detail.trade_id or f"{detail.code}:{detail.reason}"


def _rowcount_or(chunk: int, result) -> int:
    """`INSERT` 的受影响行数；驱动返回 -1/None 时退回输入行数（不制造假告警）。"""
    count = getattr(result, "rowcount", None)
    return count if isinstance(count, int) and count >= 0 else chunk


def _recon_row(row) -> dict:
    """`sector_flow_recon` 一行 → dict（对拍用例与读路径都用同一形状）。"""
    return {
        "trade_date": row.trade_date,
        "kind": row.kind,
        "boards": row.boards,
        "compared": row.compared,
        "mismatched": row.mismatched,
        "skipped_no_members": row.skipped_no_members,
        "skipped_dynamic": row.skipped_dynamic,
        "skipped_missing": row.skipped_missing,
        "max_rel_diff": _num(row.max_rel_diff),
        "median_rel_diff": _num(row.median_rel_diff),
        "details": list(row.details or []),
        "as_of": row.as_of,
        "ingested_at": row.ingested_at,
    }


def _num(value) -> float | None:
    """Numeric 列 → float；None 保持 None（缺数据不当 0，见 CLAUDE.md 铁律）。"""
    return None if value is None else float(value)


def _auction_row(row: AuctionDaily) -> dict:
    """`auction_daily` 一行 → dict（竞价榜与单票查询共用同一字段形状）。"""
    return {
        "code": row.code,
        "auction_price": row.auction_price,
        "prev_close": row.prev_close,
        "change_pct": row.change_pct,
        "limit_up": row.limit_up,
        "is_limit": row.is_limit,
        "auction_volume": row.auction_volume,
        "auction_amount": row.auction_amount,
        "match_ratio": row.match_ratio,
        "captured_at": row.captured_at,
    }


def _pool_row(
    stock: ZtStock | ZbStock | DtStock,
    trade_date,
    ingested_at: datetime,
    *,
    source: str | None = None,
) -> dict:
    row = {
        "source": source,
        "code": stock.code,
        "trade_date": trade_date,
        "name": stock.name,
        "price": getattr(stock, "price", None),
        "change_pct": getattr(stock, "change_pct", None),
        "first_limit_time": getattr(stock, "first_limit_time", None),
        "last_limit_time": getattr(stock, "last_limit_time", None),
        "break_count": getattr(stock, "break_count", 0),
        "turnover_pct": getattr(stock, "turnover_pct", None),
        "sector": getattr(stock, "sector", None),
        "ingested_at": ingested_at,
    }
    if isinstance(stock, ZtStock):
        row.update(
            limit_days=stock.limit_days,
            seal_amount=stock.seal_amount,
            seal_ratio=stock.seal_ratio,
            float_cap=stock.float_cap,
            amount=stock.amount,
            zt_stat=stock.zt_stat,
        )
    elif isinstance(stock, DtStock):
        row.update(limit_days=stock.days, seal_amount=Decimal(0))
    else:
        row.update(limit_days=1, seal_amount=Decimal(0), amount=stock.amount)
    return row


#: 活跃席位评级：席位画像里 grade 属于这三档才算「游资/活跃」（口径见
#: `docs/glossary.md`「活跃席位」）。`active_seat_codes` 与 `_decorate_lhb` 共用。
ACTIVE_SEAT_GRADES = ("S", "A", "B")


class SqlSyncRepository:
    """`SyncRepository` 的 SQLAlchemy 实现（由用例在事务内使用）。"""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    def _transaction_token(self) -> tuple[object | None, object | None]:
        """当前 `(根事务, savepoint)` 身份。

        `get_transaction()` 只反映最外层事务：兄弟协程在 savepoint 内 `rollback()` 时
        根事务身份不变，只看它会漏报；`get_nested_transaction()` 返回当前 savepoint
        （没有则 None）。假 session（单测）没有这个方法时按「无 savepoint」处理。
        """
        get_nested = getattr(self._session, "get_nested_transaction", None)
        nested = get_nested() if callable(get_nested) else None
        return self._session.get_transaction(), nested

    def _assert_transaction_unchanged(
        self, token: tuple[object | None, object | None], *, label: str = "sector_member"
    ) -> None:
        """共享 session 仍必须是 `token` 描述的那**一组**事务（根 + savepoint）。

        `label` 只影响错误前缀（sector_member / lhb / lhb_derived…），断言逻辑一致。

        不能用 `in_transaction()` 判断「有没有被回滚」：`execute` 会 autobegin，
        rollback 之后的下一条 SQL 又会开一个新事务，`in_transaction()` 恒为 True。
        只能比较事务身份——被兄弟协程回滚后身份必变（或变 None）。
        嵌套场景同理：savepoint 回滚/新建时根事务不变，必须同时比较
        `get_nested_transaction()`，否则 `begin_nested()` 下的回滚会漏报。

        入口**不要求**已有事务：调用方在新 session 上首写时，由 DELETE 自己 autobegin。
        也**不会拒绝**「进入函数前外层已被回滚」的情况——DELETE 会 autobegin 一个新事务，
        这一步在函数内无法与正常首写区分；安全性依赖写串行（同一个共享 session 不并发
        使用，调用方 `SyncSectorMembers` 串行写库），回滚只会发生在 chunk 之间。
        """
        current = self._transaction_token()
        if current[0] is not token[0] or current[1] is not token[1]:
            raise RuntimeError(f"{label}: 写入期间外层事务被回滚，本次写入放弃")

    def _assert_or_adopt_transaction(
        self, token: tuple[object | None, object | None], *, label: str
    ) -> tuple[object | None, object | None]:
        """校验事务身份；`token` 还没绑定事务时采纳当前身份作为本段基准。

        `token[0] is None` 表示进入本段前一句写都没发过（新 session 首写由 SQL 自己
        autobegin），首写之后拿到的身份不是「被换掉」，而是本段该钉住的新基准，直接
        采纳。这就是 `replace_sector_members`「DELETE 之后才取 token」的同一条规则，
        区别只是删除段有多条语句、基准要逐句推进。已有基准时只校验、不换基准。
        """
        if token[0] is None:
            return self._transaction_token()
        self._assert_transaction_unchanged(token, label=label)
        return token

    async def delete_pools(self, kind: str, trade_date) -> int:
        """删除某日某个池的全部行（历史池覆盖补数用；调用方负责 commit）。"""
        table = _POOL_TABLES[kind]
        result = await self._session.execute(
            delete(table).where(table.trade_date == trade_date)
        )
        return int(result.rowcount or 0)

    async def upsert_pools(
        self,
        kind: str,
        trade_date,
        stocks: Sequence[ZtStock | ZbStock | DtStock],
        *,
        ingested_at: datetime,
        source: str | None = None,
    ) -> int:
        table = _POOL_TABLES[kind]
        if not stocks:
            return 0
        # 冲突键是 (code, trade_date)；trade_date 对本次调用恒定，按 code 去重等价。
        unique_stocks = _dedupe_by(
            stocks, lambda stock: stock.code, label=f"pool:{kind}"
        )
        src = resolve_source(source)
        rows = [
            _pool_row(stock, trade_date, ingested_at, source=src)
            for stock in unique_stocks
        ]
        update_cols = [
            col
            for col in rows[0]
            if col not in ("code", "trade_date")
            and not (col == "source" and src is None)
        ]
        for chunk in _chunks(rows):
            stmt = insert(table).values(chunk)
            stmt = stmt.on_conflict_do_update(
                index_elements=[table.code, table.trade_date],
                # 必须用 excluded（本次要插入的值）；直接引用 table.c 是「保持旧值」的空操作
                set_={col: getattr(stmt.excluded, col) for col in update_cols},
            )
            await self._session.execute(stmt)
        return len(rows)

    async def upsert_sprint_pool(
        self,
        trade_date,
        stocks: Sequence,
        *,
        ingested_at: datetime,
        source: str | None = None,
    ) -> int:
        """强势股池定格：按 `(code, trade_date)` 幂等 upsert（同日重跑只刷新，不重复）。"""
        if not stocks:
            return 0
        unique_stocks = _dedupe_by(
            stocks, lambda stock: stock.code, label="sprint_pool"
        )
        src = resolve_source(source)
        rows = [
            {
                "code": stock.code,
                "trade_date": trade_date,
                "name": stock.name,
                "price": stock.price,
                "change_pct": stock.change_pct,
                "turnover_pct": stock.turnover_pct,
                "sector": stock.sector,
                "source": src or stock.source,
                "as_of": stock.as_of,
                "ingested_at": ingested_at,
            }
            for stock in unique_stocks
        ]
        for chunk in _chunks(rows):
            stmt = insert(SprintPool).values(chunk)
            stmt = stmt.on_conflict_do_update(
                index_elements=[SprintPool.code, SprintPool.trade_date],
                set_={
                    col: getattr(stmt.excluded, col)
                    for col in rows[0]
                    if col not in ("code", "trade_date")
                },
            )
            await self._session.execute(stmt)
        return len(rows)

    async def upsert_sector_daily(
        self,
        trade_date,
        kind: str,
        sectors: Sequence[SectorFlow],
        *,
        ingested_at: datetime,
        source: str | None = None,
    ) -> int:
        if not sectors:
            return 0
        # 冲突键是 (board_code, kind, trade_date)；kind/date 对本次调用恒定，
        # 所以按 sector_code 去重等价于按完整冲突键去重（保留第一条）。
        unique_sectors = _dedupe_by(
            sectors, lambda sector: sector.sector_code, label=f"sector_daily:{kind}"
        )
        src = resolve_source(source)
        # share 的分母用去重后的金额合计：上游重复行如果参与求和会把占比算小。
        total = sum(
            (s.amount for s in unique_sectors if s.amount is not None), Decimal(0)
        )
        rows = [
            {
                "board_code": sector.sector_code,
                "kind": kind,
                "trade_date": trade_date,
                "board_name": sector.sector_name,
                "amount": sector.amount,
                "share": (sector.amount / total).quantize(Decimal("0.0001")) if total > 0 else None,
                "rank_pct": None,
                "crowd": None,
                "share_delta": None,
                # 涨/跌家数来自东财 clist f104/f105（item 139 之前从未落库，
                # sector-board/sector-profile 只能显示「—」）；None 原样保留，不写 0。
                "up_count": sector.up_count,
                "down_count": sector.down_count,
                "source": src,
                "ingested_at": ingested_at,
            }
            for sector in unique_sectors
        ]
        written_rows = 0
        for chunk in _chunks(rows):
            stmt = insert(SectorDaily).values(chunk)
            stmt = stmt.on_conflict_do_update(
                index_elements=[SectorDaily.board_code, SectorDaily.kind, SectorDaily.trade_date],
                set_={
                    "board_name": stmt.excluded.board_name,
                    "amount": stmt.excluded.amount,
                    "share": stmt.excluded.share,
                    "up_count": stmt.excluded.up_count,
                    "down_count": stmt.excluded.down_count,
                    "ingested_at": stmt.excluded.ingested_at,
                    **({"source": stmt.excluded.source} if src is not None else {}),
                },
            )
            result = await self._session.execute(stmt)
            written_rows += _rowcount_or(len(chunk), result)
        if written_rows != len(rows):
            # 覆盖率校验：去重后应写入 N 行，实际只影响 M 行时不能静默。
            logger.warning(
                "sector_daily 写入覆盖率不足：%s %s 上游唯一 %d 行，实际写入 %d 行",
                trade_date,
                kind,
                len(rows),
                written_rows,
            )
        await self._upsert_sector_meta(kind, unique_sectors, ingested_at=ingested_at)
        return len(rows)

    async def refresh_sector_daily_metrics(
        self,
        trade_date: date,
        *,
        kinds: Sequence[str] | None = None,
    ) -> dict[str, int]:
        """重算某交易日 `sector_daily` 的五列派生值（幂等，只 UPDATE 这五列）。

        口径与读侧回落路径对齐，详见 `docs/data-model.md` §sector_daily：
        - `rank_pct`：当日 share 的同 kind 横截面归一化名次；分母含 `sector_meta` 中
          当日没有快照的板块（读侧会把它们追加到榜单末尾），不足 2 个板块时给 1.0。
          share 是 4 位小数、并列很多；并列时按 amount 降序、board_code 升序做确定性
          tie-break（读侧只按 share 稳定排序，并列顺序依赖查询返回顺序，无法逐板块复现）。
        - `crowd`：share ÷ 前 5 个「`sector_daily` 已有数据」的交易日均值（不含当天，
          不足 5 个给 NULL）；复用 `share_crowd`，与读侧同源。
        - `share_delta`：share − **上一交易日**（交易日历）share；上一交易日该板块没有行
          （或 share 为空）给 NULL，不跨日、不补 0。
        - `main_net`：同日 `sector_flow_daily.main_net`；没有资金流行保持 NULL。
        - `zt_count`：仅在当日 `zt_pool` 已有数据时，按「当前成分 ∩ 涨停池」计数；
          没有涨停池数据保持 NULL，不把「未采集」写成 0。

        返回 `{kind: 实际更新行数}`。调用方负责 commit。
        """
        stats: dict[str, int] = {}
        previous_day = previous_trading_day(trade_date)
        for kind in kinds or _SECTOR_DAILY_KINDS:
            recent_dates = list(
                (
                    await self._session.execute(
                        select(SectorDaily.trade_date)
                        .where(
                            SectorDaily.kind == kind,
                            SectorDaily.trade_date <= trade_date,
                        )
                        .distinct()
                        .order_by(SectorDaily.trade_date.desc())
                        .limit(6)
                    )
                ).scalars()
            )
            if trade_date not in recent_dates:
                stats[kind] = 0
                continue
            # crowd 的窗口与读侧一致：只认 sector_daily 已有数据的最近 5 日。
            history_dates = [day for day in recent_dates if day < trade_date][:5]
            history_date_set = set(history_dates)
            query_dates = sorted(
                {trade_date, previous_day, *history_dates}, reverse=True
            )
            rows = (
                await self._session.execute(
                    select(
                        SectorDaily.board_code,
                        SectorDaily.trade_date,
                        SectorDaily.share,
                        SectorDaily.amount,
                    )
                    .where(
                        SectorDaily.kind == kind,
                        SectorDaily.trade_date.in_(query_dates),
                    )
                    .order_by(SectorDaily.trade_date.desc())
                )
            ).all()
            target_shares: dict[str, Decimal | None] = {}
            target_amounts: dict[str, Decimal | None] = {}
            previous_shares: dict[str, Decimal] = {}
            histories: dict[str, list[Decimal]] = defaultdict(list)
            for code, day, share, amount in rows:
                if day == trade_date:
                    target_shares[code] = share
                    target_amounts[code] = amount
                if day == previous_day and share is not None:
                    previous_shares[code] = share
                if day in history_date_set and share is not None:
                    histories[code].append(share)
            if not target_shares:
                stats[kind] = 0
                continue

            codes = list(target_shares)
            catalog_codes = set(
                (
                    await self._session.execute(
                        select(SectorMeta.board_code).where(SectorMeta.kind == kind)
                    )
                ).scalars()
            )
            ranks = rank_pct_series(
                target_shares,
                total_boards=len(set(codes) | catalog_codes),
                tie_breakers=target_amounts,
            )
            flow_rows = (
                await self._session.execute(
                    select(
                        SectorFlowDaily.board_code,
                        SectorFlowDaily.main_net,
                    ).where(
                        SectorFlowDaily.trade_date == trade_date,
                        SectorFlowDaily.board_code.in_(codes),
                    )
                )
            ).all()
            main_nets = {code: main_net for code, main_net in flow_rows}
            limit_up_counts = await self.sector_limit_up_counts(codes, trade_date)

            params = [
                {
                    "b_board_code": code,
                    "b_kind": kind,
                    "b_trade_date": trade_date,
                    "v_rank_pct": ranks.get(code),
                    "v_crowd": share_crowd(share, histories.get(code, [])),
                    "v_share_delta": share_delta(share, previous_shares.get(code)),
                    "v_main_net": main_nets.get(code),
                    "v_zt_count": limit_up_counts.get(code),
                }
                for code, share in target_shares.items()
            ]
            # 用 Core Table 做 executemany：ORM 实体的批量 UPDATE 会走
            # 「按主键逐行」路径，要求参数里带主键列，这里参数名是自定义 bindparam。
            table = cast(Table, SectorDaily.__table__)
            stmt = (
                table.update()
                .where(table.c.board_code == bindparam("b_board_code"))
                .where(table.c.kind == bindparam("b_kind"))
                .where(table.c.trade_date == bindparam("b_trade_date"))
                .values(
                    rank_pct=bindparam("v_rank_pct"),
                    crowd=bindparam("v_crowd"),
                    share_delta=bindparam("v_share_delta"),
                    main_net=bindparam("v_main_net"),
                    zt_count=bindparam("v_zt_count"),
                )
            )
            await self._session.execute(stmt, params)
            stats[kind] = len(params)
        return stats

    async def _upsert_sector_meta(
        self, kind: str, sectors: Sequence[SectorFlow], *, ingested_at: datetime
    ) -> None:
        """板块名称索引：搜索靠它，采集时顺手刷新拼音。"""
        from app.shared.kernel.pinyin import pinyin_of

        unique_sectors = _dedupe_by(
            sectors, lambda sector: sector.sector_code, label=f"sector_meta:{kind}"
        )
        rows = []
        for sector in unique_sectors:
            full, initials = pinyin_of(sector.sector_name)
            rows.append(
                {
                    "board_code": sector.sector_code,
                    "board_name": sector.sector_name,
                    "kind": kind,
                    "name_pinyin": full,
                    "name_initials": initials,
                    "ingested_at": ingested_at,
                }
            )
        written_rows = 0
        for chunk in _chunks(rows):
            stmt = insert(SectorMeta).values(chunk)
            stmt = stmt.on_conflict_do_update(
                index_elements=[SectorMeta.board_code],
                set_={
                    "board_name": stmt.excluded.board_name,
                    "kind": stmt.excluded.kind,
                    "name_pinyin": stmt.excluded.name_pinyin,
                    "name_initials": stmt.excluded.name_initials,
                    "ingested_at": stmt.excluded.ingested_at,
                },
            )
            result = await self._session.execute(stmt)
            written_rows += _rowcount_or(len(chunk), result)
        if written_rows != len(rows):
            logger.warning(
                "sector_meta 写入覆盖率不足：%s 上游唯一 %d 行，实际写入 %d 行",
                kind,
                len(rows),
                written_rows,
            )

    async def upsert_index_kline(
        self,
        index: str,
        bars: Sequence[Kline],
        *,
        ingested_at: datetime,
        source: str | None = None,
    ) -> int:
        if not bars:
            return 0
        src = resolve_source(source)
        # 冲突键是 (code=index, trade_date)：index 对本次调用恒定，按日期去重即可。
        # 丢弃重复日期，保留排序后的第一条（change_pct 的 prev_close 也按去重后序列算）。
        unique_bars = _dedupe_by(
            sorted(bars, key=lambda bar: bar.trade_date),
            lambda bar: bar.trade_date,
            label=f"index_kline:{index}",
        )
        rows = []
        prev_close: Decimal | None = None
        for bar in unique_bars:
            change_pct = (
                ((bar.close - prev_close) / prev_close).quantize(Decimal("0.0001"))
                if prev_close and prev_close > 0
                else None
            )
            rows.append(
                {
                    "code": index,
                    "trade_date": bar.trade_date,
                    "open": bar.open,
                    "high": bar.high,
                    "low": bar.low,
                    "close": bar.close,
                    "change_pct": change_pct,
                    "volume": bar.volume,
                    "amount": bar.amount,
                    "source": src,
                    "ingested_at": ingested_at,
                }
            )
            prev_close = bar.close
        for chunk in _chunks(rows):
            stmt = insert(IndexKline).values(chunk)
            stmt = stmt.on_conflict_do_update(
                index_elements=[IndexKline.code, IndexKline.trade_date],
                set_={
                    "open": stmt.excluded.open,
                    "high": stmt.excluded.high,
                    "low": stmt.excluded.low,
                    "close": stmt.excluded.close,
                    "change_pct": stmt.excluded.change_pct,
                    "volume": stmt.excluded.volume,
                    "amount": stmt.excluded.amount,
                    "ingested_at": stmt.excluded.ingested_at,
                    **({"source": stmt.excluded.source} if src is not None else {}),
                },
            )
            await self._session.execute(stmt)
        return len(rows)

    async def upsert_sector_flow(
        self,
        board_code,
        points: Sequence[SectorFlowPoint],
        *,
        ingested_at: datetime,
        source: str | None = None,
    ) -> int:
        src = resolve_source(source) or "eastmoney"
        # 冲突键是 (board_code, trade_date)，board_code 对本次调用恒定 → 按 trade_date 去重。
        unique_points = _dedupe_by(
            points,
            lambda point: point.trade_date,
            label=f"sector_flow:{board_code}",
        )
        rows = [
            {
                "board_code": board_code,
                "trade_date": point.trade_date,
                "main_net": point.main_net,
                "main_pct": point.main_pct,
                "small_net": point.small_net,
                "mid_net": point.mid_net,
                "big_net": point.big_net,
                "super_net": point.super_net,
                "close": point.close,
                "change_pct": point.change_pct,
                "source": src,
                "ingested_at": ingested_at,
            }
            for point in unique_points
        ]
        if not rows:
            return 0
        for chunk in _chunks(rows):
            stmt = insert(SectorFlowDaily).values(chunk)
            stmt = stmt.on_conflict_do_update(
                index_elements=[SectorFlowDaily.board_code, SectorFlowDaily.trade_date],
                set_={
                    col: getattr(stmt.excluded, col)
                    for col in rows[0]
                    if col not in ("board_code", "trade_date")
                },
            )
            await self._session.execute(stmt)
        return len(rows)

    async def replace_sector_members(
        self,
        board_code,
        board_name: str | None,
        codes: Sequence[str],
        *,
        ingested_at: datetime,
        source: str | None = None,
    ) -> int:
        """用一个板块的最新成分替换旧成分（先删后插，同一外层事务）。

        空成分早退：`codes` 去重后为空时直接返回 0，保留旧成员（上游偶发空页不能
        把板块清空）。

        事务守卫边界：**进入函数前外层已被回滚的情况不再拒绝**。回滚后
        `session.get_transaction()` 返回 None，与「新 session 首写、DELETE 会 autobegin」
        无法区分，任何入口检查都会把正常首写误报成故障。安全性依赖**写串行**：
        调用方（`SyncSectorMembers`）在同一个共享 session 上串行写库，回滚只会发生在
        chunk 之间；入口已有事务时，DELETE 后仍校验身份没变，之后每个 chunk 写前/写后
        也校验（`_assert_transaction_unchanged`），一旦被兄弟协程换掉事务就在写之前抛错。
        """
        src = resolve_source(source)
        # 成分股主键是 (board_code, code)：normalize 后再去重（保留第一次出现的顺序）。
        normalized = [normalize_code(code) for code in codes]
        unique_codes = _dedupe_by(
            normalized, lambda code: code, label=f"sector_member:{board_code}"
        )
        if not unique_codes:
            # 空成分早退：先删后插会把旧成员清空、再写 0 行。上游偶发空页/过滤后为空
            # 时保留旧成员，等下一轮成功数据覆盖。
            return 0
        rows = [
            {
                "board_code": board_code,
                "code": code,
                "board_name": board_name,
                "weight": None,
                "source": src,
                "ingested_at": ingested_at,
            }
            for code in unique_codes
        ]
        written_rows = 0
        # 先删后插在**同一个外层事务**里：插入失败由调用方的 `session_scope` 整体回滚，
        # 不能留下「板块成员被清空」的中间态。这里刻意不用 `begin_nested()`——调用方
        # （`SyncSectorMembers`）与其它写操作共享同一个 AsyncSession，并发进出 SAVEPOINT
        # 会让 `session._transaction` 被覆盖（SQLAlchemy 不支持并发使用 session）。
        # 入口不要求已有事务（新 session 首写会自动开）；只在 DELETE / 每个 INSERT
        # chunk 之后确认事务身份没变（见 `_assert_transaction_unchanged`）。
        # 入口可能还没有事务（新 session 首写时 DELETE 会 autobegin）；有事务时记下身份，
        # DELETE 之后必须还是同一个（根事务 + savepoint），否则说明 DELETE 期间被兄弟
        # 协程回滚了。
        entry_transaction = self._transaction_token()
        await self._session.execute(
            delete(SectorMember).where(SectorMember.board_code == board_code)
        )
        transaction = self._transaction_token()
        if entry_transaction[0] is not None:
            self._assert_transaction_unchanged(entry_transaction)
        self._assert_transaction_unchanged(transaction)
        for chunk in _chunks(rows):
            # 上一 chunk 之后若已被兄弟协程回滚，这里抛在写之前，不再往新事务里插半批。
            self._assert_transaction_unchanged(transaction)
            result = await self._session.execute(insert(SectorMember).values(chunk))
            written_rows += _rowcount_or(len(chunk), result)
            self._assert_transaction_unchanged(transaction)
        if written_rows != len(rows):
            logger.warning(
                "sector_member 写入覆盖率不足：%s 上游唯一 %d 个 code，实际写入 %d 行",
                board_code,
                len(rows),
                written_rows,
            )
        self._assert_transaction_unchanged(transaction)
        await self.snapshot_sector_members(
            board_code,
            unique_codes,
            as_of=ingested_at,
            source=src or "unknown",
            expect_transaction=transaction,
        )
        return len(rows)

    def _assert_snapshot_transaction(
        self, token: tuple[object | None, object | None] | None
    ) -> None:
        """快照段与成员段共用同一组事务（根 + savepoint）；None 表示调用方未要求校验。"""
        if token is not None:
            self._assert_transaction_unchanged(token)

    async def snapshot_sector_members(
        self,
        board_code: str,
        codes: Sequence[str],
        *,
        as_of: datetime,
        source: str,
        expect_transaction: tuple[object | None, object | None] | None = None,
    ) -> None:
        """只归档真实观测日期；不从当前成分制造过去的名单。

        `expect_transaction` 由 `replace_sector_members` 传入：快照的三段写（batch
        upsert / 明细 DELETE / 明细 INSERT）必须仍在同一组事务（根 + savepoint）里。
        否则兄弟协程 rollback 后，快照的下一句 SQL 会 autobegin 新事务，跟着外层收尾
        单独提交，留下「成员没写、快照写了」的中间态。
        """
        snapshot_date = to_cn(as_of).date()
        ingested_at = now_utc()
        meta = await self._session.get(SectorMeta, board_code)
        self._assert_snapshot_transaction(expect_transaction)
        kind = meta.kind if meta else None
        expected = (
            await self._session.scalar(
                select(func.count()).select_from(SectorMeta).where(SectorMeta.kind == kind)
            )
            if kind
            else 0
        )
        self._assert_snapshot_transaction(expect_transaction)
        stmt = insert(SectorMemberSnapshotBatch).values(
            board_code=board_code,
            snapshot_date=snapshot_date,
            board_name=meta.board_name if meta else None,
            kind=kind,
            member_count=len(codes),
            expected_boards=expected,
            as_of=as_of,
            ingested_at=ingested_at,
            source=source,
        )
        await self._session.execute(
            stmt.on_conflict_do_update(
                index_elements=[
                    SectorMemberSnapshotBatch.board_code,
                    SectorMemberSnapshotBatch.snapshot_date,
                ],
                set_={
                    key: getattr(stmt.excluded, key)
                    for key in (
                        "board_name",
                        "kind",
                        "member_count",
                        "expected_boards",
                        "as_of",
                        "ingested_at",
                        "source",
                    )
                },
            )
        )
        self._assert_snapshot_transaction(expect_transaction)
        await self._session.execute(
            delete(SectorMemberSnapshot).where(
                SectorMemberSnapshot.board_code == board_code,
                SectorMemberSnapshot.snapshot_date == snapshot_date,
            )
        )
        self._assert_snapshot_transaction(expect_transaction)
        for chunk in _chunks(
            [
                {
                    "board_code": board_code,
                    "snapshot_date": snapshot_date,
                    "code": code,
                    "as_of": as_of,
                    "ingested_at": ingested_at,
                }
                for code in codes
            ]
        ):
            self._assert_snapshot_transaction(expect_transaction)
            await self._session.execute(insert(SectorMemberSnapshot).values(chunk))
            self._assert_snapshot_transaction(expect_transaction)

    async def rebuild_sector_daily_local(
        self, start: date, end: date, *, ingested_at: datetime, apply: bool = True
    ) -> dict:
        from app.marketdata.domain.sector_history import local_sector_water

        rows = (
            (
                await self._session.execute(
                    text("""
            SELECT b.board_code, b.snapshot_date, b.kind, b.board_name,
                   b.member_count, b.expected_boards, b.as_of,
                   count(k.amount)::integer AS priced_count, sum(k.amount) AS amount
            FROM sector_member_snapshot_batch b
            LEFT JOIN sector_member_snapshot m ON m.board_code=b.board_code AND m.snapshot_date=b.snapshot_date
            LEFT JOIN kline_daily k ON k.code=m.code AND k.trade_date=b.snapshot_date
            WHERE b.snapshot_date BETWEEN :start AND :end AND b.kind IN ('industry','concept')
            GROUP BY b.board_code,b.snapshot_date ORDER BY b.snapshot_date,b.board_code
        """),
                    {"start": start, "end": end},
                )
            )
            .mappings()
            .all()
        )
        values = local_sector_water([dict(row) for row in rows])
        if apply:
            await self._session.execute(
                delete(SectorDailyLocal).where(SectorDailyLocal.trade_date.between(start, end))
            )
            for chunk in _chunks([{**row, "ingested_at": ingested_at} for row in values]):
                await self._session.execute(insert(SectorDailyLocal).values(chunk))
        incomplete = sum(row["share"] is None for row in values)
        gaps = []
        if not values:
            gaps.append("区间没有已观测的历史成分，不能用当前成分倒填")
        elif incomplete:
            gaps.append(f"{incomplete} 行缺完整成分、同日日线或板块全集，占比留空")
        return {
            "rows": len(values),
            "days": len({row["trade_date"] for row in values}),
            "incomplete_rows": incomplete,
            "applied": apply,
            "source": "local_members_daily",
            "gaps": gaps,
        }

    async def sector_local_history_rows(self, board_code: str, *, days: int = 60) -> list[dict]:
        rows = (
            (
                await self._session.execute(
                    select(SectorDailyLocal)
                    .where(SectorDailyLocal.board_code == board_code)
                    .order_by(SectorDailyLocal.trade_date.desc())
                    .limit(days)
                )
            )
            .scalars()
            .all()
        )
        return [
            {
                "trade_date": row.trade_date.isoformat(),
                "share": row.share,
                "amount": row.amount,
                "source": row.source,
                "member_count": row.member_count,
                "priced_count": row.priced_count,
                "universe_complete": row.universe_complete,
                "as_of": row.as_of,
                "ingested_at": row.ingested_at,
            }
            for row in reversed(rows)
        ]

    async def list_sector_codes(self, kind: str | None = None) -> list[str]:
        stmt = select(SectorDaily.board_code)
        catalog = select(SectorMeta.board_code)
        if kind:
            stmt = stmt.where(SectorDaily.kind == kind)
            catalog = catalog.where(SectorMeta.kind == kind)
        combined = stmt.union(catalog).subquery()
        result = await self._session.execute(
            select(combined.c.board_code).order_by(combined.c.board_code)
        )
        return [row[0] for row in result.all()]

    async def list_sector_flow_latest(self) -> dict[str, date]:
        """每板块已落库的最新资金流交易日（一次查询，判断哪些板块已回填到最新）。"""
        stmt = select(
            SectorFlowDaily.board_code, func.max(SectorFlowDaily.trade_date)
        ).group_by(SectorFlowDaily.board_code)
        result = await self._session.execute(stmt)
        return {row[0]: row[1] for row in result.all()}

    # -------------------------------------------------- 池内资金流的同日读侧
    # `pool_flow` 是从**同一交易日**已落库的四张表派生的聚合表（不是从上游再拉一遍），
    # 所以这里提供同一天的三池代码 / 板块成分 / 板块主力净额 / 个股主力净额 四个只读查询。
    async def pool_codes(self, trade_date: date) -> dict[str, list[str]]:
        out: dict[str, list[str]] = {}
        for kind, model in (("zt", ZtPool), ("zb", ZbPool), ("dt", DtPool)):
            rows = await self._session.execute(
                select(model.code).where(model.trade_date == trade_date)
            )
            out[kind] = [str(code).strip() for code in rows.scalars().all() if code]
        return out

    async def sector_members_by_board(
        self, *, kind: str | None = None
    ) -> dict[str, list[str]]:
        """板块 → 成分股代码（按 board_code、code 升序，输出确定）。

        `sector_member` 同时含行业与概念板块；传 `kind`（如 `"industry"`）时
        只返回 `sector_meta.kind` 匹配的板块，避免把概念板块混进行业口径。
        """
        stmt = select(SectorMember.board_code, SectorMember.code)
        if kind is not None:
            stmt = stmt.join(
                SectorMeta, SectorMeta.board_code == SectorMember.board_code
            ).where(SectorMeta.kind == kind)
        stmt = stmt.order_by(SectorMember.board_code.asc(), SectorMember.code.asc())
        rows = await self._session.execute(stmt)
        out: dict[str, list[str]] = {}
        for board_code, code in rows.all():
            out.setdefault(str(board_code), []).append(str(code).strip())
        return out

    async def sector_flow_on(self, trade_date: date) -> dict[str, Decimal]:
        """该交易日每个板块的主力净流入（元）。"""
        rows = await self._session.execute(
            select(SectorFlowDaily.board_code, SectorFlowDaily.main_net).where(
                SectorFlowDaily.trade_date == trade_date,
                SectorFlowDaily.main_net.is_not(None),
            )
        )
        return {str(code): value for code, value in rows.all() if value is not None}

    async def stock_flow_on(self, trade_date: date) -> dict[str, Decimal]:
        """该交易日每只股票的主力净流入（元）。"""
        rows = await self._session.execute(
            select(StockFlow.code, StockFlow.main_net).where(
                StockFlow.trade_date == trade_date,
                StockFlow.main_net.is_not(None),
            )
        )
        return {str(code): value for code, value in rows.all() if value is not None}

    async def kline_codes_on(self, trade_date: date) -> list[str]:
        """该交易日有日线的**全部**代码——资金流采集与板块聚合的唯一全市场口径。

        为什么不用三池 ∪ 持仓（`sync_runner._universe`）：那只是盘中关心的子集
        （11-23 实测 199 只），板块求和需要全市场 5570 只。
        """
        rows = await self._session.execute(
            select(KlineDaily.code).where(KlineDaily.trade_date == trade_date)
        )
        return [str(code).strip() for code in rows.scalars().all() if code]

    async def latest_kline_codes(self, *, on_or_before: date) -> tuple[date | None, list[str]]:
        """`on_or_before` 之前最近一个有日线的交易日及其全部代码（盘中还没有当日日线时兜底）。"""
        day = await self._session.scalar(
            select(func.max(KlineDaily.trade_date)).where(KlineDaily.trade_date <= on_or_before)
        )
        if day is None:
            return None, []
        return day, await self.kline_codes_on(day)

    async def latest_stock_flow_date(self) -> date | None:
        """`stock_flow` 最近一个交易日（审计脚本挑默认对拍日）。"""
        return await self._session.scalar(select(func.max(StockFlow.trade_date)))

    async def stock_flow_coverage(self, *, days: int = 10) -> list[dict]:
        """最近 N 个交易日：日线只数 vs 个股资金流只数（只读，缺口自己说话）。"""
        recent = (
            select(KlineDaily.trade_date)
            .distinct()
            .order_by(KlineDaily.trade_date.desc())
            .limit(max(int(days), 1))
            .scalar_subquery()
        )
        kline = (
            select(KlineDaily.trade_date, func.count().label("rows"))
            .where(KlineDaily.trade_date.in_(recent))
            .group_by(KlineDaily.trade_date)
            .subquery()
        )
        flows = (
            select(StockFlow.trade_date, func.count().label("rows"))
            .where(StockFlow.trade_date.in_(recent))
            .group_by(StockFlow.trade_date)
            .subquery()
        )
        rows = await self._session.execute(
            select(
                kline.c.trade_date,
                kline.c.rows.label("kline_codes"),
                func.coalesce(flows.c.rows, 0).label("flow_codes"),
            )
            .outerjoin(flows, flows.c.trade_date == kline.c.trade_date)
            .order_by(kline.c.trade_date)
        )
        return [
            {
                "trade_date": row.trade_date,
                "kline_codes": int(row.kline_codes or 0),
                "flow_codes": int(row.flow_codes or 0),
            }
            for row in rows.all()
        ]

    async def sector_names_kinds(self) -> tuple[dict[str, str], dict[str, str]]:
        """板块名与类别（`sector_meta` 是板块名的唯一来源）。"""
        rows = await self._session.execute(
            select(SectorMeta.board_code, SectorMeta.board_name, SectorMeta.kind)
        )
        names: dict[str, str] = {}
        kinds: dict[str, str] = {}
        for board_code, board_name, kind in rows.all():
            code = str(board_code)
            if board_name:
                names[code] = str(board_name)
            if kind:
                kinds[code] = str(kind)
        return names, kinds

    async def upsert_sector_flow_recon(self, values: dict) -> None:
        """影子对拍留档：按 `(trade_date, kind)` 幂等 upsert（重跑同一天覆盖旧结果）。"""
        table = SectorFlowRecon
        stmt = insert(table).values(**values)
        await self._session.execute(
            stmt.on_conflict_do_update(
                index_elements=[table.trade_date, table.kind],
                set_={
                    col: getattr(stmt.excluded, col)
                    for col in values
                    if col not in ("trade_date", "kind")
                },
            )
        )

    async def sector_flow_recon_rows(
        self, *, trade_date: date | None = None, days: int = 5
    ) -> list[dict]:
        """对拍留档（默认最近 N 个交易日，按日倒序）。"""
        stmt = select(SectorFlowRecon)
        if trade_date is not None:
            stmt = stmt.where(SectorFlowRecon.trade_date == trade_date)
        else:
            recent = (
                select(SectorFlowRecon.trade_date)
                .distinct()
                .order_by(SectorFlowRecon.trade_date.desc())
                .limit(days)
            )
            stmt = stmt.where(SectorFlowRecon.trade_date.in_(recent))
        rows = await self._session.execute(
            stmt.order_by(SectorFlowRecon.trade_date.desc(), SectorFlowRecon.kind)
        )
        return [_recon_row(row) for row in rows.scalars().all()]

    async def prune_sector_flow_recon(self, *, keep_days: int = 5) -> int:
        """只留最近 N 个交易日的对拍行（这张表是留档，不是历史明细）。"""
        keep = (
            select(SectorFlowRecon.trade_date)
            .distinct()
            .order_by(SectorFlowRecon.trade_date.desc())
            .limit(max(keep_days, 1))
            .scalar_subquery()
        )
        result = await self._session.execute(
            delete(SectorFlowRecon).where(SectorFlowRecon.trade_date.not_in(keep))
        )
        return int(result.rowcount or 0)

    async def lhb_landed(self, trade_date: date) -> bool:
        """该交易日是否已**完整落库**（只读存在性 + partial 缺口收口，不拉全表）。

        调度器窗口轮询用它判断「今天已经完整落过库就停」——手动 CLI 补过、历史回补过
        的日期也算，避免 17:00–20:00 每 5 分钟重复爬东财。

        C 路线评审 F1 改口径：**有行 ≠ 完整**。判定 = 当天有 `lhb_record` 行 **且**
        没有未收口的 partial 缺口行（`market_data_gap` data_point=lhb, code=partial）。
        partial 行由 `SyncLhb` 在「三报表未全部取尽」时写入、在完整批次落库时 resolve；
        没有它，首轮只落部分页的日子会永远被跳过、缺行静默成永久缺口。
        """
        stmt = (
            select(LhbRecord.trade_date)
            .where(LhbRecord.trade_date == trade_date)
            .limit(1)
        )
        if (await self._session.execute(stmt)).first() is None:
            return False
        open_partial = (
            await self._session.execute(
                select(MarketDataGap.id)
                .where(
                    MarketDataGap.trade_date == trade_date,
                    MarketDataGap.data_point == LHB_DATA_POINT,
                    MarketDataGap.code == PARTIAL_GAP_CODE,
                    MarketDataGap.resolved_at.is_(None),
                )
                .limit(1)
            )
        ).first()
        return open_partial is None

    async def replace_lhb(
        self,
        trade_date,
        details: Sequence[LhbDetail],
        *,
        ingested_at: datetime,
        source: str | None = None,
    ) -> tuple[int, int]:
        """写入一批龙虎榜明细，返回 `(榜单行数, 席位行数)`。

        **删除口径**：`trade_date` 是本批**完整覆盖**的交易日（`SyncLhb` 用
        `get_lhb_detail(target)` 按日取数，所以只有它有这个保证），整日 DELETE 再插——
        整日删才能带走上游已下榜的旧行。明细里其余交易日是上游混入 / 重试带出的零散记录，
        本批并不覆盖它们那一天，因此只按本批出现的 `(trade_date, trade_id)` 替换：
        记录段纯 upsert（业务列相同零更新），席位段只删**本批没有的** `(side, rank)`，
        **不整日删除**。同内容重放不推进 `ingested_at`——它是 `lhb_primary_published_at`
        的发布时刻，被重放推后会让已纳入的历史日再次判 stale、白白整行重算（item 82）；
        内容真的变化才更新并前进。宁可为顺带日留下少量过期行，也不能静默删掉那些日子
        库里既有的榜单行。口径与派生层 `replace_lhb_derived` 一致，见
        `docs/collection-schedule.md`、`docs/roadmap.md` 三·六。

        **目标日守卫**：只有本批确实包含目标日的明细，才整日删目标日。批次里没有任何
        目标日明细（全顺带日 / 空批）说明输入异常（上游混源、重试或调用方传错日期）——
        整日删会把目标日清空且一行都补不回来，所以跳过整日删、记 `no_target_rows`
        warning 并保留既有行。正常生产链路不会触发：东财适配器按 `TRADE_DATE` 单日取数、
        每条明细按请求日盖章，这是对上游异常与未来调用方的契约守卫。
        """
        src = resolve_source(source)
        # 主键是 (trade_date, trade_id)：同一条多行 INSERT 里出现两个相同冲突键会撞
        # 唯一约束，整批失败。去重键必须与用例层 `dedupe_lhb_details` 一致，带上
        # `detail.trade_date`——混源/重试带出同一 TRADE_ID 的不同交易日记录时，两条
        # 都要保留，否则派生统计（吃用例层的去重结果）会比库内行数多计。
        # 同一只股票不同上榜原因仍是不同 trade_id，不能按 code 去重（金额不可跨记录相加）。
        details = _dedupe_by(
            details,
            lambda detail: (detail.trade_date, _lhb_record_key(detail)),
            label=f"lhb:{trade_date}",
        )
        # 顺带日期 = 本批明细里除目标日之外的交易日；它们只以本批出现的主键参与替换。
        stray_keys = sorted(
            {
                (detail.trade_date, _lhb_record_key(detail))
                for detail in details
                if detail.trade_date != trade_date
            }
        )
        # 顺带日每个主键在本批带了哪些 (side, rank)：席位段据此只删「本批没有的名次」。
        # 口径与写入段一致（`buy` / `sell` 各自从 1 起按列表顺序编号）。
        stray_seat_ranks: dict[tuple[date, str], list[tuple[str, int]]] = {
            key: [] for key in stray_keys
        }
        for detail in details:
            if detail.trade_date == trade_date:
                continue
            ranks = stray_seat_ranks[(detail.trade_date, _lhb_record_key(detail))]
            for side, side_seats in (
                ("buy", detail.seats_buy),
                ("sell", detail.seats_sell),
            ):
                ranks.extend((side, rank) for rank in range(1, len(side_seats) + 1))
        # 目标日守卫：只有本批确实包含目标日明细才整日删。没有目标日行的批次（全顺带日 /
        # 空批）不是「完整覆盖」，整日删会清空目标日且没有一行补回来——跳过并点名。
        # 判据与用例层 `SyncLhb` 共用 `target_day_details`，两层不能各自解释。
        transaction = self._transaction_token()
        has_target_rows = bool(target_day_details(details, trade_date))
        if has_target_rows:
            await self._session.execute(
                delete(LhbRecord).where(LhbRecord.trade_date == trade_date)
            )
            transaction = self._assert_or_adopt_transaction(transaction, label="lhb")
            await self._session.execute(
                delete(LhbSeatRow).where(LhbSeatRow.trade_date == trade_date)
            )
            transaction = self._assert_or_adopt_transaction(transaction, label="lhb")
        else:
            logger.warning(
                "lhb：本批不含目标交易日 %s 的任何明细（no_target_rows），跳过该日整日删除、"
                "保留库里既有行；请核对上游返回与调用方传入的 trade_date",
                trade_date,
            )
        # 顺带日不再「按主键整条先删后插」（item 82：同内容重放也会把 ingested_at 推到
        # 本批时刻，把已纳入的历史日再次判 stale——发布时刻语义见 `_write_lhb_rows`）。
        # 记录段改为纯 upsert（业务列相同零更新）；席位段只删**本批没有的**
        # `(side, rank)`，本批存在的席位同样走条件 upsert。本批某键一条席位都没有时，
        # 按原「先删后插」语义清空该键既有席位（上游席位报表为空 = 该记录没有席位，
        # 不是「本批没带、请保留旧值」）。
        #
        # 两层分块：外层 `_chunks` 仍按 `_CHUNK` 记录键切（与旧删除段一致，事务身份断言
        # 的粒度不变）；内层 `_chunks_lhb_stray_keys` 再按「绑定槽 + tuple 预算」细分——
        # 席位差量 DELETE 的 2 列 IN 与 4 列 NOT IN 都随席位数放大，固定 _CHUNK=1000
        # 会撞 PG 参数/解析栈上限（评审 PR #303 P1：1000×8 报参数超限、1000×10 报栈溢出）。
        # 每条 DELETE 前后都校验事务身份（与 `replace_sector_members`、`_write_lhb_rows`
        # 同款）：兄弟协程在两条语句之间回滚并 autobegin 新事务时，不校验就会把剩余删除
        # 与整批 INSERT 写进新事务，破坏写入的原子性。
        for keys_chunk in _chunks(stray_keys):
            for chunk in _chunks_lhb_stray_keys(keys_chunk, stray_seat_ranks):
                transaction = self._assert_or_adopt_transaction(transaction, label="lhb")
                batch_seat_keys = [
                    (day, trade_id, side, rank)
                    for day, trade_id in chunk
                    for side, rank in stray_seat_ranks[(day, trade_id)]
                ]
                statement = delete(LhbSeatRow).where(
                    tuple_(LhbSeatRow.trade_date, LhbSeatRow.trade_id).in_(chunk)
                )
                if batch_seat_keys:
                    statement = statement.where(
                        tuple_(
                            LhbSeatRow.trade_date,
                            LhbSeatRow.trade_id,
                            LhbSeatRow.side,
                            LhbSeatRow.rank,
                        ).not_in(batch_seat_keys)
                    )
                await self._session.execute(statement)
                transaction = self._assert_or_adopt_transaction(transaction, label="lhb")
        if stray_keys:
            counts: dict[date, int] = defaultdict(int)
            for day, _trade_id in stray_keys:
                counts[day] += 1
            logger.warning(
                "lhb：本批混入非目标交易日（%s）的明细，raw 层只按 (trade_date, trade_id) "
                "精确替换这些行（记录 upsert、席位只删本批没有的名次）、未整日删除，"
                "避免带走这些日期库里既有的榜单行；"
                "它们当日未被本批覆盖的部分可能是过期数据，要等各自交易日的完整同步才刷新",
                "、".join(f"{day}：{count} 条" for day, count in sorted(counts.items())),
            )
        if not details:
            return 0, 0
        records = [
            {
                "trade_date": detail.trade_date,
                "trade_id": _lhb_record_key(detail),
                "code": detail.code,
                "name": detail.name,
                "trade_market": detail.trade_market,
                "is_primary": detail.is_primary,
                "buy_amt": detail.buy_amt,
                "sell_amt": detail.sell_amt,
                "close_price": detail.close_price,
                "change_pct": detail.change_pct,
                "turnover_rate": detail.turnover_rate,
                "accum_amount": detail.accum_amount,
                "net_buy": detail.net_buy,
                "buy_inst": detail.buy_inst,
                "sell_inst": detail.sell_inst,
                "reason": detail.reason,
                "source": src,
                "ingested_at": ingested_at,
            }
            for detail in details
        ]
        seats = []
        for detail in details:
            for side, side_seats in (("buy", detail.seats_buy), ("sell", detail.seats_sell)):
                for rank, seat in enumerate(side_seats, start=1):
                    seats.append(
                        {
                            "trade_date": detail.trade_date,
                            "trade_id": _lhb_record_key(detail),
                            "code": detail.code,
                            "side": side,
                            "rank": rank,
                            "seat_name": seat.name,
                            "seat_code": seat.seat_code,
                            "seat_type": seat.seat_type,
                            "buy": seat.buy,
                            "sell": seat.sell,
                            "net": seat.net,
                            "total_buy_rio": seat.total_buy_rio,
                            "rise_prob_3d": seat.rise_prob_3d,
                            "source": src,
                            "ingested_at": ingested_at,
                        }
                    )
        # 事务身份已由上面的删除段钉住（每条 DELETE 前后校验），分块写继续用同一组身份：
        # 共享 session 与调用方同源，兄弟协程在 chunk 之间回滚时会把事务换掉；若不在写
        # 下一块前发现并抛错，就会往新事务里插半批（records 写了一半、seats 写进另一
        # 事务），破坏先删后插的原子性。
        # 两段写，与上面的删除范围一一对应：目标日刚被整日删空，普通 INSERT 就够（单日
        # 正常链路只走这一段，逐字段等价于基线）；顺带日不再预先删除整行，纯
        # `ON CONFLICT DO UPDATE`——业务列相同零更新（重放同内容不推进 `ingested_at`），
        # 内容变化才覆盖；并发写撞同一主键也不至于整批失败。
        await self._write_lhb_rows(
            LhbRecord,
            [row for row in records if row["trade_date"] == trade_date],
            transaction=transaction,
        )
        await self._write_lhb_rows(
            LhbRecord,
            [row for row in records if row["trade_date"] != trade_date],
            transaction=transaction,
            conflict_columns=("trade_date", "trade_id"),
        )
        # 座位主键 (trade_date, trade_id, side, rank)；上游同一席位重复返回时
        # （或 detail 重复的兜底）同样不能出现在同一条多行 INSERT 里。
        unique_seats = _dedupe_by(
            seats,
            lambda seat: (
                seat["trade_date"],
                seat["trade_id"],
                seat["side"],
                seat["rank"],
            ),
            label=f"lhb_seat:{trade_date}",
        )
        await self._write_lhb_rows(
            LhbSeatRow,
            [row for row in unique_seats if row["trade_date"] == trade_date],
            transaction=transaction,
        )
        await self._write_lhb_rows(
            LhbSeatRow,
            [row for row in unique_seats if row["trade_date"] != trade_date],
            transaction=transaction,
            conflict_columns=("trade_date", "trade_id", "side", "rank"),
        )
        return len(records), len(unique_seats)

    async def _write_lhb_rows(
        self,
        table,
        rows: list[dict],
        *,
        transaction: tuple[object | None, object | None],
        conflict_columns: tuple[str, ...] | None = None,
    ) -> None:
        """分块写 `lhb_record` / `lhb_seat`，每块前后校验事务身份（`replace_lhb` 专用）。

        `conflict_columns` 给出主键列时走 `ON CONFLICT DO UPDATE`（顺带日期：只以本批出现
        的键覆盖旧行）；为 None 时是普通 INSERT（目标日期：整日刚删过，本就不该冲突）。

        冲突更新的 `WHERE` 只在**业务列**（本批插入列中除冲突键、``ingested_at`` 与来源标记
        ``source`` 外的任一列）``IS DISTINCT FROM`` 现有值时才生效：重放同内容撞主键时整行
        （含 ``ingested_at``）保持原值，不推进发布时刻（``lhb_primary_published_at`` 取
        primary 行的 ``max(ingested_at)``，被重放推进会让已纳入过的历史日再次判 stale、
        被 20:30 补扫整行重写）；内容真的变化才更新并推进 ``ingested_at``。

        ``source`` 是来源标记、不是内容：同内容重放即使命中了另一个数据源（eastmoney vs
        备源）也不推进发布时刻——评分不读 ``source``，换源不代表数据变了，推进只会多一次
        无意义重算；此时既有行的 ``source`` 也保持首次写入值（来源变更本身不刷新行）。
        业务列真的变化时 ``source`` 仍随整行一起刷新。
        """
        for chunk in _chunks(rows):
            self._assert_transaction_unchanged(transaction, label="lhb")
            stmt = insert(table).values(chunk)
            if conflict_columns is not None:
                business_columns = [
                    col
                    for col in chunk[0]
                    if col not in conflict_columns
                    and col not in ("ingested_at", "source")
                ]
                stmt = stmt.on_conflict_do_update(
                    index_elements=list(conflict_columns),
                    set_={
                        col: getattr(stmt.excluded, col)
                        for col in chunk[0]
                        if col not in conflict_columns
                    },
                    where=or_(
                        *(
                            getattr(table, col).is_distinct_from(stmt.excluded[col])
                            for col in business_columns
                        )
                    )
                    if business_columns
                    else None,
                )
            await self._session.execute(stmt)
            self._assert_transaction_unchanged(transaction, label="lhb")

    async def upsert_zt_reasons(
        self, rows, *, ingested_at: datetime, source: str | None = None
    ) -> int:
        """涨停原因：reason 原样整串，tags 存 jsonb；按 (trade_date, code) 幂等。"""
        if not rows:
            return 0
        src = resolve_source(source)
        table = ZtReason
        # 冲突键 (trade_date, code)；上游重复返回同一只票时先归一，保留第一条。
        unique_rows = _dedupe_by(
            rows,
            lambda row: (row.trade_date, row.code),
            label="zt_reason",
        )
        values = [
            {
                "trade_date": row.trade_date,
                "code": row.code,
                "name": row.name,
                "reason": row.reason,
                "tags": list(row.tags),
                "limit_up_type": row.limit_up_type,
                "high_days": row.high_days,
                "first_seal": row.first_seal,
                "source": src or row.source,
                "ingested_at": ingested_at,
                "updated_at": ingested_at,
            }
            for row in unique_rows
        ]
        for chunk in _chunks(values):
            stmt = insert(table).values(chunk)
            stmt = stmt.on_conflict_do_update(
                index_elements=[table.trade_date, table.code],
                set_={
                    col: getattr(stmt.excluded, col)
                    for col in chunk[0]
                    if col not in ("trade_date", "code")
                },
            )
            await self._session.execute(stmt)
        return len(values)

    # ------------------------------------------------------------------ 情绪
    async def upsert_emotion(
        self, board, *, ingested_at: datetime, source: str | None = None
    ) -> int:
        """一天的盘面情绪（含连板天梯分布），按 trade_date 幂等。"""
        table = EmotionDaily
        src = resolve_source(source) or "derived"
        values = {
            "trade_date": board.trade_date,
            "zt_count": board.zt_count,
            "zb_count": board.zb_count,
            "dt_count": board.dt_count,
            "zb_rate": board.zb_rate,
            "max_board": board.max_board,
            "ladder": {str(level.days): level.count for level in board.ladder},
            "promote_rate": board.promote_rate,
            "premium_avg": board.premium_avg,
            "sentiment": board.sentiment,
            "metrics": board.metrics,
            "computed_at": ingested_at,
            "source": src,
            "ingested_at": ingested_at,
        }
        stmt = insert(table).values(values)
        stmt = stmt.on_conflict_do_update(
            index_elements=[table.trade_date],
            set_={key: getattr(stmt.excluded, key) for key in values if key != "trade_date"},
        )
        await self._session.execute(stmt)
        return 1

    async def get_emotion(self, trade_date) -> dict | None:
        row = (
            await self._session.execute(
                select(EmotionDaily).where(EmotionDaily.trade_date == trade_date)
            )
        ).scalar_one_or_none()
        if row is None:
            return None
        return {
            "trade_date": row.trade_date,
            "zt_count": row.zt_count,
            "zb_count": row.zb_count,
            "dt_count": row.dt_count,
            "zb_rate": row.zb_rate,
            "max_board": row.max_board,
            "ladder": row.ladder or {},
            "promote_rate": row.promote_rate,
            # 历史行是百分数、新行是 ratio，读路径统一成 ratio（见 normalize_premium_ratio）
            "premium_avg": normalize_premium_ratio(row.premium_avg),
            "sentiment": row.sentiment,
            "metrics": row.metrics or {},
        }

    async def list_zt_codes(self, trade_date) -> list[str]:
        result = await self._session.execute(
            select(ZtPool.code).where(ZtPool.trade_date == trade_date)
        )
        return [row[0] for row in result.all()]

    # -------------------------------------------------------------- 个股日线
    async def upsert_kline_daily(
        self,
        bars: Sequence[DailyBar],
        *,
        ingested_at: datetime,
        repair_zero: bool = False,
        source: str | None = None,
    ) -> int:
        """日线回补：默认「只补 amount 的空洞」，其余已有列一律不覆盖。

        默认 `ON CONFLICT (code, trade_date) DO UPDATE SET amount=excluded.amount
        WHERE kline_daily.amount IS NULL AND excluded.amount IS NOT NULL`：
        混源后腾讯行 `amount` 恒为 NULL，东财恢复再回补同一段时把成交额补上，
        但**不碰 OHLC/volume/change_pct/source**（OHLC 口径一致，差异只在 amount；
        东财 amount 是官方口径，补 NULL 不是 D5 说的「派生」）。重复回补幂等：
        已有 amount 的行不会被重写。

        已有行可能是更权威的整段历史（含复权派生列、别处校对过的值），
        回补只负责把空洞填上；要改已有值请走专门的数据修复，不在这里顺手覆盖。

        `repair_zero=True` 是给「当日全市场快照」用的唯一例外：只更新
        `volume=0 / amount 为 NULL 或 0 / close=0` 的已知坏占位行（历史遗留的
        「缺数据当 0」痕迹），正常行仍然一根都不碰。

        **单位守卫**（item 181）：`volume` 与 `amount/close` 量级差 20 倍以上的行直接丢弃，
        不写也不改（判据见 `domain/volume_unit.py`）。这里是所有日线写入的最后一关——
        在线用例会在 gap 里说明丢了几根，脚本直连本方法时至少留下 warning 日志。
        """
        suspect = [
            bar
            for bar in bars
            if is_volume_unit_suspect(bar.volume, bar.close, bar.amount)
        ]
        if suspect:
            sample = "、".join(f"{bar.code} {bar.trade_date.isoformat()}" for bar in suspect[:5])
            logger.warning(
                "日线单位可疑，已拒绝写入 %d 根（volume 与 amount/close 量级差 20 倍以上，疑似按手）：%s",
                len(suspect),
                sample,
            )
            bars = [bar for bar in bars if not is_volume_unit_suspect(bar.volume, bar.close, bar.amount)]
        if not bars:
            return 0
        # 冲突键 (code, trade_date)：混源/重试可能把同一天同一只票送两次，先归一，
        # 避免同一条 ON CONFLICT DO UPDATE 里重复键触发 CardinalityViolationError。
        bars = _dedupe_by(
            bars,
            lambda bar: (normalize_code(bar.code), bar.trade_date),
            label="kline_daily",
        )
        src = resolve_source(source)
        rows = [
            {
                "code": normalize_code(bar.code),
                "trade_date": bar.trade_date,
                "open": bar.open,
                "high": bar.high,
                "low": bar.low,
                "close": bar.close,
                "volume": bar.volume,
                "amount": bar.amount,
                "change_pct": bar.change_pct,
                "source": src,
                "ingested_at": ingested_at,
            }
            for bar in bars
        ]
        table = KlineDaily
        inserted = 0
        for chunk in _chunks(rows):
            stmt = insert(table).values(chunk)
            if repair_zero:
                excluded = stmt.excluded
                stmt = stmt.on_conflict_do_update(
                    index_elements=[table.code, table.trade_date],
                    set_={
                        "open": excluded.open,
                        "high": excluded.high,
                        "low": excluded.low,
                        "close": excluded.close,
                        "volume": excluded.volume,
                        "amount": excluded.amount,
                        "change_pct": excluded.change_pct,
                        "ingested_at": excluded.ingested_at,
                        **({"source": excluded.source} if src is not None else {}),
                    },
                    where=or_(
                        table.volume == 0,
                        table.amount.is_(None),
                        table.amount == 0,
                        table.close == 0,
                    ),
                )
            else:
                excluded = stmt.excluded
                stmt = stmt.on_conflict_do_update(
                    index_elements=[table.code, table.trade_date],
                    set_={"amount": excluded.amount},
                    where=and_(
                        table.amount.is_(None),
                        excluded.amount.is_not(None),
                    ),
                )
            result = await self._session.execute(stmt)
            inserted += result.rowcount or 0
        return inserted

    async def kline_presence_on(
        self, trade_date: date
    ) -> dict[str, tuple[int, Decimal | None, Decimal, str | None]]:
        """某交易日已落库的代码 → `(volume, amount, close, source)`。

        当日快照落库前用：只补「没有行」或「行是 0 值占位」的票，已有正常行不重写。
        `source` 用来区分「腾讯日线本来就不返回 amount」与「东财行缺 amount 的坏占位」
        ——前者不算坏行，不能被快照反复重写（P5.1）。
        """
        result = await self._session.execute(
            select(
                KlineDaily.code,
                KlineDaily.volume,
                KlineDaily.amount,
                KlineDaily.close,
                KlineDaily.source,
            ).where(KlineDaily.trade_date == trade_date)
        )
        return {
            code: (volume, amount, close, source)
            for code, volume, amount, close, source in result.all()
        }

    async def kline_amount_gap_dates(
        self,
        *,
        beg: date | None = None,
        end: date | None = None,
        codes: Sequence[str] | None = None,
    ) -> dict[str, list[date]]:
        """`amount` 为空但 OHLC 正常的存量行，按代码分组。

        判据是 `amount IS NULL AND volume > 0 AND close > 0`：说明行本身不是
        「缺数据当 0」的坏占位，只是当时那个源没给成交额（混源回补时先写进来的
        腾讯行是典型）。0 值占位行走当日快照的 `repair_zero` 路径，不在这里处理。

        补库脚本按代码一次拉 `[min, max]` 区间，再用 `upsert_kline_daily` 默认
        分支只补 amount——重复跑不会命中已补过的行，OHLC/source 不动。
        """
        stmt = (
            select(KlineDaily.code, KlineDaily.trade_date)
            .where(
                KlineDaily.amount.is_(None),
                KlineDaily.volume > 0,
                KlineDaily.close > 0,
            )
            .order_by(KlineDaily.code, KlineDaily.trade_date)
        )
        if beg is not None:
            stmt = stmt.where(KlineDaily.trade_date >= beg)
        if end is not None:
            stmt = stmt.where(KlineDaily.trade_date <= end)
        if codes:
            stmt = stmt.where(KlineDaily.code.in_([normalize_code(code) for code in codes]))
        gaps: dict[str, list[date]] = {}
        for code, trade_date in (await self._session.execute(stmt)).all():
            gaps.setdefault(code, []).append(trade_date)
        return gaps

    async def active_security_codes(self) -> list[str]:
        """全部在市 A 股代码（`securities.status='active'`），日线回补的默认范围。"""
        result = await self._session.execute(
            select(Security.code)
            .where(Security.status == "active")
            .order_by(Security.code)
        )
        return [row[0] for row in result.all()]

    async def kline_latest_dates(self, codes: Sequence[str]) -> dict[str, date]:
        """每个代码库里最新一根日线的日期（日线回补断点续跑用）。

        不回库的代码不出现在结果里；调用方按「最新日期 < 目标日」判定还没补齐。
        """
        wanted = [normalize_code(code) for code in codes if code]
        if not wanted:
            return {}
        latest: dict[str, date] = {}
        for chunk in _chunks([{"code": code} for code in wanted], size=1000):
            statement = (
                select(KlineDaily.code, func.max(KlineDaily.trade_date))
                .where(KlineDaily.code.in_([row["code"] for row in chunk]))
                .group_by(KlineDaily.code)
            )
            for code, last_date in (await self._session.execute(statement)).all():
                if last_date is not None:
                    latest[code] = last_date
        return latest

    async def all_listed_dates(self) -> dict[str, date | None]:
        """全部证券的上市日（`securities.listed_date`），上市位置解析器的批量入口。"""
        result = await self._session.execute(select(Security.code, Security.listed_date))
        return {code: listed_date for code, listed_date in result.all()}

    async def listed_dates(self, codes: Sequence[str]) -> dict[str, date | None]:
        """`securities.listed_date`（上市日）。

        只返回库里有行的代码，值为 `None` 表示行在但上市日没导入；没行的代码
        不出现。调用方要用「未知不等于首日」的口径处理缺失。
        """
        wanted = [normalize_code(code) for code in codes if code]
        if not wanted:
            return {}
        found: dict[str, date | None] = {}
        for start in range(0, len(wanted), _CHUNK):
            chunk = wanted[start : start + _CHUNK]
            statement = select(Security.code, Security.listed_date).where(
                Security.code.in_(chunk)
            )
            for code, listed_date in (await self._session.execute(statement)).all():
                found[code] = listed_date
        return found

    async def earliest_kline_dates(self, codes: Sequence[str]) -> dict[str, date]:
        """每个代码库里最早一根日线的日期（上市日缺失时的兜底）。

        `kline_daily` 是全历史回补口径，绝大多数股票首根日线就是上市日；
        但对采集晚几天的老股会偏晚，所以只作为兜底、并把来源写进 evidence。
        """
        wanted = [normalize_code(code) for code in codes if code]
        if not wanted:
            return {}
        earliest: dict[str, date] = {}
        for start in range(0, len(wanted), _CHUNK):
            chunk = wanted[start : start + _CHUNK]
            statement = (
                select(KlineDaily.code, func.min(KlineDaily.trade_date))
                .where(KlineDaily.code.in_(chunk))
                .group_by(KlineDaily.code)
            )
            for code, first_date in (await self._session.execute(statement)).all():
                if first_date is not None:
                    earliest[code] = first_date
        return earliest

    # -------------------------------------------------------------- 分钟线
    async def replace_kline_minute(
        self,
        code: str,
        trade_date,
        bars,
        *,
        ingested_at: datetime,
        source: str | None = None,
    ) -> int:
        code = normalize_code(code)
        src = resolve_source(source)
        await self._session.execute(
            delete(KlineMinute).where(KlineMinute.code == code, KlineMinute.trade_date == trade_date)
        )
        if not bars:
            return 0
        # 主键 (code, bar_time, klt)：code/trade_date 本轮恒定，按 (bar_time, klt) 去重；
        # 同一多行 INSERT 里重复主键会让整批撞唯一约束。
        unique_bars = _dedupe_by(
            bars,
            lambda bar: (bar.bar_time, bar.klt),
            label=f"kline_minute:{code}:{trade_date}",
        )
        rows = [
            {
                "code": code,
                "bar_time": bar.bar_time,
                "klt": bar.klt,
                "trade_date": trade_date,
                "open": bar.open,
                "high": bar.high,
                "low": bar.low,
                "close": bar.close,
                "volume": bar.volume,
                "amount": bar.amount,
                "source": src or bar.source,
                "ingested_at": ingested_at,
            }
            for bar in unique_bars
        ]
        for chunk in _chunks(rows):
            await self._session.execute(insert(KlineMinute).values(chunk))
        return len(rows)

    async def list_minute_bars(self, code: str, trade_date) -> list[dict]:
        """某只股票某个交易日的分钟线（按 `bar_time` 升序，klt 原样返回）。"""
        result = await self._session.execute(
            select(KlineMinute)
            .where(
                KlineMinute.code == normalize_code(code),
                KlineMinute.trade_date == trade_date,
            )
            .order_by(KlineMinute.bar_time)
        )
        return [
            {
                "bar_time": row.bar_time,
                "klt": row.klt,
                "open": row.open,
                "high": row.high,
                "low": row.low,
                "close": row.close,
                "volume": row.volume,
                "amount": row.amount,
                "source": row.source,
            }
            for row in result.scalars().all()
        ]

    # -------------------------------------------------------------- 资金流
    async def upsert_stock_flows(
        self, trade_date, rows, *, ingested_at: datetime, source: str | None = None
    ) -> int:
        if not rows:
            return 0
        src = resolve_source(source)
        table = StockFlow
        unique_rows = _dedupe_by(
            rows,
            lambda row: (normalize_code(row.code), trade_date),
            label="stock_flow",
        )
        values = [
            {
                "code": normalize_code(row.code),
                "trade_date": trade_date,
                "main_net": row.main_net,
                "main_pct": row.main_pct,
                "super_net": row.super_net,
                "super_pct": row.super_pct,
                "big_net": row.big_net,
                "big_pct": row.big_pct,
                "small_net": row.small_net,
                "small_pct": row.small_pct,
                "source": src,
                "ingested_at": ingested_at,
            }
            for row in unique_rows
        ]
        for chunk in _chunks(values):
            stmt = insert(table).values(chunk)
            stmt = stmt.on_conflict_do_update(
                index_elements=[table.code, table.trade_date],
                set_={
                    col: getattr(stmt.excluded, col)
                    for col in chunk[0]
                    if col not in ("code", "trade_date")
                },
            )
            await self._session.execute(stmt)
        return len(values)

    async def upsert_valuations(
        self, trade_date, rows, *, ingested_at: datetime, source: str | None = None
    ) -> int:
        """日频估值/量比/市值：同日重跑**只补 NULL**，已有值一律不覆盖。

        口径来自设计 §4.1 的文字说明（不是它示例 SQL 的 COALESCE 顺序）：
        「同日重跑只补 NULL，不用空值覆盖已有值」。因此写
        `ON CONFLICT DO UPDATE SET x = COALESCE(x, excluded.x)`——已有非空值优先，
        只有库里还是 NULL 时才用本次快照补上。这样 15:18 采到一次成功快照后，重跑
        不会把同一交易日的值漂移到另一个时点。`ingested_at` 记最后一次成功写入；
        `source` / `as_of` 跟随最近一次快照，`ps_ttm`（P1 财务回填列）不在这里碰。
        """
        if not rows:
            return 0
        src = resolve_source(source) or "eastmoney"
        table = FactValuation
        unique_rows = _dedupe_by(
            rows,
            lambda row: (normalize_code(row.code), trade_date),
            label="fact_valuation",
        )
        values = [
            {
                "code": normalize_code(row.code),
                "trade_date": trade_date,
                "pe_ttm": row.pe_ttm,
                "pb": row.pb,
                "volume_ratio": row.volume_ratio,
                "total_cap": row.total_cap,
                "float_cap": row.float_cap,
                "source": src,
                "as_of": row.as_of or ingested_at,
                "ingested_at": ingested_at,
            }
            for row in unique_rows
        ]
        for chunk in _chunks(values):
            stmt = insert(table).values(chunk)
            stmt = stmt.on_conflict_do_update(
                index_elements=[table.code, table.trade_date],
                set_={
                    col: func.coalesce(getattr(table, col), getattr(stmt.excluded, col))
                    for col in (
                        "pe_ttm",
                        "pb",
                        "volume_ratio",
                        "total_cap",
                        "float_cap",
                    )
                }
                | {
                    "source": stmt.excluded.source,
                    "as_of": stmt.excluded.as_of,
                    "ingested_at": stmt.excluded.ingested_at,
                },
            )
            await self._session.execute(stmt)
        return len(values)

    async def replace_pool_flow(
        self, trade_date, rows, *, ingested_at: datetime, source: str | None = None
    ) -> int:
        src = resolve_source(source) or "derived"
        await self._session.execute(delete(PoolFlow).where(PoolFlow.trade_date == trade_date))
        if not rows:
            return 0
        # 主键 (trade_date, kind, board_code)：trade_date 本轮恒定，按 (kind, board_code) 去重。
        unique_rows = _dedupe_by(
            rows,
            lambda row: (row.kind, row.board_code),
            label=f"pool_flow:{trade_date}",
        )
        values = [
            {
                "trade_date": trade_date,
                "kind": row.kind,
                "board_code": row.board_code,
                "main_net": row.main_net,
                "zt_main_net": row.zt_main_net,
                "share_pct": row.share_pct,
                "source": src,
                "ingested_at": ingested_at,
            }
            for row in unique_rows
        ]
        for chunk in _chunks(values):
            await self._session.execute(insert(PoolFlow).values(chunk))
        return len(values)

    # -------------------------------------------------------------- 两融交易
    async def upsert_margin_trade(
        self, row, *, ingested_at: datetime, source: str | None = None
    ) -> int:
        src = resolve_source(source)
        # 单位收口（item 155）：所有两融写入都经这里，亿元量级直接拒写。
        # 读侧只有最新一行，脏行要等历史对比/回测才暴露，所以拦在写入口最便宜。
        if not margin_amounts_look_yuan(
            row.margin_balance, row.margin_finance, row.margin_securities
        ):
            raise ValueError(
                "两融金额数量级不像「元」（疑似亿元）："
                f"{row.trade_date} balance={row.margin_balance} "
                f"finance={row.margin_finance} securities={row.margin_securities}"
            )
        table = MarginTradeDaily
        existing = table.__table__
        values = {
            "trade_date": row.trade_date,
            "margin_balance": row.margin_balance,
            "margin_finance": row.margin_finance,
            "margin_securities": row.margin_securities,
            "source": src,
            "ingested_at": ingested_at,
        }
        stmt = insert(table).values(values)
        # 窗口内逐行重写：上游某天金额返回 NULL（未披露）时**保留库内旧值**，
        # 不能把已经落好的历史金额清成 NULL（COALESCE(新值, 旧值)）。
        stmt = stmt.on_conflict_do_update(
            index_elements=[table.trade_date],
            set_={
                key: func.coalesce(getattr(stmt.excluded, key), existing.c[key])
                for key in values
                if key != "trade_date"
            },
        )
        await self._session.execute(stmt)
        return 1

    async def has_trade_data(self, data_point: str, trade_date: date) -> bool:
        """该数据点在 `trade_date` 是否已有可用的落库行。

        给 `sync_runner._record_gaps` 用：某日期被单位守卫拒收、但库里本来就有有效
        行时，不应再新记一条永远消解不了的未解决缺口。**只有登记在这里的数据点**
        才做检查；未登记的按「没有数据」保守处理（宁可多记缺口，不静默吞掉）。
        目前只有 `margin` 会产出 `rejected_dates`，所以只登记它。
        """
        if data_point == "margin":
            row = (
                await self._session.execute(
                    select(
                        MarginTradeDaily.margin_balance,
                        MarginTradeDaily.margin_finance,
                        MarginTradeDaily.margin_securities,
                    ).where(MarginTradeDaily.trade_date == trade_date)
                )
            ).first()
            if row is None:
                return False
            amounts = tuple(row)
            # 与写入口单位守卫同口径：全 NULL 占位行、0 值行、亿元量级脏行都不算
            # 「有效行」——否则这些行会永久压掉本应可见的缺口。
            return any(value is not None for value in amounts) and margin_amounts_look_yuan(
                *amounts
            )
        return False

    # -------------------------------------------------------------- 题材
    async def upsert_stock_themes(
        self, trade_date, rows, *, ingested_at: datetime, source: str | None = None
    ) -> int:
        if not rows:
            return 0
        src = resolve_source(source)
        table = StockTheme
        unique_rows = _dedupe_by(
            rows,
            lambda row: (normalize_code(row.code), trade_date),
            label="stock_theme",
        )
        values = [
            {
                "code": normalize_code(row.code),
                "trade_date": trade_date,
                "name": row.name,
                "industry": row.industry,
                "region": row.region,
                "themes": list(row.themes),
                "source": src,
                "ingested_at": ingested_at,
            }
            for row in unique_rows
        ]
        for chunk in _chunks(values):
            stmt = insert(table).values(chunk)
            stmt = stmt.on_conflict_do_update(
                index_elements=[table.code, table.trade_date],
                set_={
                    col: getattr(stmt.excluded, col)
                    for col in chunk[0]
                    if col not in ("code", "trade_date")
                },
            )
            await self._session.execute(stmt)
        return len(values)

    async def rebuild_stock_themes_from_reasons(
        self, trade_date, *, ingested_at: datetime
    ) -> int:
        """用同花顺涨停原因（`zt_reason.tags`）重建当日个股题材标签。

        东财 `stock/get`（f129 概念串）被封或单次不可用时兜底：题材榜本来只统计
        当日涨停股（见 `rebuild_theme_daily` 的口径），而涨停原因正是同一批股票
        「为什么涨停」的标签，比个股全量题材更窄也更贴题，不会引入非涨停股票的噪声。
        同一天重复跑按主键覆盖，`source` 记 `ths_reason` 以便区分来源。
        """
        result = await self._session.execute(
            text(
                """
                insert into stock_theme
                    (code, trade_date, name, industry, region, themes, source, ingested_at)
                select r.code,
                       :day,
                       nullif(r.name, ''),
                       null,
                       null,
                       r.tags,
                       'ths_reason',
                       :ingested_at
                  from zt_reason r
                 where r.trade_date = :day
                   and jsonb_typeof(r.tags) = 'array'
                   and jsonb_array_length(r.tags) > 0
                on conflict (code, trade_date) do update
                   set name = excluded.name,
                       themes = excluded.themes,
                       source = excluded.source,
                       ingested_at = excluded.ingested_at
                """
            ),
            {"day": trade_date, "ingested_at": ingested_at},
        )
        return result.rowcount or 0

    async def rebuild_theme_daily(self, trade_date, *, ingested_at: datetime) -> int:
        """按「当日涨停池 ∩ 个股题材标签」重算题材榜。

        题材归因的口径是「这条故事今天有几家涨停」，所以只能统计当日涨停的股票；
        拿三池并集（含炸板/跌停/强势股）去数会把家数放大好几倍。
        """
        await self._session.execute(
            text("delete from theme_daily where trade_date = :day"),
            {"day": trade_date},
        )
        result = await self._session.execute(
            text(
                """
                insert into theme_daily
                    (trade_date, theme, zt_count, max_board, board_sum, codes, ingested_at)
                select :day,
                       t.theme,
                       count(*) as zt_count,
                       max(coalesce(z.limit_days, 1)) as max_board,
                       sum(coalesce(z.limit_days, 1)) as board_sum,
                       jsonb_agg(
                           jsonb_build_object(
                               'code', z.code,
                               'name', z.name,
                               'board', coalesce(z.limit_days, 1)
                           )
                           order by coalesce(z.limit_days, 1) desc, z.code
                       ) as codes,
                       :ingested_at
                  from stock_theme s
                  join zt_pool z on z.code = s.code and z.trade_date = s.trade_date
                 cross join lateral jsonb_array_elements_text(s.themes) as t(theme)
                 where s.trade_date = :day
                 group by t.theme
                """
            ),
            {"day": trade_date, "ingested_at": ingested_at},
        )
        return result.rowcount or 0

    async def replace_theme_daily(
        self, trade_date, rows, *, ingested_at: datetime
    ) -> int:
        await self._session.execute(delete(ThemeDaily).where(ThemeDaily.trade_date == trade_date))
        if not rows:
            return 0
        # 主键 (trade_date, theme)：trade_date 本轮恒定，按 theme 去重（保留第一条）。
        unique_rows = _dedupe_by(
            rows,
            lambda row: row.theme,
            label=f"theme_daily:{trade_date}",
        )
        values = [
            {
                "trade_date": trade_date,
                "theme": row.theme,
                "zt_count": row.zt_count,
                "max_board": row.max_board,
                "board_sum": row.board_sum,
                "codes": list(row.codes),
                "ingested_at": ingested_at,
            }
            for row in unique_rows
        ]
        for chunk in _chunks(values):
            await self._session.execute(insert(ThemeDaily).values(chunk))
        return len(values)

    # -------------------------------------------------------------- 封单快照
    async def replace_seal_snapshot(
        self,
        trade_date,
        slot: str,
        rows,
        *,
        ingested_at: datetime,
        source: str | None = None,
    ) -> int:
        src = resolve_source(source)
        """幂等写入一槽封单快照：主键冲突即更新，本轮没采到的代码删掉。

        旧写法是「先删后插」，在并发下会炸：15:05 补跑时三个槽同时解析成 15:00，
        两个 writer 都通过了 DELETE，接着撞 `seal_snapshot` 主键（trade_date+slot+code），
        抛 `UniqueViolationError` 整轮失败（2026-11-23 15:05:54 现场）。
        upsert 先行、再按本轮代码集精确删除，重复跑同一槽结果一致，并发也不丢数据。
        """
        # 主键 (trade_date, slot, code) 中前两段恒定，按归一后的 code 去重。
        rows = _dedupe_by(
            rows,
            lambda row: normalize_code(row.code),
            label=f"seal_snapshot:{trade_date}:{slot}",
        )
        values = [
            {
                "trade_date": trade_date,
                "slot": slot,
                "code": normalize_code(row.code),
                "name": row.name,
                "price": row.price,
                "seal_amount": row.seal_amount,
                "float_cap": row.float_cap,
                "seal_ratio": row.seal_ratio,
                "break_count": row.break_count,
                "first_limit_time": row.first_limit_time,
                "board_count": row.board_count,
                "ts": row.ts,
                "late": row.late,
                "source": src or row.source,
                "ingested_at": ingested_at,
            }
            for row in rows
        ]
        if not values:
            await self._session.execute(
                delete(SealSnapshot).where(
                    SealSnapshot.trade_date == trade_date, SealSnapshot.slot == slot
                )
            )
            return 0
        for chunk in _chunks(values):
            statement = insert(SealSnapshot).values(chunk)
            statement = statement.on_conflict_do_update(
                index_elements=["trade_date", "slot", "code"],
                set_={name: getattr(statement.excluded, name) for name in _SEAL_UPDATE_COLUMNS},
            )
            await self._session.execute(statement)
        await self._session.execute(
            delete(SealSnapshot).where(
                SealSnapshot.trade_date == trade_date,
                SealSnapshot.slot == slot,
                SealSnapshot.code.not_in([value["code"] for value in values]),
            )
        )
        return len(values)

    # -------------------------------------------------------------- 盘中快照
    async def upsert_market_intraday(
        self, row, *, ingested_at: datetime
    ) -> int:
        table = MarketIntraday
        values = {
            "trade_date": row.trade_date,
            "captured_at": row.captured_at,
            "zt_count": row.zt_count,
            "zb_count": row.zb_count,
            "dt_count": row.dt_count,
            "zb_rate": row.zb_rate,
            "max_board": row.max_board,
            "payload": row.payload,
            "ingested_at": ingested_at,
        }
        stmt = insert(table).values(values)
        stmt = stmt.on_conflict_do_update(
            index_elements=[table.trade_date, table.captured_at],
            set_={
                key: getattr(stmt.excluded, key)
                for key in values
                if key not in ("trade_date", "captured_at")
            },
        )
        await self._session.execute(stmt)
        return 1

    async def delete_market_intraday_before(self, cutoff: date) -> int:
        stmt = delete(MarketIntraday).where(MarketIntraday.trade_date < cutoff)
        result = await self._session.execute(stmt)
        return int(result.rowcount or 0)

    # -------------------------------------------------------------- 指数/外盘
    async def upsert_index_meta(self, rows, *, ingested_at: datetime) -> int:
        if not rows:
            return 0
        table = IndexMeta
        # 冲突键 (code)：指数目录/上游重复返回同一 code 时先归一，保留第一条。
        unique_rows = _dedupe_by(rows, lambda row: row.code, label="index_meta")
        values = [
            {
                "code": row.code,
                "name": row.name,
                "secid": row.secid,
                "kind": row.kind,
                "ingested_at": ingested_at,
            }
            for row in unique_rows
        ]
        stmt = insert(table).values(values)
        stmt = stmt.on_conflict_do_update(
            index_elements=[table.code],
            set_={key: getattr(stmt.excluded, key) for key in values[0] if key != "code"},
        )
        await self._session.execute(stmt)
        return len(values)

    async def upsert_overseas_kline(
        self, secid: str, bars, *, ingested_at: datetime, source: str | None = None
    ) -> int:
        if not bars:
            return 0
        src = resolve_source(source)
        table = OverseasKline
        # 冲突键 (secid, us_date)：secid 恒定，按美股交易日去重（保留第一条）。
        unique_bars = _dedupe_by(
            bars,
            lambda bar: bar.trade_date,
            label=f"overseas_kline:{secid}",
        )
        values = [
            {
                "secid": secid,
                "us_date": bar.trade_date,
                "open": bar.open,
                "high": bar.high,
                "low": bar.low,
                "close": bar.close,
                "change_pct": bar.change_pct,
                "volume": bar.volume,
                "amount": bar.amount,
                "source": src,
                "ingested_at": ingested_at,
            }
            for bar in unique_bars
        ]
        for chunk in _chunks(values):
            stmt = insert(table).values(chunk)
            stmt = stmt.on_conflict_do_update(
                index_elements=[table.secid, table.us_date],
                set_={
                    col: getattr(stmt.excluded, col)
                    for col in chunk[0]
                    if col not in ("secid", "us_date")
                },
            )
            await self._session.execute(stmt)
        return len(values)

    # -------------------------------------------------------------- 龙虎榜派生
    async def replace_lhb_derived(
        self,
        trade_date,
        *,
        stock_stats,
        market_stat,
        orgs,
        ingested_at: datetime,
    ) -> tuple[int, int]:
        entry_transaction = self._transaction_token()
        await self._session.execute(
            delete(LhbStockStat).where(LhbStockStat.trade_date == trade_date)
        )
        await self._session.execute(delete(LhbOrg).where(LhbOrg.trade_date == trade_date))
        await self._session.execute(
            delete(LhbMarketStat).where(LhbMarketStat.trade_date == trade_date)
        )
        # 分块写与 `replace_sector_members` 同款事务身份断言（见 `replace_lhb` 注释）。
        transaction = self._transaction_token()
        if entry_transaction[0] is not None:
            self._assert_transaction_unchanged(entry_transaction, label="lhb_derived")
        self._assert_transaction_unchanged(transaction, label="lhb_derived")
        # 先删后插同样不能带重复主键：stock 按 (trade_date, code)，org 按
        # (trade_date, code, explanation)，trade_date 本轮恒定。
        stock_stats = _dedupe_by(
            stock_stats,
            lambda row: normalize_code(row.code),
            label=f"lhb_stock_stat:{trade_date}",
        )
        orgs = _dedupe_by(
            orgs,
            lambda row: (normalize_code(row.code), row.explanation),
            label=f"lhb_org:{trade_date}",
        )
        stock_rows = [
            {
                "trade_date": trade_date,
                "code": normalize_code(row.code),
                "primary_trade_id": row.primary_trade_id,
                "inst_net_amt": row.inst_net_amt,
                "seat_inst_net_amt": row.seat_inst_net_amt,
                "north_net_amt": row.north_net_amt,
                "active_net_amt": row.active_net_amt,
                "normal_net_amt": row.normal_net_amt,
                "top_buy_seat": row.top_buy_seat,
                "concentration": row.concentration,
                "ingested_at": ingested_at,
            }
            for row in stock_stats
        ]
        org_rows = [
            {
                "trade_date": trade_date,
                "code": normalize_code(row.code),
                "explanation": row.explanation,
                "buy_amt": row.buy_amt,
                "sell_amt": row.sell_amt,
                "net_amt": row.net_amt,
                "ratio": row.ratio,
                "buy_times": row.buy_times,
                "sell_times": row.sell_times,
                "is_primary": row.is_primary,
                "ingested_at": ingested_at,
            }
            for row in orgs
        ]
        if stock_rows:
            for chunk in _chunks(stock_rows):
                self._assert_transaction_unchanged(transaction, label="lhb_derived")
                await self._session.execute(insert(LhbStockStat).values(chunk))
                self._assert_transaction_unchanged(transaction, label="lhb_derived")
        if org_rows:
            for chunk in _chunks(org_rows):
                self._assert_transaction_unchanged(transaction, label="lhb_derived")
                await self._session.execute(insert(LhbOrg).values(chunk))
                self._assert_transaction_unchanged(transaction, label="lhb_derived")
        if market_stat is not None:
            self._assert_transaction_unchanged(transaction, label="lhb_derived")
            await self._session.execute(
                insert(LhbMarketStat).values(
                    trade_date=trade_date,
                    lhb_count=market_stat.lhb_count,
                    record_count=market_stat.record_count,
                    net_amt=market_stat.net_amt,
                    inst_net_amt=market_stat.inst_net_amt,
                    active_net_amt=market_stat.active_net_amt,
                    capital_score=market_stat.capital_score,
                    capital_state=market_stat.capital_state,
                    top_net=market_stat.top_net,
                    metrics=market_stat.metrics,
                    ingested_at=ingested_at,
                )
            )
            self._assert_transaction_unchanged(transaction, label="lhb_derived")
        return len(stock_rows), len(org_rows)

    async def upsert_seat_stats(self, rows, *, ingested_at: datetime) -> int:
        if not rows:
            return 0
        table = LhbSeatStats
        unique_rows = _dedupe_by(
            rows,
            lambda row: (row.seat_code, row.as_of_date),
            label="lhb_seat_stats",
        )
        values = [
            {
                "seat_code": row.seat_code,
                "as_of_date": row.as_of_date,
                "seat_name": row.seat_name,
                "window_days": row.window_days,
                "n_buy": row.n_buy,
                "n_sell": row.n_sell,
                "net_sum": row.net_sum,
                "ret1_mean": row.ret1_mean,
                "ret3_mean": row.ret3_mean,
                "win1": row.win1,
                "lianban_hit": row.lianban_hit,
                "inst_cooccur": row.inst_cooccur,
                "hhi": row.hhi,
                "score": row.score,
                "grade": row.grade,
                "tags": list(row.tags),
                "ingested_at": ingested_at,
            }
            for row in unique_rows
        ]
        for chunk in _chunks(values):
            stmt = insert(table).values(chunk)
            stmt = stmt.on_conflict_do_update(
                index_elements=[table.seat_code, table.as_of_date],
                set_={
                    col: getattr(stmt.excluded, col)
                    for col in chunk[0]
                    if col not in ("seat_code", "as_of_date")
                },
            )
            await self._session.execute(stmt)
        return len(values)

    # ---- 盘面读接口（历史/资金面/题材/外盘），全部只读 ----

    async def list_emotion(self, *, days: int = 30) -> list[dict]:
        stmt = select(EmotionDaily).order_by(EmotionDaily.trade_date.desc()).limit(days)
        rows = (await self._session.execute(stmt)).scalars().all()
        out = []
        for row in reversed(rows):
            out.append(
                {
                    "trade_date": row.trade_date.isoformat(),
                    "zt_count": row.zt_count,
                    "zb_count": row.zb_count,
                    "dt_count": row.dt_count,
                    "zb_rate": row.zb_rate,
                    "max_board": row.max_board,
                    "promote_rate": row.promote_rate,
                    "premium_avg": normalize_premium_ratio(row.premium_avg),
                    "sentiment": row.sentiment,
                    "metrics": row.metrics,
                }
            )
        return out

    async def list_limit_up_dates(self, *, limit: int = 90) -> list[str]:
        """同时有 emotion_daily 与涨停池的交易日（升序），供涨停页日期选择器。

        两边都有的日期才算「有完整数据」：天梯要 zt_pool 的连板数，情绪条要
        emotion_daily 的 zt_count/zb_rate，缺一边选出来就是半个空页。取最近 limit 个再翻回升序。
        """
        stmt = (
            select(EmotionDaily.trade_date)
            .where(exists().where(ZtPool.trade_date == EmotionDaily.trade_date))
            .order_by(EmotionDaily.trade_date.desc())
            .limit(limit)
        )
        rows = (await self._session.execute(stmt)).scalars().all()
        return [row.isoformat() for row in reversed(rows)]

    async def count_limit_up_dates(self) -> int:
        """同时有 emotion_daily 与涨停池的交易日总数（日期选择器的分母）。"""
        stmt = (
            select(func.count())
            .select_from(EmotionDaily)
            .where(exists().where(ZtPool.trade_date == EmotionDaily.trade_date))
        )
        return int(await self._session.scalar(stmt) or 0)

    async def latest_margin(self) -> dict | None:
        stmt = select(MarginTradeDaily).order_by(MarginTradeDaily.trade_date.desc()).limit(1)
        row = (await self._session.execute(stmt)).scalars().first()
        if row is None:
            return None
        return {
            "trade_date": row.trade_date.isoformat(),
            "margin_balance": row.margin_balance,
            "margin_finance": row.margin_finance,
            "margin_securities": row.margin_securities,
            "ingested_at": row.ingested_at,
        }

    async def list_theme_daily(self, *, trade_date=None, limit: int = 12) -> list[dict]:
        stmt = select(ThemeDaily).order_by(ThemeDaily.trade_date.desc(), ThemeDaily.zt_count.desc())
        if trade_date is not None:
            stmt = stmt.where(ThemeDaily.trade_date == trade_date)
        rows = (await self._session.execute(stmt.limit(limit))).scalars().all()
        return [
            {
                "trade_date": row.trade_date.isoformat(),
                "theme": row.theme,
                "zt_count": row.zt_count,
                "max_board": row.max_board,
                "board_sum": row.board_sum,
                "codes": row.codes,
            }
            for row in rows
        ]

    async def overseas_ingested_at(self) -> dict[str, datetime]:
        """每个外盘标的最近一次入库时刻（判「这一根收盘后是否已经采过」）。

        用 `ingested_at` 而不是 `us_date`：各市场的 `us_date` 语义不同（美股是当地
        交易日、港股是北京日），拿它跟收盘时刻比会错位；入库时刻是物理时间，只跟
        「上游这根线什么时候定格」有关。
        """
        stmt = select(
            OverseasKline.secid, func.max(OverseasKline.ingested_at)
        ).group_by(OverseasKline.secid)
        rows = (await self._session.execute(stmt)).all()
        return {secid: moment for secid, moment in rows if moment is not None}

    async def recent_overseas(self, *, days: int = 2) -> list[dict]:
        stmt = select(OverseasKline).order_by(OverseasKline.us_date.desc()).limit(days * 12)
        rows = (await self._session.execute(stmt)).scalars().all()
        return [
            {
                "secid": row.secid,
                "us_date": row.us_date.isoformat() if row.us_date else None,
                "close": row.close,
                "change_pct": row.change_pct,
            }
            for row in rows
        ]

    async def latest_lhb_market(self, *, days: int = 5) -> list[dict]:
        stmt = select(LhbMarketStat).order_by(LhbMarketStat.trade_date.desc()).limit(days)
        rows = (await self._session.execute(stmt)).scalars().all()
        return [
            {
                "trade_date": row.trade_date.isoformat(),
                "lhb_count": row.lhb_count,
                "net_amt": row.net_amt,
                "inst_net_amt": row.inst_net_amt,
                "active_net_amt": row.active_net_amt,
                "capital_score": row.capital_score,
                "capital_state": row.capital_state,
                "top_net": row.top_net,
            }
            for row in rows
        ]

    async def recent_lhb_dates(self, *, limit: int | None = None) -> list[dict]:
        """有龙虎榜的交易日（按日期倒序）；`limit=None` 取全量（1239 个，供调用方自己分页）。"""
        stmt = select(LhbMarketStat).order_by(LhbMarketStat.trade_date.desc())
        if limit is not None:
            stmt = stmt.limit(limit)
        rows = (await self._session.execute(stmt)).scalars().all()
        return [
            {
                "trade_date": row.trade_date.isoformat(),
                "net_amt": str(row.net_amt) if row.net_amt is not None else None,
                "inst_net_amt": str(row.inst_net_amt) if row.inst_net_amt is not None else None,
                "lhb_count": row.lhb_count,
                "capital_state": row.capital_state,
            }
            for row in rows
        ]

    async def latest_seat_stats(self, *, limit: int | None = None) -> list[dict]:
        """最新一版席位画像（窗口内买卖次数、次日收益、评分等级）；`limit=None` 取全量。"""
        latest = (
            await self._session.execute(
                select(LhbSeatStats.as_of_date).order_by(LhbSeatStats.as_of_date.desc()).limit(1)
            )
        ).scalar()
        if latest is None:
            return []
        stmt = (
            select(LhbSeatStats)
            .where(LhbSeatStats.as_of_date == latest)
            .order_by(LhbSeatStats.score.desc().nullslast())
        )
        if limit is not None:
            stmt = stmt.limit(limit)
        rows = (await self._session.execute(stmt)).scalars().all()
        return [
            {
                "seat_code": row.seat_code,
                "seat_name": row.seat_name,
                "as_of_date": row.as_of_date.isoformat(),
                "window_days": row.window_days,
                "n_buy": row.n_buy,
                "n_sell": row.n_sell,
                "net_sum": str(row.net_sum) if row.net_sum is not None else None,
                "ret1_mean": str(row.ret1_mean) if row.ret1_mean is not None else None,
                "ret3_mean": str(row.ret3_mean) if row.ret3_mean is not None else None,
                "win1": str(row.win1) if row.win1 is not None else None,
                "lianban_hit": str(row.lianban_hit) if row.lianban_hit is not None else None,
                "score": str(row.score) if row.score is not None else None,
                "grade": row.grade,
                "tags": row.tags or [],
            }
            for row in rows
        ]

    async def active_seat_codes(self) -> set[str]:
        """活跃席位 = 最新席位画像里评级 S/A/B 的营业部。"""
        latest = (
            await self._session.execute(
                select(LhbSeatStats.as_of_date).order_by(LhbSeatStats.as_of_date.desc()).limit(1)
            )
        ).scalar()
        if latest is None:
            return set()
        rows = (
            await self._session.execute(
                select(LhbSeatStats.seat_code).where(
                    LhbSeatStats.as_of_date == latest,
                    LhbSeatStats.grade.in_(ACTIVE_SEAT_GRADES),
                )
            )
        ).scalars().all()
        return set(rows)

    async def seat_grade_tags(
        self, seat_codes: Sequence[str], *, chunk_size: int = 1000
    ) -> dict[str, dict]:
        """席位代码 → 最新一版画像的 `grade`/`tags`（未知席位不出现在返回里）。

        单日席位约 938 个，按 `chunk_size` 分块 `IN`，一次请求只发
        `ceil(n/chunk_size)` 条 SELECT，不做逐席位查询（item 350 / 方案 S4）。
        """
        codes = sorted({code for code in seat_codes if code})
        if not codes:
            return {}
        latest = select(func.max(LhbSeatStats.as_of_date)).scalar_subquery()
        result: dict[str, dict] = {}
        for start in range(0, len(codes), chunk_size):
            chunk = codes[start : start + chunk_size]
            rows = (
                await self._session.execute(
                    select(LhbSeatStats.seat_code, LhbSeatStats.grade, LhbSeatStats.tags).where(
                        LhbSeatStats.as_of_date == latest,
                        LhbSeatStats.seat_code.in_(chunk),
                    )
                )
            ).all()
            for seat_code, grade, tags in rows:
                result[seat_code] = {"grade": grade, "tags": list(tags or [])}
        return result

    async def seat_alias_map(self, seat_codes: Sequence[str]) -> dict[str, str]:
        """席位代码 → 展示别名（游资名号）。"""
        codes = [code for code in seat_codes if code]
        if not codes:
            return {}
        rows = (
            await self._session.execute(
                select(LhbSeatAlias.seat_code, LhbSeatAlias.alias).where(
                    LhbSeatAlias.seat_code.in_(codes)
                )
            )
        ).all()
        return {row[0]: row[1] for row in rows}

    async def alias_profiles(
        self, *, limit: int | None = None, alias_type: str | None = None
    ) -> list[dict]:
        """资金画像：按评分、活跃度排序的别名画像；`limit=None` 取全量（93 条）。"""
        stmt = select(LhbAliasProfile).order_by(
            LhbAliasProfile.score.desc().nullslast(),
            LhbAliasProfile.activity_rank.asc().nullslast(),
        )
        if alias_type:
            stmt = stmt.where(LhbAliasProfile.alias_type == alias_type)
        if limit is not None:
            stmt = stmt.limit(limit)
        rows = (await self._session.execute(stmt)).scalars().all()
        return [
            {
                "alias": row.alias,
                "alias_type": row.alias_type,
                "style": row.style,
                "description": row.description,
                "seat_count": row.seat_count,
                "window_days": row.window_days,
                "n_buy": row.n_buy,
                "n_sell": row.n_sell,
                "n_days": row.n_days,
                "n_codes": row.n_codes,
                "buy_sum": str(row.buy_sum) if row.buy_sum is not None else None,
                "sell_sum": str(row.sell_sum) if row.sell_sum is not None else None,
                "net_sum": str(row.net_sum) if row.net_sum is not None else None,
                "ret1_mean": str(row.ret1_mean) if row.ret1_mean is not None else None,
                "ret3_mean": str(row.ret3_mean) if row.ret3_mean is not None else None,
                "win1": str(row.win1) if row.win1 is not None else None,
                "lianban_hit": str(row.lianban_hit) if row.lianban_hit is not None else None,
                "activity_rank": row.activity_rank,
                "score": str(row.score) if row.score is not None else None,
                "grade": row.grade,
                "tags": row.tags or [],
                "top_seats": row.top_seats or [],
                "top_codes": row.top_codes or [],
                # last_active 是 Date（不是 timestamptz），按日期序列化；走 to_beijing_iso
                # 会在真库上抛 AttributeError: 'datetime.date' object has no attribute 'tzinfo'，
                # 让 /lhb/profiles 直接 500（item 146 拉全 93 行时才暴露）。
                "last_active": row.last_active.isoformat() if row.last_active else None,
            }
            for row in rows
        ]

    async def latest_lhb_trade_date(self) -> date | None:
        """本地龙虎榜席位数据的最新交易日（没有数据返回 None）。"""
        return (
            await self._session.execute(select(func.max(LhbSeatRow.trade_date)))
        ).scalar()

    async def lhb_seat_events(
        self, *, as_of: date, window_days: int = 90
    ) -> list[LhbSeatEvent]:
        """窗口内全部席位出现记录（含 inst/north，供聚合时判断机构同榜）。"""
        start = as_of - timedelta(days=window_days)
        rows = (
            await self._session.execute(
                select(
                    LhbSeatRow.trade_date,
                    LhbSeatRow.code,
                    LhbSeatRow.seat_code,
                    LhbSeatRow.seat_name,
                    LhbSeatRow.side,
                    LhbSeatRow.buy,
                    LhbSeatRow.sell,
                    LhbSeatRow.net,
                    LhbSeatRow.seat_type,
                )
                .where(
                    LhbSeatRow.trade_date >= start,
                    LhbSeatRow.trade_date <= as_of,
                    LhbSeatRow.seat_code.is_not(None),
                    LhbSeatRow.seat_code != "",
                )
                .order_by(LhbSeatRow.trade_date, LhbSeatRow.code)
            )
        ).all()
        # 席位画像链路的读侧归一（C 片第 2 轮 G-2）：`lhb_seat.code` 是 raw 列，下游
        # `lhb_stats` 的 cells 键与 `kline_closes` 的 bars 键都按 `normalize_code` 建
        # （:1749/:1755 与 lhb_stats 侧），混写日（sh600000 / 600000）裸 code 会让同一
        # 票拆双 cell、n_buy/n_sell 重复计、ret1/ret3 与连板静默缺。脏码保持原样交给
        # 下游既有防御，不在这里抛。
        out: list[LhbSeatEvent] = []
        for row in rows:
            try:
                code = normalize_code(str(row[1]))
            except InvalidArgument:
                code = str(row[1])
            out.append(
                LhbSeatEvent(
                    trade_date=row[0],
                    code=code,
                    seat_code=row[2],
                    seat_name=row[3] or "",
                    side=row[4],
                    buy=row[5],
                    sell=row[6],
                    net=row[7],
                    seat_type=row[8],
                )
            )
        return out

    async def kline_closes(
        self, *, codes: Sequence[str], start: date, end: date
    ) -> dict[str, list[tuple[date, Decimal | None, Decimal | None]]]:
        """按代码取日线收盘（`close` 与 `adj_close`），用于算席位后续收益。"""
        result: dict[str, list[tuple[date, Decimal | None, Decimal | None]]] = defaultdict(list)
        for chunk in _chunks(sorted({code for code in codes if code})):
            rows = (
                await self._session.execute(
                    select(
                        KlineDaily.code,
                        KlineDaily.trade_date,
                        KlineDaily.close,
                        KlineDaily.adj_close,
                    )
                    .where(
                        KlineDaily.code.in_(chunk),
                        KlineDaily.trade_date >= start,
                        KlineDaily.trade_date <= end,
                    )
                    .order_by(KlineDaily.code, KlineDaily.trade_date)
                )
            ).all()
            for code, trade_date, close, adj_close in rows:
                result[code].append((trade_date, close, adj_close))
        return dict(result)

    async def pool_counts_by_date(
        self, kinds: Sequence[str], dates: Sequence[date]
    ) -> dict[date, dict[str, int]]:
        """指定日期各池库内行数（只读；补数盘点空档用，避免覆盖已有行）。"""
        wanted = list(dict.fromkeys(dates))
        if not wanted:
            return {}
        counts: dict[date, dict[str, int]] = {day: {} for day in wanted}
        for kind in kinds:
            raw_table = _POOL_TABLES.get(kind)
            if raw_table is None:
                raise InvalidArgument(f"未知池类型：{kind}")
            table = cast(Any, raw_table)
            rows = (
                await self._session.execute(
                    select(table.trade_date, func.count())
                    .where(table.trade_date.in_(wanted))
                    .group_by(table.trade_date)
                )
            ).all()
            for day, count in rows:
                counts.setdefault(day, {})[kind] = int(count)
        return counts

    async def kline_board_bars(
        self, codes: Sequence[str], start: date, end: date
    ) -> dict[str, list[tuple[date, Decimal, Decimal | None]]]:
        """按代码取日线最小字段（收盘价 + 涨跌幅），供连板数自证。"""
        wanted = sorted({normalize_code(code) for code in codes if code})
        result: dict[str, list[tuple[date, Decimal, Decimal | None]]] = defaultdict(list)
        for chunk in _chunks(wanted):
            rows = (
                await self._session.execute(
                    select(
                        KlineDaily.code,
                        KlineDaily.trade_date,
                        KlineDaily.close,
                        KlineDaily.change_pct,
                    )
                    .where(
                        KlineDaily.code.in_(chunk),
                        KlineDaily.trade_date >= start,
                        KlineDaily.trade_date <= end,
                    )
                    .order_by(KlineDaily.code, KlineDaily.trade_date)
                )
            ).all()
            for code, trade_date, close, change_pct in rows:
                result[code].append((trade_date, close, change_pct))
        return dict(result)

    async def market_dates_between(self, start: date, end: date) -> list[date]:
        """区间内库内有日线的交易日序列（连板跳过停牌日标注用）。"""
        rows = (
            await self._session.execute(
                select(KlineDaily.trade_date)
                .distinct()
                .where(
                    KlineDaily.trade_date >= start,
                    KlineDaily.trade_date <= end,
                )
                .order_by(KlineDaily.trade_date)
            )
        ).scalars().all()
        return list(rows)

    async def lhb_alias_members(self, *, as_of: date) -> list[dict]:
        """别名 → 成员席位（两张人工表并集，按 valid_from/valid_to 过滤）。"""
        members: list[dict] = []
        rows = (
            await self._session.execute(
                select(LhbSeatAlias.alias, LhbSeatAlias.seat_code, LhbSeatAlias.style).where(
                    or_(
                        LhbSeatAlias.valid_to.is_(None),
                        LhbSeatAlias.valid_to >= as_of,
                    )
                )
            )
        ).all()
        members.extend(
            {"alias": alias, "seat_code": seat_code, "style": style}
            for alias, seat_code, style in rows
            if seat_code
        )
        rows = (
            await self._session.execute(
                select(LhbAliasSeat.alias, LhbAliasSeat.seat_code)
            )
        ).all()
        members.extend(
            {"alias": alias, "seat_code": seat_code, "style": None}
            for alias, seat_code in rows
            if seat_code
        )
        return members

    async def lhb_alias_profile_seeds(self) -> dict[str, dict]:
        """已有别名画像（只读 alias_type/style/tags），刷新时不新增别名。"""
        rows = (
            await self._session.execute(
                select(
                    LhbAliasProfile.alias,
                    LhbAliasProfile.alias_type,
                    LhbAliasProfile.style,
                    LhbAliasProfile.tags,
                )
            )
        ).all()
        return {
            alias: {"alias_type": alias_type, "style": style, "tags": list(tags or [])}
            for alias, alias_type, style, tags in rows
        }

    async def upsert_alias_profiles(
        self, rows: Sequence[LhbAliasProfileRow], *, ingested_at: datetime
    ) -> int:
        """只刷新已存在别名画像的 `tags`，不插入、不改其它统计列。

        别名是人工维护的知识资产：`n_buy`/`net_sum` 等列由人工画像流水线维护，
        每日 job 只根据别名成员近 90 天的行为补/改行为标签，避免覆盖历史统计。
        """
        if not rows:
            return 0
        table = LhbAliasProfile.__table__
        stmt = (
            update(table)
            .where(table.c.alias == bindparam("b_alias"))
            .values(
                tags=bindparam("b_tags"),
                updated_at=bindparam("b_updated_at"),
            )
            .execution_options(synchronize_session=False)
        )
        params = [
            {
                "b_alias": row.alias,
                "b_tags": list(row.tags),
                "b_updated_at": ingested_at,
            }
            for row in rows
        ]
        await self._session.execute(stmt, params)
        return len(rows)

    async def seal_slots(
        self, codes: Sequence[str], *, trade_date: date
    ) -> dict[str, list[dict]]:
        """批量取当日封单快照时点（watch 封单比骤降事件用；一次查询，不逐票 N+1）。

        返回 `{code: [{slot, ts, seal_ratio}]}`（按 ts、slot 升序）；没进过涨停池 /
        当日还没采到拍的代码不出现在返回里（缺数据不当 0）。
        """
        wanted = list(dict.fromkeys(str(code).strip() for code in codes if str(code).strip()))
        if not wanted:
            return {}
        rows = (
            await self._session.execute(
                select(
                    SealSnapshot.code,
                    SealSnapshot.slot,
                    SealSnapshot.ts,
                    SealSnapshot.seal_ratio,
                )
                .where(
                    SealSnapshot.trade_date == trade_date,
                    SealSnapshot.code.in_(wanted),
                )
                .order_by(SealSnapshot.code, SealSnapshot.ts, SealSnapshot.slot)
            )
        ).all()
        out: dict[str, list[dict]] = {}
        for code, slot, ts, seal_ratio in rows:
            out.setdefault(code, []).append(
                {"slot": slot, "ts": ts, "seal_ratio": seal_ratio}
            )
        return out

    async def seal_day(self, *, trade_date=None) -> dict:
        """封单快照：按时点聚合（家数/封单总额/平均封单比），并给最新时点前 5 名。"""
        day = trade_date
        if day is None:
            day = (
                await self._session.execute(
                    select(SealSnapshot.trade_date)
                    .order_by(SealSnapshot.trade_date.desc())
                    .limit(1)
                )
            ).scalar()
        if day is None:
            return {"trade_date": None, "slots": [], "top": []}
        rows = (
            await self._session.execute(
                select(SealSnapshot)
                .where(SealSnapshot.trade_date == day)
                .order_by(SealSnapshot.slot)
            )
        ).scalars().all()
        slots: dict[str, dict] = {}
        for row in rows:
            slot = slots.setdefault(
                row.slot,
                {"slot": row.slot, "count": 0, "seal_amount": 0.0, "seal_ratio_sum": 0.0, "late": 0},
            )
            slot["count"] += 1
            slot["seal_amount"] += float(row.seal_amount or 0)
            slot["seal_ratio_sum"] += float(row.seal_ratio or 0)
            slot["late"] += 1 if row.late else 0
        slot_list = []
        for slot in slots.values():
            count = slot["count"] or 1
            slot_list.append(
                {
                    "slot": slot["slot"],
                    "count": slot["count"],
                    "seal_amount": round(slot["seal_amount"], 2),
                    "avg_seal_ratio": round(slot["seal_ratio_sum"] / count, 4),
                    "late": slot["late"],
                }
            )
        latest = max(slots) if slots else None
        top = sorted(
            (row for row in rows if row.slot == latest),
            key=lambda row: float(row.seal_amount or 0),
            reverse=True,
        )[:5]
        return {
            "trade_date": day.isoformat(),
            "slots": slot_list,
            "top": [
                {
                    "code": row.code,
                    "name": row.name,
                    "seal_amount": row.seal_amount,
                    "seal_ratio": row.seal_ratio,
                    "board_count": row.board_count,
                }
                for row in top
            ],
        }

    # ---------------------------------------------------------------- 板块全景（只读）
    async def sector_meta_row(self, board_code: str) -> dict | None:
        """板块分类：给「kind 校验 + 板块名」用，本地没有该板块返回 None。"""
        row = (
            await self._session.execute(
                select(SectorMeta.board_code, SectorMeta.board_name, SectorMeta.kind).where(
                    SectorMeta.board_code == board_code
                )
            )
        ).first()
        if row is None:
            return None
        return {"board_code": row[0], "board_name": row[1], "kind": row[2]}

    async def seal_series(self, code: str, *, trade_date=None, days: int = 5) -> dict:
        """单票封单时序：最近 N 个**有记录**的交易日 × 各时点（打板细节）。

        只有 10:00/11:00/13:30/14:30/15:00 五个时点采过、且当日进过涨停池的票才有行；
        没记录就是没打过板，返回空列表让调用方报 gap，**不补 0 也不猜**。
        """
        dates_stmt = select(SealSnapshot.trade_date).where(SealSnapshot.code == code)
        if trade_date is not None:
            dates = [trade_date] if await self._session.scalar(
                dates_stmt.where(SealSnapshot.trade_date == trade_date).limit(1)
            ) else []
        else:
            found = (
                (
                    await self._session.execute(
                        dates_stmt.distinct()
                        .order_by(SealSnapshot.trade_date.desc())
                        .limit(days)
                    )
                )
                .scalars()
                .all()
            )
            dates = sorted(found)
        if not dates:
            return {
                "code": code,
                "name": None,
                "dates": [],
                "slots": [],
                "daily": [],
                "latest_ts": None,
            }
        rows = (
            (
                await self._session.execute(
                    select(SealSnapshot)
                    .where(
                        SealSnapshot.code == code,
                        SealSnapshot.trade_date.in_(dates),
                    )
                    .order_by(SealSnapshot.trade_date, SealSnapshot.slot)
                )
            )
            .scalars()
            .all()
        )
        slots = [
            {
                "trade_date": row.trade_date.isoformat(),
                "slot": row.slot,
                "ts": row.ts,
                "price": _num(row.price),
                "seal_amount": _num(row.seal_amount),
                "seal_ratio": _num(row.seal_ratio),
                "break_count": row.break_count,
                "board_count": row.board_count,
                "first_limit_time": row.first_limit_time,
                "late": bool(row.late),
            }
            for row in rows
        ]
        daily: list[dict] = []
        for day in dates:
            points = [slot for slot in slots if slot["trade_date"] == day.isoformat()]
            if not points:
                continue
            last = points[-1]
            daily.append(
                {
                    "trade_date": last["trade_date"],
                    "point_count": len(points),
                    "last_slot": last["slot"],
                    "seal_amount": last["seal_amount"],
                    "seal_ratio": last["seal_ratio"],
                    "board_count": last["board_count"],
                    "break_count": last["break_count"],
                    "first_limit_time": last["first_limit_time"],
                    "price": last["price"],
                }
            )
        return {
            "code": code,
            "name": rows[0].name if rows else None,
            "dates": [day.isoformat() for day in dates],
            "slots": slots,
            "daily": daily,
            "latest_ts": max((row.ts for row in rows if row.ts), default=None),
        }

    async def sector_board_rows(self, *, kind: str = "industry", days: int = 6) -> dict:
        """板块榜：同一行只能用一个交易日的数据（水位 + 资金流必须同日）。

        水位 `sector_daily`（成交额占比，来自当日 clist 快照）与资金流 `sector_flow_daily`
        （东财按日沉淀的 daykline）最新日可能不同。此前用「水位最新日 + 资金流最新日」拼一行，
        会把 11-20 的涨跌幅/主力净额标成 11-23（混日假数据，见 docs/data-audit-2026-11-23.md S3）。
        规则：取两张表**都有数据的最新共同交易日**——宁可整行旧一天，也不新旧混拼；
        找不到共同交易日就返回空 + `gap`，让前端显式提示，而不是拼一行出来。

        `crowd` / `rank_pct` 自 item 486 起已落 `sector_daily`：历史已收盘交易日直接
        读列；列是 NULL（当天盘中尚未跑 15:25 刷新）才按同一口径现算回落。
        `zt_count` 同样列优先，NULL 时回落「当前成分 ∩ 涨停池」。
        """
        rows = (
            (
                await self._session.execute(
                    select(SectorDaily)
                    .where(SectorDaily.kind == kind)
                    .order_by(SectorDaily.trade_date.desc())
                )
            )
            .scalars()
            .all()
        )
        if not rows:
            return {"kind": kind, "trade_date": None, "boards": [], "gap": "sector_daily.empty"}
        day = await self._session.scalar(
            select(SectorDaily.trade_date)
            .where(SectorDaily.kind == kind)
            .where(SectorDaily.trade_date.in_(select(SectorFlowDaily.trade_date)))
            .order_by(SectorDaily.trade_date.desc())
            .limit(1)
        )
        if day is None:
            return {
                "kind": kind,
                "trade_date": None,
                "boards": [],
                "gap": (
                    "sector_daily 与 sector_flow_daily 没有共同交易日，"
                    "无法保证同一行同日口径（不拼行）"
                ),
            }
        window = sorted(
            {row.trade_date for row in rows if row.trade_date <= day}, reverse=True
        )[: max(days, 2)]
        history: dict[str, list[float]] = {}
        for row in rows:
            if row.trade_date not in window[1:] or row.share is None:
                continue
            history.setdefault(row.board_code, []).append(float(row.share))
        latest_boards = [row for row in rows if row.trade_date == day]
        catalog = (await self._session.execute(select(SectorMeta).where(SectorMeta.kind == kind))).scalars().all()
        codes = {row.board_code for row in latest_boards} | {row.board_code for row in catalog}
        flow_rows = (
            (
                await self._session.execute(
                    select(SectorFlowDaily)
                    .where(SectorFlowDaily.trade_date == day)
                    .where(SectorFlowDaily.board_code.in_(codes))
                )
            )
            .scalars()
            .all()
        ) if latest_boards else []
        flows = {row.board_code: row for row in flow_rows}
        boards: list[dict[str, Any]] = []
        for row in rows:
            if row.trade_date != day:
                continue
            share = float(row.share or 0)
            flow = flows.get(row.board_code)
            # 历史已收盘交易日直接读列；仅当列为 NULL（当天盘中未刷新）时按同一
            # 口径现算回落，保证盘中仍能出数。
            crowd = float(row.crowd) if row.crowd is not None else None
            if crowd is None:
                computed = share_crowd(share, history.get(row.board_code) or [])
                crowd = float(computed) if computed is not None else None
            boards.append(
                {
                    "board_code": row.board_code,
                    "board_name": row.board_name,
                    "kind": row.kind,
                    "trade_date": day,
                    "amount": row.amount,
                    "share": round(share, 4),
                    "crowd": crowd,
                    "change_pct": flow.change_pct if flow else None,
                    "turnover_pct": None,
                    "up_count": row.up_count,
                    "down_count": row.down_count,
                    "main_net": flow.main_net if flow else None,
                    "flow_missing": flow is None,
                    "zt_count": row.zt_count,
                    "rank_pct": float(row.rank_pct) if row.rank_pct is not None else None,
                }
            )
        # share 同值时按 amount 降序、board_code 升序，与写路径 `rank_pct` 的确定性
        # tie-break 对齐（否则并列组内行顺序与读到的 rank_pct 会互相打架）。
        boards.sort(
            key=lambda item: (
                -item["share"],
                -(float(item["amount"]) if item["amount"] is not None else 0.0),
                item["board_code"],
            )
        )
        present = {row["board_code"] for row in boards}
        for meta in catalog:
            if meta.board_code in present:
                continue
            flow = flows.get(meta.board_code)
            boards.append({
                "board_code": meta.board_code, "board_name": meta.board_name,
                "kind": kind, "trade_date": day, "share": None, "amount": None,
                "crowd": None, "change_pct": flow.change_pct if flow else None,
                "main_net": flow.main_net if flow else None, "flow_missing": flow is None,
                "zt_count": None, "snapshot_missing": True, "rank_pct": None,
            })
        limits = await self.sector_limit_up_counts(list(codes), day)
        for item in boards:
            if item["zt_count"] is None:
                item["zt_count"] = limits.get(item["board_code"])
        # 当日列已刷新的板块保留库里的 rank_pct；列为 NULL（当天盘中未刷新、
        # 或该板块当日没有快照只有 catalog 行）才按位置现算回落，保持整榜都有值。
        total = len(boards)
        for index, item in enumerate(boards):
            item["rank"] = index + 1
            if item["rank_pct"] is None:
                item["rank_pct"] = round(1 - index / (total - 1), 4) if total > 1 else 1.0
        return {"kind": kind, "trade_date": day.isoformat(), "boards": boards,
                "coverage": {"total": len(boards), "quoted": len(present), "missing": len(boards) - len(present)}}

    async def sector_board_live_rows(
        self, *, kind: str = "industry", today: date, captured_at: datetime, days: int = 6
    ) -> dict:
        """板块榜**盘中当天行**：从 `sector_flow_tick` 现算，不等 15:25/15:40 的日频表。

        返回值与 `sector_board_rows` 同形，只是 `trade_date` 是 `today`、当天行的
        `share` / `crowd` / `change_pct` / `main_net` / `up_count` / `down_count`
        直接来自这一拍的成分 tick（Σ成交额、算术平均涨跌幅、Σ主力净额）。`crowd`
        分母只取 `today` **之前**最近 `days-1` 个已收盘交易日的 `sector_daily.share`
        （不含当天，否则恒等于 1），与收盘 `sector_water` 共用 `share_crowd`。
        `rank_pct` 按当日 share 名次现算，tie-break（amount desc → board_code asc）
        与写路径 `rank_pct_series` 一致。

        **动态板块**（「昨日连板」这类成分每天重算的）与 `/sector-water` / `/sector-flow`
        同口径：只进 share 分母，自己不给值（由 catalog 回落成 `snapshot_missing`），
        避免盘中硬算一个收盘对不上的数。历史交易日仍由 `sector_board_rows` 读日频列，
        两个方法不会拼在同一 `trade_date` 下（「不混日」）。
        """
        names, kinds = await self.sector_names_kinds()
        aggregates = (
            await self._session.execute(
                select(
                    SectorMember.board_code,
                    func.sum(SectorFlowTick.amount).label("amount"),
                    func.sum(SectorFlowTick.main_net).label("main_net"),
                    func.avg(SectorFlowTick.change_pct).label("change_pct"),
                    func.count().filter(SectorFlowTick.change_pct > 0).label("up_count"),
                    func.count().filter(SectorFlowTick.change_pct < 0).label("down_count"),
                )
                .join(SectorFlowTick, SectorFlowTick.code == SectorMember.code)
                .where(
                    SectorFlowTick.captured_at == captured_at,
                    SectorFlowTick.trade_date == today,
                )
                .group_by(SectorMember.board_code)
            )
        ).all()
        scoped = {
            str(code): {
                "amount": amount,
                "main_net": main_net,
                "change_pct": change_pct,
                "up_count": up_count,
                "down_count": down_count,
            }
            for code, amount, main_net, change_pct, up_count, down_count in aggregates
            if kinds.get(str(code)) == kind
        }
        # share 分母 = 同 kind 全部板块（含动态板块）成交额之和，与收盘写入口径逐字对齐；
        # 少算动态板块会让概念板块 share 整体虚高 20%+（见 live_sector_water）。
        denominator = sum(
            (row["amount"] for row in scoped.values() if row["amount"] is not None),
            Decimal(0),
        )
        history = await self.sector_share_history(
            kind=kind, before=today, days=max(days - 1, 1)
        )
        catalog = (
            (await self._session.execute(select(SectorMeta).where(SectorMeta.kind == kind)))
            .scalars()
            .all()
        )
        boards: list[dict[str, Any]] = []
        for code, row in scoped.items():
            name = names.get(code) or code
            if is_dynamic_board(name):
                # 动态板块只进分母；下面 catalog 回落成 snapshot_missing，不给水位。
                continue
            amount = row["amount"]
            share = (
                (amount / denominator).quantize(WATER_SHARE_QUANT, rounding=ROUND_HALF_UP)
                if amount is not None and denominator > 0
                else None
            )
            crowd = share_crowd(share, history.get(code) or [])
            boards.append(
                {
                    "board_code": code,
                    "board_name": name,
                    "kind": kind,
                    "trade_date": today,
                    "amount": amount,
                    "share": round(float(share), 4) if share is not None else None,
                    "crowd": float(crowd) if crowd is not None else None,
                    "change_pct": row["change_pct"],
                    "turnover_pct": None,
                    "up_count": int(row["up_count"] or 0),
                    "down_count": int(row["down_count"] or 0),
                    "main_net": row["main_net"],
                    "flow_missing": row["main_net"] is None,
                    "zt_count": None,
                    "rank_pct": None,
                    "snapshot_missing": share is None,
                }
            )
        # 与写路径 / 读侧回落同一 tie-break：share 有值在前、amount 降序、board_code 升序。
        boards.sort(
            key=lambda item: (
                item["share"] is None,
                -(item["share"] or 0.0),
                -(float(item["amount"]) if item["amount"] is not None else 0.0),
                item["board_code"],
            )
        )
        present = {item["board_code"] for item in boards if item["share"] is not None}
        existing = {item["board_code"] for item in boards}
        for meta in catalog:
            if meta.board_code in existing:
                continue
            existing.add(meta.board_code)
            boards.append(
                {
                    "board_code": meta.board_code,
                    "board_name": meta.board_name,
                    "kind": kind,
                    "trade_date": today,
                    "share": None,
                    "amount": None,
                    "crowd": None,
                    "change_pct": None,
                    "main_net": None,
                    "flow_missing": True,
                    "zt_count": None,
                    "snapshot_missing": True,
                    "rank_pct": None,
                }
            )
        limits = await self.sector_limit_up_counts(
            [item["board_code"] for item in boards], today
        )
        for item in boards:
            if item["zt_count"] is None:
                item["zt_count"] = limits.get(item["board_code"])
        total = len(boards)
        for index, item in enumerate(boards):
            item["rank"] = index + 1
            if item["rank_pct"] is None:
                item["rank_pct"] = round(1 - index / (total - 1), 4) if total > 1 else 1.0
        return {
            "kind": kind,
            "trade_date": today.isoformat(),
            "boards": boards,
            "coverage": {
                "total": total,
                "quoted": len(present),
                "missing": total - len(present),
            },
        }

    async def sector_limit_up_counts(self, codes: list[str], day: date) -> dict[str, int]:
        """同日涨停池与本地成分关系相交；无涨停池数据时保留缺失。"""
        if not codes or not await self._session.scalar(select(exists().where(ZtPool.trade_date == day))):
            return {}
        rows = await self._session.execute(
            select(SectorMember.board_code, func.count(ZtPool.code))
            .outerjoin(ZtPool, and_(ZtPool.code == SectorMember.code, ZtPool.trade_date == day))
            .where(SectorMember.board_code.in_(codes)).group_by(SectorMember.board_code)
        )
        return {code: count for code, count in rows.all()}

    async def sector_pool_rows(self, *, kind: str = "industry", limit: int = 10) -> dict:
        """资金池：该 kind 的板块在最新资金流日的主力净流入/净流出前 N。"""
        latest_flow = (
            await self._session.execute(select(func.max(SectorFlowDaily.trade_date)))
        ).scalar_one_or_none()
        if latest_flow is None:
            return {"kind": kind, "trade_date": None, "inflow": [], "outflow": []}
        latest_daily = (
            await self._session.execute(
                select(func.max(SectorDaily.trade_date)).where(SectorDaily.kind == kind)
            )
        ).scalar_one_or_none()
        codes = set(
            (
                await self._session.execute(
                    select(SectorDaily.board_code).where(
                        SectorDaily.kind == kind, SectorDaily.trade_date == latest_daily
                    )
                )
            )
            .scalars()
            .all()
        )
        rows = (
            (
                await self._session.execute(
                    select(SectorFlowDaily)
                    .where(SectorFlowDaily.trade_date == latest_flow)
                    .order_by(SectorFlowDaily.main_net.desc())
                )
            )
            .scalars()
            .all()
        )
        names = dict(
            (
                await self._session.execute(
                    select(SectorDaily.board_code, SectorDaily.board_name).where(
                        SectorDaily.trade_date == latest_daily
                    )
                )
            ).all()
        )

        def pack(row) -> dict:
            return {
                "board_code": row.board_code,
                "board_name": names.get(row.board_code, row.board_code),
                "main_net": row.main_net,
                "main_pct": row.main_pct,
                "change_pct": row.change_pct,
                "trade_date": row.trade_date,
            }

        scoped = [row for row in rows if row.board_code in codes]
        inflow = [pack(row) for row in scoped if (row.main_net or 0) > 0][:limit]
        outflow = [pack(row) for row in reversed(scoped) if (row.main_net or 0) < 0][:limit]
        return {
            "kind": kind,
            "trade_date": latest_flow.isoformat(),
            "inflow": inflow,
            "outflow": outflow,
        }

    async def sector_profile_rows(self, board_code: str, *, days: int = 60) -> dict | None:
        board_code = board_code.upper()
        latest = (
            await self._session.execute(
                select(SectorDaily)
                .where(SectorDaily.board_code == board_code)
                .order_by(SectorDaily.trade_date.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if latest is None:
            meta = (await self._session.execute(select(SectorMeta).where(SectorMeta.board_code == board_code))).scalar_one_or_none()
            if meta is None:
                return None
            return {
                "board": {"board_code": board_code, "board_name": meta.board_name,
                          "kind": meta.kind, "trade_date": None, "snapshot_missing": True},
                "history": [], "flow": [], "share_window": {"avg": None, "last": None},
            }
        flow = (
            (
                await self._session.execute(
                    select(SectorFlowDaily)
                    .where(SectorFlowDaily.board_code == board_code)
                    .order_by(SectorFlowDaily.trade_date.desc())
                    .limit(20)
                )
            )
            .scalars()
            .all()
        )
        flow_by_date = {row.trade_date: row for row in flow}
        # 板块头部的涨跌幅/主力净额必须与 trade_date 同日；资金流停在更早的交易日时
        # 不能拿旧值冒充今天（S3 混日），而是标 flow_missing 让前端显示「—」。
        latest_flow = flow_by_date.get(latest.trade_date)
        history = (
            (
                await self._session.execute(
                    select(SectorDaily)
                    .where(SectorDaily.board_code == board_code)
                    .order_by(SectorDaily.trade_date.desc())
                    .limit(days)
                )
            )
            .scalars()
            .all()
        )
        history = list(reversed(history))
        shares = [float(row.share) for row in history if row.share is not None]
        return {
            "board": {
                "board_code": latest.board_code,
                "board_name": latest.board_name,
                "kind": latest.kind,
                "trade_date": latest.trade_date.isoformat(),
                "amount": latest.amount,
                "share": latest.share,
                "change_pct": latest_flow.change_pct if latest_flow else None,
                "turnover_pct": None,
                "up_count": latest.up_count,
                "down_count": latest.down_count,
                "main_net": latest_flow.main_net if latest_flow else None,
                "flow_trade_date": latest_flow.trade_date.isoformat() if latest_flow else None,
                "flow_missing": latest_flow is None,
                "zt_count": latest.zt_count if latest.zt_count is not None else (await self.sector_limit_up_counts([board_code], latest.trade_date)).get(board_code),
            },
            "history": [
                {
                    "trade_date": row.trade_date.isoformat(),
                    "share": row.share,
                    "amount": row.amount,
                    "change_pct": (
                        flow_by_date[row.trade_date].change_pct
                        if row.trade_date in flow_by_date
                        else None
                    ),
                    "main_net": (
                        flow_by_date[row.trade_date].main_net
                        if row.trade_date in flow_by_date
                        else row.main_net
                    ),
                }
                for row in history
            ],
            "share_window": {
                "avg": round(sum(shares) / len(shares), 4) if shares else None,
                "last": round(shares[-1], 4) if shares else None,
            },
            "flow": [
                {
                    "trade_date": row.trade_date.isoformat(),
                    "main_net": row.main_net,
                    "main_pct": row.main_pct,
                    "close": row.close,
                    "change_pct": row.change_pct,
                }
                for row in reversed(flow)
            ],
        }

    async def sector_member_rows(self, board_code: str, *, limit: int = 5000) -> list[dict]:
        """板块成分 + 每只成分股最新一根日线（一次查询，避免 N+1）。

        用 `LEFT JOIN LATERAL (... ORDER BY trade_date DESC LIMIT 1)` 让每只成分股
        各走一次 `kline_daily` 主键 `(code, trade_date)` 的倒序索引；**不要**写成
        `DISTINCT ON`：PG 会把整张 `kline_daily`（1800 万行）hash join 进来再排序，
        实测最大板块（2000 只）要 10 秒以上。LATERAL 实测 ~0.5 秒（冷缓存）。

        换手率用**该股自己最后一根日线**的成交量 ÷ 最新流通股本（口径见
        `domain/turnover.py`），不用全市场最新交易日截面：停牌股会把旧量对到新一天。
        缺日线或缺流通股本 → `turnover_pct=None`，不填 0。
        """
        board_code = board_code.upper()
        latest_bar = (
            select(
                KlineDaily.trade_date,
                KlineDaily.close,
                KlineDaily.change_pct,
                KlineDaily.amount,
                KlineDaily.volume,
            )
            .where(KlineDaily.code == SectorMember.code)
            .order_by(KlineDaily.trade_date.desc())
            .limit(1)
            .lateral("latest_bar")
        )
        rows = (
            await self._session.execute(
                select(
                    SectorMember.code,
                    SectorMember.board_name,
                    Security.name,
                    latest_bar.c.trade_date,
                    latest_bar.c.close,
                    latest_bar.c.change_pct,
                    latest_bar.c.amount,
                    latest_bar.c.volume,
                    Security.float_shares,
                )
                .join(Security, Security.code == SectorMember.code, isouter=True)
                .join(latest_bar, true(), isouter=True)
                .where(SectorMember.board_code == board_code)
                .order_by(SectorMember.code)
                .limit(limit)
            )
        ).all()
        return [
            {
                "sector_code": board_code,
                "code": code,
                "name": name or code,
                "board_name": board_name,
                "price": close,
                "change_pct": change_pct,
                "amount": amount,
                "turnover_pct": turnover_rate(volume, float_shares),
                "trade_date": trade_date,
            }
            for (
                code,
                board_name,
                name,
                trade_date,
                close,
                change_pct,
                amount,
                volume,
                float_shares,
            ) in rows
        ]

    async def sector_water(self, *, kind: str = "industry", limit: int = 8) -> dict:
        """板块水位：成交额占比 share + 相对过去 5 日均值的水位 crowd。

        两步 SQL 取「最近 6 个交易日」：先 `distinct trade_date desc limit 6`，
        再只捞这 6 天的行。旧写法把该 kind 的全部历史行（实测 6.9 万行）拉进 Python
        再挑 6 天，ORM 物化就要 1 秒以上（item 158）。

        `crowd` 历史已收盘交易日直接读 `sector_daily.crowd`（item 486 落库）；
        列为 NULL（当天盘中未刷新）才按同一口径现算回落。
        """
        days = (
            await self._session.execute(
                select(SectorDaily.trade_date)
                .where(SectorDaily.kind == kind)
                .distinct()
                .order_by(SectorDaily.trade_date.desc())
                .limit(6)
            )
        ).scalars().all()
        if not days:
            return {"kind": kind, "trade_date": None, "boards": []}
        rows = (
            await self._session.execute(
                select(SectorDaily)
                .where(
                    SectorDaily.kind == kind,
                    SectorDaily.trade_date.in_(days),
                    SectorDaily.share.is_not(None),
                )
            )
        ).scalars().all()
        latest = days[0]
        by_board: dict[str, dict] = {}
        for row in rows:
            if row.trade_date in days and row.share is not None:
                by_board.setdefault(row.board_code, {"name": row.board_name, "shares": {}})
                by_board[row.board_code]["shares"][row.trade_date] = float(row.share)
        boards: list[dict[str, Any]] = []
        for row in rows:
            if row.trade_date != latest or row.board_code not in by_board:
                continue
            history = [
                by_board[row.board_code]["shares"][day]
                for day in days[1:]
                if day in by_board[row.board_code]["shares"]
            ]
            share = float(row.share or 0)
            crowd = float(row.crowd) if row.crowd is not None else None
            if crowd is None:
                computed = share_crowd(share, history)
                crowd = float(computed) if computed is not None else None
            boards.append(
                {
                    "board_code": row.board_code,
                    "board_name": row.board_name,
                    "share": round(share, 4),
                    "crowd": crowd,
                    "amount": row.amount,
                    "up_count": row.up_count,
                    "down_count": row.down_count,
                    "main_net": row.main_net,
                }
            )
        boards.sort(key=lambda item: item["share"], reverse=True)
        for index, item in enumerate(boards, start=1):
            item["rank"] = index
        return {"kind": kind, "trade_date": latest.isoformat(), "boards": boards[:limit]}

    # -------------------------------------------------------------- 盘中板块水位（item 270）
    async def persist_sector_flow_ticks(
        self,
        *,
        trade_date: date,
        captured_at: datetime,
        ticks: Mapping[str, FlowTick],
        ingested_at: datetime,
    ) -> int:
        """一拍全市场逐只快照落 `sector_flow_tick`（同一拍重跑按主键覆盖，幂等）。"""
        if not ticks:
            return 0
        rows = [
            {
                "captured_at": captured_at,
                "code": code,
                "trade_date": trade_date,
                "price": tick.price,
                "change_pct": tick.change_pct,
                "amount": tick.amount,
                "main_net": tick.main_net,
                "ingested_at": ingested_at,
            }
            for code, tick in ticks.items()
        ]
        for chunk in _chunks(rows):
            stmt = insert(SectorFlowTick).values(chunk)
            stmt = stmt.on_conflict_do_update(
                index_elements=[SectorFlowTick.captured_at, SectorFlowTick.code],
                set_={
                    "trade_date": stmt.excluded.trade_date,
                    "price": stmt.excluded.price,
                    "change_pct": stmt.excluded.change_pct,
                    "amount": stmt.excluded.amount,
                    "main_net": stmt.excluded.main_net,
                    "ingested_at": stmt.excluded.ingested_at,
                },
            )
            await self._session.execute(stmt)
        return len(rows)

    async def sector_daily_latest(self, *, kind: str) -> date | None:
        """该 kind 在 `sector_daily` 里的最新交易日（判断今天收盘定格是否已落库）。"""
        return await self._session.scalar(
            select(func.max(SectorDaily.trade_date)).where(SectorDaily.kind == kind)
        )

    async def stock_boards(self, code: str, *, kind: str | None = None) -> list[dict]:
        """单只股票所属板块（item 349）：名字取 `sector_meta`，热度取 `sector_daily` 成交额。

        `sector_member.board_name` 全表为空（采集只落 board_code），名字必须 join
        `sector_meta`。`kind=None` 取全部口径（concept/industry/sw1/sw2）。

        amount 是相关子查询按 `trade_date` 倒序取该板块最新一行：一只票最多几十个板块，
        每个都走 `(board_code, kind, trade_date)` 主键倒序索引，比整表聚合便宜。
        """
        latest_amount = (
            select(SectorDaily.amount)
            .where(SectorDaily.board_code == SectorMeta.board_code)
            .order_by(SectorDaily.trade_date.desc())
            .limit(1)
            .correlate(SectorMeta)
            .scalar_subquery()
        )
        stmt = (
            select(
                SectorMember.board_code,
                SectorMeta.board_name,
                SectorMeta.kind,
                latest_amount.label("amount"),
            )
            .join(SectorMeta, SectorMeta.board_code == SectorMember.board_code)
            .where(SectorMember.code == code)
            .order_by(SectorMember.board_code)
        )
        if kind is not None:
            stmt = stmt.where(SectorMeta.kind == kind)
        rows = (await self._session.execute(stmt)).all()
        return [
            {
                "board_code": str(row.board_code),
                "board_name": str(row.board_name),
                "kind": str(row.kind or ""),
                "amount": row.amount,
            }
            for row in rows
        ]

    async def latest_sector_flow_capture(self, *, trade_date: date) -> datetime | None:
        """该交易日最新一拍快照的时点；没有就 None（读路径据此回退收盘定格）。"""
        return await self._session.scalar(
            select(func.max(SectorFlowTick.captured_at)).where(
                SectorFlowTick.trade_date == trade_date
            )
        )

    async def sector_flow_capture_at_or_before(
        self, *, trade_date: date, at_or_before: datetime
    ) -> datetime | None:
        """该交易日不晚于 `at_or_before` 的最近一拍；涨速据此找基准拍。"""
        return await self._session.scalar(
            select(func.max(SectorFlowTick.captured_at)).where(
                SectorFlowTick.trade_date == trade_date,
                SectorFlowTick.captured_at <= at_or_before,
            )
        )

    async def sector_tick_level(self, *, board_code: str, captured_at: datetime) -> dict:
        """某一拍某板块的成分股涨跌幅算术平均 + 成交额合计（只读本地 tick）。

        口径与 `sector_flow_local.aggregate_sector_flow` 一致：涨跌幅取**算术平均**
        （不是成交额加权），缺涨跌幅的成分股不参与均值；没有任何有效成分时
        `change_pct=None`，由用例转成 gap，不填 0。
        """
        row = (
            await self._session.execute(
                select(
                    func.avg(SectorFlowTick.change_pct),
                    func.count(),
                    func.sum(SectorFlowTick.amount),
                )
                .join(SectorMember, SectorMember.code == SectorFlowTick.code)
                .where(
                    SectorMember.board_code == board_code,
                    SectorFlowTick.captured_at == captured_at,
                    SectorFlowTick.change_pct.is_not(None),
                )
            )
        ).one()
        mean, count, amount = row
        return {
            "change_pct": Decimal(mean) if mean is not None else None,
            "member_count": int(count or 0),
            "amount": amount,
        }

    async def sector_live_board_amounts(self, *, captured_at: datetime) -> dict:
        """把某一拍逐只成交额按 `sector_member` 聚合成板块成交额（含动态板块）。

        **动态板块也计入**：水位分母要与收盘 `sector_daily.share` 同口径（同 kind 全部板块
        成交额之和），少算它们会让概念板块的 share 整体虚高 20%+。动态板块自己那一行
        仍然标 gap 不给值（成分快照对不上），只借它进分母。
        """
        rows = await self._session.execute(
            select(SectorMember.board_code, func.sum(SectorFlowTick.amount))
            .join(SectorFlowTick, SectorFlowTick.code == SectorMember.code)
            .where(
                SectorFlowTick.captured_at == captured_at,
                SectorFlowTick.amount.is_not(None),
            )
            .group_by(SectorMember.board_code)
        )
        amounts = {str(board): value for board, value in rows.all() if value is not None}
        names, kinds = await self.sector_names_kinds()
        return {"amounts": amounts, "names": names, "kinds": kinds}

    async def sector_share_history(
        self, *, kind: str, before: date, days: int = 5
    ) -> dict[str, list[Decimal]]:
        """该 kind 在 `before` 之前最近 N 个交易日的收盘 share（每板块一条，按日倒序）。

        只认已收盘的 `sector_daily`：盘中 crowd 的分母是「历史 5 日均值」，不能拿当天
        实时值凑数，否则 crowd 永远等于 1。
        """
        day_rows = (
            await self._session.execute(
                select(SectorDaily.trade_date)
                .where(SectorDaily.kind == kind, SectorDaily.trade_date < before)
                .distinct()
                .order_by(SectorDaily.trade_date.desc())
                .limit(days)
            )
        ).scalars().all()
        if not day_rows:
            return {}
        rows = await self._session.execute(
            select(SectorDaily.board_code, SectorDaily.trade_date, SectorDaily.share).where(
                SectorDaily.kind == kind,
                SectorDaily.trade_date.in_(day_rows),
                SectorDaily.share.is_not(None),
            )
        )
        by_board: dict[str, dict[date, Decimal]] = {}
        for board_code, trade_date, share in rows.all():
            if share is None:
                continue
            by_board.setdefault(str(board_code), {})[trade_date] = Decimal(share)
        return {
            board_code: [shares[day] for day in day_rows if day in shares]
            for board_code, shares in by_board.items()
        }

    async def delete_sector_flow_ticks_before(self, cutoff: date) -> int:
        stmt = delete(SectorFlowTick).where(SectorFlowTick.trade_date < cutoff)
        result = await self._session.execute(stmt)
        return int(result.rowcount or 0)

    async def delete_auction_frames_before(self, cutoff: date) -> int:
        # 保留期清理（S4）：只删 `trade_date < cutoff` 的行，边界日保留；重跑删 0 行。
        stmt = delete(AuctionFrameRow).where(AuctionFrameRow.trade_date < cutoff)
        result = await self._session.execute(stmt)
        return int(result.rowcount or 0)

    async def list_quote_partitions(self) -> list[QuotePartition]:
        """列出当前 schema 下 quote_tick / quote_book 的子表（不扫数据）。"""
        rows = (
            await self._session.execute(
                text(
                    "SELECT p.relname AS parent, c.relname AS child"
                    "  FROM pg_inherits i"
                    "  JOIN pg_class p ON p.oid = i.inhparent"
                    "  JOIN pg_class c ON c.oid = i.inhrelid"
                    "  JOIN pg_namespace n ON n.oid = p.relnamespace"
                    " WHERE n.nspname = current_schema()"
                    "   AND p.relname = ANY(:tables)"
                    " ORDER BY p.relname, c.relname"
                ),
                {"tables": list(QUOTE_PARTITION_TABLES)},
            )
        ).all()
        return [
            QuotePartition(
                table=str(parent),
                name=str(child),
                day=partition_day(str(parent), str(child)),
            )
            for parent, child in rows
        ]

    async def drop_quote_partition(self, table: str, name: str) -> None:
        """DROP 一个日分区子表；名字必须严格匹配本表的分区命名，防注入/误删。"""
        if table not in QUOTE_PARTITION_TABLES:
            raise InvalidArgument(f"不支持删除分区的表：{table}")
        day = partition_day(table, name)
        if day is None or name != partition_name(table, day):
            raise InvalidArgument(f"不是合法的日分区名：{table}.{name}")
        await self._session.execute(text(f"DROP TABLE {name}"))

    async def delete_sector_member_snapshots_before(
        self, cutoff: date, *, batch_dates: int = 1
    ) -> tuple[int, int]:
        """整日删一批过期板块成分快照：明细先删、再删 batch 元数据（同一事务）。

        按 `snapshot_date` 升序取最多 `batch_dates` 个日期——一天一份完整快照，
        不能只删半天的明细（读侧按 `max(snapshot_date)` 取批次，缺行会被当成
        真实成分缺失）。
        """
        days = list(
            (
                await self._session.execute(
                    select(SectorMemberSnapshotBatch.snapshot_date)
                    .where(SectorMemberSnapshotBatch.snapshot_date < cutoff)
                    .distinct()
                    .order_by(SectorMemberSnapshotBatch.snapshot_date)
                    .limit(max(1, batch_dates))
                )
            )
            .scalars()
            .all()
        )
        if not days:
            return (0, 0)
        rows_result = await self._session.execute(
            delete(SectorMemberSnapshot).where(
                SectorMemberSnapshot.snapshot_date.in_(days)
            )
        )
        deleted_rows = _rowcount_or(0, rows_result)
        batch_result = await self._session.execute(
            delete(SectorMemberSnapshotBatch).where(
                SectorMemberSnapshotBatch.snapshot_date.in_(days)
            )
        )
        deleted_batches = _rowcount_or(0, batch_result)
        return (deleted_rows, deleted_batches)

    async def recent_news(self, *, limit: int = 30, source: str | None = None) -> list[dict]:
        stmt = select(News).order_by(News.published_at.desc()).limit(limit)
        if source:
            stmt = stmt.where(News.source == source)
        rows = (await self._session.execute(stmt)).scalars().all()
        return [
            {
                "id": row.id,
                "source": row.source,
                "title": row.title,
                "content": row.content,
                "topics": row.topics or [],
                "url": row.url,
                "severity": row.severity,
                "published_at": row.published_at,
            }
            for row in rows
        ]

    @staticmethod
    def _news_filters(
        *,
        q: str | None,
        source: str | None,
        since: datetime | None,
        until: datetime | None,
        topic: str | None = None,
    ) -> list:
        """资讯过滤条件（搜索/统计共用）：标题或正文模糊匹配 + 来源 + 题材 + 半开时间窗。

        `topic` 命中 `topics.sectors[].name`：用 jsonb 包含判断（`topics @> {"sectors":[{"name":…}]}`），
        只要求右值里的键存在，sectors 元素上的其它字段（板块代码等）不影响匹配；走 `ix_news_topics_gin`。
        """
        filters = []
        if source:
            filters.append(News.source == source)
        if topic:
            filters.append(News.topics.contains({"sectors": [{"name": topic}]}))
        if q:
            pattern = f"%{_escape_like(q)}%"
            filters.append(
                or_(
                    News.title.ilike(pattern, escape="\\"),
                    News.content.ilike(pattern, escape="\\"),
                )
            )
        if since is not None:
            filters.append(News.published_at >= since)
        if until is not None:
            filters.append(News.published_at < until)
        return filters

    async def search_news(
        self,
        *,
        q: str | None = None,
        source: str | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        topic: str | None = None,
        limit: int = NEWS_SEARCH_MAX_ROWS,
    ) -> list[dict]:
        """全量匹配（按发布时间倒序，不在这里分页）：去重与分页由用例在内存里做。"""
        stmt = (
            select(News)
            .where(
                *self._news_filters(
                    q=q, source=source, since=since, until=until, topic=topic
                )
            )
            .order_by(News.published_at.desc())
            .limit(limit)
        )
        rows = (await self._session.execute(stmt)).scalars().all()
        return [
            {
                "id": row.id,
                "source": row.source,
                "title": row.title,
                "content": row.content,
                "topics": row.topics or [],
                "url": row.url,
                "severity": row.severity,
                "published_at": row.published_at,
            }
            for row in rows
        ]

    async def search_news_dedup_page(
        self,
        *,
        q: str | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        topic: str | None = None,
        page: int = 1,
        page_size: int = 50,
    ) -> tuple[list[dict], int, int]:
        """同题去重后的**一页**资讯 + 去重后总数 + 生效页号（SQL 侧算）。

        旧路径把最多 6 万行 ORM 全量物化进 Python 再去重分页，响应 0.9s 起（item 158）。
        这里把「同题 key → 每个 key 取主源一条」下沉成 `DISTINCT ON`，只在页内取回正文：
        `cls > wscn > ths > 其它`，同主源取最新，再按发布时间倒序分页。
        `source` 非空时不能归并（那会混入其它源的同题行），仍走 `search_news`。
        `page` 越界时按 `page_meta` 收敛到最后一页（与 `page_fact` 同口径）。
        """
        filters = self._news_filters(q=q, source=None, since=since, until=until, topic=topic)
        title_key = func.coalesce(
            func.nullif(
                func.left(func.regexp_replace(News.title, NEWS_TITLE_SPACE_RE, "", "g"), 40), ""
            ),
            News.id,
        )
        priority = case(
            (News.source == "cls", 0),
            (News.source == "wscn", 1),
            (News.source == "ths", 2),
            else_=9,
        )
        total = await self._session.scalar(
            select(func.count()).select_from(
                select(title_key.label("title_key")).where(*filters).distinct().subquery()
            )
        )
        total = int(total or 0)
        meta = page_meta(max(1, page), max(1, page_size), total)
        picked = (
            select(News.id, News.published_at, title_key.label("title_key"))
            .where(*filters)
            .ext(distinct_on(title_key))
            .order_by(
                title_key, priority, News.published_at.desc().nulls_last(), News.id
            )
            .subquery()
        )
        stmt = (
            select(
                News.id,
                News.source,
                News.title,
                News.content,
                News.topics,
                News.url,
                News.severity,
                News.published_at,
            )
            .join(picked, picked.c.id == News.id)
            .order_by(picked.c.published_at.desc().nulls_last(), picked.c.id)
            .offset((meta["page"] - 1) * meta["page_size"])
            .limit(meta["page_size"])
        )
        rows = (await self._session.execute(stmt)).mappings().all()
        return [
            {
                "id": row.id,
                "source": row.source,
                "title": row.title,
                "content": row.content,
                "topics": row.topics or [],
                "url": row.url,
                "severity": row.severity,
                "published_at": row.published_at,
            }
            for row in rows
        ], total, meta["page"]

    async def news_stats(
        self,
        *,
        q: str | None = None,
        source: str | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
    ) -> dict:
        """原始条数统计（**不去重**）：总数 / 分源 / 分天（上海时区，最多近 90 天）/ 题材。

        两个口径刻意不同：
        - `total` / `by_source` / `by_day` 按全量统计，**忽略 `source`**：统计条切来源时
          三源计数不能归零，否则用户看不出其它源还有多少条。
        - `by_topic` **跟随 `source` 收窄**：题材榜要反映当前所选媒体的题材分布，
          切媒体时题材榜随之变化。
        展开用 SQL 的 `jsonb_array_elements`，不把全量资讯拉回 Python 数。
        """
        overall_filters = self._news_filters(
            q=q, source=None, since=since, until=until
        )
        source_rows = (
            await self._session.execute(
                select(News.source, func.count().label("count"))
                .where(*overall_filters)
                .group_by(News.source)
            )
        ).all()
        by_source = {row.source: int(row.count) for row in source_rows}
        day_expr = func.date(func.timezone("Asia/Shanghai", News.published_at))
        day_rows = (
            await self._session.execute(
                select(day_expr.label("day"), func.count().label("count"))
                .where(*overall_filters)
                .group_by(day_expr)
                .order_by(day_expr.desc())
                .limit(NEWS_STATS_DAYS)
            )
        ).all()
        # 一条资讯可挂多个题材：展开后每行一个题材，再按题材名分组计数。
        # 用显式 LATERAL 关联 news（不写 LATERAL 时 PG 按隐式 lateral 处理，但 SQLAlchemy 会报笛卡尔积告警）
        sector = (
            func.jsonb_array_elements(News.topics["sectors"]).table_valued("value").lateral()
        )
        topic_expr = sector.c.value.op("->>")("name")
        topic_rows = (
            await self._session.execute(
                select(topic_expr.label("name"), func.count().label("count"))
                .select_from(News)
                .join(sector, true())
                .where(
                    *self._news_filters(
                        q=q, source=source, since=since, until=until
                    ),
                    topic_expr.is_not(None),
                    topic_expr != "",
                )
                .group_by(topic_expr)
                .order_by(func.count().desc(), topic_expr.asc())
                .limit(NEWS_TOPIC_LIMIT)
            )
        ).all()
        return {
            "total": sum(by_source.values()),
            "by_source": by_source,
            "by_day": [{"date": row.day.isoformat(), "count": int(row.count)} for row in day_rows],
            "by_topic": [{"name": row.name, "count": int(row.count)} for row in topic_rows],
        }

    async def auction_top(
        self, *, trade_date: date | None, limit: int = 50, offset: int = 0
    ) -> dict:
        """某日竞价榜一页（按竞价额降序）+ 该日总行数。

        `total` 与 `rows` 同一次查询口径（同一 `day`）：调用方据此判断本页是否被截断，
        不用再猜「今天到底有没有 5000 只」。`offset` 供 SQL 分页，避免把 5000+ 行
        全捞进内存再切片。
        """
        day = trade_date or await self._session.scalar(select(func.max(AuctionDaily.trade_date)))
        if day is None:
            return {"trade_date": None, "rows": [], "total": 0}
        total = await self._session.scalar(
            select(func.count()).select_from(AuctionDaily).where(AuctionDaily.trade_date == day)
        )
        stmt = (
            select(AuctionDaily)
            .where(AuctionDaily.trade_date == day)
            .order_by(AuctionDaily.auction_amount.desc().nulls_last())
            .offset(max(0, offset))
            .limit(limit)
        )
        rows = (await self._session.execute(stmt)).scalars().all()
        return {
            "trade_date": day,
            "total": int(total or 0),
            "rows": [_auction_row(row) for row in rows],
        }

    async def auction_one(self, *, code: str, trade_date: date | None = None) -> dict:
        """单票竞价（只读本地 `auction_daily`），窗口外也能读当日已落库结果。

        日期口径与 `auction_top` 一致：没指定 `trade_date` 就用库里最近一天，而不是
        `now()` 的日期——盘前/节假日调用时「今天」还没有竞价行，拿最近一天才有意义。
        该票当天没有行时返回 `total=0`，由用例转成明确的 gap，不报错。
        """
        day = trade_date or await self._session.scalar(select(func.max(AuctionDaily.trade_date)))
        if day is None:
            return {"trade_date": None, "total": 0, "rows": []}
        row = await self._session.scalar(
            select(AuctionDaily).where(
                AuctionDaily.trade_date == day, AuctionDaily.code == normalize_code(code)
            )
        )
        if row is None:
            return {"trade_date": day, "total": 0, "rows": []}
        return {"trade_date": day, "total": 1, "rows": [_auction_row(row)]}

    async def auction_board(self, *, trade_date: date | None, limit: int = 500) -> dict:
        """竞价榜：当日全表（按竞价额降序），昨收缺失时用前一根日线收盘回填。"""
        day = trade_date or await self._session.scalar(select(func.max(AuctionDaily.trade_date)))
        if day is None:
            return {"trade_date": None, "rows": []}
        sql = text(
            """
            select a.code, s.name, a.trade_date, a.auction_price, a.auction_volume,
                   a.auction_amount, a.match_ratio, coalesce(a.prev_close, k.close) as prev_close,
                   a.limit_up, a.is_limit, a.captured_at,
                   s.name_pinyin, s.name_initials
              from auction_daily a
              left join securities s on s.code = a.code
              left join lateral (
                    select k.close
                      from kline_daily k
                     -- 只在昨收缺失时才回查日线：条件写进子查询，PG 对 prev_close 有值的行
                     -- 直接跳过整个反查（EXPLAIN 显示索引扫描 never executed），
                     -- 否则 5500 行每天反查一次 kline，冷缓存要 5.4s（item 158）。
                     where a.prev_close is null
                       and k.code = a.code and k.trade_date < a.trade_date
                     order by k.trade_date desc
                     limit 1
              ) k on true
             where a.trade_date = :day
             order by a.auction_amount desc nulls last, a.code
             limit :limit
            """
        )
        rows = (await self._session.execute(sql, {"day": day, "limit": limit})).mappings().all()
        return {"trade_date": day, "rows": [dict(row) for row in rows]}

    # ---------------------------------------------------------------- 资讯 / 竞价采集落库
    async def upsert_news(self, items: Sequence[NewsItem], *, ingested_at: datetime) -> list[str]:
        """资讯幂等落库：按 `id` 去重，重复采集直接 `ON CONFLICT DO NOTHING`。

        返回**真正新写入的 id**（已存在的 id 不在结果里）：用例拿它逐条发
        `market.news_flash` 事件，`RETURNING id` 是唯一不会跟并发写撞车的口径。
        """
        if not items:
            return []
        values = [
            {
                "id": item.id,
                "source": item.source,
                "title": item.title,
                "content": item.content,
                "topics": item.topics,
                "url": item.url,
                "severity": int(item.severity),
                "published_at": item.published_at,
                "ingested_at": ingested_at,
            }
            for item in items
        ]
        inserted: list[str] = []
        for chunk in _chunks(values):
            stmt = (
                insert(News)
                .values(chunk)
                .on_conflict_do_nothing(index_elements=["id"])
                .returning(News.id)
            )
            inserted.extend((await self._session.execute(stmt)).scalars().all())
        return inserted

    async def has_auction(self, *, trade_date: date) -> bool:
        """当天 `auction_daily` 是否已有行（`EXISTS` 走 `ix_auction_daily_date_amount` 的日期前缀）。"""
        return bool(
            await self._session.scalar(
                select(exists().where(AuctionDaily.trade_date == trade_date))
            )
        )

    async def upsert_auction(
        self,
        rows: Sequence[AuctionTick],
        *,
        trade_date: date,
        captured_at: datetime,
        ingested_at: datetime,
        source: str | None = None,
    ) -> int:
        """竞价幂等落库：按 `(code, trade_date)` 去重，只在价格/量额变化时更新。

        同一窗口重复跑（调度器重试、手工补采）不会把同样的数据反复刷 `captured_at`。
        """
        if not rows:
            return 0
        src = resolve_source(source)
        # 冲突键 (code, trade_date)：trade_date 恒定，按归一后的 code 去重。
        # 逐行归一/校验：单个非法 code 只跳过该行并 warning，不能让整批竞价落库失败
        # （P4 的 `normalize_code(row.code)` 会因单个脏 code 抛 InvalidArgument 整批失败；
        #   基线 `d1cddcee` 则不归一、脏 code 原样写库）。
        normalized: list[tuple[str, AuctionTick]] = []
        invalid = 0
        for row in rows:
            try:
                normalized.append((normalize_code(row.code), row))
            except InvalidArgument:
                invalid += 1
        if invalid:
            logger.warning(
                "auction:%s：跳过 %d 行非法证券代码（其余 %d 行照常写入）",
                trade_date,
                invalid,
                len(normalized),
            )
        if not normalized:
            return 0
        unique_rows = _dedupe_by(
            normalized,
            lambda item: item[0],
            label=f"auction:{trade_date}",
        )
        values = [
            {
                "code": code,
                "trade_date": trade_date,
                "auction_price": row.auction_price,
                "prev_close": row.prev_close,
                "change_pct": row.change_pct,
                "limit_up": row.limit_up,
                "is_limit": row.is_limit,
                "auction_volume": row.auction_volume,
                "auction_amount": row.auction_amount,
                "match_ratio": row.match_ratio,
                "captured_at": captured_at,
                "source": src,
                "ingested_at": ingested_at,
            }
            for code, row in unique_rows
        ]
        total = 0
        for chunk in _chunks(values):
            stmt = insert(AuctionDaily).values(chunk)
            stmt = stmt.on_conflict_do_update(
                index_elements=[AuctionDaily.code, AuctionDaily.trade_date],
                set_={
                    "auction_price": stmt.excluded.auction_price,
                    "prev_close": stmt.excluded.prev_close,
                    "change_pct": stmt.excluded.change_pct,
                    "limit_up": stmt.excluded.limit_up,
                    "is_limit": stmt.excluded.is_limit,
                    "auction_volume": stmt.excluded.auction_volume,
                    "auction_amount": stmt.excluded.auction_amount,
                    "match_ratio": stmt.excluded.match_ratio,
                    "captured_at": stmt.excluded.captured_at,
                    "ingested_at": stmt.excluded.ingested_at,
                },
                where=(
                    AuctionDaily.auction_price.is_distinct_from(stmt.excluded.auction_price)
                    | AuctionDaily.auction_amount.is_distinct_from(stmt.excluded.auction_amount)
                ),
            )
            total += (await self._session.execute(stmt)).rowcount or 0
        return total

    #: `auction_frame` 幂等更新时参与「是否变化」判定的业务列（PK 之外）。
    #: `ingested_at` 不参与判定——只在业务列真的变了才刷新，重试同一帧不写库。
    _AUCTION_FRAME_COLUMNS = (
        "source_ts",
        "match_price",
        "match_volume",
        "match_amount",
        "unmatched_volume",
        "unmatched_side",
        "bid1_price",
        "bid1_volume",
        "ask1_price",
        "ask1_volume",
        "prev_close",
        "change_pct",
        "source",
    )

    async def upsert_frames(
        self,
        rows: Sequence[AuctionFrame],
        *,
        ingested_at: datetime,
    ) -> int:
        """竞价过程帧幂等落库：PK `(code, trade_date, captured_at)` 冲突即更新非 PK 列。

        同一帧重复写（调度重试、手工补采）不新增行；业务列没变时只判不写，返回 0。
        缺数据留 NULL（不写 0）。非法代码单行跳过并 warning，其余行照常写入。
        """
        if not rows:
            return 0
        normalized: list[tuple[str, AuctionFrame]] = []
        invalid = 0
        for row in rows:
            try:
                normalized.append((normalize_code(row.code), row))
            except InvalidArgument:
                invalid += 1
        if invalid:
            logger.warning(
                "auction_frame:%s：跳过 %d 行非法证券代码（其余 %d 行照常写入）",
                rows[0].trade_date,
                invalid,
                len(normalized),
            )
        if not normalized:
            return 0
        unique_rows = _dedupe_by(
            normalized,
            lambda item: (item[0], item[1].trade_date, item[1].captured_at),
            label=f"auction_frame:{normalized[0][1].trade_date}",
        )
        values = [
            {
                "code": code,
                "trade_date": row.trade_date,
                "captured_at": row.captured_at,
                **{column: getattr(row, column) for column in self._AUCTION_FRAME_COLUMNS},
                "ingested_at": row.ingested_at or ingested_at,
            }
            for code, row in unique_rows
        ]
        total = 0
        for chunk in _chunks(values):
            stmt = insert(AuctionFrameRow).values(chunk)
            excluded = stmt.excluded
            changed = None
            for column in self._AUCTION_FRAME_COLUMNS:
                cond = getattr(AuctionFrameRow, column).is_distinct_from(getattr(excluded, column))
                changed = cond if changed is None else changed | cond
            stmt = stmt.on_conflict_do_update(
                index_elements=[
                    AuctionFrameRow.code,
                    AuctionFrameRow.trade_date,
                    AuctionFrameRow.captured_at,
                ],
                set_={
                    **{column: getattr(excluded, column) for column in self._AUCTION_FRAME_COLUMNS},
                    "ingested_at": excluded.ingested_at,
                },
                where=changed,
            )
            total += int(cast(Any, await self._session.execute(stmt)).rowcount or 0)
        return total

    async def search_frames(
        self,
        *,
        trade_date: date,
        code: str | None = None,
        start_at: datetime | None = None,
        end_at: datetime | None = None,
        limit: int = 200,
    ) -> list[dict]:
        """按 `code + trade_date` 或 `trade_date + captured_at` 时间范围取帧序列。

        返回按 `captured_at` 升序的字典行。`code` 为空取当日全市场；时间范围两端都含。
        只读，不落审计。
        """
        stmt = select(AuctionFrameRow).where(AuctionFrameRow.trade_date == trade_date)
        if code is not None:
            stmt = stmt.where(AuctionFrameRow.code == normalize_code(code))
        if start_at is not None:
            stmt = stmt.where(AuctionFrameRow.captured_at >= start_at)
        if end_at is not None:
            stmt = stmt.where(AuctionFrameRow.captured_at <= end_at)
        stmt = stmt.order_by(AuctionFrameRow.captured_at).limit(limit)
        rows = (await self._session.execute(stmt)).scalars().all()
        return [
            {column.name: getattr(row, column.name) for column in AuctionFrameRow.__table__.columns}
            for row in rows
        ]

    # ------------------------------------------------------------------ 搜索与指数快照
    async def stock_name(self, code: str) -> str | None:
        """单只股票名称（读 `securities` 主数据）；查不到返回 None，不用代码冒充。"""
        stmt = select(Security.name).where(Security.code == normalize_code(code))
        return (await self._session.execute(stmt)).scalar_one_or_none()

    async def search_securities(self, q: str, limit: int = 20) -> list[dict]:
        """代码/名称/全拼/首字母模糊搜索，精确代码与首字母前缀优先。"""
        kw = (q or "").strip().lower()
        if not kw:
            return []
        sql = text(
            """
            select code, name, board, is_st, name_pinyin, name_initials,
                   case
                     when lower(code) = :kw then 0
                     when lower(name) = :kw then 1
                     when name_initials like :kw || '%' then 2
                     when name_pinyin like :kw || '%' then 3
                     when code like :kw || '%' then 4
                     else 5
                   end as rank
              from securities
             where lower(code) like '%' || :kw || '%'
                or lower(name) like '%' || :kw || '%'
                or name_pinyin like '%' || :kw || '%'
                or name_initials like '%' || :kw || '%'
             order by rank, length(name), code
             limit :limit
            """
        )
        rows = (await self._session.execute(sql, {"kw": kw, "limit": limit})).mappings().all()
        return [dict(row) for row in rows]

    async def search_sectors(
        self, q: str, *, kind: str | None = None, limit: int = 10
    ) -> list[dict]:
        """板块名/拼音搜索，附带最新一根资金流（涨跌幅与主力净流入）。"""
        kw = (q or "").strip().lower()
        if not kw:
            return []
        sql = text(
            """
            select m.board_code, m.board_name, m.kind, m.name_initials,
                   f.change_pct, f.main_net, f.trade_date
              from sector_meta m
              left join lateral (
                    select f.change_pct, f.main_net, f.trade_date
                      from sector_flow_daily f
                     where f.board_code = m.board_code
                     order by f.trade_date desc
                     limit 1
              ) f on true
             where (cast(:kind as text) is null or m.kind = :kind)
               and (lower(m.board_name) like '%' || :kw || '%'
                    or m.name_pinyin like '%' || :kw || '%'
                    or m.name_initials like '%' || :kw || '%'
                    or lower(m.board_code) like '%' || :kw || '%')
             order by
                   (f.trade_date is null),
                   case
                     when m.board_name = :kw then 0
                     when m.name_initials like :kw || '%' then 1
                     when m.name_pinyin like :kw || '%' then 2
                     else 3
                   end,
                   m.board_name
             limit :limit
            """
        )
        rows = (
            await self._session.execute(sql, {"kw": kw, "kind": kind, "limit": limit})
        ).mappings().all()
        return [dict(row) for row in rows]

    async def latest_index_bars(self, codes: Sequence[str]) -> dict[str, list[dict]]:
        """每个指数最近两根日线（算涨跌额与涨跌幅，给快照/全量指数列表的开高低）。"""
        if not codes:
            return {}
        sql = text(
            """
            select code, trade_date, open, high, low, close, change_pct, ingested_at
              from (
                select code, trade_date, open, high, low, close, change_pct, ingested_at,
                       row_number() over (partition by code order by trade_date desc) as rn
                  from index_kline
                 where code = any(:codes)
              ) t
             where rn <= 2
             order by code, trade_date asc
            """
        )
        rows = (await self._session.execute(sql, {"codes": list(codes)})).mappings().all()
        grouped: dict[str, list[dict]] = {}
        for row in rows:
            grouped.setdefault(row["code"], []).append(dict(row))
        return grouped

    async def latest_overseas(self) -> list[dict]:
        """每个外盘指数最近一根（含前收），涨跌幅用最近两根收盘价现算。

        历史导入的数据 `change_pct` 是百分数、实时采集写的是比例，
        直接读会差 100 倍；这里统一用 close/prev_close-1 得到比例。
        """
        sql = text(
            """
            select secid, us_date, open, high, low, close, volume, amount, ingested_at, rn
              from (
                select secid, us_date, open, high, low, close, volume, amount, ingested_at,
                       row_number() over (partition by secid order by us_date desc) as rn
                  from overseas_kline
              ) t
             where rn <= 2
             order by secid, us_date desc
            """
        )
        rows = (await self._session.execute(sql)).mappings().all()
        latest: dict[str, dict] = {}
        for row in rows:
            item = latest.setdefault(
                row["secid"],
                {
                    "secid": row["secid"],
                    "us_date": row["us_date"],
                    "open": row["open"],
                    "high": row["high"],
                    "low": row["low"],
                    "close": row["close"],
                    "volume": row["volume"],
                    "amount": row["amount"],
                    "ingested_at": row["ingested_at"],
                    "prev_close": None,
                    "change_pct": None,
                },
            )
            if row["rn"] == 2 and item.get("close") is not None and row["close"]:
                try:
                    item["prev_close"] = float(row["close"])
                    item["change_pct"] = float(item["close"]) / float(row["close"]) - 1
                except (ArithmeticError, TypeError, ValueError):
                    item["prev_close"] = None
                    item["change_pct"] = None
        return list(latest.values())

    async def overseas_bars(
        self, secids: Sequence[str], *, count: int | None = 1
    ) -> dict[str, list[dict]]:
        """每个 secid 最近 `count+1` 根日线，按 secid 分组、日期升序。

        多取一根是给用例算 `pct_chg` 用的：库里的 `change_pct` 历史行是百分数、
        实时行是比例（见 `latest_overseas` 的注释），所以涨跌幅一律用收盘价现算。
        """
        if not secids or (count is not None and count < 1):
            return {}
        sql = text(
            """
            select secid, us_date, open, high, low, close, volume, amount,
                   change_pct, ingested_at, rn
              from (
                select secid, us_date, open, high, low, close, volume, amount,
                       change_pct, ingested_at,
                       row_number() over (partition by secid order by us_date desc) as rn
                  from overseas_kline
                 where secid = any(:secids)
              ) t
             where rn <= coalesce(:limit, rn)
             order by secid, us_date asc
            """
        )
        rows = (
            await self._session.execute(
                sql, {"secids": list(secids), "limit": None if count is None else count + 1}
            )
        ).mappings().all()
        grouped: dict[str, list[dict]] = {}
        for row in rows:
            grouped.setdefault(row["secid"], []).append(dict(row))
        return grouped

    async def sync_security_master(
        self, rows: Sequence[SecurityMaster], *, as_of_date: date, ingested_at: datetime
    ) -> SecuritySyncResult:
        """落证券主数据：新代码拿到上市日才插；已有行刷新维度 + 只补 NULL 上市日 + 刷股本。

        四条硬约束：
        1. `listed_date` 只在**库内为 NULL** 时写；已有非空值一律不覆盖，上游不一致只报告；
        2. 上游是新代码但没给上市日（待上市/申购中）就不入库——不插半成品主数据，
           避免 kline 采集把它当成「已上市」；
        3. 股本同样只在上游有值时才写，绝不拿 NULL 覆盖已有值；
        4. 已有行的 `name / market / board / is_st` 必须刷新（改名/戴帽脱帽/板块调整要生效），
           但 `status` 与已有非空 `listed_date` 不碰；`board` 上游为 NULL 时保留旧值，
           不拿「没给」覆盖「有」。

        整表读一次现状：`securities` 5900 行量级，读一次比逐只 EXISTS 便宜；也正因为是
        读-算-写，同一进程内的并发调用不会互相踩，跨进程仍是 at-least-once（写操作本身幂等）。
        刷新只对**真正变化**的行发 UPDATE，所以同一份上游数据重跑是干净的 0 行。
        """
        if not rows:
            return SecuritySyncResult()
        from app.shared.kernel.pinyin import pinyin_of

        securities = cast(Table, Security.__table__)
        current: dict[str, dict] = {}
        for db_row in (
            await self._session.execute(
                select(
                    Security.code,
                    Security.name,
                    Security.market,
                    Security.board,
                    Security.is_st,
                    Security.name_pinyin,
                    Security.name_initials,
                    Security.listed_date,
                )
            )
        ).all():
            # 用位置列而非 `.mappings()`：仓储单测常见的 fake session 只实现 `.all()`，
            # 返回元组；这里只读固定列顺序，位置索引足够且不依赖 Row 的映射能力。
            current[str(db_row[0])] = {
                "code": str(db_row[0]),
                "name": db_row[1],
                "market": db_row[2],
                "board": db_row[3],
                "is_st": db_row[4],
                "name_pinyin": db_row[5],
                "name_initials": db_row[6],
                "listed_date": db_row[7],
            }
        inserts: list[dict] = []
        inserted_by_code: dict[str, date] = {}
        inserted_with_float: set[str] = set()
        fills: list[dict] = []
        listed_filled: list[tuple[str, date]] = []
        conflicts: list[tuple[str, date, date]] = []
        skipped: list[str] = []
        float_updates: list[dict] = []
        detail_updates: list[dict] = []
        changed_name = changed_market = changed_board = changed_st = 0
        for row in rows:
            db = current.get(row.code)
            if db is None:
                if row.listed_date is None:
                    skipped.append(row.code)
                    continue
                full, initials = pinyin_of(row.name)
                inserts.append(
                    {
                        "code": row.code,
                        "name": row.name,
                        "market": row.market,
                        "board": row.board,
                        "is_st": row.is_st,
                        "name_pinyin": full,
                        "name_initials": initials,
                        "listed_date": row.listed_date,
                        "status": "active",
                        "float_shares": row.float_shares,
                        "float_shares_as_of": as_of_date if row.float_shares is not None else None,
                        "ingested_at": ingested_at,
                    }
                )
                inserted_by_code[row.code] = row.listed_date
                if row.float_shares is not None:
                    inserted_with_float.add(row.code)
                continue
            if row.float_shares is not None:
                float_updates.append(
                    {
                        "b_code": row.code,
                        "b_float_shares": row.float_shares,
                        "b_float_shares_as_of": as_of_date,
                        "b_ingested_at": ingested_at,
                    }
                )
            name_changed = row.name != db["name"]
            market_changed = row.market != db["market"]
            # `board` 是可选列：上游偶发半行/停牌票会给空，保留旧值比清空更可信。
            board_changed = row.board is not None and row.board != db["board"]
            st_changed = bool(row.is_st) != bool(db["is_st"])
            pinyin_missing = db["name_pinyin"] is None or db["name_initials"] is None
            if name_changed or market_changed or board_changed or st_changed or pinyin_missing:
                if name_changed or pinyin_missing:
                    full, initials = pinyin_of(row.name)
                else:
                    full, initials = db["name_pinyin"], db["name_initials"]
                detail_updates.append(
                    {
                        "b_code": row.code,
                        "b_name": row.name,
                        "b_name_pinyin": full,
                        "b_name_initials": initials,
                        "b_market": row.market,
                        "b_board": row.board if row.board is not None else db["board"],
                        "b_is_st": bool(row.is_st),
                        "b_ingested_at": ingested_at,
                    }
                )
                changed_name += int(name_changed)
                changed_market += int(market_changed)
                changed_board += int(board_changed)
                changed_st += int(st_changed)
            # 上市日只补空，逻辑与维度刷新互不依赖：上游没给上市日时继续按冲突/补空规则走。
            db_listed = db["listed_date"]
            if row.listed_date is None:
                continue
            if db_listed is None:
                fills.append(
                    {
                        "b_code": row.code,
                        "b_listed_date": row.listed_date,
                        "b_ingested_at": ingested_at,
                    }
                )
                listed_filled.append((row.code, row.listed_date))
            elif db_listed != row.listed_date:
                conflicts.append((row.code, db_listed, row.listed_date))

        inserted: tuple[tuple[str, date], ...] = ()
        done: set[str] = set()
        if inserts:
            # 冲突即忽略：另一个进程可能刚插了同一只票。那种情况下本轮不改它（不覆盖别人的值），
            # 上市日/股本/维度留给下一轮增量补齐。
            #
            # 必须分批：首次全量同步是 ~5900 行 × 12 列 = 7 万+ 个绑定参数，一次塞进
            # asyncpg 会炸 `InterfaceError: number of query arguments cannot exceed 32767`
            # （增量只有几十只，所以以前侥幸没炸）。每块行数按列数反推，不依赖 _CHUNK 默认值。
            rows_per_chunk = max(1, _MAX_BIND_PARAMS // len(inserts[0]))
            for chunk in _chunks(inserts, size=rows_per_chunk):
                returned = await self._session.scalars(
                    insert(securities)
                    .values(chunk)
                    .on_conflict_do_nothing(index_elements=[securities.c.code])
                    .returning(securities.c.code)
                )
                done.update(returned.all())
            inserted = tuple(
                (code, listed) for code, listed in inserted_by_code.items() if code in done
            )

        if detail_updates:
            # 只写真正变化的行：重跑同一份上游数据不会把 ingested_at 刷新成「今天又采到了」。
            # 走 Core Table 的 executemany update（where 的值在参数里，不回读 ORM 对象）。
            await self._session.execute(
                securities.update()
                .where(securities.c.code == bindparam("b_code"))
                .values(
                    name=bindparam("b_name"),
                    name_pinyin=bindparam("b_name_pinyin"),
                    name_initials=bindparam("b_name_initials"),
                    market=bindparam("b_market"),
                    board=bindparam("b_board"),
                    is_st=bindparam("b_is_st"),
                    ingested_at=bindparam("b_ingested_at"),
                ),
                detail_updates,
            )

        if float_updates:
            # 走 Core Table 的 update：ORM 实体的 executemany update 会被当成「按主键批量 UPDATE」，
            # 而这里的 where 是 `code == :b_code`（值在参数里），并且不回读 ORM 对象。
            await self._session.execute(
                securities.update()
                .where(securities.c.code == bindparam("b_code"))
                .values(
                    float_shares=bindparam("b_float_shares"),
                    float_shares_as_of=bindparam("b_float_shares_as_of"),
                    ingested_at=bindparam("b_ingested_at"),
                ),
                float_updates,
            )

        if fills:
            # 关键：`listed_date IS NULL` 同时在 SQL 里兜一道。就算上面的现状快照过时了，
            # 这条 update 也只会命中空值行——非空上市日永远不会被覆盖。
            await self._session.execute(
                securities.update()
                .where(
                    securities.c.code == bindparam("b_code"),
                    securities.c.listed_date.is_(None),
                )
                .values(
                    listed_date=bindparam("b_listed_date"),
                    ingested_at=bindparam("b_ingested_at"),
                ),
                fills,
            )

        return SecuritySyncResult(
            upstream=len(rows),
            inserted=inserted,
            # 覆盖率分子必须包含新 INSERT 行：空库首次全量全是 INSERT，只数 UPDATE 会让
            # 一次完整成功被误判成 partial，周更当天反复重拉全市场。
            float_updated=len(float_updates)
            + sum(1 for code in inserted_with_float if code in done),
            listed_filled=tuple(listed_filled),
            listed_conflicts=tuple(conflicts),
            skipped_no_date=tuple(skipped),
            listed_null_before=sum(
                1 for value in current.values() if value["listed_date"] is None
            ),
            changed_name=changed_name,
            changed_market=changed_market,
            changed_board=changed_board,
            changed_st=changed_st,
        )

    async def sync_security_status(
        self,
        rows: Sequence[SecurityMaster],
        *,
        complete: bool,
        as_of_date: date,
        ingested_at: datetime,
    ) -> SecurityStatusSyncResult:
        """盘前风险警示板快照 → `securities.is_st`（+ 名称）。

        安全规则（设计 §4.2）：命中行置 `is_st=true` 永远安全；把「库里是 ST、本次
        没出现」置 false **只在列表完整时**做。上游失败/截断时 `complete=False`，
        本轮只置 true、不清 false——一次抖动把全市场 ST 洗成非 ST 是静默漏排，
        比漏更新更严重。

        只刷新 `name`（命中行可能戴帽改名）和 `is_st`；`market/board` 不在这里动，
        留给 15:06 的全量 `security-master`。`status` 永不碰。
        """
        if not rows:
            return SecurityStatusSyncResult(upstream=0, complete=complete)
        from app.shared.kernel.pinyin import pinyin_of

        securities = cast(Table, Security.__table__)
        incoming = {row.code: row for row in rows}
        current: dict[str, dict] = {}
        for item in (
            await self._session.execute(
                select(
                    Security.code,
                    Security.name,
                    Security.name_pinyin,
                    Security.name_initials,
                    Security.is_st,
                    Security.status,
                ).where(
                    or_(
                        Security.code.in_(incoming),
                        Security.is_st.is_(True),
                    )
                )
            )
        ).all():
            current[str(item[0])] = {
                "code": str(item[0]),
                "name": item[1],
                "name_pinyin": item[2],
                "name_initials": item[3],
                "is_st": item[4],
                "status": item[5],
            }

        updates: list[dict] = []
        observations: list[StockStatusObservation] = []
        skipped: list[str] = []
        st_set_true = 0
        for code, row in incoming.items():
            db = current.get(code)
            if db is None or db["status"] != "active":
                skipped.append(code)
                continue
            name_changed = row.name != db["name"]
            st_changed = bool(row.is_st) != bool(db["is_st"])
            if name_changed or st_changed:
                if name_changed:
                    full, initials = pinyin_of(row.name)
                else:
                    full, initials = db["name_pinyin"], db["name_initials"]
                updates.append(
                    {
                        "b_code": code,
                        "b_name": row.name,
                        "b_name_pinyin": full,
                        "b_name_initials": initials,
                        "b_is_st": bool(row.is_st),
                        "b_ingested_at": ingested_at,
                    }
                )
                st_set_true += int(row.is_st and not db["is_st"])
            observations.append(
                StockStatusObservation(code=code, name=row.name, is_st=bool(row.is_st))
            )

        st_cleared = 0
        if complete:
            # 完整列表下，库里是 ST 但本次没出现的票：只改 is_st，名称保留到 15:06
            # 全量刷新（ST-only 接口不返回脱帽票的新名字，不猜）。
            for code, db in current.items():
                if code in incoming or not db["is_st"] or db["status"] != "active":
                    continue
                updates.append(
                    {
                        "b_code": code,
                        "b_name": db["name"],
                        "b_name_pinyin": db["name_pinyin"],
                        "b_name_initials": db["name_initials"],
                        "b_is_st": False,
                        "b_ingested_at": ingested_at,
                    }
                )
                observations.append(
                    StockStatusObservation(code=code, name=db["name"], is_st=False)
                )
                st_cleared += 1

        if updates:
            await self._session.execute(
                securities.update()
                .where(securities.c.code == bindparam("b_code"))
                .values(
                    name=bindparam("b_name"),
                    name_pinyin=bindparam("b_name_pinyin"),
                    name_initials=bindparam("b_name_initials"),
                    is_st=bindparam("b_is_st"),
                    ingested_at=bindparam("b_ingested_at"),
                ),
                updates,
            )

        return SecurityStatusSyncResult(
            upstream=len(rows),
            complete=complete,
            updated=len(updates),
            st_set_true=st_set_true,
            st_cleared=st_cleared,
            observations=tuple(observations),
            skipped_unknown=tuple(skipped),
        )

    async def apply_stock_status_history(
        self,
        observations: Sequence[StockStatusObservation],
        *,
        trade_date: date,
        previous_trade_date: date,
        source: str,
        observed_at: datetime,
        ingested_at: datetime,
    ) -> StockStatusHistoryResult:
        """把「本次观测到的 (name, is_st)」合并进 ST 历史区间。

        - 无开放区间：首次观测插 `bootstrap`（有历史行、只是异常缺开放区间时记 `observed`）；
        - 状态/名称任一变化：旧区间 `end_date = 上一交易日`（开区间右端），再插新区间；
        - 同一观测日重复观测（08:30 ST-only 后 15:06 全量纠正名称）：原地更新，不新增行；
        - 状态与名称都没变：只刷新 `observed_at / ingested_at`（健康检查据此判新鲜度），
          不新增行。
        每只票最多一个开放区间由 `ux_status_history_open` 兜底；写入顺序固定「先关后开」。
        """
        if not observations:
            return StockStatusHistoryResult()
        hist = cast(Table, StockStatusHistory.__table__)
        latest: dict[str, StockStatusObservation] = {}
        for item in observations:
            latest[item.code] = item
        codes = list(latest)

        active = set(
            (
                await self._session.scalars(
                    select(Security.code).where(
                        Security.code.in_(codes),
                        Security.status == "active",
                    )
                )
            ).all()
        )
        unknown = tuple(code for code in codes if code not in active)
        codes = [code for code in codes if code in active]
        if not codes:
            return StockStatusHistoryResult(skipped_unknown=unknown)

        has_history = set(
            (
                await self._session.scalars(
                    select(hist.c.code).where(hist.c.code.in_(codes)).distinct()
                )
            ).all()
        )
        open_rows = (
            await self._session.execute(
                select(
                    hist.c.code,
                    hist.c.start_date,
                    hist.c.name,
                    hist.c.is_st,
                ).where(hist.c.code.in_(codes), hist.c.end_date.is_(None))
            )
        ).all()
        open_by_code = {
            str(row[0]): {
                "code": str(row[0]),
                "start_date": row[1],
                "name": row[2],
                "is_st": row[3],
            }
            for row in open_rows
        }

        closes: list[dict] = []
        inserts: list[dict] = []
        corrections: list[dict] = []
        heartbeats: list[dict] = []
        bootstrapped = opened = closed = updated = unchanged = 0
        for code in codes:
            item = latest[code]
            current = open_by_code.get(code)
            if current is None:
                is_bootstrap = code not in has_history
                inserts.append(
                    {
                        "code": code,
                        "start_date": trade_date,
                        "end_date": None,
                        "is_st": item.is_st,
                        "name": item.name,
                        "source": "bootstrap" if is_bootstrap else source,
                        "observed_at": observed_at,
                        "ingested_at": ingested_at,
                    }
                )
                opened += 1
                bootstrapped += int(is_bootstrap)
                continue
            if bool(current["is_st"]) == item.is_st and current["name"] == item.name:
                heartbeats.append(
                    {
                        "b_code": code,
                        "b_observed_at": observed_at,
                        "b_ingested_at": ingested_at,
                    }
                )
                unchanged += 1
                continue
            if current["start_date"] == trade_date:
                corrections.append(
                    {
                        "b_code": code,
                        "b_start_date": trade_date,
                        "b_is_st": item.is_st,
                        "b_name": item.name,
                        "b_source": source,
                        "b_observed_at": observed_at,
                        "b_ingested_at": ingested_at,
                    }
                )
                updated += 1
                continue
            # 开区间右端不含当天：旧状态在「上一交易日」收盘结束。
            # 防御：开放区间起点晚于上一交易日（历史数据异常）时至少保证 end >= start。
            end_date = max(previous_trade_date, current["start_date"])
            closes.append({"b_code": code, "b_end_date": end_date})
            inserts.append(
                {
                    "code": code,
                    "start_date": trade_date,
                    "end_date": None,
                    "is_st": item.is_st,
                    "name": item.name,
                    "source": source,
                    "observed_at": observed_at,
                    "ingested_at": ingested_at,
                }
            )
            closed += 1
            opened += 1

        if closes:
            await self._session.execute(
                hist.update()
                .where(
                    hist.c.code == bindparam("b_code"),
                    hist.c.end_date.is_(None),
                )
                .values(end_date=bindparam("b_end_date")),
                closes,
            )
        if inserts:
            # 首次 bootstrap / 同日已有行（人工区间或 08:30 先开的）都走 upsert：
            # 冲突键就是主键，重复跑同一观测日不会炸、也不会多一行。
            rows_per_chunk = max(1, _MAX_BIND_PARAMS // len(inserts[0]))
            for chunk in _chunks(inserts, size=rows_per_chunk):
                stmt = insert(hist).values(chunk)
                await self._session.execute(
                    stmt.on_conflict_do_update(
                        index_elements=[hist.c.code, hist.c.start_date],
                        set_={
                            "end_date": stmt.excluded.end_date,
                            "is_st": stmt.excluded.is_st,
                            "name": stmt.excluded.name,
                            "source": stmt.excluded.source,
                            "observed_at": stmt.excluded.observed_at,
                            "ingested_at": stmt.excluded.ingested_at,
                        },
                    )
                )
        if corrections:
            await self._session.execute(
                hist.update()
                .where(
                    hist.c.code == bindparam("b_code"),
                    hist.c.start_date == bindparam("b_start_date"),
                )
                .values(
                    is_st=bindparam("b_is_st"),
                    name=bindparam("b_name"),
                    source=bindparam("b_source"),
                    observed_at=bindparam("b_observed_at"),
                    ingested_at=bindparam("b_ingested_at"),
                ),
                corrections,
            )
        if heartbeats:
            await self._session.execute(
                hist.update()
                .where(
                    hist.c.code == bindparam("b_code"),
                    hist.c.end_date.is_(None),
                )
                .values(
                    observed_at=bindparam("b_observed_at"),
                    ingested_at=bindparam("b_ingested_at"),
                ),
                heartbeats,
            )

        return StockStatusHistoryResult(
            bootstrapped=bootstrapped,
            opened=opened,
            closed=closed,
            updated=updated,
            unchanged=unchanged,
            skipped_unknown=unknown,
        )

    async def commit(self) -> None:
        await self._session.commit()

    # ---------------------------------------------------------- 盘中特征只读查询（item 633）
    async def sector_flow_tick_turnover(
        self, *, captured_at: datetime
    ) -> tuple[Decimal | None, int]:
        """某一拍全市场快照的成交额合计（元）与代码数；该拍不存在返回 ``(None, 0)``。

        `sector_flow_tick.amount` 是每只个股**当日累计成交额**，SUM 即全市场近似成交额；
        没有任何行时直接判不可用（不把空和当 0）。
        """
        row = (
            await self._session.execute(
                select(
                    func.count(SectorFlowTick.code), func.sum(SectorFlowTick.amount)
                ).where(SectorFlowTick.captured_at == captured_at)
            )
        ).one()
        count = int(row[0] or 0)
        total = Decimal(row[1]) if row[1] is not None else None
        if count == 0 or total is None:
            return None, 0
        return total, count

    async def recent_quote_ticks(
        self,
        code: str,
        *,
        since: datetime,
        until: datetime | None = None,
        limit: int = 600,
    ) -> list[dict]:
        """单票窗口内最近 N 拍行情（按 ``ts`` 升序）；``price`` 为空的行不返回。"""
        stmt = select(QuoteTick).where(QuoteTick.code == code, QuoteTick.ts >= since)
        if until is not None:
            stmt = stmt.where(QuoteTick.ts <= until)
        rows = (
            (await self._session.execute(stmt.order_by(QuoteTick.ts.desc()).limit(limit)))
            .scalars()
            .all()
        )
        rows.reverse()
        return [
            {
                "ts": row.ts,
                "price": row.price,
                "change_pct": row.change_pct,
                "volume": row.volume,
                "amount": row.amount,
                "ingested_at": row.ingested_at,
                "source": row.source,
            }
            for row in rows
            if row.price is not None
        ]

    async def recent_quote_books(
        self,
        code: str,
        *,
        since: datetime,
        until: datetime | None = None,
        limit: int = 120,
    ) -> list[dict]:
        """单票窗口内最近 N 盘五档（``ts`` 升序）；缺档按连续有效档截断，不补 0。"""
        stmt = select(QuoteBook).where(QuoteBook.code == code, QuoteBook.ts >= since)
        if until is not None:
            stmt = stmt.where(QuoteBook.ts <= until)
        rows = (
            (await self._session.execute(stmt.order_by(QuoteBook.ts.desc()).limit(limit)))
            .scalars()
            .all()
        )
        rows.reverse()
        return [
            {"ts": row.ts, "asks": _book_side(row, "ask"), "bids": _book_side(row, "bid")}
            for row in rows
        ]

    async def sector_member_codes(self, board_code: str, *, limit: int = 5000) -> list[str]:
        """板块成分股代码列表（只取 code，不拉日线；板块联动判定龙头/跟随用）。"""
        rows = await self._session.execute(
            select(SectorMember.code)
            .where(SectorMember.board_code == board_code)
            .order_by(SectorMember.code)
            .limit(limit)
        )
        return [row[0] for row in rows.all()]


def _book_side(row: QuoteBook, side: str) -> list[tuple[Decimal, int]]:
    """把五档平铺列还原成从一档起的连续有效档 ``[(price, vol), ...]``。"""
    levels: list[tuple[Decimal, int]] = []
    for index in range(1, 6):
        price = getattr(row, f"{side}{index}_price")
        volume = getattr(row, f"{side}{index}_vol")
        if price is None or volume is None:
            break
        levels.append((price, volume))
    return levels
