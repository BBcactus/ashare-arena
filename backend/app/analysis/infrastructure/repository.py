"""analysis 域仓储：读 marketdata 事实 + 读写 `candidates`。"""
from __future__ import annotations

from datetime import date, datetime
from typing import Any

from sqlalchemy import Boolean, Date, Integer, column, delete, func, select, table
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from app.analysis.application.scoring import CandidateSource
from app.analysis.domain.scoring import is_scoring_concept
from app.analysis.infrastructure.models import CandidateRow
from app.shared.infra.columns import AMOUNT, RATIO, TEXT, TZ
from app.shared.kernel.time import to_cn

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
# primary 保证每票每日一条；`trade_id` 只用于 ORDER BY（primary 异常日 ≥2 条时取最后一条，
# 即最大 trade_id，顺序确定、可复现——异常由派生层 warning 点名，见 roadmap）。多日榜的 net_buy / accum_amount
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
)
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


def _time_of(value: Any):
    """timestamptz → 北京时间 `time`；None 保留 None。"""
    return to_cn(value).time() if value is not None else None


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

    async def load(self, trade_date: date) -> CandidateSource | None:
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

        flows = {
            row.code: row
            for row in (
                await self._session.execute(
                    select(_STOCK_FLOW).where(_STOCK_FLOW.c.trade_date == trade_date)
                )
            ).all()
        }
        themes = {
            row.code: row
            for row in (
                await self._session.execute(
                    select(_STOCK_THEME).where(_STOCK_THEME.c.trade_date == trade_date)
                )
            ).all()
        }
        lhbs = {
            row.code: row
            for row in (
                await self._session.execute(
                    select(_LHB_STOCK_STAT).where(_LHB_STOCK_STAT.c.trade_date == trade_date)
                )
            ).all()
        }
        lhb_records = {
            row.code: row
            for row in (
                await self._session.execute(
                    select(
                        _LHB_RECORD.c.code,
                        _LHB_RECORD.c.net_buy,
                        _LHB_RECORD.c.accum_amount,
                        _LHB_RECORD.c.reason,
                    )
                    .where(
                        _LHB_RECORD.c.trade_date == trade_date,
                        _LHB_RECORD.c.is_primary.is_(True),
                    )
                    # primary 异常日（每 (trade_date, code) ≥2 条）下面的 dict 折叠会取最后一条
                    # （= 最大 trade_id，因升序排序）；排序键固定，同一份数据重算结果可复现。
                    # 正常链路每票每日恰一条（异常由派生层 warning 点名）。
                    .order_by(_LHB_RECORD.c.trade_id)
                )
            ).all()
        }
        # 「当日榜单是否已发布」：一条 primary 记录都没有 = 还没落库（采集窗口 17:00–20:00）。
        # 必须与「已发布但该票未上榜」分开传给评分（score_lhb 三态），否则 15:35 的
        # 「还没落库」会被写成「没上榜所以 0 分」的无声 0（违反「缺数据不当 0」）。
        # **假设当日一次整日落库**：采集侧 `_lhb_rows` 只取 pageSize=500 第一页、不读上游
        # total / 不翻页（eastmoney.py），上游若分次发布或单日明细 >500 行，这里会把
        # 「部分落库」误判成「已完整发布」，缺的票按未上榜记真 0。采集侧完整性缺口登记在
        # docs/roadmap.md（P17 已知限制），本片不改采集链路。
        lhb_published = bool(lhb_records)

        rows: list[dict[str, Any]] = []
        sector_counts: dict[str, int] = {}
        concepts, concept_counts = await self._load_concepts({stock.code for stock in pool})
        for stock in pool:
            theme = themes.get(stock.code)
            # zt_pool.sector 缺失时用个股题材里的行业兜底（题材表按代码+交易日一一对应）。
            sector = stock.sector or (theme.industry if theme else None)
            if sector:
                sector_counts[sector] = sector_counts.get(sector, 0) + 1

            flow = flows.get(stock.code)
            stat = lhbs.get(stock.code)
            record = lhb_records.get(stock.code)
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
        self, pool_codes: set[str]
    ) -> tuple[dict[str, list[dict[str, Any]]], dict[str, int]]:
        """当日涨停票的概念归属（每票最强前 3）与各概念涨停家数。

        一次查 ``sector_member``（kind=concept）在内存里聚合，不做 N+1：候选池约 190 只、
        每票 20–45 个概念，单独查是 190 次往返。归属用静态成员快照，与当日涨停池求交，
        得到「该概念今天有几家涨停」。

        两条过滤：``is_scoring_concept`` 过滤动态/宽基/资金风格；成分超过
        ``CONCEPT_MAX_MEMBERS`` 的板块当「选股标签」处理（专精特新 1253 只、
        央国企改革 1451 只），不然它们会长期占据「当日最强概念」，把真实题材压下去。
        """
        members = (
            await self._session.execute(
                select(
                    _SECTOR_MEMBER.c.board_code,
                    _SECTOR_MEMBER.c.code,
                    _SECTOR_META.c.board_name,
                )
                .join(_SECTOR_META, _SECTOR_META.c.board_code == _SECTOR_MEMBER.c.board_code)
                .where(_SECTOR_META.c.kind == "concept")
            )
        ).all()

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
        """
        return await self._session.scalar(
            select(func.max(CandidateRow.ingested_at)).where(
                CandidateRow.trade_date == trade_date
            )
        )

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
