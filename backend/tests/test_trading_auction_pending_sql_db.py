"""Orca 跟踪项 106：竞价池查询的谓词写法契约——裸列必须与部分索引谓词一致。

编号说明：「Orca 跟踪项 106」是 Orca 评审跟踪列表的编号（来源：PR #307 对抗评审
P3-3），**不是**主人项目任务编号——项目自己的 item 106 是 2026-11-24 的前端标准
统一条目（见 changelog 底部）。

背景：`ix_oms_order_auction_pending`（迁移 20261279）的谓词是裸列 `WHERE
auction_pending`。PG 用部分索引要求查询谓词能由索引谓词**表达式级证明**蕴含：
`.is_(True)` 渲染成 `auction_pending IS true`，planner 证不出等价，查询用不上该
索引——330k 行实测退化到 status 索引扫 3 万行再 Filter（changelog 对应段的
EXPLAIN 取证）。行为上两种写法行集相同（列 `NOT NULL DEFAULT false`，WHERE 语境
下等价），所以**功能差异测不出来**，这里守 SQL 文本。

守卫设计（PR #308 评审 P3-1/P3-2 修订）：

- 判定对象是**实际执行的语句文本**（engine 的 `before_cursor_execute` 捕获），不是
  ORM 语句对象的编译文本。两者会不同：`clear_auction_pending` 的裸列谓词无法被
  ORM evaluator 求值，`synchronize_session='auto'` 静默降级 fetch，实发 UPDATE 带
  `RETURNING oms_order.id`（评审实测；本文件不断言 RETURNING 本身——那是 SQLAlchemy
  版本细节，但判定必须看实发文本，否则多一条探针语句时守卫会对错的语句空转）。
- 判定方式是 WHERE 区间的 **token 级**检查：`auction_pending` 的每次出现都必须处于
  裸布尔谓词位置（向左跳过表限定符与括号后，前邻 token ∈ {AND, 区间起点}；向右
  跳过收括号后，后邻 token ∈ {AND, 区间终点}），且至少出现一次。任意合取位置、
  表别名、包一层括号都不误红；`IS true` / `IS NOT FALSE` / `= true` / `true = col` /
  `CASE WHEN …` / `NOT col` / `!= false` 全部挡住。
- 失败文案的事实口径：实测**只有 `IS true`（及 `IS NOT FALSE` / `CASE` 这类不能
  折叠成裸列的写法）丢部分索引**；`= true` 会被常量折叠成裸列、与裸列同 plan，
  被挡是因为契约要求与索引谓词逐字一致的规范形，不是因为丢索引。
- checker 自身由一组合成用例覆盖（不依赖真库）：每种写法的预期裁决 + `= true`
  失败文案的事实正确性。

为什么只测这两条仓储方法：全仓只有它们按 `auction_pending` 做 SQL 过滤
（`app/trading/infrastructure/sql_repository.py` 的 list/clear，09:25 结算与
09:30 兜底共用），其余路径是 ORM 属性读写，不经该索引。

测试库卫生：本文件的写操作全部在**未提交事务**内执行、结束回滚，不落任何行——
反方向隔离（外部在线 matcher 的当天 `clear_auction_pending` 误清本用例的行）靠
「不 commit、未提交行对其他连接不可见」；2099 探针日只负责正方向隔离（本用例的
clear 只有下界，跑当天会把共享库里其它用例的当日竞价行一并清掉）。即便如此，
默认 conftest 仍禁止指向生产库，不要为本文件放行 `ARENA_TEST_ALLOW_PROD_DB`。

**边界 vs 缺口**（Orca 跟踪项 107）：`clear_auction_pending` 只清在途行
（`status IN ('submitted','partial')`）是**有意的清理边界**；「终态行带着
`auction_pending=true`」本身是**缺口形态**（基线终态转换不清标记），应用路径已由
`Order.enter_terminal` 保证不再产出、历史行由迁移 `20261287_auction_pending_fix`
回填。本文件用裸 SQL 造这种行只钉边界（clear 不许越界），缺口的红→绿在
`tests/test_trading_auction_pending_terminal_db.py`。
"""
from __future__ import annotations

import re
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import datetime, timedelta

import pytest
from sqlalchemy import (
    case,
    event,
    select,
    text,
    true,
    update,
)
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import aliased

from app.core.config import get_settings
from app.shared.kernel.time import CN_TZ
from app.trading.infrastructure.models import OmsOrder
from app.trading.infrastructure.sql_repository import SqlTradingRepository

# 本仓库 pytest asyncio_mode=auto、默认 loop_scope=session，无需 module 级 mark；
# 标了反而给同步的 checker 用例刷 PytestWarning。

# 远期交易日：本用例对 clear_auction_pending（只有下界、没有上界）的调用限定在
# 2099 年，不会触及共享测试库里其它用例的当日行。反方向的隔离见模块 docstring。
DAY = datetime(2099, 1, 6, tzinfo=CN_TZ)
SINCE = DAY
BEFORE = DAY + timedelta(hours=9, minutes=25)

_COLUMN = "auction_pending"
_WHERE_RE = re.compile(r"\bwhere\b", re.IGNORECASE)
_WHERE_END_RE = re.compile(r"\b(?:returning|order\s+by|limit|group\s+by)\b", re.IGNORECASE)
_TOKEN_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*|::|[<>=!]{1,2}|[(),.]|\S")
_IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")

# 裸列谓词两侧允许的邻接 token：AND 或区间端点。任何运算符/IS/WHEN/逗号等都不在此列。
_ALLOWED_BEFORE = {None, "and"}
_ALLOWED_AFTER = {None, "and"}


def _where_region(sql: str) -> str | None:
    """截取 WHERE 到语句尾（RETURNING / ORDER BY / LIMIT 之前）的文本区间。

    只看 WHERE 区间有两个原因：UPDATE 的 `SET auction_pending=false` 不属于谓词；
    语句其它部分的列引用（SELECT 列清单）也不该按布尔谓词判定。
    """
    start = _WHERE_RE.search(sql)
    if start is None:
        return None
    tail = sql[start.end() :]
    end = _WHERE_END_RE.search(tail)
    return tail[: end.start()] if end else tail


def _prev_significant(tokens: list[str], i: int) -> str | None:
    """列引用向左找邻接 token：跳过表限定符（`t.` / `schema.t.`）与开括号。"""
    j = i - 1
    while j >= 0:
        tok = tokens[j].lower()
        if tok == "(":
            j -= 1
            continue
        if tok == "." and j >= 1 and _IDENT_RE.fullmatch(tokens[j - 1]):
            j -= 2
            continue
        return tok
    return None


def _next_significant(tokens: list[str], i: int) -> str | None:
    """列引用向右找邻接 token：跳过收括号（`(col)` 允许，`(col) IS true` 不允许）。"""
    j = i + 1
    while j < len(tokens) and tokens[j] == ")":
        j += 1
    return tokens[j].lower() if j < len(tokens) else None


def _predicate_violations(sql: str) -> list[str]:
    """返回裸列契约的违反项；空列表 = 通过。按 WHERE 区间内的 token 邻接判定。"""
    region = _where_region(sql)
    if region is None:
        return [f"语句没有 WHERE 区间，无法判定谓词写法：{sql}"]
    tokens = _TOKEN_RE.findall(region.lower())
    hits = [i for i, tok in enumerate(tokens) if tok == _COLUMN]
    if not hits:
        return [f"WHERE 区间没有 {_COLUMN} 谓词：{sql}"]
    problems: list[str] = []
    for i in hits:
        before = _prev_significant(tokens, i)
        after = _next_significant(tokens, i)
        if before not in _ALLOWED_BEFORE or after not in _ALLOWED_AFTER:
            around = " ".join(tokens[max(i - 3, 0) : i + 4])
            problems.append(f"`… {around} …`：前邻 {before!r} / 后邻 {after!r}")
    return problems


def _assert_bare_predicate(sql: str) -> None:
    problems = _predicate_violations(sql)
    assert not problems, (
        "布尔谓词不是与部分索引谓词 `WHERE auction_pending` 一致的裸列写法：\n  "
        + "\n  ".join(problems)
        + "\n事实口径（EXPLAIN 实测）：`IS true` 这类写法 PG 无法证明与索引谓词蕴含、"
        "查询丢部分索引（`IS NOT FALSE` / `CASE` 同理）；`= true` 会被常量折叠成裸列、"
        "当前与裸列同 plan，同样被本契约拒绝是因为要求与索引谓词逐字一致的规范形，"
        "不是因为它丢索引。\n"
        f"SQL：{sql}"
    )


def _render(stmt):
    return str(
        stmt.compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )


# ---------------------------------------------------------------------------
# checker 自身：合成用例钉住「挡什么、不误红什么」（不依赖真库）
# ---------------------------------------------------------------------------


def test_checker_accepts_bare_predicate_in_any_conjunction_position() -> None:
    status_in = OmsOrder.status.in_(["submitted", "partial"])
    first = _render(select(OmsOrder.id).where(OmsOrder.auction_pending, status_in))
    last = _render(select(OmsOrder.id).where(status_in, OmsOrder.auction_pending))
    assert _predicate_violations(first) == []
    assert _predicate_violations(last) == []


def test_checker_accepts_table_alias() -> None:
    aliased_order = aliased(OmsOrder)
    sql = _render(
        select(aliased_order.id).where(aliased_order.auction_pending, true())
    )
    assert _predicate_violations(sql) == []


def test_checker_ignores_update_set_clause() -> None:
    sql = _render(
        update(OmsOrder)
        .where(OmsOrder.auction_pending, OmsOrder.status.in_(["submitted"]))
        .values(auction_pending=False)
    )
    assert _predicate_violations(sql) == []


@pytest.mark.parametrize(
    "render",
    [
        pytest.param(
            lambda: _render(
                select(OmsOrder.id).where(OmsOrder.auction_pending.is_(True))
            ),
            id="is-true",
        ),
        pytest.param(
            lambda: _render(
                select(OmsOrder.id).where(OmsOrder.auction_pending.is_not(False))
            ),
            id="is-not-false",
        ),
        pytest.param(
            lambda: _render(
                select(OmsOrder.id).where(OmsOrder.auction_pending == true())
            ),
            id="eq-true",
        ),
        pytest.param(
            lambda: _render(
                select(OmsOrder.id).where(true() == OmsOrder.auction_pending)
            ),
            id="true-eq-col",
        ),
        pytest.param(
            lambda: _render(
                select(OmsOrder.id).where(
                    OmsOrder.status.in_(["submitted", "partial"]),
                    OmsOrder.auction_pending.is_(True),
                )
            ),
            id="is-true-in-later-conjunct",
        ),
        pytest.param(
            lambda: _render(
                select(OmsOrder.id).where(~OmsOrder.auction_pending)
            ),
            id="negated",
        ),
    ],
)
def test_checker_rejects_wrapped_forms(render: Callable[[], str]) -> None:
    assert _predicate_violations(render()) != []


def test_checker_rejects_case_wrapped_predicate() -> None:
    sql = _render(
        select(OmsOrder.id).where(
            case((OmsOrder.auction_pending, True), else_=False)
        )
    )
    assert _predicate_violations(sql) != []


def test_checker_rejects_missing_predicate() -> None:
    sql = _render(select(OmsOrder.id).where(OmsOrder.status.in_(["submitted"])))
    assert _predicate_violations(sql) != []


def test_eq_true_failure_message_states_the_measured_fact() -> None:
    """P3-1 文案纠正：`= true` 与裸列同 plan，只有 `IS true` 这类写法丢索引。"""
    sql = _render(select(OmsOrder.id).where(OmsOrder.auction_pending == true()))
    with pytest.raises(AssertionError) as excinfo:
        _assert_bare_predicate(sql)
    message = str(excinfo.value)
    assert "常量折叠" in message, "失败文案必须说明 `= true` 会被折叠、不丢索引"
    assert "IS true" in message, "失败文案必须点名真正丢索引的写法"


# ---------------------------------------------------------------------------
# 执行路径守卫：判定实际发给驱动的语句（真库）
# ---------------------------------------------------------------------------


@asynccontextmanager
async def _temp_repo() -> AsyncIterator[
    tuple[SqlTradingRepository, uuid.UUID, object]
]:
    """自建 engine/session（同 `test_execution_chain_repo` 口径）。

    写操作全程不 commit：account/order 只存在于未提交事务里，结束由 session
    close 回滚，不留残留；外部连接（在线 matcher）也看不见这些行。
    """
    engine = create_async_engine(get_settings().database_url)
    session_factory = async_sessionmaker(
        engine, expire_on_commit=False, autoflush=False
    )
    try:
        try:
            async with session_factory() as session:
                await session.execute(text("select 1 from capital_account limit 1"))
        except Exception as exc:  # noqa: BLE001 - 任何连库失败都只表示「本机无库」
            pytest.skip(f"竞价池仓储用例需要真库：{exc}")
        async with session_factory() as session:
            account_id = (
                await session.execute(
                    text(
                        "insert into capital_account (principal_id, name, cash) "
                        "values (:pid, :name, 100000.00) returning id"
                    ),
                    {"pid": uuid.uuid4(), "name": f"fix106-{uuid.uuid4().hex[:8]}"},
                )
            ).scalar_one()
            yield SqlTradingRepository(session), account_id, engine
    finally:
        await engine.dispose()


async def _executed_sql(engine, call: Callable[[], Awaitable[object]]) -> list[str]:
    """执行 `call`，返回期间实际发给驱动的语句文本（before_cursor_execute）。"""
    captured: list[str] = []

    def _before(conn, cursor, statement, parameters, context, executemany):
        captured.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", _before)
    try:
        await call()
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", _before)
    return captured


async def test_list_auction_pending_orders_executes_bare_predicate() -> None:
    async with _temp_repo() as (repo, _account_id, engine):
        stmts = await _executed_sql(
            engine,
            lambda: repo.list_auction_pending_orders(since=SINCE, before=BEFORE),
        )
    assert len(stmts) == 1, (
        f"仓储方法应恰发一条语句；语句变多时守卫目标不明确，"
        f"需扩展守卫到实际执行的每条语句，而不是只挑一条。实发：{stmts}"
    )
    assert stmts[0].lower().lstrip().startswith("select"), stmts[0]
    assert "oms_order" in stmts[0].lower(), stmts[0]
    _assert_bare_predicate(stmts[0])


async def test_clear_auction_pending_executes_bare_predicate() -> None:
    async with _temp_repo() as (repo, _account_id, engine):
        stmts = await _executed_sql(
            engine, lambda: repo.clear_auction_pending(since=SINCE)
        )
    assert len(stmts) == 1, (
        f"仓储方法应恰发一条语句；语句变多时守卫目标不明确。实发：{stmts}"
    )
    assert stmts[0].lower().lstrip().startswith("update oms_order"), stmts[0]
    # 实发 UPDATE 带 RETURNING（synchronize_session 自动降级 fetch）——判定按这条
    # 真实文本，而不是 ORM 语句对象不带 RETURNING 的编译文本（评审 P3-2）。
    _assert_bare_predicate(stmts[0])


# ---------------------------------------------------------------------------
# 行为用例：裸列写法的行集、排序与清理边界（真库，未提交事务）
# ---------------------------------------------------------------------------


async def _insert_order(
    session,
    *,
    account_id: uuid.UUID,
    code: str,
    status: str,
    submitted_at: datetime,
    auction_pending: bool,
) -> int:
    oid = (
        await session.execute(
            text(
                "insert into oms_order (account_id, code, side, price, qty, status,"
                " submitted_at, auction_pending)"
                " values (:aid, :code, 'buy', 10.00, 100, :status, :ts, :pend)"
                " returning id"
            ),
            {
                "aid": account_id,
                "code": code,
                "status": status,
                "ts": submitted_at,
                "pend": auction_pending,
            },
        )
    ).scalar_one()
    return int(oid)


async def test_list_and_clear_boundaries_and_order_on_real_db() -> None:
    """行集、半开窗口边界与 ORDER BY 时序的精确断言。"""
    async with _temp_repo() as (repo, aid, _engine):
        session = repo.session
        # 先插「时间晚、id 小」的行：若 ORDER BY 失效（堆序/插入序），两种顺序可区分。
        hit_late = await _insert_order(
            session, account_id=aid, code="600002",
            status="partial", submitted_at=DAY + timedelta(hours=9, minutes=22),
            auction_pending=True,
        )
        hit_early = await _insert_order(
            session, account_id=aid, code="600001",
            status="submitted", submitted_at=DAY + timedelta(hours=9, minutes=16),
            auction_pending=True,
        )
        # 半开窗口 [since, before) 的两个边界：since 相等要命中，before 相等不命中。
        at_since = await _insert_order(
            session, account_id=aid, code="600010",
            status="submitted", submitted_at=SINCE,
            auction_pending=True,
        )
        at_before = await _insert_order(
            session, account_id=aid, code="600011",
            status="submitted", submitted_at=BEFORE,
            auction_pending=True,
        )
        # 同一时间戳两行：ORDER BY 的 id 次序兜底（先插入者 id 小）。
        tie_a = await _insert_order(
            session, account_id=aid, code="600012",
            status="submitted", submitted_at=DAY + timedelta(hours=9, minutes=20),
            auction_pending=True,
        )
        tie_b = await _insert_order(
            session, account_id=aid, code="600013",
            status="submitted", submitted_at=DAY + timedelta(hours=9, minutes=20),
            auction_pending=True,
        )
        # 窗口外的三种不命中：早于 since / 晚于 before / 标记 false / 终态。
        before_since = await _insert_order(
            session, account_id=aid, code="600014",
            status="submitted", submitted_at=SINCE - timedelta(minutes=1),
            auction_pending=True,
        )
        late = await _insert_order(
            session, account_id=aid, code="600015",
            status="submitted", submitted_at=DAY + timedelta(hours=9, minutes=30),
            auction_pending=True,
        )
        miss_flag = await _insert_order(
            session, account_id=aid, code="600016",
            status="submitted", submitted_at=DAY + timedelta(hours=9, minutes=17),
            auction_pending=False,
        )
        # 终态 + true 是**历史存量污染**的形态（修复前终态转换不清标记，Orca 跟踪
        # 项 107）：当前应用路径按不变式 `auction_pending ⇒ 在途` 已不会产出（终态
        # 统一走 `Order.enter_terminal`），历史行由迁移 `20261287_auction_pending_fix`
        # 回填；这里用裸 SQL 造它，只为钉住 clear 的**清理边界**，不是缺口用例。
        terminal_polluted = await _insert_order(
            session, account_id=aid, code="600017",
            status="filled", submitted_at=DAY + timedelta(hours=9, minutes=18),
            auction_pending=True,
        )

        orders = await repo.list_auction_pending_orders(since=SINCE, before=BEFORE)
        expected = {
            at_since: (SINCE, at_since),
            hit_early: (DAY + timedelta(hours=9, minutes=16), hit_early),
            tie_a: (DAY + timedelta(hours=9, minutes=20), tie_a),
            tie_b: (DAY + timedelta(hours=9, minutes=20), tie_b),
            hit_late: (DAY + timedelta(hours=9, minutes=22), hit_late),
        }
        mine = [o.id for o in orders if o.id in expected]
        # 全序断言：submitted_at 升序（at_since 00:00 最早，hit_early 09:16 < 同刻
        # tie_a/tie_b 按 id 升序 < hit_late 09:22）。插入序是 [hit_late 最先]，
        # 与期望序相反——ORDER BY 被删或退化成堆序时这里必红。
        assert mine == [at_since, hit_early, tie_a, tie_b, hit_late], (
            "ORDER BY submitted_at, id 的实际顺序不符"
        )
        assert not {o.id for o in orders} & {
            at_before, before_since, late, miss_flag, terminal_polluted
        }, "before 边界（严格 <）、since 之前、false、终态都不应命中"

        cleared = await repo.clear_auction_pending(since=SINCE)
        # 精确数：清理无上界，本用例 since(含) 之后在途且 true 的恰 7 行
        # （hit_late / hit_early / at_since / at_before / tie_a / tie_b / late）；
        # before_since 在下界外、terminal_polluted 终态、miss_flag 已 false，都不计入。
        assert cleared == 7, f"清理行数应精确为 7，实际 {cleared}"

        flags: dict[int, bool] = dict(
            (
                await session.execute(
                    text(
                        "select id, auction_pending from oms_order"
                        " where id = any(:ids)"
                    ),
                    {
                        "ids": [
                            hit_early, hit_late, at_since, at_before, tie_a,
                            tie_b, late, before_since, miss_flag, terminal_polluted,
                        ]
                    },
                )
            ).all()
        )
        for cleared_id in (hit_early, hit_late, at_since, at_before, tie_a, tie_b, late):
            assert flags[cleared_id] is False, f"在途竞价单 {cleared_id} 应被清理"
        assert flags[before_since] is True, "早于 since 的行不应被清理（下界）"
        assert flags[miss_flag] is False, "本来就是 false 的行保持 false"
        # **清理边界**，不是「终态该行保持 true」的行为承诺：`clear_auction_pending`
        # 只兜底在途竞价单（`status IN ('submitted','partial')`），不越界改终态行——
        # 否则终态转换漏清标记会被它悄悄抹平，缺口用例（应用路径不该产出这种行）
        # 就没人守了。不变式 `auction_pending ⇒ 在途` 由 `Order.enter_terminal` 与
        # 历史回填迁移 `20261287_auction_pending_fix` 保证，缺口的红→绿用例见
        # `tests/test_trading_auction_pending_terminal_db.py`（Orca 跟踪项 107）。
        assert flags[terminal_polluted] is True, "兜底清理越界改了终态行（边界已破）"
