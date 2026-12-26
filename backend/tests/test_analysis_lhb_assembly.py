"""P17 装配层契约：`SqlCandidateSource.load` 的查询语义 / 三态判定 + `replace` 先删后插。

为什么有这份文件（评审 P2-2 + 二轮评审必修）：`_lhb_block` 纯函数已测，但「查哪张表、
带什么 WHERE、同日覆盖写是否先删」这层 SQL 语义此前没有任何自动化覆盖——把
`is_primary` 过滤删掉、把 `trade_date` 谓词删掉、把 `lhb_published` 写死 True、把
`replace` 的 delete 去掉，analysis 测试全绿。这里用一个**按语句目标表分发罐装行、
并按语句编译出的 `trade_date` 绑定值过滤**的假 session 把这几条钉住（不连库、不写库）：

1. `lhb_record` 查询必须带 `trade_date` + `is_primary` 谓词，且只取四列、按 `trade_id` 定序；
2. **行为级**钉 `trade_date`：同 code 在被评分日与另一日各有 primary 记录时，只许用被评分日
   的 net_buy / accum_amount；另一日记录不得参与装配、不得把「未发布」刷成「已发布」。
   去掉 `trade_date` 谓词时假 session 会放行全部罐装行，下述用例即变红；
3. 主记录为空时全池 `lhb={"published": False}`、`source.lhb_published is False`；
4. `replace` 必须先 DELETE 当日再插入。

对 SQL 文本只做**结构断言**（whereclause 表达式树 / selected_columns / order_by 子句），
不看编译后的整段 SQL——`is_primary.is_(True)` 与 `is_primary == True` 编译文本不同
（IS true / = true）但语义等价，等价改写不应误红。
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

from sqlalchemy.dialects import postgresql
from sqlalchemy.sql import operators, visitors
from sqlalchemy.sql.dml import Delete
from sqlalchemy.sql.elements import BinaryExpression, True_

from app.analysis.infrastructure.repository import SqlCandidateRepository, SqlCandidateSource

DAY = date(2026, 12, 4)
OTHER_DAY = date(2026, 12, 3)


class _FakeResult:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def all(self) -> list[Any]:
        return self._rows

    def first(self) -> Any:
        # G-1 的 partial 缺口 EXISTS 探测走 `.limit(1) + first()`。
        return self._rows[0] if self._rows else None


def _tables_of(stmt: Any) -> set[str]:
    """语句引用的表名（含 join 两侧）；用于给假 session 分发罐装行。"""
    names: set[str] = set()
    for source in stmt.get_final_froms():
        name = getattr(source, "name", None)
        if name:
            names.add(name)
            continue
        for side in ("left", "right"):
            inner = getattr(source, side, None)
            inner_name = getattr(inner, "name", None)
            if inner_name:
                names.add(inner_name)
    return names


def _bound_trade_date(stmt: Any) -> date | None:
    """语句编译后绑定的 ``trade_date`` 参数值；谓词被删掉时为 None。

    这是「行为级」钉住 trade_date 的关键：假 session 据此过滤罐装行，谓词一旦消失，
    另一日的罐装行就会被放行，装配结果随之改变（用例变红）。
    """
    compiled = stmt.compile(dialect=postgresql.dialect())
    for name, value in compiled.params.items():
        if "trade_date" in name and isinstance(value, date):
            return value
    return None


class _PoolRow(SimpleNamespace):
    """zt_pool 行：字段与 load() 读取的属性一一对应。"""


POOL_ROW = _PoolRow(
    code="600001",
    name="测试股",
    limit_days=2,
    first_limit_time=None,
    seal_amount=Decimal("100000000.00"),
    seal_ratio=Decimal("0.05"),
    float_cap=Decimal("5000000000.00"),
    break_count=0,
    turnover_pct=Decimal("0.10"),
    sector="AI",
)


class _FakeSession:
    """按语句目标表返回罐装行，并按语句绑定的 trade_date 过滤；记录语句供结构断言。"""

    def __init__(self, *, lhb_records: list[Any], lhb_stats: list[Any] | None = None) -> None:
        self._canned: dict[str, Any] = {
            "emotion_daily": 3,
            "zt_pool": [POOL_ROW],
            "stock_flow": [],
            "stock_theme": [],
            "lhb_stock_stat": lhb_stats or [],
            "lhb_record": lhb_records,
            "sector_member": [],
            # G-1 起装配会独立查 `market_data_gap` 的 lhb partial 未收口 EXISTS：
            # 罐装空行 = 无未收口缺口，published 语义由 records 行本身决定。
            "market_data_gap": [],
        }
        self.statements: list[Any] = []

    @staticmethod
    def _filter_bound_day(stmt: Any, rows: list[Any]) -> list[Any]:
        bound = _bound_trade_date(stmt)
        if bound is None:
            return list(rows)
        # 无 trade_date 属性的罐装行（zt_pool 的 POOL_ROW）视为与任意日期无关，放行。
        return [row for row in rows if getattr(row, "trade_date", bound) == bound]

    async def scalar(self, stmt: Any) -> Any:
        self.statements.append(stmt)
        tables = _tables_of(stmt)
        assert "emotion_daily" in tables, f"意外的 scalar 查询：{tables}"
        return self._canned["emotion_daily"]

    async def execute(self, stmt: Any) -> _FakeResult:
        self.statements.append(stmt)
        tables = _tables_of(stmt)
        for table in (
            "lhb_record",
            "lhb_stock_stat",
            "stock_flow",
            "stock_theme",
            "zt_pool",
            "sector_member",
            "market_data_gap",
        ):
            if table in tables:
                return _FakeResult(self._filter_bound_day(stmt, self._canned.get(table) or []))
        raise AssertionError(f"意外的查询：{tables}")


def _lhb_stmt(session: _FakeSession) -> Any:
    return next(s for s in session.statements if "lhb_record" in _tables_of(s))


def _primary_true_predicates(stmt: Any) -> list[Any]:
    """whereclause 里「is_primary 与 true 比较」的表达式（结构断言，不看 SQL 文本）。"""
    where = stmt.whereclause
    if where is None:
        return []
    found = []
    for element in visitors.iterate(where):
        if not isinstance(element, BinaryExpression):
            continue
        if getattr(element.left, "name", None) != "is_primary":
            continue
        if element.operator not in (operators.is_, operators.eq):
            continue
        right = element.right
        if isinstance(right, True_) or getattr(right, "value", None) is True:
            found.append(element)
    return found


async def test_lhb_query_structure_primary_filter_columns_and_order() -> None:
    """结构断言：五列投影 + is_primary=true 谓词 + trade_id 定序。

    谓词走表达式树识别，`is_(True)` 与 `== true` 两种等价写法都认；删谓词、换表、
    改投影或去掉排序会变红。`reason` 是理由文案的窗口判据（item 60），计分不用；
    `trade_id` 是席位挂接复合键与 primary 选择器的消费列（C 片 F5/F4），投影缺它
    会让挂接退回裸键。
    """
    session = _FakeSession(lhb_records=[])
    await SqlCandidateSource(session).load(DAY)  # type: ignore[arg-type]

    stmt = _lhb_stmt(session)
    assert set(stmt.selected_columns.keys()) == {
        "trade_id",
        "code",
        "net_buy",
        "accum_amount",
        "reason",
    }, "投影必须是 trade_id + code + 两计分金额 + 窗口判据；删/加列都说明装配契约变了"
    assert _primary_true_predicates(stmt), "primary 过滤丢了：非 primary 行会进装配"
    order_names = [getattr(clause, "name", None) for clause in stmt._order_by_clauses]
    assert order_names == ["trade_id"], f"primary 异常日取值顺序不确定：{order_names}"
    assert _bound_trade_date(stmt) == DAY, "lhb_record 查询没绑被评分日"


async def test_only_scored_days_records_are_used() -> None:
    """行为钉 trade_date：同 code 两日各一条 primary，只许用被评分日那一条。

    注入「去掉 trade_date 谓词」时假 session 放行全部行，dict 折叠会落到另一日
    （列表里排在后面）的 900000/9000000 上，本用例变红。
    """
    scored_day = SimpleNamespace(
        trade_date=DAY, trade_id="100", code="600001",
        net_buy=Decimal("5000000.00"), accum_amount=Decimal("100000000.00"),
        reason="日涨幅偏离值达到7%的前5只证券",
    )
    other_day = SimpleNamespace(
        trade_date=OTHER_DAY, trade_id="200", code="600001",
        net_buy=Decimal("900000.00"), accum_amount=Decimal("9000000.00"),
        reason="连续三个交易日内，涨幅偏离值累计达到20%的证券",
    )
    session = _FakeSession(lhb_records=[scored_day, other_day])
    source = await SqlCandidateSource(session).load(DAY)  # type: ignore[arg-type]

    assert source is not None
    assert source.lhb_published is True
    assert source.rows[0]["lhb"] == {
        "published": True,
        "net_buy": Decimal("5000000.00"),
        "accum_amount": Decimal("100000000.00"),
        "reason": "日涨幅偏离值达到7%的前5只证券",
    }, "装配用了别的交易日的龙虎榜金额 / 窗口原因"


async def test_other_day_records_do_not_mark_the_day_published() -> None:
    """行为钉 trade_date：只有另一日的 primary 记录时，被评分日仍是「未发布」。

    注入「去掉 trade_date 谓词」会让另一日记录把 lhb_published 刷成 True、
    该票被装配成已上榜——15:35 的未发布态语义被破坏，本用例变红。
    """
    other_day = SimpleNamespace(
        trade_date=OTHER_DAY, trade_id="200", code="600001",
        net_buy=Decimal("900000.00"), accum_amount=Decimal("9000000.00"),
        reason="连续三个交易日内，涨幅偏离值累计达到20%的证券",
    )
    session = _FakeSession(lhb_records=[other_day])
    source = await SqlCandidateSource(session).load(DAY)  # type: ignore[arg-type]

    assert source is not None
    assert source.lhb_published is False
    assert source.rows and all(row["lhb"] == {"published": False} for row in source.rows)


async def test_load_marks_whole_day_unpublished_when_no_primary_rows() -> None:
    """注入「lhb_published 恒 True」会让这条变红：15:35 的未发布态会被写成未上榜无声 0。"""
    session = _FakeSession(lhb_records=[])
    source = await SqlCandidateSource(session).load(DAY)  # type: ignore[arg-type]

    assert source is not None
    assert source.lhb_published is False
    assert source.rows and all(row["lhb"] == {"published": False} for row in source.rows)


async def test_load_blocks_listed_rows_and_leaves_others_unlisted() -> None:
    record = SimpleNamespace(
        trade_date=DAY, trade_id="100", code="600001",
        net_buy=Decimal("5000000.00"), accum_amount=Decimal("100000000.00"),
        reason="日涨幅偏离值达到7%的前5只证券",
    )
    session = _FakeSession(lhb_records=[record])
    source = await SqlCandidateSource(session).load(DAY)  # type: ignore[arg-type]

    assert source is not None
    assert source.lhb_published is True
    assert source.rows[0]["lhb"] == {
        "published": True,
        "net_buy": Decimal("5000000.00"),
        "accum_amount": Decimal("100000000.00"),
        "reason": "日涨幅偏离值达到7%的前5只证券",
    }


async def test_stat_only_row_is_listed_with_missing_amounts() -> None:
    """primary 记录缺失、派生行存在：判「已上榜」但两量缺失——走 score_lhb 的 gap 分支，不是无声 0。"""
    other = SimpleNamespace(
        trade_date=DAY, trade_id="100", code="600002",
        net_buy=Decimal("1.00"), accum_amount=Decimal("100.00"),
        reason="日涨幅偏离值达到7%的前5只证券",
    )
    stat = SimpleNamespace(trade_date=DAY, code="600001")
    session = _FakeSession(lhb_records=[other], lhb_stats=[stat])
    source = await SqlCandidateSource(session).load(DAY)  # type: ignore[arg-type]

    assert source is not None
    assert source.lhb_published is True
    block = source.rows[0]["lhb"]
    assert block == {"published": True, "net_buy": None, "accum_amount": None, "reason": None}


async def test_stat_on_other_day_is_treated_as_unlisted() -> None:
    """行为钉 trade_date：派生行只在被评分日有效；另一日的 stat 不得把该票标成已上榜。"""
    other = SimpleNamespace(
        trade_date=DAY, trade_id="100", code="600002",
        net_buy=Decimal("1.00"), accum_amount=Decimal("100.00"),
        reason="日涨幅偏离值达到7%的前5只证券",
    )
    stat = SimpleNamespace(trade_date=OTHER_DAY, code="600001")
    session = _FakeSession(lhb_records=[other], lhb_stats=[stat])
    source = await SqlCandidateSource(session).load(DAY)  # type: ignore[arg-type]

    assert source is not None
    assert source.lhb_published is True  # 当日有别的票上榜
    assert source.rows[0]["lhb"] is None, "另一日的派生行被当成当日上榜"


class _RecordingWriteSession:
    """只记录写操作顺序的假 session（replace 用）。"""

    def __init__(self) -> None:
        self.ops: list[Any] = []

    async def execute(self, stmt: Any) -> _FakeResult:
        self.ops.append(stmt)
        return _FakeResult([])

    def add_all(self, rows: list[Any]) -> None:
        self.ops.append(("add_all", len(rows)))

    async def flush(self) -> None:
        self.ops.append(("flush",))


async def test_replace_deletes_the_day_before_inserting() -> None:
    """注入「replace 去掉 delete」会让这条变红：同日二次打分残留旧行（PK 冲突或脏数据）。"""
    session = _RecordingWriteSession()
    repo = SqlCandidateRepository(session)  # type: ignore[arg-type]

    saved = await repo.replace(
        DAY, [{"code": "600001", "role": "真龙", "score": 80.0, "engine_version": "v6"}]
    )

    assert saved == 1
    assert session.ops, "replace 没有发任何语句"
    first = session.ops[0]
    assert isinstance(first, Delete), f"第一条语句不是 DELETE：{first!r}"
    compiled = first.compile(dialect=postgresql.dialect())
    assert "DELETE FROM candidates" in str(compiled)
    assert "trade_date" in str(compiled)
    assert _bound_trade_date(first) == DAY, "DELETE 没绑当日（会清掉全表/别日）"
    # 顺序：先删当日，再插入，最后 flush
    assert session.ops[1] == ("add_all", 1)
    assert session.ops[-1] == ("flush",)
