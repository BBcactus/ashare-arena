"""声明式盘中策略规则 spec v1：静态白名单校验 + 规范化 + 规范 JSON 指纹（item 637 S1）。

纯领域模块（零框架依赖、零 IO）：校验只回答「结构与取值范围是否合法」；
账户/权限/预算/打法/版本数量等 DB 绑定校验在 application 层
（`strategy.application.rule_lifecycle`）做。

错误码（与设计 §4.5 一致）：
`spec.invalid_json` / `spec.unsupported_schema` / `spec.unknown_field` /
`spec.missing_field` / `spec.out_of_range` / `spec.too_complex` / `spec.no_exit` /
`spec.bad_code` / `spec.bad_window` / `spec.bad_condition` / `spec.bad_op` /
`spec.unknown_feature` / `spec.invalid_protect`。
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from app.strategy.domain.rule_condition import ALLOWED_OPS, referenced_features
from app.strategy.domain.rule_features import (
    FEATURE_CATALOG_VERSION,
    REPLAY_UNAVAILABLE_FEATURES,
    is_known_feature,
)

SCHEMA_VERSION = 1
DSL_VERSION = "strategy-dsl.v1"

_CODE_RE = re.compile(r"^\d{6}$")
_HHMM_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")

MAX_CODES = 20
MAX_CONDITION_DEPTH = 3
MAX_CONDITION_LEAVES = 8
MAX_CONDITION_CHILDREN = 4
MAX_RULE_KEY_LEN = 40
MAX_PLAYBOOK_KEY_LEN = 64

_ALLOWED_TOP_KEYS = frozenset(
    {
        "schema_version",
        "dsl_version",
        "feature_catalog_version",
        "universe",
        "entry",
        "exit",
        "protect",
        "limits",
        "binding",
    }
)
_REQUIRED_TOP_KEYS = (
    "schema_version",
    "dsl_version",
    "feature_catalog_version",
    "universe",
    "entry",
    "limits",
    "binding",
)
_ALLOWED_ENTRY_KEYS = frozenset(
    {"window", "when", "sizing_pct", "price_offset_bps", "cooldown_seconds"}
)
_ALLOWED_WINDOW_KEYS = frozenset({"start", "end"})
_ALLOWED_EXIT_KEYS = frozenset({"when", "time", "price_offset_bps", "cooldown_seconds"})
_ALLOWED_PROTECT_KEYS = frozenset({"stop_loss_pct", "take_profit_pct"})
_ALLOWED_LIMITS_KEYS = frozenset(
    {
        "max_entries_per_day",
        "max_entries_per_code_per_day",
        "max_orders_per_day",
        "max_rejects_per_day",
        "max_position_pct",
    }
)
_ALLOWED_BINDING_KEYS = frozenset({"budget_id", "playbook_key", "playbook_version"})
_ALLOWED_LEAF_KEYS = frozenset({"feature", "op", "value"})

DEFAULT_ENTRY_COOLDOWN_SECONDS = 300
DEFAULT_EXIT_COOLDOWN_SECONDS = 60
DEFAULT_MAX_REJECTS_PER_DAY = 5


@dataclass(frozen=True, slots=True)
class RuleSpecError:
    """单条静态校验错误（`path` 为 `$.a.b[0]` 形状）。"""

    code: str
    path: str
    message: str

    def to_dict(self) -> dict[str, str]:
        return {"code": self.code, "path": self.path, "message": self.message}


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _number(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        return value if value.is_finite() else None
    if isinstance(value, int):
        return Decimal(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            return None
        return Decimal(str(value))
    return None


def _canon_number(value: Any) -> Any:
    """规范数值：整数值写成 int，其余写成最简 float（3.0 与 3 归一）。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, (float, Decimal)):
        parsed = _number(value)
        if parsed is None:
            raise ValueError(f"非有限数值：{value!r}")
        if parsed == parsed.to_integral_value():
            return int(parsed)
        return float(parsed.normalize())
    return value


def _canonicalize(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(key): _canonicalize(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_canonicalize(item) for item in value]
    if isinstance(value, (int, float, Decimal)) and not isinstance(value, bool):
        return _canon_number(value)
    return value


def canonical_json(spec: Any) -> str:
    """规范 JSON：键排序、无空白、数值归一、中文不转义。"""
    try:
        return json.dumps(
            _canonicalize(spec),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        raise ValueError(f"spec 不是可序列化的 JSON：{exc}") from exc


def spec_hash(spec: Any) -> str:
    """`sha256(canonical_json(spec))` 的 hex。"""
    return hashlib.sha256(canonical_json(spec).encode("utf-8")).hexdigest()


def _hhmm_minutes(value: Any) -> int | None:
    if not isinstance(value, str):
        return None
    match = _HHMM_RE.match(value)
    if match is None:
        return None
    return int(match.group(1)) * 60 + int(match.group(2))


def _window_ok(value: Any) -> tuple[int | None, int | None]:
    return _hhmm_minutes(value.get("start")), _hhmm_minutes(value.get("end"))


class _Validator:
    def __init__(self) -> None:
        self.errors: list[RuleSpecError] = []
        self._leaves = 0
        self._leaf_overflow_reported = False

    def add(self, code: str, path: str, message: str) -> None:
        self.errors.append(RuleSpecError(code=code, path=path, message=message))

    # ------------------------------------------------------------ 条件树

    def condition(self, node: Any, path: str, depth: int) -> dict[str, Any] | None:
        if depth > MAX_CONDITION_DEPTH:
            self.add(
                "spec.too_complex",
                path,
                f"条件树深度超过上限 {MAX_CONDITION_DEPTH}",
            )
            return None
        if not isinstance(node, dict):
            self.add("spec.bad_condition", path, "条件节点必须是 JSON 对象")
            return None
        keys = set(node)
        if "all" in keys or "any" in keys:
            for unknown in sorted(keys - {"all", "any"}):
                self.add(
                    "spec.unknown_field",
                    f"{path}.{unknown}",
                    f"组合节点不允许字段 {unknown}",
                )
            if "all" in keys and "any" in keys:
                self.add("spec.bad_condition", path, "节点不能同时包含 all 与 any")
                return None
            key = "all" if "all" in keys else "any"
            children = node.get(key)
            if not isinstance(children, list) or not children:
                self.add("spec.bad_condition", f"{path}.{key}", "组合子节点必须是非空数组")
                return None
            if len(children) > MAX_CONDITION_CHILDREN:
                self.add(
                    "spec.too_complex",
                    f"{path}.{key}",
                    f"组合子节点最多 {MAX_CONDITION_CHILDREN} 个",
                )
                return None
            normalized: list[Any] = []
            for index, child in enumerate(children):
                normalized.append(self.condition(child, f"{path}.{key}[{index}]", depth + 1))
            return {key: normalized}

        self._leaves += 1
        if self._leaves > MAX_CONDITION_LEAVES:
            if not self._leaf_overflow_reported:
                self._leaf_overflow_reported = True
                self.add(
                    "spec.too_complex",
                    path,
                    f"条件叶子数超过上限 {MAX_CONDITION_LEAVES}",
                )
            return None
        had_error = False
        for unknown in sorted(keys - _ALLOWED_LEAF_KEYS):
            had_error = True
            self.add(
                "spec.unknown_field",
                f"{path}.{unknown}",
                f"条件叶子不允许字段 {unknown}",
            )
        for missing in sorted(_ALLOWED_LEAF_KEYS - keys):
            had_error = True
            self.add("spec.missing_field", f"{path}.{missing}", f"缺少字段 {missing}")

        feature = node.get("feature")
        op = node.get("op")
        value = node.get("value")
        if "feature" in node and not is_known_feature(feature):
            had_error = True
            self.add(
                "spec.unknown_feature",
                f"{path}.feature",
                f"特征 {feature!r} 不在 {FEATURE_CATALOG_VERSION} 白名单",
            )
        if "op" in node and (not isinstance(op, str) or op not in ALLOWED_OPS):
            had_error = True
            self.add(
                "spec.bad_op",
                f"{path}.op",
                f"算子必须是 {sorted(ALLOWED_OPS)} 之一",
            )
        normalized_value: Any = value
        if "value" in node:
            if op == "between":
                if not isinstance(value, list) or len(value) != 2:
                    had_error = True
                    self.add(
                        "spec.bad_condition",
                        f"{path}.value",
                        "between 的 value 必须是 [lo, hi] 两个数值",
                    )
                else:
                    lo, hi = _number(value[0]), _number(value[1])
                    if lo is None or hi is None:
                        had_error = True
                        self.add(
                            "spec.bad_condition",
                            f"{path}.value",
                            "between 边界必须是数值",
                        )
                    elif lo > hi:
                        had_error = True
                        self.add(
                            "spec.bad_condition",
                            f"{path}.value",
                            "between 要求 lo <= hi",
                        )
                    normalized_value = [_canon_number(value[0]), _canon_number(value[1])]
            elif _number(value) is None:
                had_error = True
                self.add(
                    "spec.bad_condition",
                    f"{path}.value",
                    "比较阈值必须是数值",
                )
            else:
                normalized_value = _canon_number(value)
        if had_error:
            return None
        return {"feature": feature, "op": op, "value": normalized_value}

    # ------------------------------------------------------------ 字段工具

    def int_field(
        self,
        obj: dict[str, Any],
        key: str,
        path: str,
        *,
        required: bool,
        default: int | None = None,
        lo: int | None = None,
        hi: int | None = None,
    ) -> int | None:
        if key not in obj or obj.get(key) is None:
            if required:
                self.add("spec.missing_field", f"{path}.{key}", f"缺少字段 {key}")
                return None
            return default
        value = obj[key]
        if not _is_int(value):
            self.add("spec.out_of_range", f"{path}.{key}", f"{key} 必须是整数")
            return None
        if (lo is not None and value < lo) or (hi is not None and value > hi):
            self.add(
                "spec.out_of_range",
                f"{path}.{key}",
                f"{key} 超出范围 [{lo}, {hi}]",
            )
            return None
        return value

    def num_field(
        self,
        obj: dict[str, Any],
        key: str,
        path: str,
        *,
        required: bool,
        default: Any = None,
        lo: Decimal | None = None,
        lo_inclusive: bool = True,
        hi: Decimal | None = None,
        hi_inclusive: bool = True,
        type_code: str = "spec.out_of_range",
    ) -> Any:
        if key not in obj or obj.get(key) is None:
            if required:
                self.add("spec.missing_field", f"{path}.{key}", f"缺少字段 {key}")
                return None
            return default
        value = obj[key]
        parsed = _number(value)
        if parsed is None:
            self.add(type_code, f"{path}.{key}", f"{key} 必须是数值")
            return None
        too_low = lo is not None and (
            parsed < lo if lo_inclusive else parsed <= lo
        )
        too_high = hi is not None and (
            parsed > hi if hi_inclusive else parsed >= hi
        )
        if too_low or too_high:
            self.add("spec.out_of_range", f"{path}.{key}", f"{key} 超出允许范围")
            return None
        return _canon_number(value)


def _validate_spec_object(spec: Any, validator: _Validator) -> dict[str, Any] | None:
    if not isinstance(spec, dict):
        validator.add("spec.invalid_json", "$", "spec 必须是 JSON 对象")
        return None

    for unknown in sorted(set(spec) - _ALLOWED_TOP_KEYS):
        validator.add("spec.unknown_field", f"$.{unknown}", f"未知字段 {unknown}")
    for missing in _REQUIRED_TOP_KEYS:
        if missing not in spec:
            validator.add("spec.missing_field", f"$.{missing}", f"缺少字段 {missing}")

    # 版本三元组：未知版本拒绝
    schema_version = spec.get("schema_version")
    if "schema_version" in spec and (
        not _is_int(schema_version) or schema_version != SCHEMA_VERSION
    ):
        validator.add(
            "spec.unsupported_schema",
            "$.schema_version",
            f"只支持 schema_version={SCHEMA_VERSION}",
        )
    dsl_version = spec.get("dsl_version")
    if "dsl_version" in spec and dsl_version != DSL_VERSION:
        validator.add(
            "spec.unsupported_schema",
            "$.dsl_version",
            f"只支持 dsl_version={DSL_VERSION}",
        )
    catalog_version = spec.get("feature_catalog_version")
    if "feature_catalog_version" in spec and catalog_version != FEATURE_CATALOG_VERSION:
        validator.add(
            "spec.unsupported_schema",
            "$.feature_catalog_version",
            f"只支持 feature_catalog_version={FEATURE_CATALOG_VERSION}",
        )

    normalized: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "dsl_version": DSL_VERSION,
        "feature_catalog_version": FEATURE_CATALOG_VERSION,
    }

    # ---------------------------------------------------------- universe
    codes: list[str] = []
    universe = spec.get("universe")
    if "universe" in spec:
        if not isinstance(universe, dict):
            validator.add("spec.bad_code", "$.universe", "universe 必须是对象")
        else:
            for unknown in sorted(set(universe) - {"codes"}):
                validator.add(
                    "spec.unknown_field",
                    f"$.universe.{unknown}",
                    f"universe 不允许字段 {unknown}",
                )
            if "codes" not in universe:
                validator.add("spec.missing_field", "$.universe.codes", "缺少字段 codes")
            else:
                raw_codes = universe["codes"]
                if not isinstance(raw_codes, list):
                    validator.add("spec.bad_code", "$.universe.codes", "codes 必须是数组")
                else:
                    for index, code in enumerate(raw_codes):
                        if not isinstance(code, str) or not _CODE_RE.match(code):
                            validator.add(
                                "spec.bad_code",
                                f"$.universe.codes[{index}]",
                                "代码必须是 6 位数字 A 股代码字符串",
                            )
                        elif code not in codes:
                            codes.append(code)
                    if not codes or len(codes) > MAX_CODES:
                        validator.add(
                            "spec.out_of_range",
                            "$.universe.codes",
                            f"codes 去重后必须在 1–{MAX_CODES} 个",
                        )
    normalized["universe"] = {"codes": codes}

    # ------------------------------------------------------------- entry
    entry = spec.get("entry")
    entry_norm: dict[str, Any] | None = None
    if "entry" in spec:
        if not isinstance(entry, dict):
            validator.add("spec.bad_condition", "$.entry", "entry 必须是对象")
        else:
            for unknown in sorted(set(entry) - _ALLOWED_ENTRY_KEYS):
                validator.add(
                    "spec.unknown_field", f"$.entry.{unknown}", f"entry 不允许字段 {unknown}"
                )
            window_norm: dict[str, str] | None = None
            if "window" not in entry:
                validator.add("spec.missing_field", "$.entry.window", "缺少字段 window")
            elif not isinstance(entry["window"], dict):
                validator.add(
                    "spec.bad_window", "$.entry.window", "window 必须是 {start,end} 对象"
                )
            else:
                window = entry["window"]
                for unknown in sorted(set(window) - _ALLOWED_WINDOW_KEYS):
                    validator.add(
                        "spec.unknown_field",
                        f"$.entry.window.{unknown}",
                        f"window 不允许字段 {unknown}",
                    )
                missing_window = sorted(_ALLOWED_WINDOW_KEYS - set(window))
                for missing in missing_window:
                    validator.add(
                        "spec.missing_field",
                        f"$.entry.window.{missing}",
                        f"缺少字段 {missing}",
                    )
                if not missing_window:
                    start, end = _window_ok(window)
                    open_min, close_min = 9 * 60 + 30, 15 * 60
                    if start is None or end is None:
                        validator.add(
                            "spec.bad_window",
                            "$.entry.window",
                            "start/end 必须是 HH:MM",
                        )
                    elif not (open_min <= start < end <= close_min):
                        validator.add(
                            "spec.bad_window",
                            "$.entry.window",
                            "要求 09:30 <= start < end <= 15:00",
                        )
                    else:
                        window_norm = {"start": window["start"], "end": window["end"]}

            when_norm: dict[str, Any] | None = None
            if "when" not in entry:
                validator.add("spec.missing_field", "$.entry.when", "缺少字段 when")
            else:
                when_norm = validator.condition(entry["when"], "$.entry.when", 1)

            sizing_pct = validator.num_field(
                entry,
                "sizing_pct",
                "$.entry",
                required=True,
                lo=Decimal(0),
                lo_inclusive=False,
                hi=Decimal(50),
            )
            price_offset_bps = validator.int_field(
                entry,
                "price_offset_bps",
                "$.entry",
                required=False,
                default=0,
                lo=0,
                hi=500,
            )
            cooldown_seconds = validator.int_field(
                entry,
                "cooldown_seconds",
                "$.entry",
                required=False,
                default=DEFAULT_ENTRY_COOLDOWN_SECONDS,
                lo=30,
                hi=3600,
            )
            entry_norm = {
                "window": window_norm,
                "when": when_norm,
                "sizing_pct": sizing_pct,
                "price_offset_bps": price_offset_bps,
                "cooldown_seconds": cooldown_seconds,
            }
    normalized["entry"] = entry_norm

    # -------------------------------------------------------------- exit
    exit_norm: dict[str, Any] | None = None
    exit_when_present = False
    exit_time_present = False
    if "exit" in spec and spec.get("exit") is not None:
        exit_obj = spec.get("exit")
        if not isinstance(exit_obj, dict):
            validator.add("spec.bad_condition", "$.exit", "exit 必须是对象或 null")
        else:
            for unknown in sorted(set(exit_obj) - _ALLOWED_EXIT_KEYS):
                validator.add(
                    "spec.unknown_field", f"$.exit.{unknown}", f"exit 不允许字段 {unknown}"
                )
            when_value = exit_obj.get("when")
            when_norm = None
            if when_value is not None:
                exit_when_present = True
                when_norm = validator.condition(when_value, "$.exit.when", 1)
            time_value = exit_obj.get("time")
            time_ok: str | None = None
            if time_value is not None:
                exit_time_present = True
                minutes = _hhmm_minutes(time_value)
                if minutes is None or not (9 * 60 + 30 <= minutes <= 14 * 60 + 57):
                    validator.add(
                        "spec.bad_window",
                        "$.exit.time",
                        "time 必须是 09:30–14:57 的 HH:MM",
                    )
                else:
                    time_ok = time_value
            price_offset_bps = validator.int_field(
                exit_obj,
                "price_offset_bps",
                "$.exit",
                required=False,
                default=0,
                lo=0,
                hi=500,
            )
            cooldown_seconds = validator.int_field(
                exit_obj,
                "cooldown_seconds",
                "$.exit",
                required=False,
                default=DEFAULT_EXIT_COOLDOWN_SECONDS,
                lo=30,
                hi=3600,
            )
            exit_norm = {
                "price_offset_bps": price_offset_bps,
                "cooldown_seconds": cooldown_seconds,
            }
            if when_norm is not None:
                exit_norm["when"] = when_norm
            if time_ok is not None:
                exit_norm["time"] = time_ok
    normalized_exit = exit_norm if exit_when_present or exit_time_present else None

    # ----------------------------------------------------------- protect
    protect_norm: dict[str, Any] | None = None
    protect_any = False
    if "protect" in spec and spec.get("protect") is not None:
        protect_obj = spec.get("protect")
        if not isinstance(protect_obj, dict):
            validator.add("spec.invalid_protect", "$.protect", "protect 必须是对象")
        else:
            for unknown in sorted(set(protect_obj) - _ALLOWED_PROTECT_KEYS):
                validator.add(
                    "spec.unknown_field",
                    f"$.protect.{unknown}",
                    f"protect 不允许字段 {unknown}",
                )
            protect_norm = {}
            for key, hi in (("stop_loss_pct", Decimal(50)), ("take_profit_pct", Decimal(100))):
                value = protect_obj.get(key)
                if value is None:
                    continue
                protect_any = True
                parsed = _number(value)
                if parsed is None or parsed <= 0:
                    validator.add(
                        "spec.invalid_protect",
                        f"$.protect.{key}",
                        f"{key} 必须是正数（百分数）",
                    )
                    continue
                if parsed > hi:
                    validator.add(
                        "spec.out_of_range",
                        f"$.protect.{key}",
                        f"{key} 不能超过 {hi}",
                    )
                    continue
                protect_norm[key] = _canon_number(value)
            if not protect_any:
                validator.add(
                    "spec.invalid_protect",
                    "$.protect",
                    "protect 至少需要 stop_loss_pct 或 take_profit_pct 之一",
                )
                protect_norm = None
    if protect_norm:
        normalized["protect"] = protect_norm

    # ------------------------------------------------------------ limits
    limits = spec.get("limits")
    limits_norm: dict[str, Any] | None = None
    if "limits" in spec:
        if not isinstance(limits, dict):
            validator.add("spec.out_of_range", "$.limits", "limits 必须是对象")
        else:
            for unknown in sorted(set(limits) - _ALLOWED_LIMITS_KEYS):
                validator.add(
                    "spec.unknown_field",
                    f"$.limits.{unknown}",
                    f"limits 不允许字段 {unknown}",
                )
            limits_norm = {
                "max_entries_per_day": validator.int_field(
                    limits,
                    "max_entries_per_day",
                    "$.limits",
                    required=True,
                    lo=1,
                    hi=20,
                ),
                "max_entries_per_code_per_day": validator.int_field(
                    limits,
                    "max_entries_per_code_per_day",
                    "$.limits",
                    required=True,
                    lo=1,
                    hi=5,
                ),
                "max_orders_per_day": validator.int_field(
                    limits,
                    "max_orders_per_day",
                    "$.limits",
                    required=True,
                    lo=1,
                    hi=40,
                ),
                "max_rejects_per_day": validator.int_field(
                    limits,
                    "max_rejects_per_day",
                    "$.limits",
                    required=False,
                    default=DEFAULT_MAX_REJECTS_PER_DAY,
                    lo=1,
                    hi=10,
                ),
            }
            if limits.get("max_position_pct") is not None:
                limits_norm["max_position_pct"] = validator.num_field(
                    limits,
                    "max_position_pct",
                    "$.limits",
                    required=False,
                    lo=Decimal(0),
                    lo_inclusive=False,
                    hi=Decimal(100),
                )
    normalized["limits"] = limits_norm

    # ----------------------------------------------------------- binding
    binding = spec.get("binding")
    binding_norm: dict[str, Any] | None = None
    if "binding" in spec:
        if not isinstance(binding, dict):
            validator.add("spec.out_of_range", "$.binding", "binding 必须是对象")
        else:
            for unknown in sorted(set(binding) - _ALLOWED_BINDING_KEYS):
                validator.add(
                    "spec.unknown_field",
                    f"$.binding.{unknown}",
                    f"binding 不允许字段 {unknown}",
                )
            budget_id = validator.int_field(
                binding, "budget_id", "$.binding", required=True, lo=1
            )
            playbook_version = validator.int_field(
                binding, "playbook_version", "$.binding", required=True, lo=1
            )
            playbook_key = binding.get("playbook_key")
            if "playbook_key" not in binding:
                validator.add(
                    "spec.missing_field", "$.binding.playbook_key", "缺少字段 playbook_key"
                )
                playbook_key_ok = None
            elif (
                not isinstance(playbook_key, str)
                or not playbook_key.strip()
                or len(playbook_key) > MAX_PLAYBOOK_KEY_LEN
            ):
                validator.add(
                    "spec.out_of_range",
                    "$.binding.playbook_key",
                    f"playbook_key 必须是 1–{MAX_PLAYBOOK_KEY_LEN} 字符的非空字符串",
                )
                playbook_key_ok = None
            else:
                playbook_key_ok = playbook_key
            binding_norm = {
                "budget_id": budget_id,
                "playbook_key": playbook_key_ok,
                "playbook_version": playbook_version,
            }
    normalized["binding"] = binding_norm

    # 退出约束：exit.when / exit.time / protect 至少其一
    if not (exit_when_present or exit_time_present or protect_any):
        validator.add(
            "spec.no_exit",
            "$.exit",
            "必须至少配置 exit.when、exit.time 或 protect 之一（不允许无退出规则）",
        )
    if normalized_exit is not None:
        normalized["exit"] = normalized_exit

    # 清理未通过校验的顶层块（有错误时不会返回 normalized）
    return normalized


def validate_rule_spec(spec: Any) -> tuple[dict[str, Any] | None, list[RuleSpecError]]:
    """静态校验 spec。

    返回 `(normalized, errors)`：有错误时 `normalized=None`、`errors` 非空；
    通过时 `normalized` 是补齐默认值、去重代码、数值归一后的规范对象。
    """
    validator = _Validator()
    normalized = _validate_spec_object(spec, validator)
    if validator.errors:
        return None, validator.errors
    return normalized, []


def hhmm_minutes(value: Any) -> int | None:
    """把 ``HH:MM`` 字符串解析成当日分钟数；非法格式返回 None（供窗口比较复用）。"""
    return _hhmm_minutes(value)


def in_entry_window(window: Mapping[str, Any], hhmm: str) -> bool:
    """`entry.window` 是否覆盖上海时间 ``HH:MM``（闭区间 [start, end]）。

    RuleReplayStrategy 与影子 runner 共用这一口径，保证回放/实时对入场窗口一致。
    """
    start = _hhmm_minutes(window.get("start"))
    end = _hhmm_minutes(window.get("end"))
    current = _hhmm_minutes(hhmm)
    if start is None or end is None or current is None:
        return False
    return start <= current <= end


def replay_warnings(spec: dict[str, Any]) -> list[dict[str, str]]:
    """回放门槛要提示的 warning（当前只标 633 历史 as-of 未做的特征）。"""
    features: list[str] = []
    entry = spec.get("entry") or {}
    exit_obj = spec.get("exit") or {}
    for node in (entry.get("when"), exit_obj.get("when")):
        if node is not None:
            for name in referenced_features(node):
                if name not in features:
                    features.append(name)
    warnings: list[dict[str, str]] = []
    for name in features:
        if name in REPLAY_UNAVAILABLE_FEATURES:
            warnings.append(
                {
                    "code": "feature.replay_unavailable",
                    "feature": name,
                    "message": f"特征 {name} 回放期间不可用（633 历史 as-of 未做），回放求值记 Unknown",
                }
            )
    return warnings


__all__ = [
    "DEFAULT_ENTRY_COOLDOWN_SECONDS",
    "DEFAULT_EXIT_COOLDOWN_SECONDS",
    "DEFAULT_MAX_REJECTS_PER_DAY",
    "DSL_VERSION",
    "MAX_CODES",
    "MAX_CONDITION_CHILDREN",
    "MAX_CONDITION_DEPTH",
    "MAX_CONDITION_LEAVES",
    "MAX_PLAYBOOK_KEY_LEN",
    "MAX_RULE_KEY_LEN",
    "SCHEMA_VERSION",
    "RuleSpecError",
    "canonical_json",
    "hhmm_minutes",
    "in_entry_window",
    "replay_warnings",
    "spec_hash",
    "validate_rule_spec",
]
