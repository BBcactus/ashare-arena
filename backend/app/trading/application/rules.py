"""Agent 交易规则的用例编排（片 B）。

边界：

- **参数校验全在 `domain/trade_rule.py`**（本模块只把异常透出去），避免同一条规则在两个
  地方有两套合法值；
- **归属**：所有读写都以调用方传入的 `agent_id` 为准，`remove_rule` / 后续 `set_enabled`
  对「不存在」与「不属于你」都回同一个 404，不泄露别的 agent 有没有这条规则；
- **检查**是纯读：不写审计、不改账户、不碰撮合。规则命中的拒单由 `place_order` 统一
  落拒绝审计（与 mandate / 熔断同一条 except 路径）。
"""
from __future__ import annotations

from collections.abc import Sequence
from datetime import date, time
from decimal import Decimal
from typing import Any
from uuid import UUID

from app.shared.kernel.errors import Conflict, InvalidArgument, NotFound
from app.shared.kernel.time import combine_cn
from app.shared.kernel.trading_rules import Side
from app.trading.domain.models import Position
from app.trading.domain.ports import TradingRepository
from app.trading.domain.trade_rule import (
    CODE_UNKNOWN_TYPE,
    MAX_RULES_PER_AGENT,
    RuleContext,
    RuleType,
    RuleViolation,
    TradeRule,
    evaluate_rules,
    parse_rule_params,
    rule_catalog,
)

CODE_DUPLICATE = "rule.duplicate"
CODE_LIMIT = "rule.limit"
CODE_NOT_FOUND = "rule.not_found"
CODE_BAD_SOURCE = "rule.bad_source"

SOURCES: frozenset[str] = frozenset({"agent", "owner"})


def parse_rule_type(rule_type: RuleType | str) -> RuleType:
    try:
        return RuleType(str(rule_type))
    except ValueError:
        allowed = "、".join(t.value for t in RuleType)
        raise InvalidArgument(
            f"未知规则类型 {rule_type!r}（可选：{allowed}）", code=CODE_UNKNOWN_TYPE
        ) from None


async def add_rule(
    repo: TradingRepository,
    *,
    agent_id: UUID,
    rule_type: RuleType | str,
    params: dict | None = None,
    note: str = "",
    source: str = "agent",
) -> TradeRule:
    """新增一条规则。同 agent 同类型只能有一条（要改参数先 `rule_remove` 再 add）。"""
    if source not in SOURCES:
        raise InvalidArgument(
            f"source 只能是 {'/'.join(sorted(SOURCES))}，收到 {source!r}", code=CODE_BAD_SOURCE
        )
    kind = parse_rule_type(rule_type)
    canonical = parse_rule_params(kind, params)
    existing = await repo.get_rule_by_agent_type(agent_id, kind)
    if existing is not None:
        raise Conflict(
            f"已有同类型规则（id={existing.id}，{kind.value}）；要改参数先 rule_remove 再重新 rule_add",
            code=CODE_DUPLICATE,
            detail={"existing_rule_id": existing.id, "rule_type": kind.value},
        )
    current = await repo.list_rules_by_agent(agent_id, enabled_only=False)
    if len(current) >= MAX_RULES_PER_AGENT:
        raise InvalidArgument(
            f"规则最多 {MAX_RULES_PER_AGENT} 条（当前 {len(current)} 条）；先 rule_remove 不再需要的",
            code=CODE_LIMIT,
            detail={"limit": MAX_RULES_PER_AGENT, "current": len(current)},
        )
    rule = TradeRule(
        agent_id=agent_id,
        rule_type=kind,
        params=canonical,
        enabled=True,
        source=source,
        note=note.strip(),
    )
    return await repo.add_rule(rule)


async def list_rules(repo: TradingRepository, *, agent_id: UUID) -> list[TradeRule]:
    return await repo.list_rules_by_agent(agent_id, enabled_only=False)


def rules_payload(rules: Sequence[TradeRule]) -> dict[str, Any]:
    """规则清单的对外形状。

    agent 自己的 `GET /rules`、owner 的 `/my/agents/{id}/rules`、admin 的
    `/admin/agents/{id}/rules` 共用这一份：三处字段必须一致，否则同一条规则在
    三个界面上看起来不一样。`supported_types` 一并返回，读的人不用再翻工具文档。
    """
    items = [rule.to_payload() for rule in rules]
    return {
        "rules": items,
        "count": len(items),
        "enabled_count": sum(1 for rule in rules if rule.enabled),
        "supported_types": rule_catalog(),
    }


async def remove_rule(repo: TradingRepository, *, agent_id: UUID, rule_id: int) -> TradeRule:
    rule = await repo.get_rule(rule_id)
    if rule is None or rule.agent_id != agent_id:
        raise NotFound(f"规则 {rule_id} 不存在", code=CODE_NOT_FOUND)
    await repo.delete_rule(rule_id)
    return rule


async def set_rule_enabled(
    repo: TradingRepository, *, rule_id: int, enabled: bool, agent_id: UUID | None = None
) -> TradeRule:
    """启停规则（owner 管理端后续接口用；`agent_id` 传了就同时校验归属）。"""
    rule = await repo.get_rule(rule_id)
    if rule is None or (agent_id is not None and rule.agent_id != agent_id):
        raise NotFound(f"规则 {rule_id} 不存在", code=CODE_NOT_FOUND)
    updated = TradeRule(
        id=rule.id,
        agent_id=rule.agent_id,
        rule_type=rule.rule_type,
        params=rule.params,
        enabled=enabled,
        source=rule.source,
        note=rule.note,
        created_at=rule.created_at,
    )
    await repo.save_rule(updated)
    return updated


async def check_agent_rules(
    repo: TradingRepository,
    *,
    agent_id: UUID | None,
    side: Side,
    code: str,
    price: Decimal,
    qty: int,
    market_price: Decimal,
    limit_up: Decimal | None,
    position: Position | None,
    equity: Decimal,
    today: date,
) -> RuleViolation | None:
    """下单前的规则闸门：无规则 / 非 BUY / 脚本路径（无 agent）一律放行。

    `orders_today` 只在存在启用的日频规则时才查库，避免每笔买单都多一次 count；
    日频按 **agent** 计（跨账户），否则多账户会绕开自设上限。
    """
    if side is not Side.BUY or agent_id is None:
        return None
    rules = await repo.list_rules_by_agent(agent_id, enabled_only=True)
    if not rules:
        return None
    orders_today = 0
    if any(rule.rule_type is RuleType.MAX_ORDERS_PER_DAY for rule in rules):
        orders_today = await repo.count_agent_orders_since(
            agent_id, combine_cn(today, time.min)
        )
    context = RuleContext(
        side=side,
        code=code,
        price=price,
        qty=qty,
        market_price=market_price,
        limit_up=limit_up,
        position_qty=position.qty_total if position is not None else 0,
        position_cost=position.cost_price if position is not None else Decimal(0),
        position_value=position.market_value if position is not None else Decimal(0),
        equity=equity,
        orders_today=orders_today,
    )
    return evaluate_rules(rules, context)
