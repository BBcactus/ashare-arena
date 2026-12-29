"""item 637 S1：策略规则纯领域——spec 白名单校验、规范化/哈希、三值求值、特征目录与状态机。"""

from __future__ import annotations

import copy
import hashlib
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from uuid import uuid4

import pytest

from app.strategy.domain import rule_features
from app.strategy.domain.rule import (
    MAX_RULE_NAME_LENGTH,
    MAX_RULE_VERSIONS,
    StrategyAccountSwitch,
    StrategyRule,
    StrategyRuleVersion,
    is_valid_rule_key,
)
from app.strategy.domain.rule_condition import (
    condition_outcome,
    evaluate_condition,
    referenced_features,
)
from app.strategy.domain.rule_features import FEATURE_CATALOG_VERSION
from app.strategy.domain.rule_spec import (
    DEFAULT_ENTRY_COOLDOWN_SECONDS,
    DEFAULT_EXIT_COOLDOWN_SECONDS,
    DEFAULT_MAX_REJECTS_PER_DAY,
    DSL_VERSION,
    SCHEMA_VERSION,
    canonical_json,
    replay_warnings,
    spec_hash,
    validate_rule_spec,
)
from app.strategy.domain.rule_state import (
    AUTO_STOP_REASONS,
    S1_TRANSITIONS,
    STATUSES,
    RuleStateInvalidTransition,
    auto_stop_reason,
    can_transition,
    is_valid_status,
    next_status,
)


def _leaf(
    feature: str = "ret_30s", op: str = "gt", value: Any = 0.5
) -> dict[str, Any]:
    return {"feature": feature, "op": op, "value": value}


def valid_spec() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "dsl_version": DSL_VERSION,
        "feature_catalog_version": FEATURE_CATALOG_VERSION,
        "universe": {"codes": ["600519", "000001"]},
        "entry": {
            "window": {"start": "09:35", "end": "14:55"},
            "when": {
                "all": [
                    _leaf("ret_30s", "gt", 0.5),
                    {
                        "any": [
                            _leaf("book_imbalance", "between", [-0.2, 0.8]),
                            _leaf("volume_surge_ratio", "gte", 2),
                        ]
                    },
                ]
            },
            "sizing_pct": 20,
        },
        "exit": {"time": "14:50"},
        "protect": {"stop_loss_pct": 5, "take_profit_pct": 8},
        "limits": {
            "max_entries_per_day": 3,
            "max_entries_per_code_per_day": 1,
            "max_orders_per_day": 6,
        },
        "binding": {"budget_id": 1, "playbook_key": "daban", "playbook_version": 1},
    }


def _codes(spec: Any) -> list[str]:
    normalized, errors = validate_rule_spec(spec)
    assert normalized is None
    return [error.code for error in errors]


def _paths(spec: Any) -> list[str]:
    _normalized, errors = validate_rule_spec(spec)
    return [error.path for error in errors]


# ------------------------------------------------------------------ 静态校验


def test_valid_spec_normalized_and_defaults_filled() -> None:
    normalized, errors = validate_rule_spec(valid_spec())
    assert errors == []
    assert normalized is not None
    assert normalized["schema_version"] == SCHEMA_VERSION
    assert normalized["dsl_version"] == DSL_VERSION
    assert normalized["feature_catalog_version"] == FEATURE_CATALOG_VERSION
    assert normalized["universe"] == {"codes": ["600519", "000001"]}
    entry = normalized["entry"]
    assert entry["price_offset_bps"] == 0
    assert entry["cooldown_seconds"] == DEFAULT_ENTRY_COOLDOWN_SECONDS
    assert entry["sizing_pct"] == 20
    exit_norm = normalized["exit"]
    assert exit_norm == {
        "price_offset_bps": 0,
        "cooldown_seconds": DEFAULT_EXIT_COOLDOWN_SECONDS,
        "time": "14:50",
    }
    assert normalized["protect"] == {"stop_loss_pct": 5, "take_profit_pct": 8}
    assert normalized["limits"]["max_rejects_per_day"] == DEFAULT_MAX_REJECTS_PER_DAY
    assert normalized["limits"]["max_entries_per_day"] == 3
    assert normalized["binding"] == {
        "budget_id": 1,
        "playbook_key": "daban",
        "playbook_version": 1,
    }


def test_numbers_normalized_and_codes_deduped() -> None:
    spec = valid_spec()
    spec["universe"]["codes"] = ["600519", "600519", "000001"]
    spec["entry"]["sizing_pct"] = 20.0
    spec["entry"]["when"] = {
        "all": [_leaf("ret_30s", "between", [Decimal("0.50"), 3.0])]
    }
    normalized, errors = validate_rule_spec(spec)
    assert errors == []
    assert normalized is not None
    assert normalized["universe"]["codes"] == ["600519", "000001"]
    assert normalized["entry"]["sizing_pct"] == 20 and isinstance(
        normalized["entry"]["sizing_pct"], int
    )
    assert normalized["entry"]["when"]["all"][0]["value"] == [0.5, 3]


def test_rejects_non_object_and_unknown_top_field() -> None:
    assert _codes(None) == ["spec.invalid_json"]
    assert _codes([]) == ["spec.invalid_json"]
    spec = valid_spec()
    spec["backdoor"] = "rm -rf"
    assert _codes(spec) == ["spec.unknown_field"]
    assert "$.backdoor" in _paths(spec)


def test_rejects_missing_required_top_fields() -> None:
    for field in ("schema_version", "universe", "entry", "limits", "binding"):
        spec = valid_spec()
        del spec[field]
        codes = _codes(spec)
        assert "spec.missing_field" in codes
        assert f"$.{field}" in _paths(spec)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("schema_version", 2),
        ("schema_version", True),
        ("dsl_version", "strategy-dsl.v2"),
        ("feature_catalog_version", "strategy-features.v2"),
    ],
)
def test_unsupported_versions_rejected(field: str, value: Any) -> None:
    spec = valid_spec()
    spec[field] = value
    assert "spec.unsupported_schema" in _codes(spec)


def test_universe_codes_validation() -> None:
    spec = valid_spec()
    spec["universe"]["codes"] = ["600519", "sh600000"]
    assert _codes(spec) == ["spec.bad_code"]

    spec = valid_spec()
    spec["universe"]["codes"] = [f"{i:06d}" for i in range(21)]
    assert _codes(spec) == ["spec.out_of_range"]
    assert "$.universe.codes" in _paths(spec)

    spec = valid_spec()
    spec["universe"]["codes"] = ["60051"]
    assert "spec.bad_code" in _codes(spec)
    spec["universe"] = {"codes": "600519"}
    assert "spec.bad_code" in _codes(spec)
    spec["universe"] = {}
    assert "spec.missing_field" in _codes(spec)
    spec["universe"] = {"codes": ["600519"], "extra": 1}
    assert "spec.unknown_field" in _codes(spec)


def test_entry_window_bounds() -> None:
    for window in (
        {"start": "09:29", "end": "14:00"},
        {"start": "10:00", "end": "10:00"},
        {"start": "10:00", "end": "15:01"},
        {"start": "9:30", "end": "14:55"},
        {"start": "09:30", "end": "14:55:00"},
    ):
        spec = valid_spec()
        spec["entry"]["window"] = window
        assert _codes(spec) == ["spec.bad_window"], window
    spec = valid_spec()
    spec["entry"]["window"] = {"start": "09:30"}
    assert "spec.missing_field" in _codes(spec)
    spec["entry"]["window"] = {"start": "09:30", "end": "15:00", "x": 1}
    assert "spec.unknown_field" in _codes(spec)


def test_entry_window_and_size_limits() -> None:
    cases: list[tuple[str, Any, str]] = [
        ("sizing_pct", 0, "spec.out_of_range"),
        ("sizing_pct", 50.01, "spec.out_of_range"),
        ("sizing_pct", "20", "spec.out_of_range"),
        ("price_offset_bps", -1, "spec.out_of_range"),
        ("price_offset_bps", 501, "spec.out_of_range"),
        ("price_offset_bps", 1.5, "spec.out_of_range"),
        ("cooldown_seconds", 29, "spec.out_of_range"),
        ("cooldown_seconds", 3601, "spec.out_of_range"),
    ]
    for field, value, expected in cases:
        spec = valid_spec()
        spec["entry"][field] = value
        assert expected in _codes(spec), (field, value)
    spec = valid_spec()
    del spec["entry"]["sizing_pct"]
    assert _codes(spec) == ["spec.missing_field"]
    spec = valid_spec()
    del spec["entry"]["when"]
    assert _codes(spec) == ["spec.missing_field"]
    spec = valid_spec()
    del spec["entry"]["window"]
    assert _codes(spec) == ["spec.missing_field"]
    spec = valid_spec()
    spec["entry"]["sizing_pct"] = 50
    spec["entry"]["price_offset_bps"] = 500
    spec["entry"]["cooldown_seconds"] = 3600
    assert validate_rule_spec(spec)[1] == []


def test_condition_tree_whitelist_and_complexity() -> None:
    spec = valid_spec()
    spec["entry"]["when"] = _leaf("future_alpha", "gt", 1)
    assert _codes(spec) == ["spec.unknown_feature"]

    spec = valid_spec()
    spec["entry"]["when"] = _leaf("ret_30s", "matches", 1)
    assert _codes(spec) == ["spec.bad_op"]

    spec = valid_spec()
    spec["entry"]["when"] = {"all": [_leaf("ret_30s", "gt", "high")]}
    assert _codes(spec) == ["spec.bad_condition"]
    assert "$.entry.when.all[0].value" in _paths(spec)

    spec = valid_spec()
    spec["entry"]["when"] = {"all": [_leaf("ret_30s", "between", [2, 1])]}
    assert "spec.bad_condition" in _codes(spec)
    spec["entry"]["when"] = {"all": [_leaf("ret_30s", "between", [1])]}
    assert "spec.bad_condition" in _codes(spec)

    spec = valid_spec()
    spec["entry"]["when"] = {"all": [_leaf()], "any": [_leaf()]}
    assert "spec.bad_condition" in _codes(spec)

    spec = valid_spec()
    spec["entry"]["when"] = {"all": []}
    assert "spec.bad_condition" in _codes(spec)

    spec = valid_spec()
    spec["entry"]["when"] = {"all": [_leaf() for _ in range(5)]}
    assert "spec.too_complex" in _codes(spec)

    spec = valid_spec()
    spec["entry"]["when"] = {"all": [_leaf() for _ in range(9)]}
    assert "spec.too_complex" in _codes(spec)

    # 深度 4（根 all=1 → all=2 → all=3 → all=4 → leaf 超限）
    spec = valid_spec()
    spec["entry"]["when"] = {
        "all": [{"all": [{"all": [{"all": [_leaf()]}]}]}]
    }
    assert "spec.too_complex" in _codes(spec)

    spec = valid_spec()
    spec["entry"]["when"] = {
        "all": [{"any": [_leaf()]}]
    }
    assert validate_rule_spec(spec)[1] == []


def test_exit_protect_and_no_exit_constraint() -> None:
    spec = valid_spec()
    del spec["exit"]
    del spec["protect"]
    assert _codes(spec) == ["spec.no_exit"]

    spec = valid_spec()
    spec["exit"] = {"when": _leaf("ret_60s", "lt", -1)}
    del spec["protect"]
    normalized, errors = validate_rule_spec(spec)
    assert errors == []
    assert normalized is not None
    assert normalized["exit"]["when"] == _leaf("ret_60s", "lt", -1)
    assert "time" not in normalized["exit"]

    spec = valid_spec()
    del spec["exit"]
    # 只有 protect 也允许退出
    assert validate_rule_spec(spec)[1] == []

    for value in ("14:58", "09:29", "25:00", 1450):
        spec = valid_spec()
        spec["exit"] = {"time": value}
        assert _codes(spec) == ["spec.bad_window"], value

    spec = valid_spec()
    spec["exit"] = {"time": "09:30"}
    del spec["protect"]
    assert validate_rule_spec(spec)[1] == []

    spec = valid_spec()
    spec["protect"] = {}
    assert _codes(spec) == ["spec.invalid_protect"]
    spec["protect"] = {"stop_loss_pct": 0}
    assert "spec.invalid_protect" in _codes(spec)
    spec["protect"] = {"stop_loss_pct": 51}
    assert "spec.out_of_range" in _codes(spec)
    spec["protect"] = {"take_profit_pct": 101}
    assert "spec.out_of_range" in _codes(spec)
    spec["protect"] = {"trailing": 1}
    assert "spec.unknown_field" in _codes(spec)
    spec["protect"] = {"stop_loss_pct": 50, "take_profit_pct": 100}
    assert validate_rule_spec(spec)[1] == []


def test_limits_and_binding_ranges() -> None:
    for field, value in (
        ("max_entries_per_day", 0),
        ("max_entries_per_day", 21),
        ("max_entries_per_code_per_day", 6),
        ("max_orders_per_day", 0),
        ("max_orders_per_day", 41),
        ("max_rejects_per_day", 0),
        ("max_rejects_per_day", 11),
        ("max_position_pct", 0),
        ("max_position_pct", 101),
    ):
        spec = valid_spec()
        spec["limits"][field] = value
        assert "spec.out_of_range" in _codes(spec), (field, value)
    spec = valid_spec()
    del spec["limits"]["max_orders_per_day"]
    assert "spec.missing_field" in _codes(spec)
    spec["limits"]["max_orders_per_day"] = 6
    spec["limits"]["max_position_pct"] = 100
    assert validate_rule_spec(spec)[1] == []

    for key, value in (
        ("budget_id", 0),
        ("budget_id", 1.5),
        ("playbook_version", 0),
        ("playbook_key", ""),
        ("playbook_key", "   "),
        ("playbook_key", "x" * 65),
    ):
        spec = valid_spec()
        spec["binding"][key] = value
        assert "spec.out_of_range" in _codes(spec), (key, value)
    spec = valid_spec()
    del spec["binding"]["playbook_key"]
    assert "spec.missing_field" in _codes(spec)
    spec = valid_spec()
    spec["binding"] = {"budget_id": 1, "playbook_key": "daban", "playbook_version": 1, "x": 1}
    assert "spec.unknown_field" in _codes(spec)


def test_unknown_fields_reported() -> None:
    spec = valid_spec()
    spec["entry"]["surprise"] = 1
    spec["exit"]["surprise"] = 1
    spec["limits"]["surprise"] = 1
    spec["entry"]["when"] = {"all": [{"feature": "price", "op": "gt", "value": 1, "x": 1}]}
    codes = _codes(spec)
    assert codes.count("spec.unknown_field") == 4


# ------------------------------------------------------------ 规范化 JSON/哈希


def test_canonical_json_sorted_compact_unicode_and_numbers() -> None:
    text = canonical_json({"b": 1.0, "a": [3.50, "中文", Decimal("2.0")]})
    assert text == '{"a":[3.5,"中文",2],"b":1}'
    with pytest.raises(ValueError):
        canonical_json({"x": float("nan")})
    with pytest.raises(ValueError):
        canonical_json({"x": object()})


def test_spec_hash_stable_across_ordering_and_number_forms() -> None:
    norm, errors = validate_rule_spec(valid_spec())
    assert errors == [] and norm is not None
    reordered = copy.deepcopy(valid_spec())
    reordered["entry"]["sizing_pct"] = 20.0
    reordered["entry"]["when"]["all"][0]["value"] = 0.50
    norm2, errors2 = validate_rule_spec(reordered)
    assert errors2 == [] and norm2 is not None
    assert spec_hash(norm) == spec_hash(norm2)
    assert spec_hash({"b": 1.0, "a": [2.0]}) == spec_hash({"a": [2], "b": 1})
    assert spec_hash(norm) == hashlib.sha256(
        canonical_json(norm).encode("utf-8")
    ).hexdigest()

    changed = copy.deepcopy(norm)
    changed["entry"]["sizing_pct"] = 21
    assert spec_hash(changed) != spec_hash(norm)
    changed = copy.deepcopy(norm)
    changed["universe"]["codes"] = ["000001", "600519"]
    assert spec_hash(changed) != spec_hash(norm)


def test_replay_warnings_only_for_replay_unavailable_features() -> None:
    spec = valid_spec()
    assert replay_warnings(spec) == []
    spec["entry"]["when"] = {
        "any": [
            _leaf("market_temperature_score", "gte", 60),
            _leaf("price", "gt", 10),
            _leaf("sector_temperature_score", "gte", 70),
        ]
    }
    warnings = replay_warnings(spec)
    assert [w["feature"] for w in warnings] == [
        "market_temperature_score",
        "sector_temperature_score",
    ]
    assert all(w["code"] == "feature.replay_unavailable" for w in warnings)


# ------------------------------------------------------------------ Kleene 三值


def test_kleene_all_and_any() -> None:
    t = _leaf("ret_30s", "gt", 0)
    f = _leaf("ret_30s", "lt", 0)
    u = _leaf("missing_feature", "gt", 0)
    features = {"ret_30s": 1.5}
    assert evaluate_condition({"all": [t, {"any": [t, f]}]}, features) is True
    assert evaluate_condition({"all": [t, u]}, features) is None
    assert evaluate_condition({"all": [f, u]}, features) is False
    assert evaluate_condition({"any": [f, u]}, features) is None
    assert evaluate_condition({"any": [t, u]}, features) is True
    assert evaluate_condition({"any": [f, {"all": [t, u]}]}, features) is None
    assert evaluate_condition({"all": [{"any": [f, u]}, t]}, features) is None
    assert evaluate_condition({"any": [{"all": [t, u]}, f]}, features) is None


@pytest.mark.parametrize(
    ("feature_value", "expected"),
    [(None, None), ("1.5", None), (True, None), (float("nan"), None), (0, False), (-1, False)],
)
def test_missing_or_non_numeric_feature_is_unknown_not_zero(
    feature_value: Any, expected: bool | None
) -> None:
    node = _leaf("ret_30s", "gt", 0)
    # 键缺失
    assert evaluate_condition(node, {}) is None
    # 值为 None / 非数值 / 非有限
    features: dict[str, Any] = {"ret_30s": feature_value}
    assert evaluate_condition(node, features) is expected


def test_leaf_operators() -> None:
    features = {"x": 10, "y": Decimal("2.5")}
    assert evaluate_condition(_leaf("x", "gt", 9), features) is True
    assert evaluate_condition(_leaf("x", "gt", 10), features) is False
    assert evaluate_condition(_leaf("x", "gte", 10), features) is True
    assert evaluate_condition(_leaf("x", "lt", 10), features) is False
    assert evaluate_condition(_leaf("x", "lte", 10), features) is True
    assert evaluate_condition(_leaf("x", "eq", 10.0), features) is True
    assert evaluate_condition(_leaf("x", "eq", 9), features) is False
    assert evaluate_condition(_leaf("y", "between", [2.5, 3]), features) is True
    assert evaluate_condition(_leaf("y", "between", [1, 2.4]), features) is False


def test_invalid_condition_inputs_raise() -> None:
    with pytest.raises(TypeError):
        evaluate_condition("not-a-node", {})
    with pytest.raises(TypeError):
        evaluate_condition({"op": "gt"}, {})
    with pytest.raises(ValueError):
        evaluate_condition(_leaf("x", "unknown", 1), {"x": 1})
    with pytest.raises(ValueError):
        evaluate_condition(_leaf("x", "between", [1]), {"x": 1})
    with pytest.raises(ValueError):
        evaluate_condition(_leaf("x", "between", ["a", 2]), {"x": 1})
    with pytest.raises(ValueError):
        evaluate_condition(_leaf("x", "gt", "bad"), {"x": 1})


def test_referenced_features_and_condition_outcome() -> None:
    node = {
        "all": [
            _leaf("ret_30s", "gt", 0),
            {"any": [_leaf("price", "gt", 10), _leaf("ret_30s", "lt", 5)]},
        ]
    }
    assert referenced_features(node) == ["ret_30s", "price"]
    assert referenced_features({"price": 1}) == []
    assert condition_outcome(_leaf("price", "gt", 10), {"price": 11}) == "true"
    assert condition_outcome(_leaf("price", "gt", 10), {"price": 9}) == "false"
    assert condition_outcome(_leaf("price", "gt", 10), {}) == "unknown"


# ------------------------------------------------------------------ 特征目录


def test_feature_catalog_v1_and_replay_unavailable() -> None:
    assert rule_features.FEATURE_CATALOG_VERSION == "strategy-features.v1"
    names = rule_features.feature_names()
    assert len(names) == len(set(names)) == 18
    for expected in (
        "price",
        "pct_chg",
        "ret_30s",
        "ret_60s",
        "ret_180s",
        "volume_delta_60s",
        "volume_surge_ratio",
        "book_imbalance",
        "spread_bps",
        "bid1",
        "ask1",
        "market_temperature_score",
        "stock_microstructure_score",
        "sector_temperature_score",
    ):
        assert rule_features.is_known_feature(expected), expected
    assert not rule_features.is_known_feature("made_up_feature")
    assert not rule_features.is_known_feature(None)
    assert rule_features.REPLAY_UNAVAILABLE_FEATURES == {
        "market_temperature_score",
        "sector_temperature_score",
    }
    payload = rule_features.catalog_payload()
    assert len(payload) == 18
    by_name = {item["name"]: item for item in payload}
    assert by_name["market_temperature_score"]["replay"] is False
    assert by_name["market_temperature_score"]["realtime"] is True
    assert by_name["price"]["replay"] is True
    assert set(by_name["price"]) == {
        "name",
        "unit",
        "source",
        "realtime",
        "replay",
        "description",
    }


# ------------------------------------------------------------------ 状态机与实体


def test_s1_state_machine_boundaries() -> None:
    assert len(STATUSES) == 9
    assert STATUSES == (
        "draft",
        "validated",
        "replay_checked",
        "shadow",
        "active",
        "paused",
        "standby",
        "auto_stopped",
        "retired",
    )
    assert is_valid_status("draft") and not is_valid_status("failed")
    assert S1_TRANSITIONS == {("draft", "draft"), ("draft", "validated")}
    assert can_transition("draft", "validated")
    assert not can_transition("validated", "shadow")
    assert next_status("draft", "save_draft") == "draft"
    assert next_status("draft", "validate") == "validated"
    for current, action in (
        ("validated", "save_draft"),
        ("validated", "validate"),
        ("retired", "validate"),
        ("active", "save_draft"),
        ("draft", "activate"),
    ):
        with pytest.raises(RuleStateInvalidTransition) as exc:
            next_status(current, action)
        assert exc.value.code == "state.invalid_transition"
        assert exc.value.http_status == 409
    assert len(AUTO_STOP_REASONS) == 9
    assert auto_stop_reason("trial_budget_inactive")
    assert not auto_stop_reason("made_up")


def test_rule_key_and_entity_payloads() -> None:
    assert is_valid_rule_key("abc")
    assert is_valid_rule_key("daban-1_a")
    assert not is_valid_rule_key("ab")
    assert not is_valid_rule_key("Abc")
    assert not is_valid_rule_key("-abc")
    assert not is_valid_rule_key("a" * 41)
    assert not is_valid_rule_key("abc d")
    assert not is_valid_rule_key(None)
    assert MAX_RULE_NAME_LENGTH == 80 and MAX_RULE_VERSIONS == 20

    now = datetime(2026, 12, 25, 10, 0, tzinfo=UTC)
    account_id = uuid4()
    agent_id = uuid4()
    user_id = uuid4()
    rule = StrategyRule(
        id=1,
        rule_key="daban_open",
        name="打板开板",
        account_id=account_id,
        agent_id=agent_id,
        user_id=user_id,
        created_by_type="owner",
        created_by_actor_id=f"user:{user_id}",
        current_version=1,
        status="validated",
        retired_at=None,
        created_at=now,
        updated_at=now,
    )
    payload = rule.to_payload()
    assert payload["rule_key"] == "daban_open"
    assert payload["account_id"] == account_id
    assert payload["agent_id"] == agent_id
    assert payload["created_at"] == now.isoformat()

    version = StrategyRuleVersion(
        id=10,
        rule_id=1,
        version=1,
        status="validated",
        spec={"schema_version": 1},
        spec_hash="h" * 64,
        validate_report={"ok": True},
        replay_gate_id=None,
        trial_budget_id=7,
        playbook_key="daban",
        playbook_version=2,
        auto_stop_reason=None,
        auto_stop_detail=None,
        validated_at=now,
        activated_at=None,
        paused_at=None,
        auto_stopped_at=None,
        retired_at=None,
        created_at=now,
        updated_at=now,
    )
    version_payload = version.to_payload()
    assert version_payload["binding"] == {
        "trial_budget_id": 7,
        "playbook_key": "daban",
        "playbook_version": 2,
    }
    assert version_payload["spec"] == {"schema_version": 1}
    summary = version.summary_payload()
    assert "spec" not in summary
    assert summary["validate_report"] == {"ok": True}

    switch = StrategyAccountSwitch(
        account_id=account_id,
        enabled=True,
        reason="恢复",
        by_type="owner",
        by_actor_id="user:x",
        updated_at=now,
    )
    switch_payload = switch.to_payload(account_name="主账户")
    assert switch_payload["account_id"] == account_id
    assert switch_payload["enabled"] is True
    assert switch_payload["account_name"] == "主账户"
    assert "account_name" not in switch.to_payload()
