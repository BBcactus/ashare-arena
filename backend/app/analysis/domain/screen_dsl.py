"""选股 DSL：解析、校验与三值求值。

DSL 是前端与 agent 共用的结构化查询语言（docs/design/stock-screener-design.md
§5.2）。本模块只做纯逻辑——不碰数据库、不碰框架：

- `parse()` 把外部 payload 变成一个已校验的 `ParsedQuery`，任何非法输入都在
  这里抛 `InvalidArgument`（错误码 `screen.*`，HTTP 422），绝不静默忽略；
- `evaluate()` 按 SQL 的三值逻辑求值：字段为 null 时**所有算子都不命中**
  （包括 `not_in` 与 `not`），结果保持 `None`，调用方据此把字段记进 `missing`；
- `sort_items()` 保证「空值恒最后 + code 升序兜底」，同输入必得同顺序。

字段名字、算子、值类型全部来自 `screen_fields.FIELD_SPECS`，这里不硬编码任何
字段算子——新增字段只改目录，DSL 自动支持。唯一的字段级钩子是 `code`：
比较前统一 `normalize_code` 成 6 位数字（接受 sh/sz/bj 前缀）。

`live=true` 是查询级开关（不是 where 条件）：只允许查当前交易日盘中快照，
不能与 `trade_date` 同时出现（错误码 `screen.live.trade_date_forbidden`）。
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date, datetime, time
from typing import Any, Final, NoReturn

from app.analysis.domain.screen_fields import FIELD_BY_NAME, FieldSpec, resolve_field
from app.shared.kernel.errors import InvalidArgument
from app.shared.kernel.trading_rules import normalize_code

TRADE_DATE_FIELD: Final = "trade_date"
#: 板块聚合字段的查询级锁定参数（不是条件字段）：kind 缺省 concept。
SECTOR_KINDS: Final = ("concept", "industry")
DEFAULT_SECTOR_KIND: Final = "concept"
MAX_DEPTH: Final = 8
MAX_NODES: Final = 200
MAX_ORDER_BY: Final = 5
MAX_INCLUDE: Final = 50
MAX_IN_VALUES: Final = 200
MAX_TEXT_LENGTH: Final = 64
DEFAULT_LIMIT: Final = 50
MAX_LIMIT: Final = 200
MAX_OFFSET_SPAN: Final = 6000

_GROUP_KEYS: Final = frozenset({"and", "or", "not"})
_QUERY_KEYS: Final = frozenset(
    {
        "trade_date",
        "where",
        "order_by",
        "group_by",
        "limit",
        "offset",
        "include",
        "sector_kind",
        "sector_name",
        "live",
    }
)
_CONDITION_KEYS: Final = frozenset({"field", "expr", "op", "value", "amp_cap"})
_DIRECTIONS: Final = frozenset({"asc", "desc"})
_NUMERIC_TYPES: Final = frozenset({"number", "ratio", "money", "int"})
#: `expr`（右值字段引用）只支持两值比较；between/in/contains 没有「另一个字段」语义。
_EXPR_OPS: Final = frozenset({"=", "!=", ">", ">=", "<", "<="})
#: 条件回显：算子用符号，字段用目录里的中文 label（稳定、与前端同一套词）。
_OP_TEXT: Final = {
    "=": "=",
    "!=": "≠",
    ">": ">",
    ">=": "≥",
    "<": "<",
    "<=": "≤",
    "between": "介于",
    "in": "属于",
    "not_in": "不属于",
    "contains": "包含",
}
#: 查询时可覆写参数的字段（目前只有盒体天数的振幅上限）。
_OVERRIDABLE_PARAMS: Final = frozenset({"amp_cap"})


# ---------------------------------------------------------------------------
# 数据模型
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Condition:
    """一个叶子条件。`text` 是稳定的人读渲染（回显与 explain 都用它）。

    三种右值形态：
    - 常量：`value` 直接是期望值；
    - 常量 × 字段（`expr`）：`value` 是系数（缺省 1），右值取同一行的 `rhs` 字段；
    - 参数覆写（`amp_cap`）：右值仍是常量，但左值按覆写参数现算（`values_key`）。
    """

    field: str
    op: str
    value: Any
    text: str
    spec: FieldSpec
    index: int
    #: `expr` 解析出的右值字段（数值型、单值）；为 None 表示常量比较。
    rhs: FieldSpec | None = None
    #: `expr` 的右值系数：`实际右值 = rhs 行值 × multiplier`。
    multiplier: float = 1.0
    #: 覆写物化指标的计算参数（目前只有 `box_days_*` 的 `amp_cap`）。
    amp_cap: float | None = None

    @property
    def values_key(self) -> str:
        """求值时左值从 row 的哪个键取：默认是字段名，带参数覆写时是合成键。"""
        if self.amp_cap is None:
            return self.field
        return override_key(self.field, self.amp_cap)

    @property
    def fields(self) -> set[str]:
        """本条件用到的全部字段（含右值字段），供装载与可用性校验。"""
        return {self.field} if self.rhs is None else {self.field, self.rhs.name}


def override_key(field: str, amp_cap: float) -> str:
    """参数覆写值在 row 里的键（读适配器按同一函数写入，避免两处拼字符串）。"""
    return f"{field}#amp_cap={amp_cap:g}"


@dataclass(frozen=True, slots=True)
class Group:
    """and / or / not 组合。`not` 语义 = 对所有子节点 AND 后取反。"""

    op: str
    children: tuple[Node, ...]


type Node = Condition | Group


@dataclass(frozen=True, slots=True)
class ParsedQuery:
    """校验后的查询。`conditions` 是叶子条件的前序展开，供 explain 用。"""

    trade_date: date | None
    where: Node
    order_by: tuple[tuple[str, str], ...]
    group_by: tuple[str, ...]
    limit: int
    offset: int
    include: tuple[str, ...]
    conditions: tuple[Condition, ...]
    #: 板块聚合的板块锁定口径（只对 `sector_*` 字段生效；不是 where 条件）。
    sector_kind: str = DEFAULT_SECTOR_KIND
    sector_name: str | None = None
    #: 盘中实时选股：`live=true` 用实时快照现算 P1（不读当日物化、不写日线事实表）。
    live: bool = False

    @property
    def used_fields(self) -> set[str]:
        used: set[str] = set()
        for condition in self.conditions:
            used |= condition.fields
        return used


# ---------------------------------------------------------------------------
# 解析与校验
# ---------------------------------------------------------------------------


def parse(payload: Any) -> ParsedQuery:
    """解析外部 payload；非法输入抛 `InvalidArgument`（code=`screen.*`）。"""
    if not isinstance(payload, dict):
        _fail(
            "screen.condition.ambiguous",
            "query 必须是一个对象",
            expected=sorted(_QUERY_KEYS),
        )
    body: dict[str, Any] = payload
    unknown = set(body) - _QUERY_KEYS
    if unknown:
        _fail(
            "screen.condition.ambiguous",
            f"query 里有未知键：{', '.join(sorted(unknown))}",
            expected=sorted(_QUERY_KEYS),
        )

    trade_date = _parse_trade_date(body.get(TRADE_DATE_FIELD))
    live = _parse_live(body.get("live"))
    if live and trade_date is not None:
        _fail(
            "screen.live.trade_date_forbidden",
            "live=true 只能查当前交易日盘中快照，不能同时传 trade_date；"
            "历史/盘后日期请去掉 live",
            field="trade_date",
            expected=["去掉 trade_date 或去掉 live"],
        )
    where_payload = body.get("where")
    state = _ParseState()
    where = _parse_where(where_payload, state, depth=0)
    conditions = state.conditions

    order_by = _parse_order_by(body.get("order_by"))
    group_by = _parse_group_by(body.get("group_by"))
    include = _parse_include(body.get("include"))
    sector_kind = _parse_sector_kind(body.get("sector_kind"))
    sector_name = _parse_sector_name(body.get("sector_name"))
    limit = _parse_limit(body.get("limit"))
    offset = _parse_offset(body.get("offset"), limit)

    return ParsedQuery(
        trade_date=trade_date,
        where=where,
        order_by=order_by,
        group_by=group_by,
        limit=limit,
        offset=offset,
        include=include,
        conditions=tuple(conditions),
        sector_kind=sector_kind,
        sector_name=sector_name,
        live=live,
    )


@dataclass
class _ParseState:
    nodes: int = 0
    conditions: list[Condition] = field(default_factory=list)


def _parse_trade_date(raw: Any) -> date | None:
    if raw is None:
        return None
    if isinstance(raw, datetime):
        return raw.date()
    if isinstance(raw, date):
        return raw
    if isinstance(raw, str):
        try:
            return date.fromisoformat(raw)
        except ValueError:
            pass
    _fail(
        "screen.type_mismatch",
        "trade_date 必须是 YYYY-MM-DD 字符串或 null",
        expected="date",
        actual=type(raw).__name__,
    )


def _parse_live(raw: Any) -> bool:
    if raw is None:
        return False
    if not isinstance(raw, bool):
        _fail(
            "screen.type_mismatch",
            "live 必须是 true / false（true=查当前盘中实时快照）",
            expected="boolean",
            actual=type(raw).__name__,
        )
    return raw


def _parse_sector_kind(raw: Any) -> str:
    """板块聚合的 kind：只开放概念/行业（申万等其它口径留后续）。"""
    if raw is None:
        return DEFAULT_SECTOR_KIND
    if not isinstance(raw, str) or raw not in SECTOR_KINDS:
        _fail(
            "screen.type_mismatch",
            f"sector_kind 只能是 {' / '.join(SECTOR_KINDS)}，收到 {raw!r}",
            expected=list(SECTOR_KINDS),
        )
    return raw


def _parse_sector_name(raw: Any) -> str | None:
    """锁定具体板块名；不校验是否存在（是否存在由读适配器查库后回 `indicator.sector_ambiguous`）。"""
    if raw is None:
        return None
    if not isinstance(raw, str) or not raw.strip() or len(raw) > MAX_TEXT_LENGTH:
        _fail(
            "screen.type_mismatch",
            f"sector_name 需要 1..{MAX_TEXT_LENGTH} 字符的板块名",
            expected="string",
            actual=type(raw).__name__,
        )
    return raw.strip()


def _parse_where(raw: Any, state: _ParseState, *, depth: int) -> Node:
    if raw is None:
        return Group("and", ())
    if depth > MAX_DEPTH:
        _fail(
            "screen.where.too_large",
            f"where 嵌套超过 {MAX_DEPTH} 层",
            max_depth=MAX_DEPTH,
        )
    if not isinstance(raw, dict):
        _fail(
            "screen.condition.ambiguous",
            "where 必须是对象：{\"and\": [...]} / {\"or\": [...]} / {\"not\": [...]} 或单个条件",
            expected=["and", "or", "not", "field"],
        )

    keys = set(raw)
    group_keys = keys & _GROUP_KEYS
    if group_keys:
        if len(keys) != 1 or len(group_keys) != 1:
            _fail(
                "screen.condition.ambiguous",
                "组合节点只能有一个键（and / or / not）",
                expected=["and", "or", "not"],
            )
        op = next(iter(group_keys))
        children_raw = raw[op]
        if not isinstance(children_raw, list) or not children_raw:
            _fail(
                "screen.condition.ambiguous",
                f"{op} 的值必须是非空数组",
                expected="array",
            )
        if op == "not" and len(children_raw) > MAX_NODES:
            _fail("screen.where.too_large", f"not 子条件超过 {MAX_NODES} 个")
        children = tuple(
            _parse_where(child, state, depth=depth + 1) for child in children_raw
        )
        return Group(op, children)

    return _parse_condition(raw, state)


def _parse_condition(raw: dict[str, Any], state: _ParseState) -> Condition:
    unknown = set(raw) - _CONDITION_KEYS
    if unknown:
        _fail(
            "screen.condition.ambiguous",
            f"条件里有未知键：{', '.join(sorted(unknown))}",
            expected=sorted(_CONDITION_KEYS),
        )
    name = raw.get("field")
    if "field" in raw and (not isinstance(name, str) or not name):
        _fail(
            "screen.invalid_field",
            "field 必须是非空字符串",
            expected=sorted(FIELD_BY_NAME),
        )
    if not isinstance(name, str) or not name:
        # `expr` 是右值字段引用，不能单独成条件（三值比较必须有左值）。
        _fail(
            "screen.expr.invalid",
            "条件缺少 field；expr 是右值字段引用，"
            '形如 {"field": "close", "op": ">=", "expr": "ma5"}，'
            "不支持自由表达式（不引入 eval）",
            expected=sorted(FIELD_BY_NAME),
        )
    spec = resolve_field(name)
    if spec is None:
        _fail(
            "screen.invalid_field",
            f"未知字段 {name}；先调 screen_fields 查字段名，不要猜",
            expected=sorted(FIELD_BY_NAME),
        )

    rhs, multiplier = _parse_rhs(spec, raw)
    allowed_ops = _EXPR_OPS if rhs is not None else spec.ops
    op = raw.get("op")
    if not isinstance(op, str) or op not in allowed_ops:
        _fail(
            "screen.invalid_op",
            f"字段 {name}（{spec.type}）不支持算子 {op!r}"
            + ("；expr 只支持 = != > >= < <=" if rhs is not None else ""),
            field=name,
            expected=list(allowed_ops),
        )

    if rhs is None:
        if "value" not in raw:
            _fail(
                "screen.type_mismatch",
                f"字段 {name} 的条件缺少 value",
                field=name,
                expected=spec.type,
            )
        value = _coerce_value(spec, op, raw["value"])
    else:
        value = multiplier

    amp_cap = _parse_amp_cap(spec, raw)

    state.nodes += 1
    if state.nodes > MAX_NODES:
        _fail(
            "screen.where.too_large",
            f"where 叶子条件超过 {MAX_NODES} 个",
            max_nodes=MAX_NODES,
        )

    condition = Condition(
        field=spec.name,
        op=op,
        value=value,
        text=_render_condition(spec, op, value, rhs=rhs, amp_cap=amp_cap),
        spec=spec,
        index=len(state.conditions),
        rhs=rhs,
        multiplier=multiplier,
        amp_cap=amp_cap,
    )
    state.conditions.append(condition)
    return condition


def _parse_rhs(spec: FieldSpec, raw: dict[str, Any]) -> tuple[FieldSpec | None, float]:
    """解析 `expr`（右值字段引用）与系数 `value`；未给 expr 返回 (None, 1.0)。"""
    if "expr" not in raw:
        return None, 1.0
    if "amp_cap" in raw:
        _fail(
            "screen.condition.ambiguous",
            "amp_cap 只能和常量 value 一起用，不能与 expr 同时出现",
            field=spec.name,
            expected=["value", "amp_cap"],
        )
    if spec.type not in _NUMERIC_TYPES:
        _fail(
            "screen.invalid_field",
            f"expr 需要左侧字段是数值型；{spec.name} 是 {spec.type}",
            field=spec.name,
            expected=sorted(_NUMERIC_TYPES),
        )
    expr = raw["expr"]
    if not isinstance(expr, str) or not expr:
        _fail(
            "screen.invalid_field",
            "expr 必须是右值字段名（非空字符串），不支持自由表达式",
            field=spec.name,
            expected=sorted(FIELD_BY_NAME),
        )
    if expr == spec.name:
        _fail(
            "screen.expr.invalid",
            f"expr 右值不能是左侧字段自身（{spec.name}）",
            field=spec.name,
        )
    try:
        rhs = resolve_field(expr)
    except InvalidArgument as exc:
        # 窗口越界/未注册对调用方都是「这个右值不存在」，统一报 invalid_field。
        _fail(
            "screen.invalid_field",
            f"expr 右值字段不可用：{exc.message}",
            field=expr,
            expected=sorted(FIELD_BY_NAME),
        )
    if rhs is None:
        _fail(
            "screen.invalid_field",
            f"expr 引用了未知字段 {expr}；先调 screen_fields(phase='P1') 查字段名",
            field=expr,
            expected=sorted(FIELD_BY_NAME),
        )
    if rhs.type not in _NUMERIC_TYPES:
        _fail(
            "screen.invalid_field",
            f"expr 只能引用数值型字段；{rhs.name} 是 {rhs.type}",
            field=expr,
            expected=sorted(_NUMERIC_TYPES),
        )
    return rhs, _parse_multiplier(spec, raw.get("value", 1.0))


def _parse_multiplier(spec: FieldSpec, raw: Any) -> float:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        _fail(
            "screen.type_mismatch",
            f"expr 的 value 是右值系数（数字，缺省 1）；{spec.name} 收到 {raw!r}",
            field=spec.name,
            expected="positive number",
        )
    multiplier = float(raw)
    if not math.isfinite(multiplier) or multiplier <= 0:
        _fail(
            "screen.type_mismatch",
            f"expr 的系数必须 > 0 且有限；{spec.name} 收到 {raw!r}",
            field=spec.name,
            expected="positive number",
        )
    return multiplier


def _parse_amp_cap(spec: FieldSpec, raw: dict[str, Any]) -> float | None:
    """`amp_cap`：按自定义振幅上限现算 `box_days_*`（默认口径仍是物化的 15%）。"""
    if "amp_cap" not in raw:
        return None
    if not (set(spec.params or ()) & _OVERRIDABLE_PARAMS):
        supported = sorted(
            name for name, item in FIELD_BY_NAME.items() if set(item.params or ()) & _OVERRIDABLE_PARAMS
        )
        _fail(
            "screen.invalid_field",
            f"字段 {spec.name} 不支持 amp_cap；只有 {', '.join(supported)} 可用",
            field=spec.name,
            expected=supported,
        )
    cap = raw["amp_cap"]
    if isinstance(cap, bool) or not isinstance(cap, (int, float)):
        _fail(
            "screen.type_mismatch",
            f"{spec.name} 的 amp_cap 必须是 (0, 1] 的小数（0.12 = 12%）",
            field=spec.name,
            expected="number",
        )
    value = float(cap)
    if not math.isfinite(value) or not 0 < value <= 1:
        _fail(
            "screen.type_mismatch",
            f"{spec.name} 的 amp_cap 必须在 (0, 1] 之间（0.12 = 12%），收到 {cap!r}",
            field=spec.name,
            expected=[0, 1],
        )
    return value


def _coerce_value(spec: FieldSpec, op: str, raw: Any) -> Any:
    if op == "between":
        if not isinstance(raw, (list, tuple)) or len(raw) != 2:
            _fail(
                "screen.type_mismatch",
                f"{spec.name} 的 between 值必须是 [low, high] 两元素数组",
                field=spec.name,
                expected="[low, high]",
            )
        low = _coerce_scalar(spec, raw[0])
        high = _coerce_scalar(spec, raw[1])
        if low > high:
            _fail(
                "screen.type_mismatch",
                f"{spec.name} 的 between 下界大于上界",
                field=spec.name,
                expected="low <= high",
            )
        return (low, high)
    if op in ("in", "not_in"):
        if not isinstance(raw, (list, tuple)) or not raw:
            _fail(
                "screen.type_mismatch",
                f"{spec.name} 的 {op} 值必须是非空数组",
                field=spec.name,
                expected="array",
            )
        if len(raw) > MAX_IN_VALUES:
            _fail(
                "screen.where.too_large",
                f"{spec.name} 的 {op} 值最多 {MAX_IN_VALUES} 个",
                field=spec.name,
                max_values=MAX_IN_VALUES,
            )
        return tuple(_coerce_scalar(spec, item) for item in raw)
    return _coerce_scalar(spec, raw)


def _coerce_scalar(spec: FieldSpec, raw: Any) -> Any:
    if spec.name == "code":
        if not isinstance(raw, str) or not raw.strip() or len(raw) > MAX_TEXT_LENGTH:
            _fail(
                "screen.type_mismatch",
                f"{spec.name} 需要证券代码字符串（如 600519 / sh600519）",
                field=spec.name,
                expected="string",
                actual=type(raw).__name__,
            )
        try:
            return normalize_code(raw)
        except InvalidArgument:
            _fail(
                "screen.type_mismatch",
                f"{spec.name} 的代码 {raw!r} 无法识别；请传 6 位代码（可带 sh/sz/bj 前缀）",
                field=spec.name,
                expected="6 位数字代码",
            )
    if spec.type in _NUMERIC_TYPES:
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            _fail(
                "screen.type_mismatch",
                f"{spec.name} 需要数字（单位 {spec.unit}）",
                field=spec.name,
                expected="number",
                actual=type(raw).__name__,
            )
        return float(raw)
    if spec.type == "bool":
        if not isinstance(raw, bool):
            _fail(
                "screen.type_mismatch",
                f"{spec.name} 需要 true / false",
                field=spec.name,
                expected="boolean",
                actual=type(raw).__name__,
            )
        return raw
    if spec.type == "time":
        if not isinstance(raw, str):
            _fail(
                "screen.type_mismatch",
                f"{spec.name} 需要 HH:MM 或 HH:MM:SS",
                field=spec.name,
                expected="time",
                actual=type(raw).__name__,
            )
        parsed = _parse_time(raw)
        if parsed is None:
            _fail(
                "screen.type_mismatch",
                f"{spec.name} 的时刻 {raw!r} 无法解析，用 HH:MM 或 HH:MM:SS",
                field=spec.name,
                expected="HH:MM[:SS]",
            )
        return parsed
    # enum / string
    if not isinstance(raw, str) or not raw or len(raw) > MAX_TEXT_LENGTH:
        _fail(
            "screen.type_mismatch",
            f"{spec.name} 需要 1..{MAX_TEXT_LENGTH} 字符的字符串",
            field=spec.name,
            expected="string",
            actual=type(raw).__name__,
        )
    if spec.enum and raw not in spec.enum:
        _fail(
            "screen.type_mismatch",
            f"{spec.name} 的取值 {raw!r} 不在枚举内",
            field=spec.name,
            expected=list(spec.enum),
        )
    return raw


def _parse_time(raw: str) -> time | None:
    text = raw.strip()
    if "T" in text:  # 允许直接粘 timestamptz 的 ISO 串，只取时刻
        text = text.split("T", 1)[1]
    for pattern in ("%H:%M:%S", "%H:%M"):
        try:
            return datetime.strptime(text, pattern).time()
        except ValueError:
            continue
    return None


def _parse_order_by(raw: Any) -> tuple[tuple[str, str], ...]:
    if raw is None:
        return ()
    if isinstance(raw, (str, dict)):
        raw = [raw]
    if not isinstance(raw, list) or len(raw) > MAX_ORDER_BY:
        _fail(
            "screen.invalid_field",
            f"order_by 最多 {MAX_ORDER_BY} 项",
            max_items=MAX_ORDER_BY,
        )
    result: list[tuple[str, str]] = []
    for item in raw:
        name: Any = None
        direction: Any = "asc"
        if isinstance(item, str):
            name = item
        elif isinstance(item, dict):
            name = item.get("field")
            direction = item.get("dir", "asc")
            extra = set(item) - {"field", "dir"}
            if extra:
                _fail(
                    "screen.condition.ambiguous",
                    f"order_by 里有未知键：{', '.join(sorted(extra))}",
                    expected=["field", "dir"],
                )
        else:
            _fail(
                "screen.condition.ambiguous",
                "order_by 的元素必须是字段名或 {field, dir}",
                expected=["field", "dir"],
            )
        spec = resolve_field(name) if isinstance(name, str) else None
        if spec is None:
            _fail(
                "screen.invalid_field",
                f"order_by 引用了未知字段 {name!r}",
                expected=sorted(FIELD_BY_NAME),
            )
        if not spec.sortable:
            _fail(
                "screen.invalid_field",
                f"字段 {name} 不支持排序（sortable=false）",
                field=name,
            )
        if direction not in _DIRECTIONS:
            _fail(
                "screen.invalid_op",
                f"排序方向 {direction!r} 非法，只能是 asc / desc",
                field=name,
                expected=["asc", "desc"],
            )
        result.append((name, direction))
    return tuple(result)


def _parse_group_by(raw: Any) -> tuple[str, ...]:
    if raw is None:
        return ()
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list):
        _fail(
            "screen.group_by.invalid",
            "group_by 必须是字段名数组",
            expected="array",
        )
    result: list[str] = []
    for name in raw:
        spec = resolve_field(name) if isinstance(name, str) else None
        if spec is None or not spec.groupable:
            _fail(
                "screen.group_by.invalid",
                f"字段 {name!r} 不支持分组；可用："
                + ", ".join(s.name for s in FIELD_BY_NAME.values() if s.groupable),
                expected=[s.name for s in FIELD_BY_NAME.values() if s.groupable],
            )
        if name not in result:
            result.append(name)
    return tuple(result)


def _parse_include(raw: Any) -> tuple[str, ...]:
    if raw is None:
        return ()
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list) or len(raw) > MAX_INCLUDE:
        _fail(
            "screen.invalid_field",
            f"include 必须是最多 {MAX_INCLUDE} 项的字段名数组",
            expected=sorted(FIELD_BY_NAME),
        )
    result: list[str] = []
    for name in raw:
        if not isinstance(name, str) or resolve_field(name) is None:
            _fail(
                "screen.invalid_field",
                f"include 引用了未知字段 {name!r}",
                expected=sorted(FIELD_BY_NAME),
            )
        if name not in result:
            result.append(name)
    return tuple(result)


def _parse_limit(raw: Any) -> int:
    if raw is None:
        return DEFAULT_LIMIT
    if isinstance(raw, bool) or not isinstance(raw, int):
        _fail(
            "screen.limit.out_of_range",
            f"limit 必须是 1..{MAX_LIMIT} 的整数",
            expected=[1, MAX_LIMIT],
        )
    if raw < 1 or raw > MAX_LIMIT:
        _fail(
            "screen.limit.out_of_range",
            f"limit 必须在 1..{MAX_LIMIT} 之间",
            expected=[1, MAX_LIMIT],
            actual=raw,
        )
    return raw


def _parse_offset(raw: Any, limit: int) -> int:
    if raw is None:
        return 0
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
        _fail(
            "screen.limit.out_of_range",
            "offset 必须是 >= 0 的整数",
            expected=0,
            actual=raw,
        )
    if limit + raw > MAX_OFFSET_SPAN:
        _fail(
            "screen.limit.out_of_range",
            f"limit + offset 不能超过 {MAX_OFFSET_SPAN}，请加条件收窄结果",
            expected=MAX_OFFSET_SPAN,
        )
    return raw


def _render_condition(
    spec: FieldSpec,
    op: str,
    value: Any,
    *,
    rhs: FieldSpec | None = None,
    amp_cap: float | None = None,
) -> str:
    """稳定中文回显：字段名换成目录 label，算子换符号（前端用同一套词）。"""
    label = spec.label or spec.name
    if rhs is not None:
        right = rhs.label or rhs.name
        if value != 1.0:  # 系数 1 不显示：`收盘价 ≥ 5日均线` 比 `× 1` 好读
            right = f"{right} × {_fmt(value)}"
        return f"{label} {_OP_TEXT[op]} {right}"
    if op == "between":
        low, high = value
        text = f"{label} {_OP_TEXT[op]} [{_fmt(low)}, {_fmt(high)}]"
    elif op in ("in", "not_in"):
        text = f"{label} {_OP_TEXT[op]} [{', '.join(_fmt(item) for item in value)}]"
    elif op == "contains":
        text = f'{label} {_OP_TEXT[op]} "{value}"'
    else:
        text = f"{label} {_OP_TEXT[op]} {_fmt(value)}"
    if amp_cap is not None:
        text += f"（振幅上限 {amp_cap * 100:g}%）"
    return text


def _fmt(value: Any) -> str:
    if isinstance(value, float):
        return f"{value:g}"
    if isinstance(value, time):
        return value.isoformat()
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _fail(code: str, message: str, **detail: Any) -> NoReturn:
    raise InvalidArgument(message, code=code, detail=detail)


# ---------------------------------------------------------------------------
# 求值（三值逻辑）
# ---------------------------------------------------------------------------

type Values = dict[str, Any]


def evaluate(node: Node, values: Values) -> bool | None:
    """SQL 三值逻辑：`None` 表示「字段缺失，无法判定」，不等于 false。"""
    if isinstance(node, Condition):
        return match_condition(node, values)
    results = [evaluate(child, values) for child in node.children]
    if not results:
        return True
    if node.op == "and":
        if any(result is False for result in results):
            return False
        if any(result is None for result in results):
            return None
        return True
    if node.op == "or":
        if any(result is True for result in results):
            return True
        if any(result is None for result in results):
            return None
        return False
    # not：对内部条件 AND 后取反
    inner = evaluate(Group("and", node.children), values)
    return None if inner is None else not inner


def match_condition(condition: Condition, values: Values) -> bool | None:
    actual, expected = resolve_operands(condition, values)
    if condition.rhs is not None and expected is None:
        return None  # 右值字段当天没值：无法判定，不算不命中
    return compare(actual, condition.op, expected)


def resolve_operands(condition: Condition, values: Values) -> tuple[Any, Any]:
    """取出 (左值, 右值)：左值可能来自参数覆写，右值可能来自同一行的另一字段。

    explain 的 `actual`/`expected` 与求值共用这一处，避免两边口径漂移。
    """
    actual = values.get(condition.values_key)
    if condition.rhs is None:
        return actual, condition.value
    right = values.get(condition.rhs.name)
    if right is None:
        return actual, None
    return actual, float(right) * condition.multiplier


def compare(actual: Any, op: str, expected: Any) -> bool | None:
    if actual is None:
        return None
    if isinstance(actual, (list, tuple, set, frozenset)):
        return _compare_multi(actual, op, expected)
    if op == "between":
        low, high = expected
        return bool(low <= actual <= high)
    if op == "=":
        return bool(actual == expected)
    if op == "!=":
        return bool(actual != expected)
    if op == ">":
        return bool(actual > expected)
    if op == ">=":
        return bool(actual >= expected)
    if op == "<":
        return bool(actual < expected)
    if op == "<=":
        return bool(actual <= expected)
    if op == "contains":
        return str(expected) in str(actual)
    # 单值字段上的 in / not_in
    if op == "in":
        return bool(actual in expected)
    if op == "not_in":
        return bool(actual not in expected)
    return None


def _compare_multi(actual: Any, op: str, expected: Any) -> bool | None:
    """多值字段（concept）：`in` = 任一命中，`not_in` = 全部不命中。"""
    values = [item for item in actual if item is not None]
    if not values:
        return None
    if op == "in":
        return any(item in expected for item in values)
    if op == "not_in":
        return all(item not in expected for item in values)
    if op == "=":
        return bool(expected in values)
    if op == "!=":
        return bool(expected not in values)
    if op == "contains":
        return any(str(expected) in str(item) for item in values)
    return None


# ---------------------------------------------------------------------------
# 排序
# ---------------------------------------------------------------------------


def sort_items(
    items: list[dict[str, Any]], order_by: tuple[tuple[str, str], ...]
) -> list[dict[str, Any]]:
    """空值恒最后、并列按 code 升序；先排 code 再逐层稳定排序。"""
    items.sort(key=lambda item: str(item.get("code") or ""))
    for name, direction in reversed(order_by):
        present = [item for item in items if item.get(name) is not None]
        absent = [item for item in items if item.get(name) is None]
        present.sort(key=lambda item: _sort_value(item[name]), reverse=direction == "desc")
        items = present + absent
    return items


def _sort_value(value: Any) -> Any:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    if isinstance(value, bool):
        return 1 if value else 0
    if isinstance(value, time):
        return value.isoformat()
    return str(value)
