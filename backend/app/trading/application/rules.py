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

from collections.abc import Mapping, Sequence
from datetime import date, datetime, time
from decimal import Decimal
from typing import Any
from uuid import UUID

from app.analysis.application.limit_up_history_query import (
    EvaluateLimitUpHistory,
    LimitUpHistoryPort,
    LimitUpHistoryRequest,
)
from app.analysis.application.screen_query import LimitUpConstraint
from app.shared.kernel.errors import Conflict, Forbidden, InvalidArgument, NotFound
from app.shared.kernel.time import combine_cn, now_cn
from app.shared.kernel.trading_rules import Side
from app.trading.domain.models import Position
from app.trading.domain.ports import TradingRepository
from app.trading.domain.trade_rule import (
    CODE_UNKNOWN_TYPE,
    LIMIT_UP_WITHIN_DEFAULT_DAYS,
    MAX_RULES_PER_AGENT,
    RuleContext,
    RuleType,
    RuleViolation,
    TradeRule,
    evaluate_rules,
    parse_rule_params,
    rule_catalog,
    rule_side,
)

CODE_DUPLICATE = "rule.duplicate"
CODE_LIMIT = "rule.limit"
CODE_NOT_FOUND = "rule.not_found"
CODE_BAD_SOURCE = "rule.bad_source"
CODE_BAD_ACCOUNT_SCOPE = "rule.bad_account_scope"
CODE_SOURCE_READONLY = "rule.source_readonly"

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
    await ensure_rule_accounts_bound(repo, agent_id=agent_id, kind=kind, params=canonical)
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


async def ensure_rule_accounts_bound(
    repo: TradingRepository,
    *,
    agent_id: UUID,
    kind: RuleType,
    params: dict[str, Any],
) -> None:
    """规则 `account_ids` 非空时，每个账户必须是该 agent 当前有效绑定的账户。

    防止把硬约束挂到别人的账户上（跨 owner/agent 隔离）；也不允许空数组退化成
    「全部账户」的隐式全局规则——必须由有权限的一方明确挑账户。
    """
    account_ids = [str(item) for item in params.get("account_ids") or ()]
    if kind is not RuleType.REQUIRE_LIMIT_UP_WITHIN:
        return
    if not account_ids:
        raise InvalidArgument(
            "account_ids 不能为空：近N日收盘涨停必要条件必须明确作用到已绑定账户",
            code=CODE_BAD_ACCOUNT_SCOPE,
        )
    bindings = await repo.list_bindings_by_agent(agent_id, active_only=True)
    bound = {str(binding.account_id) for binding in bindings}
    unknown = [item for item in account_ids if item not in bound]
    if unknown:
        raise InvalidArgument(
            f"account_ids 含未绑定到该 agent 的账户：{unknown}；只能限定在自己当前绑定的账户",
            code=CODE_BAD_ACCOUNT_SCOPE,
            detail={"account_ids": unknown},
        )


async def remove_rule(
    repo: TradingRepository,
    *,
    agent_id: UUID,
    rule_id: int,
    require_source: str | None = None,
) -> TradeRule:
    rule = await repo.get_rule(rule_id)
    if rule is None or rule.agent_id != agent_id:
        raise NotFound(f"规则 {rule_id} 不存在", code=CODE_NOT_FOUND)
    if require_source is not None and rule.source != require_source:
        raise Forbidden(
            f"规则 {rule_id} 由 {rule.source} 设定，只能由设定方修改或撤销",
            code=CODE_SOURCE_READONLY,
        )
    await repo.delete_rule(rule_id)
    return rule


async def update_rule(
    repo: TradingRepository,
    *,
    agent_id: UUID,
    rule_id: int,
    params: dict[str, Any] | None = None,
    enabled: bool | None = None,
    note: str | None = None,
    require_source: str | None = None,
) -> TradeRule:
    """修改参数 / 启停 / 备注；`require_source` 限定只有设定方（如 owner）能改。"""
    rule = await repo.get_rule(rule_id)
    if rule is None or rule.agent_id != agent_id:
        raise NotFound(f"规则 {rule_id} 不存在", code=CODE_NOT_FOUND)
    if require_source is not None and rule.source != require_source:
        raise Forbidden(
            f"规则 {rule_id} 由 {rule.source} 设定，只能由设定方修改或撤销",
            code=CODE_SOURCE_READONLY,
        )
    canonical = parse_rule_params(rule.rule_type, params) if params is not None else rule.params
    await ensure_rule_accounts_bound(
        repo, agent_id=agent_id, kind=rule.rule_type, params=canonical
    )
    updated = TradeRule(
        id=rule.id,
        agent_id=rule.agent_id,
        rule_type=rule.rule_type,
        params=canonical,
        enabled=rule.enabled if enabled is None else enabled,
        source=rule.source,
        note=rule.note if note is None else note.strip(),
        created_at=rule.created_at,
    )
    await repo.save_rule(updated)
    return updated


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
    today: date,
    equity: Decimal = Decimal(0),
    account_id: UUID | None = None,
    limit_up_history: LimitUpHistoryPort | None = None,
    now: datetime | None = None,
) -> RuleViolation | None:
    """下单前的规则闸门：无规则 / 脚本路径（无 agent）/ 该方向无适用规则一律放行。

    方向隔离按 `RULE_SIDES`：BUY 路径检查除 `min_sell_amount` 外的 8 类规则；SELL 路径
    只检查 `min_sell_amount`（既有的 6 类与新增买入类规则绝不拦卖出）。

    `orders_today` 只在存在启用的日频规则时才查库，避免每笔买单都多一次 count；
    日频按 **agent** 计（跨账户），否则多账户会绕开自设上限。

    `require_limit_up_within` 需要历史涨停事实：只有存在**作用到本账户**的该类型规则时，
    才用 analysis 的公开评估器核实单票窗口（同一 as_of / 窗口 / 口径与选股字段一致）。
    端口缺失时按 `unknown` 交给规则拒买（待核实不默认放行），而不是静默放行。

    SELL 路径只跑 `min_sell_amount`：不需要 `equity`（调用方可不传）、不查日频笔数、
    不查涨停历史；`position` 仅作只读上下文。`now` 缺省按 `now_cn()` 注入
    `RuleContext.now`，`buy_time_window` 与 `_limit_up_within_facts` 共用同一时刻。
    """
    if agent_id is None:
        return None
    rules = await repo.list_rules_by_agent(agent_id, enabled_only=True)
    applicable = [
        rule for rule in rules if rule.enabled and rule_side(rule.rule_type) is side
    ]
    if not applicable:
        return None
    orders_today = 0
    if side is Side.BUY and any(
        rule.rule_type is RuleType.MAX_ORDERS_PER_DAY for rule in applicable
    ):
        orders_today = await repo.count_agent_orders_since(
            agent_id, combine_cn(today, time.min)
        )
    limit_up_within: dict[str, Any] | None = None
    limit_rule = next(
        (
            rule
            for rule in applicable
            if rule.rule_type is RuleType.REQUIRE_LIMIT_UP_WITHIN
            and _rule_applies_to_account(rule, account_id)
        ),
        None,
    )
    if limit_rule is not None:
        limit_up_within = await _limit_up_within_facts(
            limit_rule, code=code, as_of=today, port=limit_up_history, now=now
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
        account_id=account_id,
        limit_up_within=limit_up_within,
        now=now if now is not None else now_cn(),
    )
    return evaluate_rules(applicable, context)


def _rule_applies_to_account(rule: TradeRule, account_id: UUID | None) -> bool:
    """规则是否作用到该账户。`require_limit_up_within` 必须显式列账户，空范围不作用任何人。"""
    scope = {str(item) for item in rule.params.get("account_ids") or ()}
    if rule.rule_type is RuleType.REQUIRE_LIMIT_UP_WITHIN:
        return bool(scope) and account_id is not None and str(account_id) in scope
    return not scope or (account_id is not None and str(account_id) in scope)


async def require_limit_up_rules_for_account(
    repo: TradingRepository, *, agent_id: UUID, account_id: UUID
) -> list[TradeRule]:
    """筛选/复核共用的只读查询：该 agent 当前启用且作用到该账户的近 N 日涨停必要条件。

    只返回显式启用的规则；被删除、关闭、解绑或不属于该账户的规则都不会出现在结果里。
    """
    rules = await repo.list_rules_by_agent(agent_id, enabled_only=True)
    return [
        rule
        for rule in rules
        if rule.enabled
        and rule.rule_type is RuleType.REQUIRE_LIMIT_UP_WITHIN
        and _rule_applies_to_account(rule, account_id)
    ]


async def require_bound_account(
    repo: TradingRepository, *, agent_id: UUID, account_id: UUID
) -> None:
    """账户必须是该 agent 当前有效绑定的账户；否则 404（不泄露别的账户是否存在）。"""
    bindings = await repo.list_bindings_by_agent(agent_id, active_only=True)
    if not any(binding.account_id == account_id for binding in bindings):
        raise NotFound("该账户未绑定到当前 agent", code="binding.not_found")


async def screen_constraints_for_account(
    repo: TradingRepository, *, agent_id: UUID, account_id: UUID
) -> list[LimitUpConstraint]:
    """选股/解释共用的账户约束：只取当前启用、作用到该绑定账户的已确认规则。

    解绑、关闭、删除规则或撤回纪律后，下一次查询自动不再出现；不读记忆文件或缓存。
    """
    await require_bound_account(repo, agent_id=agent_id, account_id=account_id)
    rules = await require_limit_up_rules_for_account(
        repo, agent_id=agent_id, account_id=account_id
    )
    return [
        LimitUpConstraint(
            rule_id=rule.id,
            days=int(rule.params.get("days", LIMIT_UP_WITHIN_DEFAULT_DAYS)),
            min_times=int(rule.params.get("min_times", 1)),
            account_id=str(account_id),
            agent_id=str(agent_id),
            source=rule.source,
            note=rule.note,
        )
        for rule in rules
    ]


async def _limit_up_within_facts(
    rule: TradeRule,
    *,
    code: str,
    as_of: date,
    port: LimitUpHistoryPort | None,
    now: datetime | None,
) -> dict[str, Any]:
    """用与选股字段同一评估器核实单票窗口；查不到也回带证据的 `unknown`，不抛。"""
    days = int(rule.params.get("days", LIMIT_UP_WITHIN_DEFAULT_DAYS))
    min_times = int(rule.params.get("min_times", 1))
    if port is None:
        return {
            "status": "unknown",
            "as_of": as_of.isoformat(),
            "window_start": None,
            "window_end": None,
            "hit_dates": [],
            "gap": "rule.check_unavailable",
            "reason": "本进程未装配历史涨停事实端口，无法核实窗口",
        }
    try:
        clock = now_cn if now is None else (lambda: now)
        result = await EvaluateLimitUpHistory(port, now=clock).execute(
            LimitUpHistoryRequest(
                codes=(code,),
                as_of=as_of,
                window_days=days,
                min_times=min_times,
            )
        )
    except Exception as exc:  # noqa: BLE001 - 读库失败必须变成可解释的拒买，不是 500
        return {
            "status": "unknown",
            "as_of": as_of.isoformat(),
            "window_start": None,
            "window_end": None,
            "hit_dates": [],
            "gap": "rule.check_failed",
            "reason": f"核实历史涨停时读取失败：{exc}",
        }
    fact = result.fact or {}
    items = fact.get("items") or []
    item = next((row for row in items if str(row.get("code")) == code), None)
    if item is None:
        return {
            "status": "unknown",
            "as_of": as_of.isoformat(),
            "window_start": (fact.get("window") or {}).get("start"),
            "window_end": (fact.get("window") or {}).get("end"),
            "hit_dates": [],
            "gap": "rule.check_no_fact",
            "reason": result.gap or "评估器没有返回该标的的窗口事实",
        }
    window = item.get("window") if isinstance(item.get("window"), Mapping) else {}
    return {
        "status": item.get("status") or "unknown",
        "as_of": item.get("as_of") or fact.get("as_of"),
        "window_start": window.get("start") or item.get("window_start"),
        "window_end": window.get("end") or item.get("window_end"),
        "hit_dates": list(item.get("hit_dates") or ()),
        "unknown_days": item.get("unknown_days"),
        "suspended_days": item.get("suspended_days"),
        "insufficient_history": item.get("insufficient_history"),
        "reason": item.get("reason"),
        "gap": item.get("gap") or result.gap,
    }
