"""买入前复核规则 `require_limit_up_within`：与选股条件共用同一 60 日评估口径。

固定的是**正向必要条件**：近 N 个已结束交易日至少 min_times 次收盘封板才放行；
完整窗口无命中（complete_no_hit）明确不符合、拒买；资料不足（unknown）待核实、也拒买。
1. 只有显式配置且作用到该绑定账户的启用规则才检查；未配置时下单行为完全不变；
2. 无全局启用：account_ids 必填非空且必须是当前 agent 已绑定账户；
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
from app.trading.domain.models import AccountBinding, Position
from app.trading.domain.trade_rule import (
    RuleContext,
    RuleType,
    TradeRule,
    evaluate_rule,
    parse_rule_params,
)
from tests.identity_fixtures import agent_uuid
from tests.test_trading_order_flow import (
    PERSONAL_ACCOUNT_ID,
    FakeMarket,
    FakeRepo,
    _bind,
    _settings,
    _setup,
)

AGENT_ID = agent_uuid(2)
OTHER_AGENT_ID = agent_uuid(3)
TRADE_DAY = date(2026, 11, 19)  # 周四，盘中 10:00
NOW = datetime(2026, 11, 19, 10, 0, tzinfo=CN_TZ)
WINDOW = completed_trading_days_before(TRADE_DAY, 60, now=NOW)  # 截至 11-18
LISTED_OLD = date(2020, 1, 2)
ACCOUNT = PERSONAL_ACCOUNT_ID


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
    merged = {"account_ids": [str(ACCOUNT)], **(params or {})}
    return TradeRule(
        id=rule_id,
        agent_id=AGENT_ID,
        rule_type=RuleType.REQUIRE_LIMIT_UP_WITHIN,
        params=parse_rule_params(RuleType.REQUIRE_LIMIT_UP_WITHIN, merged),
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
        "account_id": ACCOUNT,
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


def _hit_ctx(**overrides) -> dict:
    base = {
        "status": "hit",
        "window_start": "2026-08-20",
        "window_end": "2026-11-18",
        "hit_dates": ["2026-11-18"],
        "min_times": 1,
    }
    base.update(overrides)
    return base


# ---------------------------------------------------------------- 参数与领域判定


def test_params_defaults_and_bounds() -> None:
    assert parse_rule_params(RuleType.REQUIRE_LIMIT_UP_WITHIN, {"account_ids": [str(ACCOUNT)]}) == {
        "days": 60,
        "min_times": 1,
        "account_ids": [str(ACCOUNT)],
    }
    assert parse_rule_params(
        RuleType.REQUIRE_LIMIT_UP_WITHIN,
        {"days": 20, "min_times": 2, "account_ids": [str(ACCOUNT)]},
    ) == {"days": 20, "min_times": 2, "account_ids": [str(ACCOUNT)]}
    for bad in (
        {},  # 无账户范围 = 不能全局启用
        {"account_ids": []},
        {"account_ids": None},
        {"account_ids": "x"},
        {"account_ids": ["not-a-uuid"]},
        {"days": 0, "account_ids": [str(ACCOUNT)]},
        {"days": 251, "account_ids": [str(ACCOUNT)]},
        {"days": "60", "account_ids": [str(ACCOUNT)]},
        {"days": True, "account_ids": [str(ACCOUNT)]},
        {"min_times": 0, "account_ids": [str(ACCOUNT)]},
        {"min_times": 21, "account_ids": [str(ACCOUNT)]},
        {"days": 1, "min_times": 2, "account_ids": [str(ACCOUNT)]},  # min_times 不得大于窗口
        {"days": 20, "min_times": 21, "account_ids": [str(ACCOUNT)]},
        {"mode": "touch", "account_ids": [str(ACCOUNT)]},  # 不为示例扩多余选项
        {"x": 1, "account_ids": [str(ACCOUNT)]},
    ):
        with pytest.raises(InvalidArgument) as excinfo:
            parse_rule_params(RuleType.REQUIRE_LIMIT_UP_WITHIN, bad)
        assert excinfo.value.code == "rule.invalid_params"
    # 旧反向名称已删除，不保留别名
    assert not hasattr(RuleType, "NO_BUY_IF_LIMIT_UP_WITHIN")


def test_domain_hit_passes_complete_no_hit_rejects_unknown_unverified() -> None:
    rule = _rule()
    # 完整窗口无收盘涨停：明确不符合必要条件
    no_hit = evaluate_rule(rule, _ctx(limit_up_within={"status": "complete_no_hit"}))
    assert no_hit is not None
    assert no_hit.code == "rule.require_limit_up_within.not_met"
    assert no_hit.detail["status"] == "complete_no_hit"
    assert no_hit.detail["hint"]
    assert "必要条件" in no_hit.message and "窗口" in no_hit.message

    # 命中且证据足够：放行
    hit = _ctx(limit_up_within=_hit_ctx())
    assert evaluate_rule(rule, hit) is None

    # min_times > 1 时只命中一次不算满足
    twice = _rule({"min_times": 2})
    assert evaluate_rule(twice, _ctx(limit_up_within=_hit_ctx())) is not None
    assert evaluate_rule(
        twice,
        _ctx(
            limit_up_within=_hit_ctx(
                min_times=2,
                hit_dates=["2026-11-18", "2026-10-12"],
            )
        ),
    ) is None

    # 资料不足：待核实，不得声称没有涨停，但同样拒买
    unknown = evaluate_rule(
        rule,
        _ctx(limit_up_within={"status": "unknown", "gap": "窗口内有 1 天缺数据"}),
    )
    assert unknown is not None
    assert unknown.code == "rule.require_limit_up_within.unverified"
    assert unknown.detail["status"] == "unknown"
    assert unknown.detail["gap"] == "窗口内有 1 天缺数据"
    assert "待核实" in unknown.message
    # 评估器未装配（limit_up_within 缺失）同样视为待核实，不默认放行
    missing = evaluate_rule(rule, _ctx())
    assert missing is not None and missing.code == "rule.require_limit_up_within.unverified"

    # 正证据优先：hit 即使别日有未知也不被推翻（由评估器给出 hit 状态）
    evidence_hit = evaluate_rule(
        rule,
        _ctx(limit_up_within=_hit_ctx(unknown_days=["2026-11-05"], gap=None)),
    )
    assert evidence_hit is None


def test_domain_account_scope_and_sell_and_disabled() -> None:
    account_a = agent_uuid(11)
    account_b = agent_uuid(12)
    rule = _rule({"account_ids": [str(account_a)]})
    no_hit = {"status": "complete_no_hit", "reason": "窗口完整无命中"}
    # 规则只限定在 account_a：account_b 与无账户上下文都不受影响（空范围不生效，绝不全局）
    assert evaluate_rule(rule, _ctx(account_id=account_a, limit_up_within=no_hit)) is not None
    assert evaluate_rule(rule, _ctx(account_id=account_b, limit_up_within=no_hit)) is None
    assert evaluate_rule(rule, _ctx(account_id=None, limit_up_within=no_hit)) is None
    empty_scope = TradeRule(
        id=9,
        agent_id=AGENT_ID,
        rule_type=RuleType.REQUIRE_LIMIT_UP_WITHIN,
        params={"days": 60, "min_times": 1, "account_ids": []},
        source="owner",
    )
    assert evaluate_rule(empty_scope, _ctx(limit_up_within=no_hit)) is None
    # 卖出永远放行，停用规则不检查
    assert evaluate_rule(rule, _ctx(side=Side.SELL, account_id=account_a, limit_up_within=no_hit)) is None
    disabled = _rule({"account_ids": [str(account_a)]}, enabled=False)
    assert evaluate_rule(disabled, _ctx(account_id=account_a, limit_up_within=no_hit)) is None


# ---------------------------------------------------------------- 下单入口


@pytest.mark.asyncio
async def test_direct_buy_requires_t60_seal_and_checks_once() -> None:
    repo, market = _setup_agent()
    await rules_uc.add_rule(
        repo,
        agent_id=AGENT_ID,
        rule_type="require_limit_up_within",
        params={"days": 60, "account_ids": [str(ACCOUNT)]},
        source="owner",
    )
    port = FakeHistoryPort(sealed={WINDOW[0]})  # 第 60 日（窗口最左端）收盘封板
    result = await place_order(
        repo, market, _settings(), _buy(), now=NOW, limit_up_history=port
    )
    assert result.fact["status"] == "submitted"
    assert len(port.calls) == 1
    assert port.calls[0][1] == WINDOW
    assert result.fact.get("preparation") is None

    # 只在第 61 日（窗口外）封板：窗口内完整无命中 → 明确不符合
    from app.analysis.application.limit_up_history_query import trading_days_before

    outside = trading_days_before(WINDOW[0], 1)[0]
    assert outside < WINDOW[0]
    port_61 = FakeHistoryPort(sealed={outside})
    orders_before = len(repo.orders)
    with pytest.raises(Forbidden) as excinfo:
        await place_order(
            repo, market, _settings(), _buy(), now=NOW, limit_up_history=port_61
        )
    assert excinfo.value.code == "rule.require_limit_up_within.not_met"
    assert excinfo.value.detail["status"] == "complete_no_hit"
    assert excinfo.value.detail["window_start"] == WINDOW[0].isoformat()
    assert excinfo.value.detail["window_end"] == WINDOW[-1].isoformat()
    assert len(repo.orders) == orders_before


@pytest.mark.asyncio
async def test_no_rule_means_unchanged_behavior_and_no_history_read() -> None:
    repo, market = _setup_agent()
    port = FakeHistoryPort()
    result = await place_order(repo, market, _settings(), _buy(), now=NOW, limit_up_history=port)
    assert result.fact["status"] == "submitted"
    assert port.calls == []


@pytest.mark.asyncio
async def test_unknown_new_listing_and_no_port_block_as_unverified() -> None:
    repo, market = _setup_agent()
    await rules_uc.add_rule(
        repo,
        agent_id=AGENT_ID,
        rule_type="require_limit_up_within",
        params={"days": 60, "account_ids": [str(ACCOUNT)]},
        source="owner",
    )
    # 窗口缺一天数据 → unknown，必须拒买而不是当无命中；也不能声称没有涨停
    missing_port = FakeHistoryPort(missing={WINDOW[12]})
    with pytest.raises(Forbidden) as excinfo:
        await place_order(
            repo, market, _settings(), _buy(), now=NOW, limit_up_history=missing_port
        )
    assert excinfo.value.code == "rule.require_limit_up_within.unverified"
    assert excinfo.value.detail["status"] == "unknown"
    assert excinfo.value.detail["gap"]

    # 正证据优先：同窗口有一天缺数据，但 T-10 收盘封板 → 命中放行
    hit_with_missing = FakeHistoryPort(sealed={WINDOW[50]}, missing={WINDOW[12]})
    ok = await place_order(
        repo, market, _settings(), _buy(), now=NOW, limit_up_history=hit_with_missing
    )
    assert ok.fact["status"] == "submitted"

    # 上市不足 60 日 → 即使没有涨停也资料不足
    new_port = FakeHistoryPort(listed=WINDOW[-3])
    with pytest.raises(Forbidden) as excinfo:
        await place_order(repo, market, _settings(), _buy(), now=NOW, limit_up_history=new_port)
    assert excinfo.value.code == "rule.require_limit_up_within.unverified"
    assert excinfo.value.detail["status"] == "unknown"

    # 评估端口未装配：资料不足不放行
    with pytest.raises(Forbidden) as excinfo:
        await place_order(repo, market, _settings(), _buy(), now=NOW)
    assert excinfo.value.code == "rule.require_limit_up_within.unverified"
    assert excinfo.value.detail["status"] == "unknown"


@pytest.mark.asyncio
async def test_intraday_today_seal_not_used_and_recompute_next_day() -> None:
    repo, market = _setup_agent()
    await rules_uc.add_rule(
        repo,
        agent_id=AGENT_ID,
        rule_type="require_limit_up_within",
        params={"days": 60, "account_ids": [str(ACCOUNT)]},
        source="owner",
    )
    # 今天盘中封板：不能用于今天买入 → 窗口内无命中，拒买
    port = FakeHistoryPort(sealed={TRADE_DAY})
    with pytest.raises(Forbidden) as excinfo:
        await place_order(repo, market, _settings(), _buy(), now=NOW, limit_up_history=port)
    assert excinfo.value.code == "rule.require_limit_up_within.not_met"
    assert TRADE_DAY not in port.calls[0][1]
    assert port.calls[0][1][-1] == WINDOW[-1]

    # 次日（11-20 盘中）：11-19 已是已结束交易日 → 命中放行
    next_day = datetime(2026, 11, 20, 10, 0, tzinfo=CN_TZ)
    from dataclasses import replace

    market._quote = replace(
        market._quote, as_of=next_day, ingested_at=next_day, trade_date=date(2026, 11, 20)
    )
    next_window = completed_trading_days_before(date(2026, 11, 20), 60, now=next_day)
    assert next_window[-1] == TRADE_DAY
    port2 = FakeHistoryPort(sealed={TRADE_DAY})
    result = await place_order(
        repo, market, _settings(), _buy(), now=next_day, limit_up_history=port2
    )
    assert result.fact["status"] == "submitted"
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
        rule_type="require_limit_up_within",
        params={"days": 60, "account_ids": [str(ACCOUNT)]},
        source="owner",
    )
    port = FakeHistoryPort()  # 完整窗口无收盘涨停
    with pytest.raises(Forbidden) as excinfo:
        await place_order(
            repo, market, _settings(), _buy(qty=100), now=NOW, limit_up_history=port
        )
    assert excinfo.value.code == "rule.require_limit_up_within.not_met"


@pytest.mark.asyncio
async def test_replace_buy_order_also_checked() -> None:
    repo, market = _setup_agent()
    first = await place_order(repo, market, _settings(), _buy(), now=NOW)
    order_id = first.fact["order_id"] if "order_id" in first.fact else first.fact["id"]
    await rules_uc.add_rule(
        repo,
        agent_id=AGENT_ID,
        rule_type="require_limit_up_within",
        params={"days": 60, "account_ids": [str(ACCOUNT)]},
        source="owner",
    )
    port = FakeHistoryPort()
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
    assert excinfo.value.code == "rule.require_limit_up_within.not_met"


@pytest.mark.asyncio
async def test_sell_reduce_and_cancel_never_blocked() -> None:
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
        rule_type="require_limit_up_within",
        params={"days": 60, "account_ids": [str(ACCOUNT)]},
        source="owner",
    )
    # 即使窗口完全无命中/未知，卖出与减仓也永远放行
    port = FakeHistoryPort(missing=set(WINDOW))
    sell = PlaceOrderCommand(
        code="600000", side="sell", price=Decimal("10.00"), qty=100, agent_id=AGENT_ID
    )
    result = await place_order(
        repo, market, _settings(), sell, now=NOW, limit_up_history=port
    )
    assert result.fact["status"] == "submitted"
    assert port.calls == []  # 卖出不经过规则、也不查历史


@pytest.mark.asyncio
async def test_account_scope_isolated_and_missing_scope_rejected() -> None:
    repo, market = _setup_agent()
    current_account = next(iter(repo.accounts))
    # 缺账户范围 / 空账户范围都拒绝写入，防止全局启用
    for params in ({}, {"account_ids": []}):
        with pytest.raises(InvalidArgument) as excinfo:
            await rules_uc.add_rule(
                repo,
                agent_id=AGENT_ID,
                rule_type="require_limit_up_within",
                params=params,
                source="owner",
            )
        assert excinfo.value.code == "rule.invalid_params"
    other_account = agent_uuid(999)
    # 指向未绑定账户：拒绝写入，防止把规则挂到别人的账户上
    with pytest.raises(InvalidArgument) as excinfo:
        await rules_uc.add_rule(
            repo,
            agent_id=AGENT_ID,
            rule_type="require_limit_up_within",
            params={"account_ids": [str(other_account)]},
            source="owner",
        )
    assert excinfo.value.code == "rule.bad_account_scope"

    # 限定在别的（自己绑定的）账户：当前账户不受影响，连评估都不触发
    second_account = agent_uuid(1000)
    repo.bindings[(AGENT_ID, second_account)] = AccountBinding(
        id=99, agent_id=AGENT_ID, account_id=second_account, is_default=False
    )
    await rules_uc.add_rule(
        repo,
        agent_id=AGENT_ID,
        rule_type="require_limit_up_within",
        params={"account_ids": [str(second_account)]},
        source="owner",
    )
    port = FakeHistoryPort()
    result = await place_order(
        repo, market, _settings(), _buy(), now=NOW, limit_up_history=port
    )
    assert result.fact["status"] == "submitted"
    assert port.calls == []
    assert current_account != second_account

    # 解绑后该账户不再可用：查询约束明确 404（不会退回全局），下单也不会被旧规则拦
    from dataclasses import replace

    from app.shared.kernel.errors import NotFound

    repo.bindings[(AGENT_ID, second_account)] = replace(
        repo.bindings[(AGENT_ID, second_account)], revoked_at=NOW
    )
    with pytest.raises(NotFound) as unbound:
        await rules_uc.screen_constraints_for_account(
            repo, agent_id=AGENT_ID, account_id=second_account
        )
    assert unbound.value.code == "binding.not_found"
    # 当前（仍绑定）账户不受 second_account 规则影响
    assert (
        await rules_uc.screen_constraints_for_account(
            repo, agent_id=AGENT_ID, account_id=current_account
        )
        == []
    )


@pytest.mark.asyncio
async def test_other_agents_rule_does_not_apply() -> None:
    repo, market = _setup_agent()
    _bind(repo, OTHER_AGENT_ID)
    await rules_uc.add_rule(
        repo,
        agent_id=OTHER_AGENT_ID,
        rule_type="require_limit_up_within",
        params={"days": 60, "account_ids": [str(ACCOUNT)]},
        source="owner",
    )
    port = FakeHistoryPort()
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
        rule_type="require_limit_up_within",
        params={"days": 60, "account_ids": [str(ACCOUNT)]},
        source="owner",
    )
    assert owner_rule.source == "owner"
    # 撤销后立即失效：即使窗口无命中也不拦，且不再读历史（规则表是唯一真相）
    await rules_uc.remove_rule(
        repo, agent_id=AGENT_ID, rule_id=owner_rule.id, require_source="owner"
    )
    port = FakeHistoryPort()
    result = await place_order(
        repo, market, _settings(), _buy(), now=NOW, limit_up_history=port
    )
    assert result.fact["status"] == "submitted"
    assert port.calls == []
    assert (
        await rules_uc.screen_constraints_for_account(
            repo, agent_id=AGENT_ID, account_id=ACCOUNT
        )
        == []
    )


@pytest.mark.asyncio
async def test_owner_update_can_replace_params_and_disable() -> None:
    repo, _ = _setup_agent()
    rule = await rules_uc.add_rule(
        repo,
        agent_id=AGENT_ID,
        rule_type="require_limit_up_within",
        params={"days": 60, "account_ids": [str(ACCOUNT)]},
        source="owner",
    )
    updated = await rules_uc.update_rule(
        repo,
        agent_id=AGENT_ID,
        rule_id=rule.id,
        params={"days": 20, "min_times": 2, "account_ids": [str(ACCOUNT)]},
        note="收紧",
        require_source="owner",
    )
    assert updated.params == {"days": 20, "min_times": 2, "account_ids": [str(ACCOUNT)]}
    assert updated.note == "收紧"
    assert updated.enabled is True
    assert updated.rule_type is RuleType.REQUIRE_LIMIT_UP_WITHIN
    disabled = await rules_uc.update_rule(
        repo, agent_id=AGENT_ID, rule_id=rule.id, enabled=False, require_source="owner"
    )
    assert disabled.enabled is False
    assert (
        await rules_uc.screen_constraints_for_account(
            repo, agent_id=AGENT_ID, account_id=ACCOUNT
        )
        == []
    )
    # 指向未绑定账户重新校验；min_times>days 也拒绝
    with pytest.raises(InvalidArgument):
        await rules_uc.update_rule(
            repo,
            agent_id=AGENT_ID,
            rule_id=rule.id,
            params={"account_ids": [str(agent_uuid(888))]},
            require_source="owner",
        )
    with pytest.raises(InvalidArgument):
        await rules_uc.update_rule(
            repo,
            agent_id=AGENT_ID,
            rule_id=rule.id,
            params={"days": 1, "min_times": 2, "account_ids": [str(ACCOUNT)]},
            require_source="owner",
        )
