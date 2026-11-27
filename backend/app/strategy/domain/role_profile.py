"""Role 的「角色类型 + 能力 + 运行档案」（item 111 / S2）。

为什么把 kind 单独拿出来（`docs/role-kinds.md` §为什么）：

- 以前 `Role`（`app/strategy/domain/models.py`）只是**交易授权模板**：mandate 管仓位，
  `allowed_playbooks` 管打法。20 个预设全是交易风格，于是「角色」在代码里等于「交易员」。
  要让研究/风控/复盘进竞技场，必须有**一个能落成闸门的字段**，而不是 prompt 里的一句
  「请不要下单」——提示词不是权限。
- `kind` 决定角色**是什么**，`trading_enabled` + `capabilities` 决定它**能做什么**。
  两者分开：交易角色可以临时关掉交易（降级观察），非交易角色**永远**不能打开交易
  （`resolve_trading_enabled` 直接拒），否则「kind=research 但 trading_enabled=true」
  这种自相矛盾的行会让闸门失去意义。

形状（S3 运行档案会继续读这三个 JSONB）：

- `budget`：`{max_tokens_per_day, max_runs_per_day, max_cost_per_day_cny}`，None = 不限；
- `run_profile`：`{run_timeout_seconds, max_wakes_per_day, max_run_tokens, checkpoint_required,
  resume_limit, model}`，描述「怎么跑」——单轮超时、每日唤醒上限、单轮 token 上限、
  长任务是否要落检查点、断点续跑次数、模型覆盖；
- `output_contract`：`{deliverable, format, sections, requires_evidence}`，描述「交付什么」，
  供 prompt 生成与赛后评审读，不参与权限判断。

prompt 组装档位（item 267-S1）走 `default_prompt_profile(kind)` / `default_lite_profile(kind)`，
不在这里的 JSONB 里：`role` 表还没有 `prompt_profile` 列，S1 只由 `/agent/me` 下发按 kind
算出的默认值，形状 `{sections, max_chars, playbooks, lite}`——`sections` 可选段、`max_chars`
半稳段上限、`playbooks` 覆盖 listener 的事件打法模板、`lite` 静默轮档位。

`capabilities` 用扁平字符串（`market.read` / `trading.write` 这种 `域.动作`），
`"*"` 表示全量。**只做粗粒度闸门**：细粒度权限仍在各域用例里（如 role 的 can_edit、
mandate 的归属校验），capability 只回答「这类工具/接口对这个角色开不开」。
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from app.shared.kernel.capabilities import (
    CAP_ACCOUNT_READ,
    CAP_ALL,
    CAP_MARKET_READ,
    CAP_STRATEGY_CONFIG,
    CAP_STRATEGY_READ,
    CAP_STRATEGY_WRITE,
    CAP_TRADING_WRITE,
    CAPABILITIES,
    CAPABILITIES_NOT_IMPLIED_BY_ALL,
    can_trade,
    has_capability,
)
from app.shared.kernel.errors import InvalidArgument

#: 角色类型。trading 是历史默认（存量 20 个预设全部回填成它）。
KIND_TRADING = "trading"
KIND_RESEARCH = "research"
KIND_RISK = "risk"
KIND_REVIEW = "review"
ROLE_KINDS: tuple[str, ...] = (KIND_TRADING, KIND_RESEARCH, KIND_RISK, KIND_REVIEW)

#: 能力名词表在 `app/shared/kernel/capabilities.py`（三域共用，避免各写一份常量漂移）；
#: 这里只是把它接进 Role 的校验口径。`has_capability` / `can_trade` 同样从那里 re-export。

_CAPABILITY_CODE = "strategy.role.invalid_capability"

#: 只读能力：非交易角色默认拿这一组（写作能力 strategy.write 另给，研究要产出报告/笔记）。
READ_CAPABILITIES: tuple[str, ...] = (
    CAP_MARKET_READ,
    CAP_ACCOUNT_READ,
    CAP_STRATEGY_READ,
)

_BASE_RUN_PROFILE: dict[str, Any] = {
    "run_timeout_seconds": 900,
    "max_wakes_per_day": 96,
    "max_run_tokens": None,
    "checkpoint_required": False,
    "resume_limit": 0,
    "model": None,
}

#: 每类角色的默认档案。trading 的形状与 S1 的「单轮 15 分钟 / 每日 96 次唤醒」对齐，
#: 存量角色只加字段不改行为。
_DEFAULT_PROFILES: dict[str, dict[str, dict[str, Any]]] = {
    KIND_TRADING: {
        "budget": {},
        "run_profile": {
            **_BASE_RUN_PROFILE,
            "run_timeout_seconds": 900,
            "max_wakes_per_day": 96,
        },
        "output_contract": {
            "deliverable": "trade_decision",
            "format": "json",
            "sections": ["方向", "仓位", "理由", "止损"],
            "requires_evidence": True,
        },
    },
    KIND_RESEARCH: {
        "budget": {"max_tokens_per_day": 20_000_000},
        "run_profile": {
            **_BASE_RUN_PROFILE,
            "run_timeout_seconds": 3600,
            "max_wakes_per_day": 24,
            "resume_limit": 1,
        },
        "output_contract": {
            "deliverable": "research_report",
            "format": "markdown",
            "sections": ["结论", "证据", "反证", "跟踪项"],
            "requires_evidence": True,
        },
    },
    KIND_RISK: {
        "budget": {"max_tokens_per_day": 10_000_000},
        "run_profile": {
            **_BASE_RUN_PROFILE,
            "run_timeout_seconds": 1800,
            "max_wakes_per_day": 24,
            "resume_limit": 1,
        },
        "output_contract": {
            "deliverable": "risk_memo",
            "format": "markdown",
            "sections": ["风险点", "触发条件", "建议动作", "证据"],
            "requires_evidence": True,
        },
    },
    KIND_REVIEW: {
        "budget": {"max_tokens_per_day": 20_000_000},
        "run_profile": {
            **_BASE_RUN_PROFILE,
            "run_timeout_seconds": 7200,
            "max_wakes_per_day": 12,
            "checkpoint_required": True,
            "resume_limit": 1,
        },
        "output_contract": {
            "deliverable": "review_note",
            "format": "markdown",
            "sections": ["今日操作", "得失", "明日计划", "证据"],
            "requires_evidence": True,
        },
    },
}

_RUN_PROFILE_KEYS = frozenset(_BASE_RUN_PROFILE)
_BUDGET_KEYS = frozenset({"max_tokens_per_day", "max_runs_per_day", "max_cost_per_day_cny"})
_OUTPUT_CONTRACT_KEYS = frozenset({"deliverable", "format", "sections", "requires_evidence"})

#: prompt 段键（与 `app/agent/listener/prompt.py` 的 `PROMPT_SECTION_KEYS` 逐字一致）。
#: 11 段 system 全部由 listener 强制保留（`docs/design/system-prompt-composition.md`
#: §2.1），这里的 `sections` 只是默认值；动态段由 listener 自己决定是否渲染。
_PROMPT_SECTIONS: tuple[str, ...] = (
    "platform",
    "who",
    "owner",
    "competition",
    "role",
    "playbook",
    "capabilities",
    "tools",
    "subscriptions",
    "config",
    "closing",
)

#: 轻唤醒（lite 轮）默认只接平台随机主动唤醒；`market.watch_hit` 通常要动作，仍走完整轮
#: （`docs/design/wake-cost-and-dynamic-prompt.md` §4.4）。
_LITE_EVENT_TYPES: tuple[str, ...] = ("agent.proactive_glance",)

#: 默认关掉 lite 的角色类型：复盘是深度轮，没有「看一眼就收」的语义。
_LITE_DISABLED_KINDS: frozenset[str] = frozenset({KIND_REVIEW})

#: 半稳段（角色设定 + 打法模板）的合计字符上限默认值，与 listener 的
#: `DEFAULT_PROMPT_MAX_CHARS_HALF_STABLE` 同值。
_PROMPT_MAX_CHARS_HALF_STABLE = 4000



def validate_kind(value: Any) -> str:
    """kind 只认四个值；None/"" 走历史默认 trading。"""
    if value is None or value == "":
        return KIND_TRADING
    if not isinstance(value, str) or value not in ROLE_KINDS:
        raise InvalidArgument(
            f"角色类型只能是 {'/'.join(ROLE_KINDS)}，收到 {value!r}",
            code="strategy.role.invalid_kind",
        )
    return value


def default_trading_enabled(kind: str) -> bool:
    return kind == KIND_TRADING


def default_capabilities(kind: str) -> list[str]:
    """按 kind 的默认能力。

    **默认不含 `strategy.config`**（owner 配置面：角色/打法/比赛/派活/本金池工具）：
    交易角色默认 `*`，而 `*` 也不覆盖它——owner 要开就在角色 capabilities 里显式写
    `strategy.config`。见 `docs/role-kinds.md` §二与 `agent/domain/tool_capabilities.py`。
    """
    return [CAP_ALL] if kind == KIND_TRADING else list(READ_CAPABILITIES) + [CAP_STRATEGY_WRITE]


def default_budget(kind: str) -> dict[str, Any]:
    return dict(_DEFAULT_PROFILES[kind]["budget"])


def default_run_profile(kind: str) -> dict[str, Any]:
    return dict(_DEFAULT_PROFILES[kind]["run_profile"])


def default_output_contract(kind: str) -> dict[str, Any]:
    return dict(_DEFAULT_PROFILES[kind]["output_contract"])


def default_lite_profile(kind: str) -> dict[str, Any]:
    """轻唤醒档位（item 267-S1）：谁来判 lite、一天几次、输出多长。

    只描述「静默轮怎么跑」，不含执行路径——lite 轮本身是 S3/S4 的活；这里先把档位
    放进 `/agent/me`，让角色配置（比如复盘角色关掉 lite）从第一天起就有落点。
    """
    checked = validate_kind(kind)
    return {
        "enabled": checked not in _LITE_DISABLED_KINDS,
        "event_types": list(_LITE_EVENT_TYPES),
        "max_per_day": None,
        "max_output_chars": 40,
    }


def default_prompt_profile(kind: str) -> dict[str, Any]:
    """prompt 组装档位（item 267-S1）：可选段 / 半稳上限 / 打法模板覆盖 / lite 档。

    为什么不在 `_DEFAULT_PROFILES` 里：`role` 表还没有 `prompt_profile` 列（S1 不写迁移），
    这个函数是**唯一来源**，`/agent/me` 直接下发；等 S4 加列时再把 `resolve_*` 补上，
    形状保持不变（`sections` / `max_chars` / `playbooks` / `lite`）。
    """
    checked = validate_kind(kind)
    return {
        "sections": list(_PROMPT_SECTIONS),
        "max_chars": _PROMPT_MAX_CHARS_HALF_STABLE,
        "playbooks": {},
        "lite": default_lite_profile(checked),
    }


def default_profile(kind: str) -> dict[str, Any]:
    """seed / 迁移回填用的整包默认值（kind 已校验过时也可直接用）。"""
    checked = validate_kind(kind)
    return {
        "kind": checked,
        "trading_enabled": default_trading_enabled(checked),
        "capabilities": default_capabilities(checked),
        "budget": default_budget(checked),
        "run_profile": default_run_profile(checked),
        "output_contract": default_output_contract(checked),
    }


def resolve_trading_enabled(kind: str, value: Any) -> bool:
    """非交易角色不允许打开交易；交易角色可以关（降级观察），但不能自相矛盾。

    这条不是「提示」，是数据层的硬约束：`kind != trading` 时 `trading_enabled=true`
    直接 400，避免出现「标着研究角色却能下单」的存量行。
    """
    if value is None:
        return default_trading_enabled(kind)
    if not isinstance(value, bool):
        raise InvalidArgument(
            f"trading_enabled 必须是布尔值，收到 {value!r}",
            code="strategy.role.invalid_trading_enabled",
        )
    if value and kind != KIND_TRADING:
        raise InvalidArgument(
            f"角色类型 {kind} 不能开启交易（只有 trading 类角色可以）",
            code="strategy.role.invalid_trading_enabled",
        )
    return value


def resolve_capabilities(value: Any, kind: str) -> list[str]:
    """None → 按 kind 的默认能力；显式传就只认已知能力名（未知即 400，防 typo 静默失效）。"""
    if value is None:
        return default_capabilities(kind)
    if isinstance(value, str) or not isinstance(value, Sequence):
        raise InvalidArgument(
            f"capabilities 必须是字符串数组，收到 {value!r}",
            code=_CAPABILITY_CODE,
        )
    items: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise InvalidArgument(
                f"capabilities 里全是非空字符串，收到 {item!r}",
                code=_CAPABILITY_CODE,
            )
        name = item.strip()
        if name != CAP_ALL and name not in CAPABILITIES:
            raise InvalidArgument(
                f"未知能力 {name}（可用：{', '.join(CAPABILITIES)} 或 *）",
                code=_CAPABILITY_CODE,
            )
        if name not in items:
            items.append(name)
    if not items:
        raise InvalidArgument("capabilities 不能为空", code=_CAPABILITY_CODE)
    # 通配符压掉其余项：`["*", "market.read"]` 与 `["*"]` 语义相同，不存两种写法。
    # 例外是 `*` 不覆盖的能力（`strategy.config`）——它靠「字面写着」才生效，压掉就等于
    # 没开（item 274 片4），所以 `["*", "strategy.config"]` 原样保留。
    if CAP_ALL in items:
        return [CAP_ALL, *[i for i in items if i in CAPABILITIES_NOT_IMPLIED_BY_ALL]]
    return items


def resolve_budget(value: Any, kind: str) -> dict[str, Any]:
    return _resolve_json_object(
        value,
        kind=kind,
        default=default_budget(kind),
        code="strategy.role.invalid_budget",
        label="budget",
        check=_check_budget_field,
    )


def resolve_run_profile(value: Any, kind: str) -> dict[str, Any]:
    return _resolve_json_object(
        value,
        kind=kind,
        default=default_run_profile(kind),
        code="strategy.role.invalid_run_profile",
        label="run_profile",
        check=_check_run_profile_field,
    )


def resolve_output_contract(value: Any, kind: str) -> dict[str, Any]:
    return _resolve_json_object(
        value,
        kind=kind,
        default=default_output_contract(kind),
        code="strategy.role.invalid_output_contract",
        label="output_contract",
        check=_check_output_contract_field,
    )


def _resolve_json_object(
    value: Any,
    *,
    kind: str,
    default: dict[str, Any],
    code: str,
    label: str,
    check: Any,
) -> dict[str, Any]:
    """已知键逐个校验并补默认，未知键原样保留（向前兼容：S3 加字段不用改这里）。"""
    if value is None:
        return default
    if not isinstance(value, Mapping):
        raise InvalidArgument(f"{label} 必须是对象，收到 {value!r}", code=code)
    merged: dict[str, Any] = {**default}
    for key, item in value.items():
        if not isinstance(key, str) or not key:
            raise InvalidArgument(f"{label} 的键必须是非空字符串", code=code)
        check(key, item, code=code, label=label)
        merged[key] = item
    return merged


def _check_budget_field(key: str, value: Any, *, code: str, label: str) -> None:
    if key in _BUDGET_KEYS and value is not None and not _is_number(value):
        raise InvalidArgument(f"{label}.{key} 必须是数字或 null", code=code)


def _check_run_profile_field(key: str, value: Any, *, code: str, label: str) -> None:
    if key not in _RUN_PROFILE_KEYS:
        return
    if key in {"run_timeout_seconds", "max_wakes_per_day", "resume_limit"}:
        if key == "max_wakes_per_day" and value is None:
            return  # None = 不限唤醒次数
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            raise InvalidArgument(f"{label}.{key} 必须是非负整数", code=code)
        if key == "run_timeout_seconds" and value <= 0:
            raise InvalidArgument(f"{label}.{key} 必须为正整数", code=code)
    elif key == "max_run_tokens":
        if value is not None and (
            not isinstance(value, int) or isinstance(value, bool) or value <= 0
        ):
            raise InvalidArgument(f"{label}.{key} 必须是正整数或 null", code=code)
    elif key == "checkpoint_required":
        if not isinstance(value, bool):
            raise InvalidArgument(f"{label}.{key} 必须是布尔值", code=code)
    elif key == "model" and value is not None and (
        not isinstance(value, str) or not value.strip()
    ):
        raise InvalidArgument(f"{label}.{key} 必须是非空字符串或 null", code=code)


def _check_output_contract_field(key: str, value: Any, *, code: str, label: str) -> None:
    if key not in _OUTPUT_CONTRACT_KEYS:
        return
    if key in {"deliverable", "format"} and (
        not isinstance(value, str) or not value.strip()
    ):
        raise InvalidArgument(f"{label}.{key} 必须是非空字符串", code=code)
    if key == "sections" and (
        isinstance(value, str)
        or not isinstance(value, Sequence)
        or not all(isinstance(item, str) and item.strip() for item in value)
    ):
        raise InvalidArgument(f"{label}.{key} 必须是非空字符串数组", code=code)
    if key == "requires_evidence" and not isinstance(value, bool):
        raise InvalidArgument(f"{label}.{key} 必须是布尔值", code=code)


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


__all__ = [
    "CAPABILITIES",
    "CAP_ACCOUNT_READ",
    "CAP_ALL",
    "CAP_MARKET_READ",
    "CAP_STRATEGY_CONFIG",
    "CAP_STRATEGY_READ",
    "CAP_STRATEGY_WRITE",
    "CAP_TRADING_WRITE",
    "KIND_RESEARCH",
    "KIND_REVIEW",
    "KIND_RISK",
    "KIND_TRADING",
    "READ_CAPABILITIES",
    "ROLE_KINDS",
    "can_trade",
    "default_budget",
    "default_capabilities",
    "default_lite_profile",
    "default_output_contract",
    "default_profile",
    "default_prompt_profile",
    "default_run_profile",
    "default_trading_enabled",
    "has_capability",
    "resolve_budget",
    "resolve_capabilities",
    "resolve_output_contract",
    "resolve_run_profile",
    "resolve_trading_enabled",
    "validate_kind",
]
