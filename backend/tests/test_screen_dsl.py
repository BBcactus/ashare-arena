"""选股 DSL 与字段目录：校验、空值三值逻辑、排序稳定（S3 §8.2/§8.9）。"""
from __future__ import annotations

from datetime import time
from pathlib import Path

import pytest

from app.analysis.domain.screen_dsl import (
    MAX_DEPTH,
    MAX_IN_VALUES,
    compare,
    evaluate,
    match_condition,
    parse,
    sort_items,
)
from app.analysis.domain.screen_fields import (
    DYNAMIC_SECTOR_KEYWORDS,
    FIELD_BY_NAME,
    FIELD_SPECS,
    INDICATOR_FIELD_SPECS,
    P0_FIELD_NAMES,
    P0_FIELD_SPECS,
    FieldSpec,
)
from app.shared.kernel.errors import InvalidArgument

# P0 短语（设计文档 §3A.3）用到的字段名：构建期校验，防止目录改名后短语表静默失效
PHRASE_FIELDS = ("volume_ratio", "change_pct_1d", "is_st", "board", "list_days")

# marketdata 侧 sector_flow_local.DYNAMIC_BOARD_KEYWORDS 的子集：选股口径必须同步
SECTOR_KEYWORDS_SPOT_CHECK = ("昨日", "连板", "微盘", "次新股", "高换手")


def _error_code(payload: object) -> str:
    with pytest.raises(InvalidArgument) as excinfo:
        parse(payload)
    return str(excinfo.value.code)


# ---------------------------------------------------------------------------
# 字段目录
# ---------------------------------------------------------------------------


def test_p0_catalog_has_46_fields() -> None:
    assert len(P0_FIELD_SPECS) == 46
    assert len(P0_FIELD_NAMES) == 46
    assert all(spec.phase == "P0" for spec in P0_FIELD_SPECS)
    code = next(spec for spec in P0_FIELD_SPECS if spec.name == "code")
    assert code.ops == ("=", "!=", "in", "not_in")


def test_p1_indicator_fields_are_registered_from_registry() -> None:
    assert INDICATOR_FIELD_SPECS, "P1 指标没有登记进字段目录"
    for spec in INDICATOR_FIELD_SPECS:
        assert spec.phase == "P1"
        assert spec.indicator_type, f"{spec.name} 缺 indicator_type"
        assert spec.source_tables, f"{spec.name} 没声明来源表"
        assert spec.min_bars is None or spec.min_bars >= 1
        assert spec.name in FIELD_BY_NAME


def test_phrase_fields_all_exist() -> None:
    for name in PHRASE_FIELDS:
        assert name in FIELD_BY_NAME, f"§3A.3 短语引用的字段 {name} 不在 FIELD_SPECS"


def test_board_is_enum_and_ratio_is_decimal_unit() -> None:
    board = FIELD_BY_NAME["board"]
    assert board.enum == ("main", "gem", "star", "bj")
    assert FIELD_BY_NAME["change_pct_1d"].unit == "ratio"
    assert FIELD_BY_NAME["volume_ratio"].unit == "multiple"
    # 停牌票价格为空，价格字段必须允许 null 隐式（不接受 0 代填由读适配保证）
    assert FIELD_BY_NAME["close"].type == "money"


def test_every_field_declares_readable_source() -> None:
    for spec in FIELD_SPECS:
        assert isinstance(spec, FieldSpec)
        assert spec.source_table and spec.label and spec.description
        assert spec.ops, f"{spec.name} 没有可用算子"
        if spec.source_kind in ("cross_section", "sector_agg", "lhb_agg", "limit_up_history"):
            assert not spec.source_column, f"{spec.name} 不是单一物理列，不该声明 source_column"
            assert spec.source_tables, f"{spec.name} 没声明来源表"
        else:
            assert spec.source_column, f"{spec.name} 缺物理列"


def test_dynamic_sector_keywords_cover_marketdata_list() -> None:
    missing = [word for word in SECTOR_KEYWORDS_SPOT_CHECK if word not in DYNAMIC_SECTOR_KEYWORDS]
    assert missing == [], f"选股口径缺少动态板块关键词：{missing}"


# ---------------------------------------------------------------------------
# 解析与校验
# ---------------------------------------------------------------------------


def test_parse_accepts_nested_groups_and_renders_text() -> None:
    parsed = parse(
        {
            "where": {
                "and": [
                    {"field": "volume_ratio", "op": ">=", "value": 2},
                    {"or": [
                        {"field": "board", "op": "in", "value": ["main", "gem"]},
                        {"not": [{"field": "is_st", "op": "=", "value": True}]},
                    ]},
                ]
            },
            "order_by": [{"field": "volume_ratio", "dir": "desc"}],
            "limit": 20,
            "offset": 20,
        }
    )
    assert [c.text for c in parsed.conditions] == [
        "量比 ≥ 2",
        "交易板块 属于 [main, gem]",
        "是否 ST = true",
    ]
    assert parsed.used_fields == {"volume_ratio", "board", "is_st"}
    assert parsed.limit == 20 and parsed.offset == 20


def test_parse_rejects_unknown_field() -> None:
    assert _error_code({"where": {"field": "vt_ratio", "op": ">", "value": 1}}) == (
        "screen.invalid_field"
    )


def test_parse_rejects_op_not_supported_by_field() -> None:
    # is_st 是 bool，不支持 contains
    assert _error_code({"where": {"field": "is_st", "op": "contains", "value": "ST"}}) == (
        "screen.invalid_op"
    )


def test_parse_rejects_wrong_value_type() -> None:
    assert _error_code({"where": {"field": "volume_ratio", "op": ">", "value": "2"}}) == (
        "screen.type_mismatch"
    )
    assert _error_code({"where": {"field": "is_st", "op": "=", "value": 0}}) == (
        "screen.type_mismatch"
    )


def test_parse_accepts_field_against_field() -> None:
    parsed = parse(
        {
            "where": {
                "and": [
                    {"field": "close", "op": ">=", "expr": "ma5"},
                    {"field": "volume", "op": "<=", "expr": "vol_ma5", "value": 0.6},
                ]
            }
        }
    )
    first, second = parsed.conditions
    assert (first.field, first.op, first.rhs.name, first.value) == ("close", ">=", "ma5", 1.0)
    assert first.text == "收盘价 ≥ 5日均线"
    assert (second.rhs.name, second.value) == ("vol_ma5", 0.6)
    assert second.text == "成交量 ≤ 5日均量 × 0.6"
    assert parsed.used_fields == {"close", "ma5", "volume", "vol_ma5"}


def test_field_against_field_uses_row_value() -> None:
    condition = parse({"where": {"field": "close", "op": ">=", "expr": "ma5"}}).conditions[0]
    assert match_condition(condition, {"close": 10.5, "ma5": 10.0}) is True
    assert match_condition(condition, {"close": 9.9, "ma5": 10.0}) is False
    # 右值缺失：无法判定 → None（不是 False，进 missing 而不是静默不命中）
    assert match_condition(condition, {"close": 10.5, "ma5": None}) is None
    assert match_condition(condition, {"close": None, "ma5": 10.0}) is None

    shrunk = parse(
        {"where": {"field": "volume", "op": "<=", "expr": "vol_ma5", "value": 0.6}}
    ).conditions[0]
    assert match_condition(shrunk, {"volume": 600.0, "vol_ma5": 1000.0}) is True
    assert match_condition(shrunk, {"volume": 700.0, "vol_ma5": 1000.0}) is False


def test_parse_rejects_expr_as_left_side() -> None:
    assert _error_code({"where": {"expr": "close / prev_close - 1", "op": ">", "value": 0.05}}) == (
        "screen.expr.invalid"
    )


def test_parse_rejects_free_expression_as_rhs() -> None:
    # expr 是右值字段名，不是自由表达式：允许 field+expr 并存，但右值必须是目录字段。
    payload = {
        "where": {"field": "close", "expr": "close * 2", "op": ">", "value": 1},
    }
    assert _error_code(payload) == "screen.invalid_field"


def test_expr_rejects_unknown_or_non_numeric_field() -> None:
    unknown = {"where": {"field": "close", "op": ">", "expr": "ma999"}}
    assert _error_code(unknown) == "screen.invalid_field"
    non_numeric = {"where": {"field": "close", "op": ">", "expr": "name"}}
    assert _error_code(non_numeric) == "screen.invalid_field"


def test_expr_rejects_unordered_op_and_bad_multiplier() -> None:
    assert (
        _error_code({"where": {"field": "close", "op": "between", "expr": "ma5"}})
        == "screen.invalid_op"
    )
    assert (
        _error_code({"where": {"field": "board", "op": "=", "expr": "industry"}})
        == "screen.invalid_field"
    )
    assert (
        _error_code({"where": {"field": "volume", "op": "<=", "expr": "vol_ma5", "value": 0}})
        == "screen.type_mismatch"
    )
    assert (
        _error_code({"where": {"field": "volume", "op": "<=", "expr": "vol_ma5", "value": True}})
        == "screen.type_mismatch"
    )


def test_box_days_amp_cap_override() -> None:
    parsed = parse(
        {"where": {"field": "box_days_20", "op": ">=", "value": 3, "amp_cap": 0.12}}
    )
    condition = parsed.conditions[0]
    assert condition.amp_cap == 0.12
    assert condition.values_key == "box_days_20#amp_cap=0.12"
    assert condition.text == "20日箱体天数 ≥ 3（振幅上限 12%）"
    assert match_condition(condition, {"box_days_20#amp_cap=0.12": 4}) is True
    # 只认覆写键：物化的默认口径值不能冒充自定义上限的结果
    assert match_condition(condition, {"box_days_20": 4}) is None

    field = FIELD_BY_NAME["box_days_20"]
    assert field.to_dict()["params"]["amp_cap"] == 0.15


def test_amp_cap_only_on_box_days_and_bounds() -> None:
    assert (
        _error_code({"where": {"field": "close", "op": ">", "value": 1, "amp_cap": 0.1}})
        == "screen.invalid_field"
    )
    assert (
        _error_code({"where": {"field": "box_days_20", "op": ">=", "value": 3, "amp_cap": 0}})
        == "screen.type_mismatch"
    )
    both = {"where": {"field": "box_days_20", "op": ">=", "expr": "ma5", "amp_cap": 0.1}}
    assert _error_code(both) == "screen.condition.ambiguous"


def test_parse_rejects_between_low_above_high() -> None:
    payload = {"where": {"field": "change_pct_1d", "op": "between", "value": [0.05, -0.05]}}
    assert _error_code(payload) == "screen.type_mismatch"


def test_parse_rejects_in_value_too_long() -> None:
    payload = {
        "where": {
            "field": "concept",
            "op": "in",
            "value": [f"概念{i}" for i in range(MAX_IN_VALUES + 1)],
        }
    }
    assert _error_code(payload) == "screen.where.too_large"


def test_parse_rejects_too_deep_where() -> None:
    node: dict[str, object] = {"field": "is_st", "op": "=", "value": False}
    for _ in range(MAX_DEPTH + 1):
        node = {"and": [node]}
    assert _error_code({"where": node}) == "screen.where.too_large"


def test_parse_rejects_limit_and_offset_out_of_range() -> None:
    assert _error_code({"limit": 0}) == "screen.limit.out_of_range"
    assert _error_code({"limit": 201}) == "screen.limit.out_of_range"
    assert _error_code({"limit": 200, "offset": 6000}) == "screen.limit.out_of_range"


def test_parse_rejects_un_groupable_field() -> None:
    assert _error_code({"group_by": ["close"]}) == "screen.group_by.invalid"


def test_parse_accepts_time_value() -> None:
    parsed = parse({"where": {"field": "last_seal_time", "op": "<=", "value": "10:30"}})
    assert parsed.conditions[0].value == time(10, 30)


def test_parse_defaults() -> None:
    parsed = parse({})
    assert parsed.limit == 50 and parsed.offset == 0
    assert parsed.order_by == () and parsed.group_by == () and parsed.include == ()
    assert parsed.where is not None


# ---------------------------------------------------------------------------
# 三值逻辑（空值不命中）
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("op", "expected"),
    [
        ("=", False),
        ("!=", True),
        ("in", ["main"]),
        ("not_in", ["main"]),
        ("between", [0, 1]),
        ("contains", "main"),
    ],
)
def test_null_never_matches_any_operator(op: str, expected: object) -> None:
    assert compare(None, op, expected) is None


def test_not_keeps_null_unknown() -> None:
    parsed = parse({"where": {"not": [{"field": "is_st", "op": "=", "value": True}]}})
    assert evaluate(parsed.where, {"is_st": True}) is False
    assert evaluate(parsed.where, {"is_st": False}) is True
    # 字段缺失时 not 不能把「不知道」变成「命中」
    assert evaluate(parsed.where, {"is_st": None}) is None


def test_and_or_propagate_unknown() -> None:
    where = parse(
        {
            "where": {
                "and": [
                    {"field": "is_st", "op": "=", "value": False},
                    {"field": "volume_ratio", "op": ">", "value": 2},
                ]
            }
        }
    ).where
    assert evaluate(where, {"is_st": False, "volume_ratio": 3}) is True
    assert evaluate(where, {"is_st": True, "volume_ratio": 3}) is False
    assert evaluate(where, {"is_st": False, "volume_ratio": None}) is None

    or_where = parse(
        {
            "where": {
                "or": [
                    {"field": "is_st", "op": "=", "value": False},
                    {"field": "volume_ratio", "op": ">", "value": 2},
                ]
            }
        }
    ).where
    assert evaluate(or_where, {"is_st": False, "volume_ratio": None}) is True
    assert evaluate(or_where, {"is_st": None, "volume_ratio": 0}) is None


def test_multi_value_concept_semantics() -> None:
    values = {"concept": ["AI算力", "液冷服务器"]}
    assert compare(values["concept"], "in", ["液冷服务器"]) is True
    assert compare(values["concept"], "in", ["低空经济"]) is False
    assert compare(values["concept"], "not_in", ["低空经济"]) is True
    assert compare(values["concept"], "not_in", ["AI算力"]) is False
    assert compare(values["concept"], "contains", "液冷") is True
    assert compare([], "in", ["AI算力"]) is None


# ---------------------------------------------------------------------------
# 排序稳定
# ---------------------------------------------------------------------------


def test_sort_nulls_last_and_ties_by_code() -> None:
    items = [
        {"code": "600003", "volume_ratio": 2.0},
        {"code": "600001", "volume_ratio": None},
        {"code": "600002", "volume_ratio": 3.0},
        {"code": "600000", "volume_ratio": 2.0},
    ]
    ordered = sort_items(items, (("volume_ratio", "desc"),))
    assert [item["code"] for item in ordered] == ["600002", "600000", "600003", "600001"]


def test_sort_multi_key_is_stable() -> None:
    items = [
        {"code": "600002", "change_pct_1d": 0.05, "volume_ratio": 2.0},
        {"code": "600001", "change_pct_1d": 0.05, "volume_ratio": 3.0},
        {"code": "600003", "change_pct_1d": None, "volume_ratio": 9.0},
    ]
    ordered = sort_items(
        items,
        (("change_pct_1d", "desc"), ("volume_ratio", "desc")),
    )
    assert [item["code"] for item in ordered] == ["600001", "600002", "600003"]


def test_sort_without_order_by_is_code_ascending() -> None:
    items = [{"code": "600003"}, {"code": "600001"}, {"code": "600002"}]
    assert [item["code"] for item in sort_items(items, ())] == ["600001", "600002", "600003"]


#: 字段清单与短语表只允许出现在 `screen_fields` 返回值和 `references/tools-screen.md`，
#: 不能进常驻 prompt / SKILL 正文（设计 §3A.4：常驻上下文只放路由，字段靠工具现查）。
_PROMPT_SOURCES = ("app/agent/listener/prompt.py", "app/identity/api/SKILL.md")
_FIELD_SENTINELS = ("volume_ratio", "change_pct_5d", "in_dynamic_sector", "seal_ratio")


def test_field_catalog_stays_out_of_resident_prompt() -> None:
    root = Path(__file__).resolve().parents[1]
    for relative in _PROMPT_SOURCES:
        text = (root / relative).read_text(encoding="utf-8")
        leaked = [field for field in _FIELD_SENTINELS if field in text]
        assert not leaked, f"{relative} 里出现了字段清单：{leaked}"
