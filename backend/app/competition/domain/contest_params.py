"""赛制参数 ↔ 账户规则同构（item 360）。

比赛参数原来是一堆平铺的自由字段（`allow_boards: "all"` 字符串、`forbidden: ["ST"]`
自由标签、四档 mandate 平铺数字），与账户规则（`AccountRules`）**不同构**，导致
「预分配的比赛账户」和「用户自己配的账户」两套写法、两套校验。

本模块把赛制参数收敛成 `account_rules` 块，字段完全复用
`app.trading.domain.account_rules.AccountRules`：

```json
{
  "account_rules": {
    "mandate": {"max_position_pct": "0.2", "max_gross_pct": "1.0",
                "max_daily_loss_pct": "0.05", "max_trades_per_day": "5"},
    "allowed_boards": ["main", "gem", "star", "bse"],
    "allowed_playbooks": [],
    "forbidden": ["ST", "次新"]
  },
  "bust_threshold": -0.9, ...
}
```

**映射与校验只有一份**：板块归一、mandate 区间、禁买/打法名单全部走
`build_account_rules`（账户规则的唯一构造口），competition 不再写第二份校验。

为什么保留旧平铺键：库里已有 `contest.params` 行、`identity` 的规则摘要
（`agent_environment._rules_summary_text`）、通知消费者都按平铺键读。所以
`normalize_contest_params` 在实体构造 / 写入时做两件事——升级旧结构、把平铺键
重算成 `account_rules` 的**只读镜像**。`account_rules` 是唯一事实来源，镜像不参与判断。

口径收紧：`max_gross_pct` 的上限从 1.5 收到 1.0，与 `MandateLimits`（账户规则 /
建仓接口 / agent mandate）一致——账户规则允许的，赛制不能更松。
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from app.shared.kernel.trading_rules import MARKET_LABELS, Board
from app.trading.domain.account_rules import (
    ALL_BOARDS,
    MANDATE_FIELDS,
    AccountRules,
    build_account_rules,
    update_account_rules,
)

#: 新结构键：与账户规则完全同构。
ACCOUNT_RULES_KEY = "account_rules"

#: 与账户规则同义的旧平铺键：读旧行时映射进 `account_rules`，写新行时由它反向生成。
RULE_FLAT_KEYS: tuple[str, ...] = (*MANDATE_FIELDS, "allow_boards", "forbidden")

#: 赛制参数的范围校验（管理员可改，但不能改成越界值）。
#: 四档与 `MandateLimits` 同一口径（比例 (0, 1]），超出会被 `build_account_rules` 拒绝。
PARAM_LIMITS: dict[str, tuple[float, float]] = {
    "max_position_pct": (0.0, 1.0),
    "max_gross_pct": (0.0, 1.0),
    "max_daily_loss_pct": (0.0, 0.5),
    "max_trades_per_day": (0, 100),
    "bust_threshold": (-1.0, 0.0),
    # 赛事事件源阈值（item 377）：名次变化跨几名唤醒 / 对手当日成交额占其净值多大算大额调仓
    "rank_move_threshold": (1, 100),
    "rival_trade_ratio_threshold": (0.0, 1.0),
}

#: 默认交易约束与预算参数（contest-config §2.3–§2.7）。
DEFAULT_PARAMS: dict = {
    "allow_boards": "all",
    "forbidden": ["ST", "次新"],
    "max_position_pct": 0.20,
    "max_gross_pct": 1.0,
    "max_daily_loss_pct": 0.05,
    "max_trades_per_day": 5,
    "bust_threshold": -0.90,
    "bust_exit": True,
    "allow_transfer": False,
    "token_per_wake": 30000,
    "token_per_day": 150000,
    "freeze_memory": True,
    "merge_after": True,
    # 赛事事件源（item 377）
    "rank_move_threshold": 3,
    "rival_trade_ratio_threshold": 0.20,
}


def _default_mandate() -> dict[str, Any]:
    """赛制四档的缺省值（注意日亏默认 5%，比账户规则默认 3% 宽，不能拿 `MandateLimits()` 顶）。"""
    return {name: DEFAULT_PARAMS[name] for name in MANDATE_FIELDS}


def contest_account_rules(params: Mapping[str, Any] | None) -> AccountRules:
    """`contest.params` → `AccountRules`（读旧平铺 / 读新结构都走这一条）。

    优先级：`account_rules` 块 > 旧平铺键 > 赛制缺省（`DEFAULT_PARAMS`）。
    旧 `allow_boards` 是空数组视为「没配」→ 走 fail-closed 的 `{main}`；
    新结构里的空数组是显式「一个板块都不许买」，由 `build_account_rules` 原样保留。
    """
    data = dict(params or {})
    block = data.get(ACCOUNT_RULES_KEY)
    block = dict(block) if isinstance(block, Mapping) else {}

    explicit: dict[str, Any] = {}
    for name in MANDATE_FIELDS:
        if data.get(name) is not None:
            explicit[name] = data[name]
    legacy_boards = data.get("allow_boards")
    if legacy_boards is not None:
        # 空数组在旧结构里等于「没填」；归一成 None 交给 fail-closed
        explicit["allowed_boards"] = None if legacy_boards in ([], ()) else legacy_boards
    if data.get("forbidden") is not None:
        explicit["forbidden"] = data["forbidden"]

    for key in ("allowed_boards", "allowed_playbooks", "forbidden"):
        if key in block:
            explicit[key] = block[key]
    # 四档也接受直接写在块顶层（`build_account_rules` 本来就这么收），
    # 再让 `mandate` 子对象覆盖——两种写法都能解析，不因前端多一层少一层而炸。
    for name in MANDATE_FIELDS:
        if block.get(name) is not None:
            explicit[name] = block[name]
    block_mandate = block.get("mandate")
    if isinstance(block_mandate, Mapping):
        for name in MANDATE_FIELDS:
            if block_mandate.get(name) is not None:
                explicit[name] = block_mandate[name]

    # 非法板块 / 越界 mandate 在这里抛 InvalidArgument（422），不静默补全。
    return build_account_rules(
        explicit=explicit, template={"mandate": _default_mandate()}
    )


def normalize_contest_params(params: Mapping[str, Any] | None) -> dict:
    """把任意来源的 params 归一成「新结构 + 平铺镜像」的完整字典。

    幂等：对已归一的 params 再跑一次结果不变（写库前/读库后都可以放心调用）。
    非规则参数（`bust_threshold` / `allow_transfer` / token 预算…）原样保留。
    """
    data = dict(params or {})
    rules = contest_account_rules(data)

    merged: dict[str, Any] = {
        key: value
        for key, value in DEFAULT_PARAMS.items()
        if key not in RULE_FLAT_KEYS and key != ACCOUNT_RULES_KEY
    }
    merged.update(
        {
            key: value
            for key, value in data.items()
            if key not in RULE_FLAT_KEYS and key != ACCOUNT_RULES_KEY
        }
    )

    merged[ACCOUNT_RULES_KEY] = rules.to_payload()
    mandate = rules.mandate
    merged.update(
        {
            "max_position_pct": float(mandate.max_position_pct),
            "max_gross_pct": float(mandate.max_gross_pct),
            "max_daily_loss_pct": float(mandate.max_daily_loss_pct),
            "max_trades_per_day": int(mandate.max_trades_per_day),
            "allow_boards": (
                "all"
                if rules.allowed_boards == ALL_BOARDS
                else rules.board_values()
            ),
            "forbidden": list(rules.forbidden),
        }
    )
    return merged


def board_options() -> list[dict[str, str]]:
    """板块枚举（管理端表单的标签来源）：`[{value, label}]`，按 `Board` 声明顺序。"""
    return [{"value": board.value, "label": MARKET_LABELS[board]} for board in Board]


def apply_contest_params(
    current: Mapping[str, Any] | None, patch: Mapping[str, Any] | None
) -> dict:
    """PATCH 语义：只改传了的字段，账户规则交给 `update_account_rules`（`None` = 不动）。

    为什么不能 `merged.update(patch)` 了事：归一后的 params 里 `account_rules` 块优先于
    平铺键，管理员按旧平铺键 PATCH 一个四档值会被旧块盖回去（静默无效）。所以先在
    `AccountRules` 上做局部更新，再让 `normalize_contest_params` 重算镜像。

    旧平铺键仍可传：`allow_boards` 空数组按「没配」回到 fail-closed 的 `{main}`。
    返回**未归一**的 params（镜像与默认值由归一化补）。
    """
    base = dict(current or {})
    patch = dict(patch or {})
    block = patch.get(ACCOUNT_RULES_KEY)
    block = dict(block) if isinstance(block, Mapping) else {}

    rules = contest_account_rules(base)
    touches_rules = ACCOUNT_RULES_KEY in patch or any(
        key in patch for key in RULE_FLAT_KEYS
    )
    if touches_rules:
        mandate: dict[str, Any] = {
            name: patch[name] for name in MANDATE_FIELDS if patch.get(name) is not None
        }
        block_mandate = block.get("mandate")
        if isinstance(block_mandate, Mapping):
            mandate.update(
                {
                    name: block_mandate[name]
                    for name in MANDATE_FIELDS
                    if block_mandate.get(name) is not None
                }
            )
        boards: Any = None
        if "allowed_boards" in block:
            boards = block["allowed_boards"]
        elif "allow_boards" in patch:
            boards = patch["allow_boards"]
            if boards in ([], ()):
                boards = [Board.MAIN.value]
        rules = update_account_rules(
            rules,
            mandate=mandate or None,
            allowed_boards=boards,
            allowed_playbooks=(
                block.get("allowed_playbooks")
                if "allowed_playbooks" in block
                else None
            ),
            forbidden=(
                block.get("forbidden")
                if "forbidden" in block
                else patch.get("forbidden")
            ),
        )

    merged = {
        key: value
        for key, value in base.items()
        if key not in (*RULE_FLAT_KEYS, ACCOUNT_RULES_KEY)
    }
    merged.update(
        {
            key: value
            for key, value in patch.items()
            if key not in (*RULE_FLAT_KEYS, ACCOUNT_RULES_KEY)
        }
    )
    merged[ACCOUNT_RULES_KEY] = rules.to_payload()
    return merged
