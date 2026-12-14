"""roadmap #26：残余部分索引查询的谓词写法契约——裸列必须与索引谓词一致。

背景（`docs/roadmap.md` #26，PR #308 的同类残余）：PG 使用部分索引要求查询谓词
能由索引谓词**表达式级证明**蕴含。SQLAlchemy `.is_(True)` 渲染成 `IS true`，
planner 证不出与索引里的裸列 `enabled` / `is_default` 等价，索引用不上。行为上
两种写法行集相同（列都 `NOT NULL`，WHERE 语境下 `col IS TRUE` 与 `col` 等价），
所以**功能差异测不出来**，这里守实际执行的 SQL 文本。

覆盖的 6 处（按谓词点计，与 roadmap #26 一一对应）：

| 仓储方法 | 表 | 目标部分索引 | 索引谓词 |
|---|---|---|---|
| `clear_default_binding` | `agent_account_binding` | `uq_agent_account_binding_default` | `is_default AND revoked_at IS NULL` |
| `outbound_binding` | `channel_binding` | `ux_channel_binding_active_outbound` | `enabled AND direction IN ('outbound','both')` |
| `notification_binding` | `channel_binding` | 同上 | 同上 |
| `deactivate_outbound` | `channel_binding` | 同上 | 同上 |
| `enabled_external_binding` | `channel_binding` | （不适用） | 查询不限定 direction，见下 |
| `active_user_bindings_count` | `channel_binding` | （不适用） | 同上 |

后两处**有意不补 `direction`**：`enabled_external_binding` 的语义是「这个外部
会话是否已被任何启用绑定占用」（包括企微群这类 `direction='outbound'` 的只出站
绑定），`active_user_bindings_count` 的语义是「解除身份前，还有任何启用中的单聊
绑定引用它吗」。补 `direction IN ('inbound','both')` 会缩窄行集、改变业务判断，
所以它们接受普通索引 `ix_channel_binding_external(channel, external_type,
external_id)`，不追求命中部分唯一索引。裸列改造仍然做（统一规范形、去掉
`IS true` 这类不可证明的形状）。

守卫设计沿用 `test_trading_auction_pending_sql_db.py`（PR #308）：

- 判定对象是**实际执行的语句文本**（engine 的 `before_cursor_execute` 捕获），
  不是 ORM 语句对象的编译文本。`clear_default_binding` 的裸列谓词无法被 ORM
  evaluator 求值，`synchronize_session='auto'` 会静默降级 fetch，实发 UPDATE 带
  `RETURNING agent_account_binding.id`；判定必须看实发文本。
- 判定方式是 WHERE 区间的 **token 级**检查：目标列的每次出现都必须处于裸布尔
  谓词位置（向左跳过表限定符与括号后，前邻 token ∈ {AND, 区间起点}；向右跳过
  收括号后，后邻 token ∈ {AND, 区间终点}），且至少出现一次。`IS true` /
  `IS NOT FALSE` / `= true` / `CASE WHEN …` / `NOT col` 全部挡住。
- checker 自身由一组合成用例覆盖（不依赖真库）。

测试库卫生：本文件的写操作全部在**未提交事务**内执行、结束回滚，不落任何行。
默认 conftest 仍禁止指向生产库，不要为本文件放行 `ARENA_TEST_ALLOW_PROD_DB`。
"""
from __future__ import annotations

import re
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

import pytest
from sqlalchemy import case, event, select, text, true, update
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import aliased

from app.core.config import get_settings
from app.notification.infrastructure.channel_repository import SqlChannelRepository
from app.notification.infrastructure.models import ChannelBindingRow
from app.trading.infrastructure.models import AgentAccountBinding
from app.trading.infrastructure.sql_repository import SqlTradingRepository

# 本仓库 pytest asyncio_mode=auto、默认 loop_scope=session，无需 module 级 mark。

AGENT = uuid.UUID("44444444-4444-4444-4444-000000000001")
USER = uuid.UUID("33333333-3333-3333-3333-000000000001")

_WHERE_RE = re.compile(r"\bwhere\b", re.IGNORECASE)
_WHERE_END_RE = re.compile(r"\b(?:returning|order\s+by|limit|group\s+by)\b", re.IGNORECASE)
_TOKEN_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*|::|[<>=!]{1,2}|[(),.]|\S")
_IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")

# 裸列谓词两侧允许的邻接 token：AND 或区间端点。任何运算符/IS/WHEN/逗号等都不在此列。
_ALLOWED_BEFORE = {None, "and"}
_ALLOWED_AFTER = {None, "and"}


def _where_region(sql: str) -> str | None:
    """截取 WHERE 到语句尾（RETURNING / ORDER BY / LIMIT 之前）的文本区间。

    只看 WHERE 区间有两个原因：UPDATE 的 `SET enabled=false` 不属于谓词；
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


def _predicate_violations(sql: str, column: str) -> list[str]:
    """返回裸列契约的违反项；空列表 = 通过。按 WHERE 区间内的 token 邻接判定。"""
    region = _where_region(sql)
    if region is None:
        return [f"语句没有 WHERE 区间，无法判定谓词写法：{sql}"]
    tokens = _TOKEN_RE.findall(region.lower())
    hits = [i for i, tok in enumerate(tokens) if tok == column.lower()]
    if not hits:
        return [f"WHERE 区间没有 {column} 谓词：{sql}"]
    problems: list[str] = []
    for i in hits:
        before = _prev_significant(tokens, i)
        after = _next_significant(tokens, i)
        if before not in _ALLOWED_BEFORE or after not in _ALLOWED_AFTER:
            around = " ".join(tokens[max(i - 3, 0) : i + 4])
            problems.append(f"`… {around} …`：前邻 {before!r} / 后邻 {after!r}")
    return problems


def _assert_bare_predicate(sql: str, column: str) -> None:
    problems = _predicate_violations(sql, column)
    assert not problems, (
        f"布尔谓词不是与部分索引谓词一致的裸列写法（列 `{column}`）：\n  "
        + "\n  ".join(problems)
        + "\n事实口径（EXPLAIN 实测）：`IS true` 这类写法 PG 无法证明与索引谓词蕴含、"
        "查询丢部分索引；`= true` 会被常量折叠成裸列、当前与裸列同 plan，同样被本"
        "契约拒绝是因为要求与索引谓词逐字一致的规范形，不是因为它丢索引。\n"
        f"SQL：{sql}"
    )


def _render(stmt: Any) -> str:
    return str(
        stmt.compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )


# ---------------------------------------------------------------------------
# checker 自身：合成用例钉住「挡什么、不误红什么」（不依赖真库）
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("column", "model"),
    [("enabled", ChannelBindingRow), ("is_default", AgentAccountBinding)],
)
def test_checker_accepts_bare_predicate_in_any_conjunction_position(
    column: str, model: Any
) -> None:
    col = getattr(model, column)
    first = _render(select(model.id).where(col, model.id != 1))
    last = _render(select(model.id).where(model.id != 1, col))
    assert _predicate_violations(first, column) == []
    assert _predicate_violations(last, column) == []


def test_checker_accepts_table_alias() -> None:
    aliased_binding = aliased(ChannelBindingRow)
    sql = _render(
        select(aliased_binding.id).where(aliased_binding.enabled, true())
    )
    assert _predicate_violations(sql, "enabled") == []


def test_checker_ignores_update_set_clause() -> None:
    sql = _render(
        update(ChannelBindingRow)
        .where(ChannelBindingRow.enabled, ChannelBindingRow.target_kind == "agent")
        .values(enabled=False)
    )
    assert _predicate_violations(sql, "enabled") == []


@pytest.mark.parametrize(
    "render",
    [
        pytest.param(
            lambda: _render(
                select(ChannelBindingRow.id).where(ChannelBindingRow.enabled.is_(True))
            ),
            id="is-true",
        ),
        pytest.param(
            lambda: _render(
                select(ChannelBindingRow.id).where(ChannelBindingRow.enabled.is_not(False))
            ),
            id="is-not-false",
        ),
        pytest.param(
            lambda: _render(
                select(ChannelBindingRow.id).where(ChannelBindingRow.enabled == true())
            ),
            id="eq-true",
        ),
        pytest.param(
            lambda: _render(
                select(ChannelBindingRow.id).where(true() == ChannelBindingRow.enabled)
            ),
            id="true-eq-col",
        ),
        pytest.param(
            lambda: _render(
                select(ChannelBindingRow.id).where(
                    ChannelBindingRow.target_kind == "agent",
                    ChannelBindingRow.enabled.is_(True),
                )
            ),
            id="is-true-in-later-conjunct",
        ),
        pytest.param(
            lambda: _render(
                select(ChannelBindingRow.id).where(~ChannelBindingRow.enabled)
            ),
            id="negated",
        ),
    ],
)
def test_checker_rejects_wrapped_forms(render: Callable[[], str]) -> None:
    assert _predicate_violations(render(), "enabled") != []


def test_checker_rejects_case_wrapped_predicate() -> None:
    sql = _render(
        select(ChannelBindingRow.id).where(
            case((ChannelBindingRow.enabled, True), else_=False)
        )
    )
    assert _predicate_violations(sql, "enabled") != []


def test_checker_rejects_missing_predicate() -> None:
    sql = _render(select(ChannelBindingRow.id).where(ChannelBindingRow.target_kind == "agent"))
    assert _predicate_violations(sql, "enabled") != []


# ---------------------------------------------------------------------------
# 执行路径守卫：判定实际发给驱动的语句（真库）
# ---------------------------------------------------------------------------


@asynccontextmanager
async def _temp_session() -> AsyncIterator[tuple[Any, Any]]:
    """自建 engine/session（同 `test_trading_auction_pending_sql_db` 口径）。

    写操作全程不 commit：结束由 session close 回滚，不留残留。
    """
    engine = create_async_engine(get_settings().database_url)
    session_factory = async_sessionmaker(
        engine, expire_on_commit=False, autoflush=False
    )
    try:
        try:
            async with session_factory() as session:
                await session.execute(text("select 1 from channel_binding limit 1"))
        except Exception as exc:  # noqa: BLE001 - 任何连库失败都只表示「本机无库」
            pytest.skip(f"部分索引谓词守卫需要真库：{exc}")
        async with session_factory() as session:
            yield session, engine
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


async def _capture(call_for) -> str:
    async with _temp_session() as (session, engine):
        stmts = await _executed_sql(engine, lambda: call_for(session))
    assert len(stmts) == 1, (
        f"仓储方法应恰发一条语句；语句变多时守卫目标不明确，"
        f"需扩展守卫到实际执行的每条语句，而不是只挑一条。实发：{stmts}"
    )
    return stmts[0]


def _where_lower(sql: str) -> str:
    """WHERE 区间的小写文本；SELECT 列清单里的 `direction` 不算谓词。"""
    return (_where_region(sql) or "").lower()


async def test_clear_default_binding_executes_bare_predicate() -> None:
    stmt = await _capture(
        lambda session: SqlTradingRepository(session).clear_default_binding(
            AGENT, except_binding_id=7
        )
    )
    assert stmt.lower().lstrip().startswith("update agent_account_binding"), stmt
    _assert_bare_predicate(stmt, "is_default")


async def test_outbound_binding_executes_bare_predicate() -> None:
    stmt = await _capture(
        lambda session: SqlChannelRepository(session).outbound_binding(
            channel="feishu", target_kind="agent", target_id=AGENT
        )
    )
    assert stmt.lower().lstrip().startswith("select"), stmt
    _assert_bare_predicate(stmt, "enabled")
    assert "direction in (" in _where_lower(stmt), (
        "缺少 direction 谓词时用不上 ux_channel_binding_active_outbound："
        f"{stmt}"
    )


async def test_notification_binding_executes_bare_predicate() -> None:
    stmt = await _capture(
        lambda session: SqlChannelRepository(session).notification_binding(
            channel="feishu", user_id=USER
        )
    )
    assert stmt.lower().lstrip().startswith("select"), stmt
    _assert_bare_predicate(stmt, "enabled")
    assert "direction in (" in _where_lower(stmt), stmt


async def test_enabled_external_binding_executes_bare_predicate() -> None:
    stmt = await _capture(
        lambda session: SqlChannelRepository(session).enabled_external_binding(
            channel="feishu", external_type="user", external_id="ou_test"
        )
    )
    assert stmt.lower().lstrip().startswith("select"), stmt
    # 有意不补 direction（补了会改变「任何启用绑定都算占用」的语义）。
    assert "direction" not in _where_lower(stmt), (
        "enabled_external_binding 不得限定 direction：那会缩窄行集、改变冲突判定。"
        f"SQL：{stmt}"
    )
    _assert_bare_predicate(stmt, "enabled")


async def test_deactivate_outbound_executes_bare_predicate() -> None:
    stmt = await _capture(
        lambda session: SqlChannelRepository(session).deactivate_outbound(
            target_kind="agent", target_id=str(AGENT), exclude_id=3
        )
    )
    assert stmt.lower().lstrip().startswith("update channel_binding"), stmt
    _assert_bare_predicate(stmt, "enabled")
    assert "direction in (" in _where_lower(stmt), stmt


async def test_active_user_bindings_count_executes_bare_predicate() -> None:
    stmt = await _capture(
        lambda session: SqlChannelRepository(session).active_user_bindings_count(
            channel="feishu", external_id="ou_test"
        )
    )
    assert stmt.lower().lstrip().startswith("select count(*)"), stmt
    # 同 enabled_external_binding：不限定 direction，否则只出站绑定会被漏计。
    assert "direction" not in _where_lower(stmt), (
        "active_user_bindings_count 不得限定 direction：只出站绑定也引用该身份。"
        f"SQL：{stmt}"
    )
    _assert_bare_predicate(stmt, "enabled")
