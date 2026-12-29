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

守卫分三层（checker 实现与 PR #308 的竞价池守卫共用
`tests/sql_predicate_guard.py`，不再各抄一份）：

1. **裸列谓词**：判定对象是**实际执行的语句文本**（`before_cursor_execute` 捕获），
   不是 ORM 语句对象的编译文本。`clear_default_binding` 的裸列谓词无法被 ORM
   evaluator 求值，`synchronize_session='auto'` 会静默降级 fetch，实发 UPDATE 带
   `RETURNING agent_account_binding.id`；判定必须看实发文本。
2. **direction 绑定值**：`direction IN ($n,$m)` 的**参数值集合**必须是
   `('outbound','both')`——列写法对、值集合被改（例如多塞 `inbound`）同样破坏
   部分索引谓词语义。
3. **索引本身还在**：用 `pg_indexes` 钉住三张目标部分唯一索引的**表、列、谓词**
   （`is_default AND revoked_at IS NULL` / `enabled AND direction IN (...)`），
   索引被删、改名或谓词被改都要红。

checker 自身由一组合成用例覆盖（不依赖真库）。

测试库卫生：本文件的写操作全部在**未提交事务**内执行、结束回滚，不落任何行。
默认 conftest 仍禁止指向生产库，不要为本文件放行 `ARENA_TEST_ALLOW_PROD_DB`。
"""
from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

import pytest
from sqlalchemy import case, select, text, true, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import aliased

from app.core.config import get_settings
from app.notification.infrastructure.channel_repository import SqlChannelRepository
from app.notification.infrastructure.models import ChannelBindingRow
from app.trading.infrastructure.models import AgentAccountBinding
from app.trading.infrastructure.sql_repository import SqlTradingRepository
from tests.sql_predicate_guard import (
    assert_bare_predicate,
    capture_executed,
    direction_in_values,
    predicate_violations,
    render_sql,
    where_lower,
)

# 本仓库 pytest asyncio_mode=auto、默认 loop_scope=session，无需 module 级 mark。

AGENT = uuid.UUID("44444444-4444-4444-4444-000000000001")
USER = uuid.UUID("33333333-3333-3333-3333-000000000001")

# 与 `ux_channel_binding_active_outbound` 的索引谓词一致；改成别的集合必须红。
_OUTBOUND_DIRECTION_VALUES = ("outbound", "both")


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
    first = render_sql(select(model.id).where(col, model.id != 1))
    last = render_sql(select(model.id).where(model.id != 1, col))
    assert predicate_violations(first, column) == []
    assert predicate_violations(last, column) == []


def test_checker_accepts_table_alias() -> None:
    aliased_binding = aliased(ChannelBindingRow)
    sql = render_sql(
        select(aliased_binding.id).where(aliased_binding.enabled, true())
    )
    assert predicate_violations(sql, "enabled") == []


def test_checker_ignores_update_set_clause() -> None:
    sql = render_sql(
        update(ChannelBindingRow)
        .where(ChannelBindingRow.enabled, ChannelBindingRow.target_kind == "agent")
        .values(enabled=False)
    )
    assert predicate_violations(sql, "enabled") == []


@pytest.mark.parametrize(
    "render",
    [
        pytest.param(
            lambda: render_sql(
                select(ChannelBindingRow.id).where(ChannelBindingRow.enabled.is_(True))
            ),
            id="is-true",
        ),
        pytest.param(
            lambda: render_sql(
                select(ChannelBindingRow.id).where(ChannelBindingRow.enabled.is_not(False))
            ),
            id="is-not-false",
        ),
        pytest.param(
            lambda: render_sql(
                select(ChannelBindingRow.id).where(ChannelBindingRow.enabled == true())
            ),
            id="eq-true",
        ),
        pytest.param(
            lambda: render_sql(
                select(ChannelBindingRow.id).where(true() == ChannelBindingRow.enabled)
            ),
            id="true-eq-col",
        ),
        pytest.param(
            lambda: render_sql(
                select(ChannelBindingRow.id).where(
                    ChannelBindingRow.target_kind == "agent",
                    ChannelBindingRow.enabled.is_(True),
                )
            ),
            id="is-true-in-later-conjunct",
        ),
        pytest.param(
            lambda: render_sql(
                select(ChannelBindingRow.id).where(~ChannelBindingRow.enabled)
            ),
            id="negated",
        ),
    ],
)
def test_checker_rejects_wrapped_forms(render: Callable[[], str]) -> None:
    assert predicate_violations(render(), "enabled") != []


def test_checker_rejects_case_wrapped_predicate() -> None:
    sql = render_sql(
        select(ChannelBindingRow.id).where(
            case((ChannelBindingRow.enabled, True), else_=False)
        )
    )
    assert predicate_violations(sql, "enabled") != []


def test_checker_rejects_missing_predicate() -> None:
    sql = render_sql(select(ChannelBindingRow.id).where(ChannelBindingRow.target_kind == "agent"))
    assert predicate_violations(sql, "enabled") != []


def test_checker_reads_direction_bind_values_by_position() -> None:
    """`direction IN ($5,$6)` 按 `$n` 下标取参数；字面量写法也能读。"""
    params = ("feishu", "agent", "target", 1, "outbound", "both")
    assert direction_in_values(
        "WHERE a = $1 AND direction IN ($5::VARCHAR, $6::VARCHAR) LIMIT $4", params
    ) == ("outbound", "both")
    assert direction_in_values(
        "WHERE direction IN ('outbound', 'both')", ()
    ) == ("outbound", "both")
    assert direction_in_values("WHERE a = $1", params) is None


def test_eq_true_failure_message_states_the_measured_fact() -> None:
    """P3-1 文案纠正：`= true` 与裸列同 plan，只有 `IS true` 这类写法丢索引。"""
    sql = render_sql(select(ChannelBindingRow.id).where(ChannelBindingRow.enabled == true()))
    with pytest.raises(AssertionError) as excinfo:
        assert_bare_predicate(sql, "enabled")
    message = str(excinfo.value)
    assert "常量折叠" in message, "失败文案必须说明 `= true` 会被折叠、不丢索引"
    assert "IS true" in message, "失败文案必须点名真正丢索引的写法"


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


async def _capture(
    call_for: Callable[[Any], Awaitable[object]],
) -> tuple[str, tuple[Any, ...]]:
    async with _temp_session() as (session, engine):
        captured = await capture_executed(engine, lambda: call_for(session))
    assert len(captured) == 1, (
        f"仓储方法应恰发一条语句；语句变多时守卫目标不明确，"
        f"需扩展守卫到实际执行的每条语句，而不是只挑一条。实发：{captured}"
    )
    return captured[0]


async def test_clear_default_binding_executes_bare_predicate() -> None:
    stmt, _params = await _capture(
        lambda session: SqlTradingRepository(session).clear_default_binding(
            AGENT, except_binding_id=7
        )
    )
    assert stmt.lower().lstrip().startswith("update agent_account_binding"), stmt
    assert_bare_predicate(stmt, "is_default")


async def test_outbound_binding_executes_bare_predicate_and_outbound_values() -> None:
    stmt, params = await _capture(
        lambda session: SqlChannelRepository(session).outbound_binding(
            channel="feishu", target_kind="agent", target_id=AGENT
        )
    )
    assert stmt.lower().lstrip().startswith("select"), stmt
    assert_bare_predicate(stmt, "enabled")
    assert direction_in_values(stmt, params) == _OUTBOUND_DIRECTION_VALUES, (
        "direction 的 IN 值集合必须与 ux_channel_binding_active_outbound 的谓词一致："
        f"{direction_in_values(stmt, params)!r}；SQL：{stmt}"
    )


async def test_notification_binding_executes_bare_predicate_and_outbound_values() -> None:
    stmt, params = await _capture(
        lambda session: SqlChannelRepository(session).notification_binding(
            channel="feishu", user_id=USER
        )
    )
    assert stmt.lower().lstrip().startswith("select"), stmt
    assert_bare_predicate(stmt, "enabled")
    assert direction_in_values(stmt, params) == _OUTBOUND_DIRECTION_VALUES, (
        f"{direction_in_values(stmt, params)!r}；SQL：{stmt}"
    )


async def test_enabled_external_binding_executes_bare_predicate() -> None:
    stmt, params = await _capture(
        lambda session: SqlChannelRepository(session).enabled_external_binding(
            channel="feishu", external_type="user", external_id="ou_test"
        )
    )
    assert stmt.lower().lstrip().startswith("select"), stmt
    # 有意不补 direction（补了会改变「任何启用绑定都算占用」的语义）。
    assert "direction" not in where_lower(stmt), (
        "enabled_external_binding 不得限定 direction：那会缩窄行集、改变冲突判定。"
        f"SQL：{stmt}"
    )
    assert direction_in_values(stmt, params) is None, stmt
    assert_bare_predicate(stmt, "enabled")


async def test_deactivate_outbound_executes_bare_predicate_and_outbound_values() -> None:
    stmt, params = await _capture(
        lambda session: SqlChannelRepository(session).deactivate_outbound(
            target_kind="agent", target_id=str(AGENT), exclude_id=3
        )
    )
    assert stmt.lower().lstrip().startswith("update channel_binding"), stmt
    assert_bare_predicate(stmt, "enabled")
    assert direction_in_values(stmt, params) == _OUTBOUND_DIRECTION_VALUES, (
        f"{direction_in_values(stmt, params)!r}；SQL：{stmt}"
    )


async def test_active_user_bindings_count_executes_bare_predicate() -> None:
    stmt, params = await _capture(
        lambda session: SqlChannelRepository(session).active_user_bindings_count(
            channel="feishu", external_id="ou_test"
        )
    )
    assert stmt.lower().lstrip().startswith("select count(*)"), stmt
    # 同 enabled_external_binding：不限定 direction，否则只出站绑定会被漏计。
    assert "direction" not in where_lower(stmt), (
        "active_user_bindings_count 不得限定 direction：只出站绑定也引用该身份。"
        f"SQL：{stmt}"
    )
    assert direction_in_values(stmt, params) is None, stmt
    assert_bare_predicate(stmt, "enabled")


# ---------------------------------------------------------------------------
# 索引本身：目标部分唯一索引的表 / 列 / 谓词仍在（索引被删、改名、改谓词都红）
# ---------------------------------------------------------------------------

# name -> (表, 列, 谓词里必须出现的片段, 谓词里不得出现的片段)
_TARGET_PARTIAL_INDEXES: dict[
    str, tuple[str, tuple[str, ...], tuple[str, ...], tuple[str, ...]]
] = {
    "uq_agent_account_binding_default": (
        "agent_account_binding",
        ("agent_id",),
        ("is_default", "revoked_at is null"),
        (),
    ),
    "ux_channel_binding_active_outbound": (
        "channel_binding",
        ("target_kind", "target_id"),
        ("enabled", "'outbound'", "'both'"),
        ("'inbound'",),
    ),
    "ux_channel_binding_active_inbound": (
        "channel_binding",
        ("channel", "external_type", "external_id"),
        ("enabled", "'inbound'", "'both'"),
        ("'outbound'",),
    ),
}


async def test_target_partial_indexes_exist_with_expected_columns_and_predicate() -> None:
    names = ", ".join(f"'{name}'" for name in _TARGET_PARTIAL_INDEXES)
    async with _temp_session() as (session, _engine):
        rows = (
            await session.execute(
                text(
                    "select indexname, indexdef from pg_indexes"
                    f" where schemaname = current_schema() and indexname in ({names})"
                )
            )
        ).all()
    indexdefs = {row.indexname: row.indexdef.lower() for row in rows}
    for name, (table, columns, needles, forbidden) in _TARGET_PARTIAL_INDEXES.items():
        assert name in indexdefs, (
            f"目标部分索引不见了：{name}（索引被删或改名）；实际：{sorted(indexdefs)}"
        )
        definition = indexdefs[name]
        assert "unique index" in definition, definition
        on_part = definition.split(" on ", 1)[1]
        assert on_part.startswith((f"public.{table} ", f"{table} ")), (
            f"{name} 建在了别的表上：{definition}"
        )
        assert f"({', '.join(columns)})" in definition, (
            f"{name} 的列变了：期望 {columns}；{definition}"
        )
        assert " where " in definition, f"{name} 不再是部分索引：{definition}"
        predicate = definition.split(" where ", 1)[1]
        for needle in needles:
            assert needle in predicate, (
                f"{name} 的索引谓词缺 {needle!r}：{definition}"
            )
        for needle in forbidden:
            assert needle not in predicate, (
                f"{name} 的索引谓词出现了不该有的 {needle!r}：{definition}"
            )