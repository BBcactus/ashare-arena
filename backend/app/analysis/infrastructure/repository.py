"""analysis 域仓储：读 marketdata 事实 + 读写 `candidates`。"""
from __future__ import annotations

import logging
from datetime import date, datetime
from typing import Any

from sqlalchemy import Boolean, Date, Integer, column, delete, func, literal_column, select, table
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from app.analysis.application.scoring import LHB_BACKFILL_ANCHOR_TIME, CandidateSource
from app.analysis.domain.scoring import is_scoring_concept
from app.analysis.infrastructure.models import CandidateRow
from app.marketdata.domain.gap import LHB_DATA_POINT, PARTIAL_GAP_CODE

# 选主判据取 domain 纯函数（第 3 轮评审 P2：infra 读侧 import 另一域的
# application 转口是反向依赖，转口只留给 application 调用方）。
from app.marketdata.domain.lhb_primary import select_primary_trade_id
from app.shared.infra.columns import AMOUNT, RATIO, TEXT, TZ
from app.shared.kernel.errors import InvalidArgument
from app.shared.kernel.time import combine_cn, to_cn
from app.shared.kernel.trading_rules import normalize_code

#: 概念成员上限：超过它的概念是「选股标签」而不是题材（专精特新 1253 只、
#: 央国企改革 1451 只、新能源车 726 只仍算题材），不参与主线共振计分。
CONCEPT_MAX_MEMBERS = 900

# -- 跨域只读投影（analysis → marketdata）：列名与对端表一致，不 import 对端 ORM -------
# 跨域只读的约定是 `table()` + 最小列投影（layering.md「跨域怎么办·只读」）：
# import 对端 models 会把对方的 SQLAlchemy 元数据拖进来。本文件只用「装配 CandidateSource」
# 需要的列；类型逐列对齐 marketdata 模型（`app/shared/infra/columns.py` 的共享精度别名：
# 金额 Numeric(18,2) / 比例 Numeric(7,4) / 文本 Text / 时间 timestamptz）。
# 类型声明用于契约与方言无关性（Postgres/asyncpg 运行时不依赖它）；`column()`（TableClause）
# 不承载 nullable，可空性以对端模型为准（本文件只读投影，不建表）。
_EMOTION_DAILY = table(
    "emotion_daily",
    column("trade_date", Date),
    column("max_board", Integer),
)
_ZT_POOL = table(
    "zt_pool",
    column("code", TEXT),
    column("trade_date", Date),
    column("name", TEXT),
    column("limit_days", Integer),
    column("first_limit_time", TZ),
    column("seal_amount", AMOUNT),
    column("seal_ratio", RATIO),
    column("float_cap", AMOUNT),
    column("break_count", Integer),
    column("turnover_pct", RATIO),
    column("sector", TEXT),
)
_STOCK_FLOW = table(
    "stock_flow",
    column("code", TEXT),
    column("trade_date", Date),
    column("main_pct", RATIO),
    column("main_net", AMOUNT),
)
_STOCK_THEME = table(
    "stock_theme",
    column("code", TEXT),
    column("trade_date", Date),
    column("industry", TEXT),
    column("themes", JSONB),
)
# 派生统计只在「primary 记录缺失但派生行存在」时用作「该票确实上过榜」的存在性判据；
# 四净额（inst/north/active/normal）**不投影**——评分不用它（active 恒 NULL、normal 含 active，
# 相加即双计），装配进 `row["lhb"]` 也没有任何消费方（2026-12-08 P17 修复轮核实删除，
# 要四净额走 `lhb_stock_stat` 直查或 `dragon_tiger_get`）。
_LHB_STOCK_STAT = table(
    "lhb_stock_stat",
    column("trade_date", Date),
    column("code", TEXT),
)
# 龙虎榜计分信号（v6）：只取 primary 记录。同一 (trade_date, code) 可能有「日涨幅偏离」
# 「连续三日」等多条记录，金额**不可跨 trade_id 相加**（见 marketdata 的 LhbRecord 注释），
# primary 保证每票每日一条；primary 异常日（每 (trade_date, code) ≥2 条）不再按行序折叠，
# 与派生/展示共用 `select_primary_trade_id`（|净额| 降序 + trade_id 升序，C 路线评审 F4）。多日榜的 net_buy / accum_amount
# 是同一条记录的区间累计（区间天数 1/2/3 不等），比值同窗可比。`reason` 只用于给评分
# 理由标注窗口（连续榜累计 / 单日榜，判据见 analysis 域 `lhb_window_text`），不参与计分。
_LHB_RECORD = table(
    "lhb_record",
    column("trade_date", Date),
    column("trade_id", TEXT),
    column("code", TEXT),
    column("net_buy", AMOUNT),
    column("accum_amount", AMOUNT),
    column("reason", TEXT),
    column("is_primary", Boolean),
    # 补扫窗口的新鲜度判据（`SqlLhbBackfillRepository`）：primary 行的入库时刻。
    column("ingested_at", TZ),
)
# 采集缺口表（跨域只读投影）：LHB 的 partial 收口行挂在这（data_point=lhb,
# code=partial）。评分/补扫的「已发布」判据必须与采集侧 `lhb_landed` 读同一事实源
# ——只看 primary 行存在会把「部分落库」误判成「完整发布」（C 路线评审 F1）。
_MARKET_DATA_GAP = table(
    "market_data_gap",
    column("trade_date", Date),
    column("data_point", TEXT),
    column("code", TEXT),
    column("resolved_at", TZ),
)


def lhb_partial_open_exists(record_table):
    """相关 EXISTS：`record_table` 所在行当日有未收口的 lhb partial 缺口行。

    评分侧 `recent_lhb_dates` 与筛选侧 collected 共用（C 片第 2 轮 G-1）——
    「当日龙虎榜是否完整」只看 `SyncLhb` 写的同一批 partial 行，一套事实一个口径。
    """
    return (
        select(literal_column("1"))
        .select_from(_MARKET_DATA_GAP)
        .where(
            _MARKET_DATA_GAP.c.trade_date == record_table.c.trade_date,
            _MARKET_DATA_GAP.c.data_point == LHB_DATA_POINT,
            _MARKET_DATA_GAP.c.code == PARTIAL_GAP_CODE,
            _MARKET_DATA_GAP.c.resolved_at.is_(None),
        )
        .correlate(record_table)
        .exists()
    )


async def _lhb_partial_open(session: AsyncSession, trade_date: date) -> bool:
    """该交易日是否有未收口的 lhb partial 缺口行（只读探测，口径见 `domain/gap.py`）。"""
    found = await session.execute(
        select(_MARKET_DATA_GAP.c.trade_date)
        .where(
            _MARKET_DATA_GAP.c.trade_date == trade_date,
            _MARKET_DATA_GAP.c.data_point == LHB_DATA_POINT,
            _MARKET_DATA_GAP.c.code == PARTIAL_GAP_CODE,
            _MARKET_DATA_GAP.c.resolved_at.is_(None),
        )
        .limit(1)
    )
    return found.first() is not None


_SECTOR_MEMBER = table(
    "sector_member",
    column("board_code", TEXT),
    column("code", TEXT),
)
_SECTOR_META = table(
    "sector_meta",
    column("board_code", TEXT),
    column("kind", TEXT),
    column("board_name", TEXT),
)
# 历史日的 as-of 成分快照（`sector_member_snapshot_batch` 元数据 + `sector_member_snapshot`
# 成员明细）：补扫重算历史日时概念维必须用「交易日 15:35 计划首评时点的观测」，禁止用
# 当前 sector_member 倒填（模型注释与 `marketdata.domain.sector_history` 的口径；写入口
# `snapshot_sector_members` 在同一事务里落 batch + 明细）。`expected_boards` 是写入时该
# kind 的板块总数，用于完整性判定（同 kind 下所有行一致且板块数 = 该值才算完整快照）。
_SECTOR_SNAPSHOT_BATCH = table(
    "sector_member_snapshot_batch",
    column("board_code", TEXT),
    column("snapshot_date", Date),
    column("board_name", TEXT),
    column("kind", TEXT),
    column("expected_boards", Integer),
    column("as_of", TZ),
)
_SECTOR_SNAPSHOT_MEMBER = table(
    "sector_member_snapshot",
    column("board_code", TEXT),
    column("snapshot_date", Date),
    column("code", TEXT),
)


def _time_of(value: Any):
    """timestamptz → 北京时间 `time`；None 保留 None。"""
    return to_cn(value).time() if value is not None else None


def _norm_code(code: str | None) -> str:
    """读侧统一归一 code（C 路线评审 F2）。

    `lhb_record.code` 是 raw 列（写入口按 `LhbDetail.code` 原样写、不做归一，见
    docs/data-model.md），非东财导入 / 回放 / 未来适配器可能留下 `sh600000` /
    `600000` 混写形态。评分装配的 join / dict 键必须统一过 `normalize_code`，
    否则同票混写日候选命中失败按真 0 计。非法值（理论不该出现在库里）不抛，
    按原样当 key——读侧不能因一行脏数据打挂整轮评分。
    """
    if not code:
        return ""
    try:
        return normalize_code(code)
    except InvalidArgument:
        return code


logger = logging.getLogger(__name__)


def _fold_by_norm(rows: list, *, label: str, trade_date: date) -> dict[str, Any]:
    """按归一 code 折叠读侧行，**确定性择一并点名冲突**（C 片第 2 轮补单#1，P1）。

    旧形态 `{_norm_code(row.code): row for ...}` 在混写日（同票 `600000` /
    `sh600000` 两行业务列不同）由 dict 覆盖语义决定结果——「最后读到的那条」赢，
    而查询没有 order_by，DB 返回序不保证，评分/筛选可能日间漂移到不同行且全程
    静默。规则：调用方查询必须带 `order_by(<表>.c.code.asc())`，同归一键保留
    **raw code 字典序最小**的首行（确定、可复现），冲突键计数并 warning 点名，
    让「静默合并」变成「可见的已定择一」。
    """
    out: dict[str, Any] = {}
    dup: list[str] = []
    for row in rows:
        key = _norm_code(row.code)
        if key in out:
            if key not in dup:
                dup.append(key)
            continue
        out[key] = row
    if dup:
        logger.warning(
            "读侧 %s %s 归一键混写冲突 %d 个（按 raw code 升序保留首行，业务值差异被折叠）：%s",
            label,
            trade_date,
            len(dup),
            "、".join(dup[:10]),
        )
    return out


def _lhb_block(record: Any, stat: Any, *, published: bool) -> dict[str, Any] | None:
    """装配单票 LHB 块，三态与 ``score_lhb`` 的契约一致（不 import 对方 ORM，只碰投影行）。

    - 榜单未发布：``{"published": False}``——全池一致，评分侧据此写 gap 理由；
    - 已发布、该票未上榜：``None``——真 0；
    - 已上榜（primary 记录或派生统计任一存在）：只带计分字段 ``net_buy`` / ``accum_amount``
      与窗口判据 ``reason``（取 primary 记录；派生行只在记录缺失时作存在性判据，此时
      三者均为 None → gap 理由 / 按单日处理并注明）。
      四净额不装配（无消费方，见投影处注释）。
    """
    if not published:
        return {"published": False}
    if record is None and stat is None:
        return None
    return {
        "published": True,
        "net_buy": record.net_buy if record is not None else None,
        "accum_amount": record.accum_amount if record is not None else None,
        "reason": record.reason if record is not None else None,
    }


class SqlCandidateSource:
    """装配某交易日打分所需的全部事实。"""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def load(
        self, trade_date: date, *, concept_as_of: date | None = None
    ) -> CandidateSource | None:
        max_board = await self._session.scalar(
            select(_EMOTION_DAILY.c.max_board).where(_EMOTION_DAILY.c.trade_date == trade_date)
        )
        if max_board is None:
            return None

        pool = (
            await self._session.execute(
                select(_ZT_POOL).where(_ZT_POOL.c.trade_date == trade_date)
            )
        ).all()
        if not pool:
            return None

        # 补单#1（P1）：flows/themes/lhbs 折叠确定性 + 冲突点名——`order_by(code)`
        # 后按 raw code 升序保留首行（规则见 `_fold_by_norm`），不再由 DB 返回序
        # 决定「谁覆盖谁」，混写冲突不再静默。
        flows = _fold_by_norm(
            list(
                (
                    await self._session.execute(
                        select(_STOCK_FLOW)
                        .where(_STOCK_FLOW.c.trade_date == trade_date)
                        .order_by(_STOCK_FLOW.c.code.asc())
                    )
                ).all()
            ),
            label="stock_flow",
            trade_date=trade_date,
        )
        themes = _fold_by_norm(
            list(
                (
                    await self._session.execute(
                        select(_STOCK_THEME)
                        .where(_STOCK_THEME.c.trade_date == trade_date)
                        .order_by(_STOCK_THEME.c.code.asc())
                    )
                ).all()
            ),
            label="stock_theme",
            trade_date=trade_date,
        )
        lhbs = _fold_by_norm(
            list(
                (
                    await self._session.execute(
                        select(_LHB_STOCK_STAT)
                        .where(_LHB_STOCK_STAT.c.trade_date == trade_date)
                        .order_by(_LHB_STOCK_STAT.c.code.asc())
                    )
                ).all()
            ),
            label="lhb_stock_stat",
            trade_date=trade_date,
        )
        # 读侧键口径（C 路线评审 F2/F4）：`lhb_record.code` 按原样存（raw 写入口不动），
        # 这里统一过 `normalize_code` 再入 dict；同票同日 ≥2 条 primary 的异常日不再
        # 「折叠取最大 trade_id」，改用与派生/展示同一个 `select_primary_trade_id`
        # （|净额| 降序 + trade_id 升序），同一份数据三处选到同一条。
        grouped: dict[str, list] = {}
        for row in (
            await self._session.execute(
                select(
                    _LHB_RECORD.c.trade_id,
                    _LHB_RECORD.c.code,
                    _LHB_RECORD.c.net_buy,
                    _LHB_RECORD.c.accum_amount,
                    _LHB_RECORD.c.reason,
                )
                .where(
                    _LHB_RECORD.c.trade_date == trade_date,
                    _LHB_RECORD.c.is_primary.is_(True),
                )
                .order_by(_LHB_RECORD.c.trade_id)
            )
        ).all():
            grouped.setdefault(_norm_code(row.code), []).append(row)
        lhb_records: dict[str, Any] = {}
        for code, rows in grouped.items():
            chosen = select_primary_trade_id((r.trade_id, r.net_buy) for r in rows)
            lhb_records[code] = next(r for r in rows if str(r.trade_id) == chosen)
        # 「当日榜单是否已完整发布」：存在 primary 记录 **且** 没有未收口的 partial
        # 缺口行。必须与「已发布但该票未上榜」分开传给评分（score_lhb 三态），否则
        # 15:35 的「还没落库」会被写成「没上榜所以 0 分」的无声 0（违反「缺数据不当
        # 0」）。partial 判据消费采集侧 `SyncLhb` 写入的 `market_data_gap`
        # （data_point=lhb, code=partial）行——三报表未全部翻页取尽的那批不算完整，
        # 缺的票按未发布给 null，不按未上榜给真 0（C 路线评审 F1；旧注释里
        # 「采集只取第一页、本片不改采集链路」的已知限制已随采集侧翻页修复关闭）。
        lhb_published = bool(lhb_records) and not await _lhb_partial_open(
            self._session, trade_date
        )

        rows: list[dict[str, Any]] = []
        sector_counts: dict[str, int] = {}
        concepts, concept_counts = await self._load_concepts(
            {stock.code for stock in pool}, concept_as_of=concept_as_of
        )
        for stock in pool:
            # 查找键与上面各 dict 的键同口径（F2）：zt_pool.code 若与 flows/themes/
            # lhbs/lhb_records 存的形态不同（带后缀/大小写差异），裸 stock.code 会静默 miss。
            nkey = _norm_code(stock.code)
            theme = themes.get(nkey)
            # zt_pool.sector 缺失时用个股题材里的行业兜底（题材表按代码+交易日一一对应）。
            sector = stock.sector or (theme.industry if theme else None)
            if sector:
                sector_counts[sector] = sector_counts.get(sector, 0) + 1

            flow = flows.get(nkey)
            stat = lhbs.get(nkey)
            record = lhb_records.get(nkey)
            rows.append(
                {
                    "code": stock.code,
                    "name": stock.name,
                    "board_count": stock.limit_days,
                    "first_seal": _time_of(stock.first_limit_time),
                    "seal_amount": stock.seal_amount,
                    "seal_ratio": stock.seal_ratio,
                    "float_cap": stock.float_cap,
                    "break_count": stock.break_count,
                    "turnover_pct": stock.turnover_pct,
                    "sector": sector,
                    "concepts": concepts.get(stock.code, []),
                    "themes": list(theme.themes or []) if theme else [],
                    "main_pct": flow.main_pct if flow else None,
                    "main_net": flow.main_net if flow else None,
                    "lhb": _lhb_block(record, stat, published=lhb_published),
                }
            )

        # 板块家数按「全市场涨停」统计（含非主板/ST），口径与参考实现一致。
        return CandidateSource(
            max_board=int(max_board),
            sector_counts=sector_counts,
            rows=rows,
            concept_counts=concept_counts,
            lhb_published=lhb_published,
        )

    async def _load_concepts(
        self, pool_codes: set[str], *, concept_as_of: date | None = None
    ) -> tuple[dict[str, list[dict[str, Any]]], dict[str, int]]:
        """当日涨停票的概念归属（每票最强前 3）与各概念涨停家数。

        一次查成分（kind=concept）在内存里聚合，不做 N+1：候选池约 190 只、
        每票 20–45 个概念，单独查是 190 次往返。归属用静态成员快照，与当日涨停池求交，
        得到「该概念今天有几家涨停」。

        ``concept_as_of`` 给定时走历史日的 **as-of 成分快照**（``sector_member_snapshot``
        JOIN ``sector_member_snapshot_batch``，``snapshot_date = concept_as_of AND
        kind='concept'``）——补扫重算历史日必须用交易日 15:35 计划首评时点的观测成分
        （稳定锚点，见 ``LHB_BACKFILL_ANCHOR_TIME``），否则跨过成分周更后概念维会被
        当前名单静默改写。None = 当前 ``sector_member`` + ``sector_meta``
        （15:35 首评与今天 20:30 重评的既有语义）。

        两条过滤：``is_scoring_concept`` 过滤动态/宽基/资金风格；成分超过
        ``CONCEPT_MAX_MEMBERS`` 的板块当「选股标签」处理（专精特新 1253 只、
        央国企改革 1451 只），不然它们会长期占据「当日最强概念」，把真实题材压下去。
        """
        if concept_as_of is None:
            stmt = (
                select(
                    _SECTOR_MEMBER.c.board_code,
                    _SECTOR_MEMBER.c.code,
                    _SECTOR_META.c.board_name,
                )
                .join(_SECTOR_META, _SECTOR_META.c.board_code == _SECTOR_MEMBER.c.board_code)
                .where(_SECTOR_META.c.kind == "concept")
            )
        else:
            stmt = (
                select(
                    _SECTOR_SNAPSHOT_MEMBER.c.board_code,
                    _SECTOR_SNAPSHOT_MEMBER.c.code,
                    _SECTOR_SNAPSHOT_BATCH.c.board_name,
                )
                .join(
                    _SECTOR_SNAPSHOT_BATCH,
                    (_SECTOR_SNAPSHOT_BATCH.c.board_code == _SECTOR_SNAPSHOT_MEMBER.c.board_code)
                    & (
                        _SECTOR_SNAPSHOT_BATCH.c.snapshot_date
                        == _SECTOR_SNAPSHOT_MEMBER.c.snapshot_date
                    ),
                )
                .where(
                    _SECTOR_SNAPSHOT_BATCH.c.snapshot_date == concept_as_of,
                    _SECTOR_SNAPSHOT_BATCH.c.kind == "concept",
                )
            )
        members = (await self._session.execute(stmt)).all()

        names: dict[str, str] = {}
        board_members: dict[str, list[str]] = {}
        board_sizes: dict[str, int] = {}
        for board_code, code, board_name in members:
            if not is_scoring_concept(board_name):
                continue
            names[board_code] = board_name or ""
            board_sizes[board_code] = board_sizes.get(board_code, 0) + 1
            if code in pool_codes:
                board_members.setdefault(board_code, []).append(code)

        board_members = {
            board_code: codes
            for board_code, codes in board_members.items()
            if board_sizes[board_code] <= CONCEPT_MAX_MEMBERS
        }
        concept_counts = {board_code: len(codes) for board_code, codes in board_members.items()}
        by_code: dict[str, list[dict[str, Any]]] = {}
        for board_code, codes in board_members.items():
            hit = concept_counts[board_code]
            for code in codes:
                by_code.setdefault(code, []).append(
                    {"board_code": board_code, "board_name": names[board_code], "hits": hit}
                )
        for items in by_code.values():
            items.sort(key=lambda item: (-item["hits"], item["board_code"]))
            del items[3:]
        return by_code, concept_counts


async def _candidate_scored_at(session: AsyncSession, trade_date: date) -> datetime | None:
    """该日候选的写库时刻（``max(candidates.ingested_at)``）；None = 该日尚无候选行。

    补扫的新鲜度判据（``SqlLhbBackfillRepository.candidates_scored_at``）与
    ``GetCandidates`` 的 ``fact.scored_at``（``SqlCandidateRepository.scored_at``）必须
    永远同口径——两处只允许有这一个实现。
    """
    return await session.scalar(
        select(func.max(CandidateRow.ingested_at)).where(CandidateRow.trade_date == trade_date)
    )


class SqlLhbBackfillRepository:
    """20:30 晚到补扫的只读事实源（`LhbBackfillPort` 的 SQL 实现）。

    跨域只读 ``lhb_record`` / ``sector_member_snapshot*`` 走本文件顶部的 `table()` 投影
    （不 import marketdata ORM）；``candidates`` 是本域表，直接用 ``CandidateRow``。

    「已发布」与评分侧同一判据——**存在 primary 行且无未收口 partial 缺口行**：
    `lhb_primary_published_at` 只看 ``is_primary=true`` 并排除当日仍有
    `market_data_gap`（data_point=lhb, code=partial）未收口行的日期，某日只剩非
    primary 行或只落了一半报表时返回 None（未发布），补扫不会拿「任意行 landed /
    部分页 landed」把它重写成未发布态（C 路线评审 F1）。
    """

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def recent_lhb_dates(self, *, before: date, limit: int) -> list[date]:
        """最近 limit 个**已完整发布**（存在 primary 行、无未收口 partial 缺口）的
        LHB 交易日，严格早于 before、倒序。

        只数已发布日：只有非 primary 行的日期不占窗口位（评分侧同样不认它已发布），
        部分落库（partial 缺口未收口）的日期同样不占——否则它会挤掉一个真实交易日、
        却在补扫时以 ``unpublished`` 空转。
        """
        stmt = (
            select(_LHB_RECORD.c.trade_date)
            .where(
                _LHB_RECORD.c.trade_date < before,
                _LHB_RECORD.c.is_primary.is_(True),
                ~lhb_partial_open_exists(_LHB_RECORD),
            )
            .distinct()
            .order_by(_LHB_RECORD.c.trade_date.desc())
            .limit(limit)
        )
        return list((await self._session.execute(stmt)).scalars().all())

    async def lhb_primary_published_at(self, trade_date: date) -> datetime | None:
        """该日榜单发布时刻 = primary 记录 ``max(ingested_at)``；None = 未发布/不完整。

        用 primary 行的最晚入库时刻做新鲜度基线：评分只读 primary 行，非 primary
        行晚到不会改变分数，不应触发重算。当日仍有未收口的 lhb partial 缺口行时
        按「未完整发布」返回 None——部分页落库不配触发覆盖重算（与 ``recent_lhb_dates``、
        评分侧 ``lhb_published`` 同一判据）。
        """
        if await _lhb_partial_open(self._session, trade_date):
            return None
        return await self._session.scalar(
            select(func.max(_LHB_RECORD.c.ingested_at)).where(
                _LHB_RECORD.c.trade_date == trade_date,
                _LHB_RECORD.c.is_primary.is_(True),
            )
        )

    async def candidates_scored_at(self, trade_date: date) -> datetime | None:
        """该日候选的写库时刻（``max(ingested_at)``）；None = 该日尚无候选行。"""
        return await _candidate_scored_at(self._session, trade_date)

    async def concept_snapshot_as_of(self, *, trade_date: date) -> date | None:
        """该交易日 **15:35 计划首评时点**可用的最近一份**完整**概念成分快照的
        ``snapshot_date``。

        锚点是 ``combine_cn(trade_date, LHB_BACKFILL_ANCHOR_TIME)``（Asia/Shanghai
        墙上时间），不是候选写库时刻 ``scored_at``：补扫覆盖写会把 ``scored_at`` 推进到
        补扫时刻，拿它当锚点会让第二次补扫选到期间新归档的周更快照、再次改写历史日
        概念维（F9：稳定锚点，重复补扫选同一份快照）。同一天 16:00 后才归档的周更快照
        ``as_of > 15:35`` 不可选——15:35 的首评在事实上观测不到它。

        完整性口径同 `marketdata.domain.sector_history.local_sector_water`：同一
        ``snapshot_date``、kind=concept 的 batch 行 ``expected_boards`` 全部一致，
        且 concept 板块数 = 该值（>0）。上游分批刷新成分的中途（各行 expected 不一致 /
        板块行不齐）不可选，继续往更早找；全都不完整 → None（补扫跳过，不拿当前成分倒填）。
        batch 行与成员明细在同一事务写入（见 `snapshot_sector_members`），batch 完整
        即代表明细可用。
        """
        anchor = combine_cn(trade_date, LHB_BACKFILL_ANCHOR_TIME)
        expected = func.max(_SECTOR_SNAPSHOT_BATCH.c.expected_boards)
        stmt = (
            select(_SECTOR_SNAPSHOT_BATCH.c.snapshot_date)
            .where(
                _SECTOR_SNAPSHOT_BATCH.c.kind == "concept",
                _SECTOR_SNAPSHOT_BATCH.c.as_of <= anchor,
            )
            .group_by(_SECTOR_SNAPSHOT_BATCH.c.snapshot_date)
            .having(expected > 0)
            .having(func.count() == expected)
            .having(func.min(_SECTOR_SNAPSHOT_BATCH.c.expected_boards) == expected)
            .order_by(_SECTOR_SNAPSHOT_BATCH.c.snapshot_date.desc())
            .limit(1)
        )
        return await self._session.scalar(stmt)


class SqlCandidateRepository:
    """候选池读写。写入是「当日覆盖」：先删后插，保证幂等。"""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def replace(self, trade_date: date, items: list[dict[str, Any]]) -> int:
        await self._session.execute(delete(CandidateRow).where(CandidateRow.trade_date == trade_date))
        self._session.add_all(
            [CandidateRow(trade_date=trade_date, **item) for item in items]
        )
        await self._session.flush()
        return len(items)

    async def list(self, trade_date: date, role: str | None = None) -> list[dict[str, Any]]:
        stmt = select(CandidateRow).where(CandidateRow.trade_date == trade_date)
        if role:
            stmt = stmt.where(CandidateRow.role == role)
        stmt = stmt.order_by(
            CandidateRow.score.desc(), CandidateRow.board_count.desc(), CandidateRow.code
        )
        return [self._payload(row) for row in (await self._session.execute(stmt)).scalars()]

    async def get(self, trade_date: date, code: str) -> dict[str, Any] | None:
        row = await self._session.scalar(
            select(CandidateRow).where(
                CandidateRow.trade_date == trade_date, CandidateRow.code == code
            )
        )
        return self._payload(row) if row is not None else None

    async def latest_trade_date(self) -> date | None:
        return await self._session.scalar(select(func.max(CandidateRow.trade_date)))

    async def scored_at(self, trade_date: date) -> datetime | None:
        """该日候选的实际写库时刻（= 最近一次打分/重评分的 ``ingested_at``）。

        15:35 首评与 20:30 LHB 重评分写的是同一批行，取 max 即最后一次重算时间。
        供用例填写 ``fact.scored_at``（表达「这份结果是什么时候算的」）；``as_of`` 仍是
        事实快照时点 ``snapshot_as_of(day, ZT_POOL_READY)``，两者不可互相冒充。
        与补扫的新鲜度判据共用 ``_candidate_scored_at``（同口径，F7）。
        """
        return await _candidate_scored_at(self._session, trade_date)

    async def commit(self) -> None:
        await self._session.commit()

    @staticmethod
    def _payload(row: CandidateRow) -> dict[str, Any]:
        return {
            "trade_date": row.trade_date,
            "code": row.code,
            "name": row.name,
            "role": row.role,
            "score": row.score,
            "board_count": row.board_count,
            "sector": row.sector,
            "sector_zt": row.sector_zt,
            "concept": row.concept,
            "concept_zt": row.concept_zt,
            "concepts": row.concepts,
            "seal_pct": row.seal_pct,
            "seal_amount": row.seal_amount,
            "break_count": row.break_count,
            "turnover": row.turnover,
            "float_cap": row.float_cap,
            "first_seal": row.first_seal.strftime("%H:%M:%S") if row.first_seal else None,
            "uniboard": row.uniboard,
            "dims": row.dims,
            "reasons": row.reasons,
            "engine_version": row.engine_version,
        }
