"""部分索引查询的 SQL 谓词守卫共用实现。

两条守卫共用同一套判定（原实现分别抄在 `test_trading_auction_pending_sql_db.py`
与 `test_partial_index_bare_predicates_db.py`，约 70 行重复）：

1. **裸列谓词契约**：PG 用部分索引要求查询谓词能由索引谓词表达式级证明蕴含。
   `.is_(True)` 渲染成 `col IS true`，planner 证不出与索引里的裸列 `col` 等价，
   索引用不上。判定对象是**实际执行的语句文本**（`before_cursor_execute` 捕获），
   不是 ORM 语句对象的编译文本——UPDATE 经 `synchronize_session` 降级时实发文本
   会多 `RETURNING`，只看 ORM 编译文本会对错的语句空转。

2. **direction 绑定值**：`direction IN ($n, $m)` 的**参数值**也要钉住；列写法对、
   值集合被改（例如多塞一个 `inbound`）同样会破坏部分索引谓词的语义。

判定方式是 WHERE 区间的 **token 级**检查：目标列的每次出现都必须处于裸布尔谓词
位置（向左跳过表限定符与括号后，前邻 token ∈ {AND, 区间起点}；向右跳过收括号后，
后邻 token ∈ {AND, 区间终点}），且至少出现一次。任意合取位置、表别名、包一层
括号都不误红；`IS true` / `IS NOT FALSE` / `= true` / `true = col` / `CASE WHEN …` /
`NOT col` / `!= false` 全部挡住。

事实口径（EXPLAIN 实测）：只有 `IS true`（及 `IS NOT FALSE` / `CASE` 这类不能折叠
成裸列的写法）丢部分索引；`= true` 会被常量折叠成裸列、与裸列同 plan，被挡是因为
契约要求与索引谓词逐字一致的规范形，不是因为丢索引。
"""
from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from typing import Any

from sqlalchemy import event
from sqlalchemy.dialects import postgresql

_WHERE_RE = re.compile(r"\bwhere\b", re.IGNORECASE)
_WHERE_END_RE = re.compile(r"\b(?:returning|order\s+by|limit|group\s+by)\b", re.IGNORECASE)
_TOKEN_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*|::|[<>=!]{1,2}|[(),.]|\S")
_IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_DIRECTION_IN_RE = re.compile(r"\bdirection\s+in\s*\(([^)]*)\)", re.IGNORECASE)
_BIND_REF_RE = re.compile(r"\$(\d+)")
_LITERAL_RE = re.compile(r"'([^']*)'")

# 裸列谓词两侧允许的邻接 token：AND 或区间端点。任何运算符/IS/WHEN/逗号等都不在此列。
_ALLOWED_BEFORE = {None, "and"}
_ALLOWED_AFTER = {None, "and"}


def where_region(sql: str) -> str | None:
    """截取 WHERE 到语句尾（RETURNING / ORDER BY / LIMIT 之前）的文本区间。

    只看 WHERE 区间有两个原因：UPDATE 的 SET 子句不属于谓词；语句其它部分的列
    引用（SELECT 列清单）也不该按布尔谓词判定。
    """
    start = _WHERE_RE.search(sql)
    if start is None:
        return None
    tail = sql[start.end() :]
    end = _WHERE_END_RE.search(tail)
    return tail[: end.start()] if end else tail


def where_lower(sql: str) -> str:
    """WHERE 区间的小写文本；SELECT 列清单里的列引用不算谓词。"""
    return (where_region(sql) or "").lower()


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


def predicate_violations(sql: str, column: str) -> list[str]:
    """返回裸列契约的违反项；空列表 = 通过。按 WHERE 区间内的 token 邻接判定。"""
    region = where_region(sql)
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


def assert_bare_predicate(sql: str, column: str) -> None:
    problems = predicate_violations(sql, column)
    assert not problems, (
        f"布尔谓词不是与部分索引谓词一致的裸列写法（列 `{column}`）：\n  "
        + "\n  ".join(problems)
        + "\n事实口径（EXPLAIN 实测）：`IS true` 这类写法 PG 无法证明与索引谓词蕴含、"
        "查询丢部分索引（`IS NOT FALSE` / `CASE` 同理）；`= true` 会被常量折叠成裸列、"
        "当前与裸列同 plan，同样被本契约拒绝是因为要求与索引谓词逐字一致的规范形，"
        "不是因为它丢索引。\n"
        f"SQL：{sql}"
    )


def direction_in_values(sql: str, params: tuple[Any, ...]) -> tuple[Any, ...] | None:
    """取 WHERE 里 `direction IN (...)` 的值集合（支持绑定参数与字面量）。

    返回 `None` 表示语句没有 direction IN 谓词。绑定参数按 `$n` 从 `params`
    的**位置**取值（asyncpg 的实发参数顺序即 `$n` 下标）。
    """
    match = _DIRECTION_IN_RE.search(sql)
    if match is None:
        return None
    body = match.group(1)
    refs = _BIND_REF_RE.findall(body)
    if refs:
        return tuple(params[int(ref) - 1] for ref in refs)
    return tuple(_LITERAL_RE.findall(body))


def render_sql(stmt: Any) -> str:
    """把 ORM 语句对象编译成带字面量的 PostgreSQL 文本（合成用例用）。"""
    return str(
        stmt.compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )


async def capture_executed(
    engine: Any, call: Callable[[], Awaitable[object]]
) -> list[tuple[str, tuple[Any, ...]]]:
    """执行 `call`，返回期间实际发给驱动的 (语句文本, 位置参数)（真库守卫用）。"""
    captured: list[tuple[str, tuple[Any, ...]]] = []

    def _before(conn, cursor, statement, parameters, context, executemany):
        params = () if parameters is None else tuple(parameters)
        captured.append((statement, params))

    event.listen(engine.sync_engine, "before_cursor_execute", _before)
    try:
        await call()
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", _before)
    return captured


async def capture_statements(
    engine: Any, call: Callable[[], Awaitable[object]]
) -> list[str]:
    """执行 `call`，只返回期间实际发给驱动的语句文本。"""
    return [statement for statement, _ in await capture_executed(engine, call)]