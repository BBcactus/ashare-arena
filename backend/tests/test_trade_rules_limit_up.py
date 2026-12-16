"""买入前复核规则 `no_buy_if_limit_up_within`：与选股条件共用同一 60 日评估口径。

钉住：
1. 只有显式配置且启用的规则才拦；未配置时下单行为完全不变；
2. 命中 / 资料不足都拒买，完整无命中放行；账户范围只作用指定绑定账户；
3. 直买、加仓、改单都经过，卖出永远放行（A8）；
4. 盘中不得把当日封板算进窗口（A10），窗口只到最新已结束交易日；
5. owner 只能改/撤自己设的规则，agent 自设规则只读；跨账户/跨 agent 隔离。
"""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

import pytest

from app.analysis.application.limit_up_history_query import (
    LimitUpHistoryFacts,
    completed_trading_days_before,
)
from app.analysis.domain.limit_up_history import DayFact
from app.shared.kernel.errors import Forbidden, InvalidArgument
from app.shared.kernel.time import CN_TZ
from app.shared.kernel.trading_rules import Side
from app.trading.application import rules as rules_uc
from app.trading.application.orders import (
    PlaceOrderCommand,
    place_order,
    replace_order,
)
from app.trading.domain.models import Position
from app.trading.domain.trade_rule import (
    RuleContext,
    RuleType,
    TradeRule,
    evaluate_rule,
    parse_rule_params,
)
from tests.identity_fixtures import agent_uuid
from tests.test_trading_order_flow import FakeMarket, FakeRepo, _bind, _settings, _setup

AGENT_ID = agent_uuid(2)
OTHER_AGENT_ID = agent_uuid(3)
TRADE_DAY = date(2026, 11, 19)  # 周四，盘中 10:00
NOW = datetime(2026, 11, 19, 10, 0, tzinfo=CN_TZ)
WINDOW = completed_trading_days_before(TRADE_DAY, 60, now=NOW)  # 截至 11-18
LISTED_OLD = date(2020, 1, 2)


class FakeHistoryPort:
    def __init__(
        self,
        *,
        sealed: set[date] | None = None,
        missing: set[date] | None = None,
        listed: date | None = LISTED_OLD,
    ) -> None:
        self.sealed = sealed or set()
        self.missing = missing or set()
        self.listed = listed
        self.calls: list[tuple[tuple[str, ...], tuple[date, ...]]] = []

    async def load(self, codes, dates) -> LimitUpHistoryFacts:
        code_list = tuple(codes)
        date_list = tuple(dates)
        self.calls.append((code_list, date_list))
        facts = {
            code: {
                day: (
                    DayFact(day, missing=True, gap="测试缺日")
                    if day in self.missing
                    else DayFact(day, has_bar=True, sealed=day in self.sealed)
                )
                for day in date_list
            }
            for code in code_list
        }
        return LimitUpHistoryFacts(
            facts=facts, listed_dates={code: self.listed for code in code_list}
        )


def _rule(params: dict | None = None, *, rule_id: int = 1, enabled: bool = True) -> TradeRule:
    return TradeRule(
        id=rule_id,
        agent_id=AGENT_ID,
        rule_type=RuleType.NO_BUY_IF_LIMIT_UP_WITHIN,
        params=parse_rule_params(RuleType.NO_BUY_IF_LIMIT_UP_WITHIN, params or {}),
        enabled=enabled,
        source="owner",
    )


def _ctx(**overrides) -> RuleContext:
    base = {
        "side": Side.BUY,
        "code": "600000",
        "price": Decimal("10.00"),
        "qty": 100,
        "market_price": Decimal("10.00"),
        "limit_up": Decimal("11.00"),
        "equity": Decimal(100000),
    }
    base.update(overrides)
    return RuleContext(**base)


def _buy(agent_id=AGENT_ID, qty: int = 100, code: str = "600000") -> PlaceOrderCommand:
    return PlaceOrderCommand(
        code=code,
        side="buy",
        price=Decimal("10.00"),
        qty=qty,
        agent_id=agent_id,
        reason="limit up rule test",
    )


def _setup_agent() -> tuple[FakeRepo, FakeMarket]:
    repo, market = _setup()
    _bind(repo, AGENT_ID)
    return repo, market


# ---------------------------------------------------------------- 参数与领域判定


def test_params_defaults_and_bounds() -> None:
    assert parse_rule_params(RuleType.NO_BUY_IF_LIMIT_UP_WITHIN, {}) == {
        "days": 60,
        "min_times": 1,
        "account_ids": [],
    }
    assert parse_rule_params(
        RuleType.NO_BUY_IF_LIMIT_UP_WITHIN, {"days": 20, "min_times": 2}
    ) == {"days": 20, "min_times": 2, "account_ids": []}
    for bad in (
        {"days": 0},
        {"days": 251},
        {"days": "60"},
        {"days": True},
        {"min_times": 0},
        {"min_times": 21},
        {"account_ids": "x"},
        {"account_ids": ["not-a-uuid"]},
        {"mode": "touch"},  # 不为示例扩多余选项
        {"x": 1},
    ):
        with pytest.raises(InvalidArgument) as excinfo:
            parse_rule_params(RuleType.NO_BUY_IF_LIMIT_UP_WITHIN, bad)
        assert excinfo.value.code == "rule.invalid_params"


def test_domain_hit_complete_no_hit_unknown() -> None:
    rule = _rule()
    hit = _ctx(
        limit_up_within={
            "status": "hit",
            "window_start": "2026-08-20",
            "window_end": "2026-11-18",
            "hit_dates": ["2026-11-18"],
        }
    )
    violation = evaluate_rule(rule, hit)
    assert violation is not None
    assert violation.code == "rule.no_buy_if_limit_up_within"
    assert violation.detail["status"] == "hit"
    assert violation.detail["hit_dates"] == ["2026-11-18"]
    assert "不买" in violation.message

    assert evaluate_rule(rule, _ctx(limit_up_within={"status": "complete_no_hit"})) is None

    unknown = evaluate_rule(
        rule,
        _ctx(limit_up_within={"status": "unknown", "gap": "窗口内有 1 天缺数据"}),
    )
    assert unknown is not None
    assert unknown.code == "rule.no_buy_if_limit_up_within"
    assert unknown.detail["status"] == "unknown"
    assert unknown.detail["gap"] == "窗口内有 1 天缺数据"
    # 评估器未装配（limit_up_within 缺失）同样视为资料不足，不默认放行
    assert evaluate_rule(rule, _ctx()) is not None


def test_domain_account_scope_and_sell_and_disabled() -> None:
    account_a = agent_uuid(11)
    account_b = agent_uuid(12)
    rule = _rule({"account_ids": [str(account_a)]})
    hit = {"status": "hit", "hit_dates": ["2026-11-18"], "window_start": "x", "window_end": "y"}
    assert evaluate_rule(rule, _ctx(account_id=account_a, limit_up_within=hit)) is not None
    # 规则只限定在 account_a：account_b 与未绑定账户上下文都放行
    assert evaluate_rule(rule, _ctx(account_id=account_b, limit_up_within=hit)) is None
    assert evaluate_rule(rule, _ctx(account_id=None, limit_up_within=hit)) is None
    # 卖出永远放行，停用规则不拦
    assert evaluate_rule(rule, _ctx(side=Side.SELL, account_id=account_a, limit_up_within=hit)) is None
    disabled = _rule({"account_ids": [str(account_a)]}, enabled=False)
    assert evaluate_rule(disabled, _ctx(account_id=account_a, limit_up_within=hit)) is None


# ---------------------------------------------------------------- 下单入口


@pytest.mark.asyncio
async def test_direct_buy_blocked_by_t60_seal_and_checked_once() -> None:
    repo, market = _setup_agent()
    await rules_uc.add_rule(
        repo,
        agent_id=AGENT_ID,
        rule_type="no_buy_if_limit_up_within",
        params={"days": 60},
        source="owner",
    )
    port = FakeHistoryPort(sealed={WINDOW[0]})  # 第 60 日（窗口最左端）收盘封板
    with pytest.raises(Forbidden) as excinfo:
        await place_order(
            repo, market, _settings(), _buy(), now=NOW, limit_up_history=port
        )
    assert excinfo.value.code == "rule.no_buy_if_limit_up_within"
    assert excinfo.value.detail["status"] == "hit"
    assert excinfo.value.detail["hit_dates"] == [WINDOW[0].isoformat()]
    assert repo.orders == {}
    assert len(port.calls) == 1
    assert port.calls[0][1] == WINDOW


@pytest.mark.asyncio
async def test_complete_no_hit_allows_buy_without_rule_behavior_change() -> None:
    repo, market = _setup_agent()
    port = FakeHistoryPort()
    # 未配置规则：完全不查历史事实，行为与原来一致
    result = await place_order(repo, market, _settings(), _buy(), now=NOW, limit_up_history=port)
    assert result.fact["status"] == "submitted"
    assert port.calls == []

    # 配置规则且窗口完整无命中 → 放行
    await rules_uc.add_rule(
        repo,
        agent_id=AGENT_ID,
        rule_type="no_buy_if_limit_up_within",
        params={},
        source="owner",
    )
    result = await place_order(repo, market, _settings(), _buy(qty=200), now=NOW, limit_up_history=port)
    assert result.fact["status"] == "submitted"
    assert len(port.calls) == 1


@pytest.mark.asyncio
async def test_unknown_blocks_buy_with_reason() -> None:
    repo, market = _setup_agent()
    await rules_uc.add_rule(
        repo,
        agent_id=AGENT_ID,
        rule_type="no_buy_if_limit_up_within",
        params={},
        source="owner",
    )
    # 缺一天数据 → unknown，必须拒买而不是当无命中
    missing_port = FakeHistoryPort(missing={WINDOW[12]})
    with pytest.raises(Forbidden) as excinfo:
        await place_order(
            repo, market, _settings(), _buy(), now=NOW, limit_up_history=missing_port
        )
    assert excinfo.value.code == "rule.no_buy_if_limit_up_within"
    assert excinfo.value.detail["status"] == "unknown"
    assert excinfo.value.detail["gap"]

    # 上市不足 60 日 → 即使没有涨停也资料不足
    new_port = FakeHistoryPort(listed=WINDOW[-3])
    with pytest.raises(Forbidden) as excinfo:
        await place_order(repo, market, _settings(), _buy(), now=NOW, limit_up_history=new_port)
    assert excinfo.value.code == "rule.no_buy_if_limit_up_within"
    assert excinfo.value.detail["status"] == "unknown"

    # 评估端口未装配：资料不足不放行
    with pytest.raises(Forbidden) as excinfo:
        await place_order(repo, market, _settings(), _buy(), now=NOW)
    assert excinfo.value.detail["status"] == "unknown"


@pytest.mark.asyncio
async def test_intraday_today_seal_not_used_and_recompute_next_day() -> None:
    repo, market = _setup_agent()
    await rules_uc.add_rule(
        repo,
        agent_id=AGENT_ID,
        rule_type="no_buy_if_limit_up_within",
        params={},
        source="owner",
    )
    port = FakeHistoryPort(sealed={TRADE_DAY})  # 今天封板：盘中不能用于今天买入
    result = await place_order(repo, market, _settings(), _buy(), now=NOW, limit_up_history=port)
    assert result.fact["status"] == "submitted"
    assert TRADE_DAY not in port.calls[0][1]
    assert port.calls[0][1][-1] == WINDOW[-1]

    # 次日（11-20 盘中）：11-19 已是已结束交易日 → 命中并拒买
    next_day = datetime(2026, 11, 20, 10, 0, tzinfo=CN_TZ)
    from dataclasses import replace

    market._quote = replace(
        market._quote, as_of=next_day, ingested_at=next_day, trade_date=date(2026, 11, 20)
    )
    next_window = completed_trading_days_before(date(2026, 11, 20), 60, now=next_day)
    assert next_window[-1] == TRADE_DAY
    port2 = FakeHistoryPort(sealed={TRADE_DAY})
    with pytest.raises(Forbidden) as excinfo:
        await place_order(repo, market, _settings(), _buy(), now=next_day, limit_up_history=port2)
    assert excinfo.value.code == "rule.no_buy_if_limit_up_within"
    assert excinfo.value.detail["status"] == "hit"
    assert port2.calls[0][1][-1] == TRADE_DAY
    assert date(2026, 11, 20) not in port2.calls[0][1]


@pytest.mark.asyncio
async def test_add_position_also_checked() -> None:
    repo, market = _setup_agent()
    account_id = next(iter(repo.accounts))
    repo.positions[(account_id, "600000")] = Position(
        account_id=account_id,
        code="600000",
        qty_total=500,
        qty_available=500,
        cost_price=Decimal("10.00"),
        last_price=Decimal("10.00"),
    )
    await rules_uc.add_rule(
        repo,
        agent_id=AGENT_ID,
        rule_type="no_buy_if_limit_up_within",
        params={},
        source="owner",
    )
    port = FakeHistoryPort(sealed={WINDOW[59]})  # T-1 收盘封板
    with pytest.raises(Forbidden) as excinfo:
        await place_order(
            repo, market, _settings(), _buy(qty=100), now=NOW, limit_up_history=port
        )
    assert excinfo.value.code == "rule.no_buy_if_limit_up_within"


@pytest.mark.asyncio
async def test_replace_buy_order_also_checked() -> None:
    repo, market = _setup_agent()
    first = await place_order(repo, market, _settings(), _buy(), now=NOW)
    order_id = first.fact["order_id"] if "order_id" in first.fact else first.fact["id"]
    await rules_uc.add_rule(
        repo,
        agent_id=AGENT_ID,
        rule_type="no_buy_if_limit_up_within",
        params={},
        source="owner",
    )
    port = FakeHistoryPort(sealed={WINDOW[0]})
    with pytest.raises(Forbidden) as excinfo:
        await replace_order(
            repo,
            market,
            _settings(),
            order_id,
            Decimal("10.00"),
            100,
            agent_id=AGENT_ID,
            now=NOW,
            limit_up_history=port,
        )
    assert excinfo.value.code == "rule.no_buy_if_limit_up_within"


@pytest.mark.asyncio
async def test_sell_never_blocked_even_when_rule_hits() -> None:
    repo, market = _setup_agent()
    account_id = next(iter(repo.accounts))
    repo.positions[(account_id, "600000")] = Position(
        account_id=account_id,
        code="600000",
        qty_total=100,
        qty_available=100,
        cost_price=Decimal("10.00"),
        last_price=Decimal("10.00"),
    )
    await rules_uc.add_rule(
        repo,
        agent_id=AGENT_ID,
        rule_type="no_buy_if_limit_up_within",
        params={},
        source="owner",
    )
    port = FakeHistoryPort(sealed=set(WINDOW))
    sell = PlaceOrderCommand(
        code="600000", side="sell", price=Decimal("10.00"), qty=100, agent_id=AGENT_ID
    )
    result = await place_order(
        repo, market, _settings(), sell, now=NOW, limit_up_history=port
    )
    assert result.fact["status"] == "submitted"
    assert port.calls == []  # 卖出不经过规则、也不查历史


@pytest.mark.asyncio
async def test_account_scope_isolated_between_accounts() -> None:
    repo, market = _setup_agent()
    current_account = next(iter(repo.accounts))
    other_account = agent_uuid(999)
    # 指向未绑定账户：拒绝写入，防止把规则挂到别人的账户上
    with pytest.raises(InvalidArgument) as excinfo:
        await rules_uc.add_rule(
            repo,
            agent_id=AGENT_ID,
            rule_type="no_buy_if_limit_up_within",
            params={"account_ids": [str(other_account)]},
            source="owner",
        )
    assert excinfo.value.code == "rule.bad_account_scope"

    # 限定在别的（自己绑定的）账户：当前账户不受影响
    second_account = agent_uuid(1000)
    # FakeRepo.add_account 只接受 Account；直接造一个绑定并保留默认账户
    from app.trading.domain.models import AccountBinding

    repo.bindings[(AGENT_ID, second_account)] = AccountBinding(
        id=99, agent_id=AGENT_ID, account_id=second_account, is_default=False
    )
    await rules_uc.add_rule(
        repo,
        agent_id=AGENT_ID,
        rule_type="no_buy_if_limit_up_within",
        params={"account_ids": [str(second_account)]},
        source="owner",
    )
    port = FakeHistoryPort(sealed={WINDOW[0]})
    result = await place_order(
        repo, market, _settings(), _buy(), now=NOW, limit_up_history=port
    )
    assert result.fact["status"] == "submitted"
    assert port.calls == []  # 规则不作用当前账户，连评估都不触发
    assert current_account != second_account


@pytest.mark.asyncio
async def test_other_agents_rule_does_not_apply() -> None:
    repo, market = _setup_agent()
    await rules_uc.add_rule(
        repo,
        agent_id=OTHER_AGENT_ID,
        rule_type="no_buy_if_limit_up_within",
        params={},
        source="owner",
    )
    port = FakeHistoryPort(sealed=set(WINDOW))
    result = await place_order(
        repo, market, _settings(), _buy(), now=NOW, limit_up_history=port
    )
    assert result.fact["status"] == "submitted"
    assert port.calls == []


# ---------------------------------------------------------------- owner 来源与撤销


@pytest.mark.asyncio
async def test_owner_source_guard_and_revocation_no_resurrection() -> None:
    repo, market = _setup_agent()
    agent_rule = await rules_uc.add_rule(
        repo,
        agent_id=AGENT_ID,
        rule_type="no_buy_after_limit_up",
        params={},
        note="agent 自设",
    )
    # owner 不能改/撤 agent 自设的规则
    with pytest.raises(Forbidden) as excinfo:
        await rules_uc.remove_rule(
            repo, agent_id=AGENT_ID, rule_id=agent_rule.id, require_source="owner"
        )
    assert excinfo.value.code == "rule.source_readonly"
    with pytest.raises(Forbidden):
        await rules_uc.update_rule(
            repo,
            agent_id=AGENT_ID,
            rule_id=agent_rule.id,
            enabled=False,
            require_source="owner",
        )

    owner_rule = await rules_uc.add_rule(
        repo,
        agent_id=AGENT_ID,
        rule_type="no_buy_if_limit_up_within",
        params={"days": 60},
        source="owner",
    )
    assert owner_rule.source == "owner"
    # 撤销后立即失效；同一天再买不拦（规则表是唯一真相）
    await rules_uc.remove_rule(
        repo, agent_id=AGENT_ID, rule_id=owner_rule.id, require_source="owner"
    )
    port = FakeHistoryPort(sealed=set(WINDOW))
    result = await place_order(
        repo, market, _settings(), _buy(), now=NOW, limit_up_history=port
    )
    assert result.fact["status"] == "submitted"
    assert port.calls == []


@pytest.mark.asyncio
async def test_owner_update_can_replace_params_and_disable() -> None:
    repo, _ = _setup_agent()
    rule = await rules_uc.add_rule(
        repo,
        agent_id=AGENT_ID,
        rule_type="no_buy_if_limit_up_within",
        params={},
        source="owner",
    )
    updated = await rules_uc.update_rule(
        repo,
        agent_id=AGENT_ID,
        rule_id=rule.id,
        params={"days": 20, "min_times": 2},
        note="收紧",
        require_source="owner",
    )
    assert updated.params == {"days": 20, "min_times": 2, "account_ids": []}
    assert updated.note == "收紧"
    assert updated.enabled is True
    disabled = await rules_uc.update_rule(
        repo, agent_id=AGENT_ID, rule_id=rule.id, enabled=False, require_source="owner"
    )
    assert disabled.enabled is False
    # 取消账户范围也会重新校验绑定
    with pytest.raises(InvalidArgument):
        await rules_uc.update_rule(
            repo,
            agent_id=AGENT_ID,
            rule_id=rule.id,
            params={"account_ids": [str(agent_uuid(888))]},
            require_source="owner",
        )
