"""下单/撤单/T+1 的应用层单测：冻结不变量 + 拒单码 + 幂等。"""
from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import date, datetime, time
from decimal import Decimal
from uuid import UUID

import pytest

from app.core.config import Settings
from app.shared.kernel.errors import Conflict, Forbidden, Frozen, InvalidArgument, NotFound
from app.shared.kernel.time import CN_TZ, combine_cn
from app.shared.kernel.trading_rules import Side, calc_fee
from app.trading.application.matching import OrderMatcher, roll_t1
from app.trading.application.orders import (
    PlaceOrderCommand,
    can_access_account,
    cancel_order,
    expire_open_orders,
    place_order,
)
from app.trading.application.portfolio import get_order as get_order_uc
from app.trading.domain.account_rules import ALL_BOARDS, AccountRules
from app.trading.domain.breaker import CODE_DAILY_LOSS_BREAKER, BreakerStatus
from app.trading.domain.fill_probability import FillFeatures
from app.trading.domain.idempotency import DuplicateOrderIdempotencyError
from app.trading.domain.kill_switch import CODE_KILL_SWITCH, KillSwitch
from app.trading.domain.mandate import (
    CODE_DAILY_LOSS,
    CODE_GROSS,
    CODE_POSITION,
    CODE_TRADES,
    CODE_UNPRICED,
    MandateLimits,
)
from app.trading.domain.models import (
    Account,
    AccountBinding,
    BookLevel,
    BookView,
    MatchSummary,
    Order,
    OrderStatus,
    Position,
    QuoteView,
    Security,
    T1Roll,
)
from tests.identity_fixtures import account_uuid, agent_uuid, principal_uuid

PERSONAL_ACCOUNT_ID = account_uuid(1)
CONTEST_ACCOUNT_ID = account_uuid(9)
OWNER_PRINCIPAL_ID = principal_uuid(1)
TRADING_AGENT_ID = agent_uuid(2)

NOW = datetime(2026, 11, 19, 10, 0, 0, tzinfo=CN_TZ)
TODAY = date(2026, 11, 19)


class FakeRepo:
    def __init__(self) -> None:
        self.accounts: dict[UUID, Account] = {}
        self.positions: dict[tuple[UUID, str], Position] = {}
        self.orders: dict[int, Order] = {}
        self.trades: list = []
        self.breakers: dict[int, object] = {}
        self.kill_switch = KillSwitch()
        self.events: list = []
        self.ledger: list = []
        self.audits: list = []
        self.rolls: dict[tuple[int, date], T1Roll] = {}
        self.bindings: dict[tuple[UUID, UUID], AccountBinding] = {}
        # item 136：agent_id → autoexec_enabled；缺省 None = 假仓储没有这个 agent
        self.agent_autoexec: dict[int, bool] = {}
        # item 111 / S2：agent_id → 角色闸门；缺省 None = 角色缺失/老库，按无闸门处理
        self.role_gates: dict[int, object] = {}
        # item 275 / S2：agent_id → 主打法 key（打法白名单闸门用）
        self.playbooks: dict[int, str] = {}
        # D2：playbook_id → key（账户主打法解析用）
        self.playbook_keys: dict[int, str] = {}
        # item 361：contest_id → 赛期闸门投影；缺省 = 比赛行不存在（fail-closed）
        self.contest_gates: dict[int, object] = {}
        self.securities = {"600000": Security("600000", "浦发银行", "SH", "main", False, "listed")}
        # 片 B：agent 交易规则（id → 规则）；下单前检查从这里读
        self.rules: dict[int, object] = {}
        self._next_order_id = 1
        self.commits = 0
        self.skip_writes = 0
        self.save_writes = 0

    def add_account(self, acc: Account) -> Account:
        acc.id = acc.id or account_uuid(len(self.accounts) + 1)
        self.accounts[acc.id] = acc
        return acc

    async def get_account(self, account_id: UUID, *, for_update: bool = False):
        return self.accounts.get(account_id)

    async def get_account_for_update(self, account_id: UUID):
        return self.accounts.get(account_id)

    async def get_account_by_principal(self, principal_id: UUID, *, for_update: bool = False):
        return next((a for a in self.accounts.values() if a.principal_id == principal_id), None)

    async def list_accounts(self):
        return list(self.accounts.values())

    async def save_account(self, account: Account) -> None:
        self.accounts[account.id] = account

    async def save_day_start_equity(
        self, account_id: UUID, *, equity, trade_date
    ) -> None:
        account = self.accounts.get(account_id)
        if account is not None:
            account.day_start_equity = equity
            account.day_start_date = trade_date

    async def list_bindings_by_agent(self, agent_id: UUID, *, active_only: bool = True):
        rows = [
            b
            for (aid, _), b in self.bindings.items()
            if aid == agent_id and (b.revoked_at is None or not active_only)
        ]
        return sorted(rows, key=lambda b: (not b.is_default, -(b.id or 0)))

    async def get_binding(self, agent_id: UUID, account_id: UUID, *, active_only: bool = True):
        binding = self.bindings.get((agent_id, account_id))
        if binding is None or (active_only and binding.revoked_at is not None):
            return None
        return binding

    async def agent_autoexec_enabled(self, agent_id: UUID) -> bool | None:
        return self.agent_autoexec.get(agent_id)

    async def agent_role_gate(self, agent_id: UUID):
        return self.role_gates.get(agent_id)

    async def agent_playbook_key(self, agent_id: UUID):
        return self.playbooks.get(agent_id)

    async def agent_access_block_reason(self, agent_id: UUID) -> str | None:
        # 停用/软删闸（撮合用）：假仓储没有身份表，统一按可用处理。专门验证停用后
        # 不成交的用例走真库（tests/test_trading_agent_disabled_db.py）。
        return None

    async def contest_trade_gate(self, contest_id: int):
        return self.contest_gates.get(contest_id)

    async def playbook_key_by_id(self, playbook_id: int):
        return self.playbook_keys.get(playbook_id)

    async def playbook_id_by_key(self, key: str):
        return next(
            (pid for pid, value in self.playbook_keys.items() if value == key), None
        )

    async def security(self, code: str):
        return self.securities.get(code)

    async def get_position(self, account_id: UUID, code: str, *, for_update: bool = False):
        return self.positions.get((account_id, code))

    async def get_position_for_update(self, account_id: UUID, code: str):
        return self.positions.get((account_id, code))

    async def list_positions(self, account_id: UUID):
        return [p for (aid, _), p in self.positions.items() if aid == account_id and p.qty_total > 0]

    async def save_position(self, position: Position) -> None:
        self.positions[(position.account_id, position.code)] = position

    async def update_position_last_price(self, account_id, code, price) -> None:
        position = self.positions.get((account_id, code))
        if position is not None:
            position.last_price = price

    async def update_position_available(self, account_id, code, qty_available) -> None:
        position = self.positions.get((account_id, code))
        if position is not None:
            position.qty_available = qty_available

    async def add_order(self, order: Order) -> Order:
        order.id = self._next_order_id
        self._next_order_id += 1
        self.orders[order.id] = order
        return order

    async def get_order(self, order_id: int):
        return self.orders.get(order_id)

    async def get_order_for_update(self, order_id: int):
        return self.orders.get(order_id)

    async def find_order_by_idempotency(self, key: str):
        return next((o for o in self.orders.values() if o.idempotency_key == key), None)

    async def save_order(self, order: Order) -> None:
        self.save_writes += 1
        self.orders[order.id] = order

    async def record_match_skip(
        self,
        order_id: int,
        *,
        reason: str,
        at: datetime,
        min_interval_seconds: float = 60.0,
    ) -> bool:
        """roadmap #17：假仓储只算「尝试写了几次」；阈值由应用层判据挡。"""
        order = self.orders.get(order_id)
        if order is None or not order.status.is_open:
            return False
        order.last_match_skip = reason
        order.last_match_at = at
        self.skip_writes += 1
        return True

    async def list_orders(
        self,
        account_id: UUID,
        *,
        statuses=None,
        code=None,
        side=None,
        limit: int = 100,
        after_id: int | None = None,
        ascending: bool = False,
    ):
        rows = [o for o in self.orders.values() if o.account_id == account_id]
        if statuses:
            rows = [o for o in rows if o.status in statuses]
        if code is not None:
            rows = [o for o in rows if o.code == code]
        if side is not None:
            rows = [o for o in rows if o.side is side]
        if after_id is not None:
            # 与真仓储同口径：升序取 id > after_id，降序取 id < after_id。
            rows = [
                o
                for o in rows
                if ((o.id or 0) > after_id if ascending else (o.id or 0) < after_id)
            ]
        rows.sort(key=lambda o: o.id or 0, reverse=not ascending)
        return rows[:limit]

    async def list_open_orders(self, limit: int = 50):
        return [o for o in self.orders.values() if o.status.is_open][:limit]

    # ---- 保护单（OCO）：假仓储不存 trigger，撤单/废单的级联查询返回空 ----

    async def add_trigger(self, trigger):
        return trigger

    async def save_trigger(self, trigger) -> None:
        return None

    async def get_trigger(self, trigger_id: int):
        return None

    async def get_trigger_for_update(self, trigger_id: int):
        return None

    async def get_trigger_by_child_order(self, order_id: int):
        return None

    async def find_trigger_by_child_idempotency_key(self, key: str):
        return None

    async def list_triggers_by_account(
        self, account_id, *, statuses=None, code=None, side=None, limit: int = 100
    ):
        return []

    async def list_triggers_by_code(self, code, *, statuses=None, limit: int = 100):
        return []

    async def list_triggers_by_status(self, statuses, limit: int = 100):
        return []

    async def list_triggers_by_oco_group(self, oco_group):
        return []

    async def list_triggers_by_parent_order(self, order_id):
        return []

    async def load_fill_features(self, code, *, trade_date, now):
        """默认不给特征 → 撮合退化成确定性队列（概率测试自己塞 FakeFillRepo）。"""
        return FillFeatures()

    async def add_trade(self, trade):
        self.trades.append(trade)
        return trade

    async def list_trades(self, account_id: UUID, limit: int = 100):
        return [t for t in self.trades if t.account_id == account_id][:limit]

    async def add_ledger(self, entry):
        self.ledger.append(entry)

    async def list_ledger(self, account_id: UUID, limit: int = 100):
        return self.ledger[:limit]

    async def try_lock_account(self, account_id: UUID) -> bool:
        return True

    async def get_roll(self, account_id: UUID, trade_date: date):
        return self.rolls.get((account_id, trade_date))

    async def add_roll(self, roll: T1Roll) -> T1Roll:
        roll.id = len(self.rolls) + 1
        self.rolls[(roll.account_id, roll.trade_date)] = roll
        return roll

    async def count_orders_since(self, account_id: UUID, since, *, until=None) -> int:
        return sum(
            1
            for o in self.orders.values()
            if o.account_id == account_id
            and o.submitted_at is not None
            and o.submitted_at >= since
            and (until is None or o.submitted_at < until)
        )

    # ---- agent 交易规则（片 B）：假仓储按 agent 存取，enabled_only 过滤同 SQL ----

    async def list_rules_by_agent(self, agent_id: UUID, *, enabled_only: bool = True):
        rows = [
            rule
            for rule in self.rules.values()
            if rule.agent_id == agent_id and (rule.enabled or not enabled_only)
        ]
        return sorted(rows, key=lambda rule: rule.id or 0)

    async def get_rule(self, rule_id: int):
        return self.rules.get(rule_id)

    async def get_rule_by_agent_type(self, agent_id: UUID, rule_type):
        return next(
            (
                rule
                for rule in self.rules.values()
                if rule.agent_id == agent_id and rule.rule_type == rule_type
            ),
            None,
        )

    async def add_rule(self, rule):
        rule = replace(rule, id=len(self.rules) + 1)
        self.rules[rule.id] = rule
        return rule

    async def save_rule(self, rule) -> None:
        self.rules[rule.id] = rule

    async def delete_rule(self, rule_id: int) -> None:
        self.rules.pop(rule_id, None)

    async def count_agent_orders_since(self, agent_id: UUID, since, *, until=None) -> int:
        return sum(
            1
            for order in self.orders.values()
            if order.agent_id == agent_id
            and order.submitted_at is not None
            and order.submitted_at >= since
            and (until is None or order.submitted_at < until)
        )

    async def add_breaker(self, breaker):
        existing = await self.get_breaker(breaker.account_id, breaker.day, breaker.kind)
        if existing is not None:
            return existing
        breaker = replace(breaker, id=len(self.breakers) + 1)
        self.breakers[breaker.id] = breaker
        return breaker

    async def get_breaker(self, account_id: UUID, day, kind=None):
        for breaker in self.breakers.values():
            if (
                breaker.account_id == account_id
                and breaker.day == day
                and (kind is None or breaker.kind == kind)
            ):
                return breaker
        return None

    async def list_breakers(self, *, status=None, limit: int = 100):
        return list(self.breakers.values())[:limit]

    async def clear_breaker(self, breaker_id: int, *, by: str, now, note: str = ""):
        breaker = self.breakers[breaker_id]
        cleared = replace(
            breaker,
            status=BreakerStatus.CLEARED,
            cleared_at=now,
            cleared_by=by,
            note=(f"{breaker.note} | {note}" if note else breaker.note),
        )
        self.breakers[breaker_id] = cleared  # 假仓储也要真的落库，否则「解除后可再买」测不出来
        return cleared

    async def count_trades(self, account_id: UUID, trade_date: date, *, side=None, before=None) -> int:
        return sum(
            1
            for t in self.trades
            if t.account_id == account_id
            and (side is None or t.side is side)
            and (before is None or t.traded_at < before)
            and t.traded_at.date() == trade_date
        )

    async def buy_qty_by_code(self, account_id: UUID, trade_date: date) -> dict[str, int]:
        bought: dict[str, int] = {}
        for t in self.trades:
            if (
                t.account_id == account_id
                and t.side is Side.BUY
                and t.traded_at.date() == trade_date
            ):
                bought[t.code] = bought.get(t.code, 0) + t.qty
        return bought

    async def add_audit(self, record) -> None:
        self.audits.append(record)

    async def get_kill_switch(self):
        return self.kill_switch

    async def set_kill_switch(self, switch, *, by: str, now):
        self.kill_switch = switch
        return switch

    async def emit(self, event) -> bool:
        """事件回灌：测试里只记录，不连事件中枢。"""
        self.events.append(event)
        return True

    async def commit(self) -> None:
        self.commits += 1

    async def rollback(self) -> None:
        pass

    async def flush(self) -> None:
        # 假仓储的读写都直接落在内存字典上，flush 无需动作；
        # 竞价结算等「批内 flush、批末 commit」的用例在假仓储里天然成立。
        return None


class FakeMarket:
    def __init__(self, quote: QuoteView, book: BookView | None = None) -> None:
        self._quote = quote
        self._book = book or _book()

    async def quote(self, code: str) -> QuoteView:
        return self._quote

    async def quotes(self, codes: list[str]):
        return {c: self._quote for c in codes}

    async def book(self, code: str) -> BookView:
        return self._book


def _quote() -> QuoteView:
    return QuoteView(
        code="600000",
        name="浦发银行",
        price=Decimal("10.00"),
        prev_close=Decimal("10.00"),
        limit_up=Decimal("11.00"),
        limit_down=Decimal("9.00"),
        as_of=NOW,
        ingested_at=NOW,
        trade_date=TODAY,
    )


def _book() -> BookView:
    return BookView(
        code="600000",
        bids=(BookLevel(Decimal("9.99"), 500),),
        asks=(BookLevel(Decimal("10.00"), 1000), BookLevel(Decimal("10.01"), 1000)),
        ts=NOW,
        ingested_at=NOW,
        trade_date=TODAY,
        source="test",
    )


def _settings() -> Settings:
    return Settings(dev_principal_id=OWNER_PRINCIPAL_ID)


def _setup(cash: str = "100000.00") -> tuple[FakeRepo, FakeMarket]:
    repo = FakeRepo()
    repo.add_account(
        Account(
            id=None,
            principal_id=OWNER_PRINCIPAL_ID,
            initial_capital=Decimal(cash),
            cash=Decimal(cash),
            withdrawable_cash=Decimal(cash),
        )
    )
    return repo, FakeMarket(_quote())


@pytest.mark.asyncio
async def test_place_buy_freezes_limit_amount_plus_fee_and_cancel_releases():
    repo, market = _setup()
    result = await place_order(
        repo,
        market,
        _settings(),
        PlaceOrderCommand(code="600000", side="buy", price=Decimal("10.00"), qty=100),
        now=NOW,
    )
    order = repo.orders[1]
    est_fee = calc_fee(Side.BUY, Decimal("1000.00")).total
    assert order.status is OrderStatus.SUBMITTED
    assert order.est_fee == est_fee
    account = repo.accounts[PERSONAL_ACCOUNT_ID]
    assert account.frozen_cash == Decimal("1000.00") + est_fee
    assert account.available_cash == Decimal("100000.00") - Decimal("1000.00") - est_fee
    assert repo.audits[-1].result == "success"
    assert result.fact["status"] == "submitted"

    await cancel_order(repo, _settings(), order.id, now=NOW)
    assert repo.orders[1].status is OrderStatus.CANCELLED
    assert repo.accounts[PERSONAL_ACCOUNT_ID].frozen_cash == Decimal("0.00")
    assert repo.accounts[PERSONAL_ACCOUNT_ID].available_cash == Decimal("100000.00")


@pytest.mark.asyncio
async def test_place_sell_freezes_position_qty():
    repo, market = _setup()
    repo.positions[(PERSONAL_ACCOUNT_ID, "600000")] = Position(
        account_id=PERSONAL_ACCOUNT_ID, code="600000", qty_total=500, qty_available=500
    )
    await place_order(
        repo,
        market,
        _settings(),
        PlaceOrderCommand(code="600000", side="sell", price=Decimal("10.00"), qty=200),
        now=NOW,
    )
    position = repo.positions[(PERSONAL_ACCOUNT_ID, "600000")]
    assert position.frozen_qty == 200
    assert position.sellable_qty == 300

    await cancel_order(repo, _settings(), 1, now=NOW)
    assert repo.positions[(PERSONAL_ACCOUNT_ID, "600000")].frozen_qty == 0


# ------------------------------------------- 统一交易窗口闸门（item 88 P1-3）

PRE_OPEN = datetime(2026, 11, 19, 8, 0, tzinfo=CN_TZ)
LUNCH = datetime(2026, 11, 19, 12, 0, tzinfo=CN_TZ)
AFTER_CLOSE = datetime(2026, 11, 19, 15, 1, tzinfo=CN_TZ)
SATURDAY = datetime(2026, 11, 21, 10, 0, tzinfo=CN_TZ)


@pytest.mark.asyncio
@pytest.mark.parametrize("moment", [PRE_OPEN, AFTER_CLOSE, SATURDAY])
async def test_place_rejected_outside_trading_window(moment):
    """盘前 / 收盘后 / 非交易日：统一拒单 `order.session_closed`，不入队不冻结。"""
    repo, market = _setup()
    with pytest.raises(Conflict) as exc:
        await place_order(repo, market, _settings(), _buy(100), now=moment)
    assert exc.value.code == "order.session_closed"
    assert repo.orders == {}
    assert repo.accounts[PERSONAL_ACCOUNT_ID].frozen_cash == Decimal("0.00")


@pytest.mark.asyncio
async def test_place_at_lunch_is_accepted_and_queued():
    """午休 11:30–13:00 收单排队：委托入队并冻结，13:00 起参与连续竞价。"""
    repo, _ = _setup()
    market = FakeMarket(replace(_quote(), as_of=LUNCH))
    result = await place_order(repo, market, _settings(), _buy(100), now=LUNCH)
    assert result.fact["status"] == "submitted"
    assert repo.orders[1].auction_pending is False
    assert repo.accounts[PERSONAL_ACCOUNT_ID].frozen_cash > 0


@pytest.mark.asyncio
async def test_cancel_rejected_after_close_but_allowed_at_lunch():
    repo, market = _setup()
    await place_order(repo, market, _settings(), _buy(100), now=NOW)
    with pytest.raises(Conflict) as exc:
        await cancel_order(repo, _settings(), 1, now=AFTER_CLOSE)
    assert exc.value.code == "order.cancel_closed"
    assert repo.orders[1].status is OrderStatus.SUBMITTED

    await cancel_order(repo, _settings(), 1, now=LUNCH)
    assert repo.orders[1].status is OrderStatus.CANCELLED


@pytest.mark.asyncio
async def test_matcher_force_session_bypasses_window_gates():
    """本地演示开关：撮合不看墙钟，下单/撤单也不看，否则演示模式下委托进不来。"""
    repo, market = _setup()
    settings = Settings(dev_principal_id=OWNER_PRINCIPAL_ID, matcher_force_session=True)
    await place_order(repo, market, settings, _buy(100), now=PRE_OPEN)
    await cancel_order(repo, settings, 1, now=AFTER_CLOSE)
    assert repo.orders[1].status is OrderStatus.CANCELLED


@pytest.mark.asyncio
async def test_reject_when_cash_insufficient_and_audit_rejected():
    repo, market = _setup(cash="500.00")
    with pytest.raises(Conflict) as exc:
        await place_order(
            repo,
            market,
            _settings(),
            PlaceOrderCommand(code="600000", side="buy", price=Decimal("10.00"), qty=100),
            now=NOW,
        )
    assert exc.value.code == "risk.insufficient_cash"
    assert repo.orders == {}
    assert repo.accounts[PERSONAL_ACCOUNT_ID].frozen_cash == Decimal("0.00")
    assert repo.audits[-1].result == "rejected"


@pytest.mark.asyncio
async def test_reject_emits_order_rejected_event_with_scope():
    """拒单不入队，但必须进事件流：agent 才能被叫醒/在 event_list 里看到原因。"""
    repo, market = _setup()
    account = repo.accounts[PERSONAL_ACCOUNT_ID]
    account.rules = replace(
        account.rules,
        mandate=replace(account.rules.mandate, max_trades_per_day=0),
    )
    with pytest.raises(Forbidden) as exc:
        await place_order(
            repo,
            market,
            _settings(),
            PlaceOrderCommand(
                code="600000", side="buy", price=Decimal("10.00"), qty=100
            ),
            now=NOW,
        )
    assert exc.value.code == "risk.mandate.trades"
    assert repo.orders == {}
    (event,) = repo.events
    assert event.type == "trading.order_rejected"
    assert event.severity == 1
    assert event.subject_type == "stock" and event.subject_id == "600000"
    assert event.payload["reason_code"] == "risk.mandate.trades"
    assert event.payload["scope"] == "platform"
    assert event.payload["code"] == "600000"
    assert event.dedupe_key == f"reject:{PERSONAL_ACCOUNT_ID}:{NOW.isoformat()}:600000"


@pytest.mark.asyncio
async def test_reject_bad_lot():
    repo, market = _setup()
    with pytest.raises(InvalidArgument) as exc:
        await place_order(
            repo,
            market,
            _settings(),
            PlaceOrderCommand(code="600000", side="buy", price=Decimal("10.00"), qty=150),
            now=NOW,
        )
    assert exc.value.code == "risk.bad_qty"


@pytest.mark.asyncio
async def test_reject_t1_sell_of_today_buy():
    repo, market = _setup()
    repo.positions[(PERSONAL_ACCOUNT_ID, "600000")] = Position(
        account_id=PERSONAL_ACCOUNT_ID, code="600000", qty_total=300, qty_available=0
    )
    with pytest.raises(Conflict) as exc:
        await place_order(
            repo,
            market,
            _settings(),
            PlaceOrderCommand(code="600000", side="sell", price=Decimal("10.00"), qty=100),
            now=NOW,
        )
    assert exc.value.code == "risk.insufficient_position"


@pytest.mark.asyncio
async def test_idempotent_place_does_not_double_freeze():
    repo, market = _setup()
    cmd = PlaceOrderCommand(
        code="600000",
        side="buy",
        price=Decimal("10.00"),
        qty=100,
        idempotency_key="abc",
    )
    first = await place_order(repo, market, _settings(), cmd, now=NOW)
    frozen = repo.accounts[PERSONAL_ACCOUNT_ID].frozen_cash
    second = await place_order(repo, market, _settings(), cmd, now=NOW)
    assert first.fact["id"] == second.fact["id"]
    assert second.extra["duplicate"] is True
    assert repo.accounts[PERSONAL_ACCOUNT_ID].frozen_cash == frozen
    assert len(repo.orders) == 1


@pytest.mark.asyncio
async def test_blank_idempotency_keys_are_treated_as_absent():
    """P2-3：`""` / 纯空白不落幂等键、不互相去重，两次下单是两张独立委托。"""
    repo, market = _setup()
    results = [
        await place_order(
            repo,
            market,
            _settings(),
            PlaceOrderCommand(
                code="600000",
                side="buy",
                price=Decimal("10.00"),
                qty=100,
                idempotency_key=raw,
            ),
            now=NOW,
        )
        for raw in ("", "   ")
    ]
    assert {result.fact["id"] for result in results} == {1, 2}
    assert all(not result.extra.get("duplicate") for result in results)
    assert all(order.idempotency_key is None for order in repo.orders.values())
    assert len(repo.orders) == 2
    assert repo.accounts[PERSONAL_ACCOUNT_ID].frozen_cash == 2 * (
        Decimal("1000.00") + calc_fee(Side.BUY, Decimal("1000.00")).total
    )


class _DuplicateOnInsertRepo(FakeRepo):
    """模拟并发窗口：预检时还没有原单，INSERT 撞唯一键抛 `DuplicateOrderIdempotencyError`。

    第二次 `find_order_by_idempotency` 返回 `existing`（`None` 模拟 23505 后原单被
    并发迁走、回读不到）。
    """

    def __init__(self, existing: Order | None) -> None:
        super().__init__()
        self._existing = existing
        self._precheck_done = False
        self.add_order_calls = 0

    async def find_order_by_idempotency(self, key: str):
        if not self._precheck_done:
            self._precheck_done = True
            return None
        return self._existing

    async def add_order(self, order: Order) -> Order:
        self.add_order_calls += 1
        raise DuplicateOrderIdempotencyError


def _race_repo(existing: Order | None) -> _DuplicateOnInsertRepo:
    repo = _DuplicateOnInsertRepo(existing)
    repo.add_account(
        Account(
            id=None,
            principal_id=OWNER_PRINCIPAL_ID,
            initial_capital=Decimal("100000.00"),
            cash=Decimal("100000.00"),
            withdrawable_cash=Decimal("100000.00"),
        )
    )
    return repo


def _existing_other_account_order() -> Order:
    return Order(
        id=99,
        account_id=account_uuid(77),
        code="600000",
        side=Side.BUY,
        price=Decimal("10.00"),
        qty=100,
        submitted_at=NOW,
    )


def _race_cmd() -> PlaceOrderCommand:
    return PlaceOrderCommand(
        code="600000",
        side="buy",
        price=Decimal("10.00"),
        qty=100,
        idempotency_key="race-key",
    )


@pytest.mark.asyncio
async def test_race_cross_account_conflict_has_no_reject_side_effects():
    """P3-1：竞态分支的跨账户 409 与预检分支同口径——不写事件/拒单审计。"""
    repo = _race_repo(_existing_other_account_order())
    market = FakeMarket(_quote())
    with pytest.raises(Conflict) as exc:
        await place_order(repo, market, _settings(), _race_cmd(), now=NOW)
    assert exc.value.code == "order.idempotency_conflict"
    assert repo.add_order_calls == 1
    assert repo.events == []
    assert repo.audits == []
    assert repo.commits == 0
    assert repo.orders == {}
    assert repo.accounts[PERSONAL_ACCOUNT_ID].frozen_cash == Decimal("0.00")


@pytest.mark.asyncio
async def test_race_missing_original_maps_to_conflict_not_500():
    """P3-2：23505 后回读不到原单 → 409 `order.idempotency_conflict`，不冒非 DomainError。"""
    repo = _race_repo(None)
    market = FakeMarket(_quote())
    with pytest.raises(Conflict) as exc:
        await place_order(repo, market, _settings(), _race_cmd(), now=NOW)
    assert exc.value.code == "order.idempotency_conflict"
    assert not isinstance(exc.value, DuplicateOrderIdempotencyError)
    assert repo.events == []
    assert repo.audits == []
    assert repo.commits == 0


@pytest.mark.asyncio
async def test_roll_t1_unlocks_once_per_day():
    repo = FakeRepo()
    repo.add_account(Account(id=None, principal_id=OWNER_PRINCIPAL_ID))
    repo.positions[(PERSONAL_ACCOUNT_ID, "600000")] = Position(
        account_id=PERSONAL_ACCOUNT_ID, code="600000", qty_total=500, qty_available=0
    )
    morning = datetime(2026, 11, 19, 9, 20, tzinfo=CN_TZ)
    results = await roll_t1(repo, calendar=None, now=morning, force_session=True)
    assert results == [{"account_id": PERSONAL_ACCOUNT_ID, "status": "done"}]
    assert repo.positions[(PERSONAL_ACCOUNT_ID, "600000")].qty_available == 500
    assert await roll_t1(repo, calendar=None, now=morning, force_session=True) == []


@pytest.mark.asyncio
async def test_roll_t1_late_run_unlocks_overnight_only():
    """解锁时点后才补跑（如 10:30）：只放隔夜部分，当日买入继续锁（T+1 不破）。

    item 88 P1-1：解锁口径是 `qty_available = qty_total − 当日买入数量`（逐票）。
    500 股里 200 股是今天 10:00 买的，补跑只能放 300 股。
    """
    repo = FakeRepo()
    repo.add_account(Account(id=None, principal_id=OWNER_PRINCIPAL_ID))
    repo.positions[(PERSONAL_ACCOUNT_ID, "600000")] = Position(
        account_id=PERSONAL_ACCOUNT_ID, code="600000", qty_total=500, qty_available=0
    )

    class _Trade:
        account_id = PERSONAL_ACCOUNT_ID
        code = "600000"
        qty = 200
        side = Side.BUY
        traded_at = datetime(2026, 11, 19, 10, 0, tzinfo=CN_TZ)

    repo.trades.append(_Trade())
    late = datetime(2026, 11, 19, 10, 30, tzinfo=CN_TZ)
    results = await roll_t1(repo, calendar=None, now=late, force_session=True)
    assert results == [{"account_id": PERSONAL_ACCOUNT_ID, "status": "done"}]
    assert repo.positions[(PERSONAL_ACCOUNT_ID, "600000")].qty_available == 300


@pytest.mark.asyncio
async def test_roll_t1_skips_when_buy_before_unlock():
    """09:15 解锁时点之前出现买入成交 = 成交时间异常：不冒险中途解锁，记 t1.missed。"""
    repo = FakeRepo()
    repo.add_account(Account(id=None, principal_id=OWNER_PRINCIPAL_ID))
    repo.positions[(PERSONAL_ACCOUNT_ID, "600000")] = Position(
        account_id=PERSONAL_ACCOUNT_ID, code="600000", qty_total=500, qty_available=0
    )

    class _Trade:
        account_id = PERSONAL_ACCOUNT_ID
        code = "600000"
        qty = 100
        side = Side.BUY
        traded_at = datetime(2026, 11, 19, 9, 10, tzinfo=CN_TZ)

    repo.trades.append(_Trade())
    late = datetime(2026, 11, 19, 10, 30, tzinfo=CN_TZ)
    results = await roll_t1(repo, calendar=None, now=late, force_session=True)
    assert results == [{"account_id": PERSONAL_ACCOUNT_ID, "status": "skipped"}]
    assert repo.positions[(PERSONAL_ACCOUNT_ID, "600000")].qty_available == 0
    assert repo.rolls[(PERSONAL_ACCOUNT_ID, TODAY)].skip_reason == "t1.missed"


@pytest.mark.asyncio
async def test_roll_t1_unlocks_via_targeted_update_not_row_write():
    """调用点级保护（PR #292 评审 P2-2）：T+1 解锁必须走定向 `update_position_available`。

    回归到整行 `save_position` 时这里直接 AssertionError：解锁读到的持仓在「读 → 写」
    之间可能已被竞价结算改过 qty_total，整行回写会把当日买入抹成可卖（T+1 破）。
    """

    class _NoRowWriteRepo(FakeRepo):
        async def save_position(self, position: Position) -> None:
            raise AssertionError(
                "T+1 解锁必须走 update_position_available，禁止整行 save_position"
            )

    repo = _NoRowWriteRepo()
    repo.add_account(Account(id=None, principal_id=OWNER_PRINCIPAL_ID))
    repo.positions[(PERSONAL_ACCOUNT_ID, "600000")] = Position(
        account_id=PERSONAL_ACCOUNT_ID, code="600000", qty_total=500, qty_available=0
    )
    morning = datetime(2026, 11, 19, 9, 16, tzinfo=CN_TZ)
    results = await roll_t1(repo, calendar=None, now=morning, force_session=True)
    assert results == [{"account_id": PERSONAL_ACCOUNT_ID, "status": "done"}]
    assert repo.positions[(PERSONAL_ACCOUNT_ID, "600000")].qty_available == 500


# --------------------------------------------------------------------- mandate 前置风控
# 口径见 docs/risk-control.md §三：只拦买入；笔数按「已入队订单」；日亏损用基准权益列。


def _buy(qty: int, price: str = "10.00") -> PlaceOrderCommand:
    return PlaceOrderCommand(code="600000", side="buy", price=Decimal(price), qty=qty)


def _sell(qty: int, price: str = "10.00") -> PlaceOrderCommand:
    return PlaceOrderCommand(code="600000", side="sell", price=Decimal(price), qty=qty)


@pytest.mark.asyncio
async def test_mandate_position_rejects_and_reports_value():
    repo, market = _setup()
    repo.accounts[PERSONAL_ACCOUNT_ID].rules = AccountRules(
        mandate=MandateLimits(max_position_pct=Decimal("0.10"))
    )
    with pytest.raises(Forbidden) as excinfo:
        await place_order(
            repo,
            market,
            _settings(),
            _buy(2000),  # 20000 / 100000 = 20%
            now=NOW,
        )
    assert excinfo.value.code == CODE_POSITION
    assert excinfo.value.detail["mandate_value"] == "0.10"
    assert excinfo.value.detail["actual"] == "0.200000"
    assert excinfo.value.detail["violations"] == [CODE_POSITION]
    assert repo.orders == {}  # 越权单不入队
    assert repo.audits[-1].result == "rejected"
    assert repo.audits[-1].detail["scope"] == "platform"


@pytest.mark.asyncio
async def test_mandate_position_counts_existing_holding():
    repo, market = _setup(cash="90000.00")
    repo.positions[(PERSONAL_ACCOUNT_ID, "600000")] = Position(
        account_id=PERSONAL_ACCOUNT_ID,
        code="600000",
        qty_total=1000,
        qty_available=1000,
        cost_price=Decimal("10.00"),
        last_price=Decimal("10.00"),
    )
    # 已有 10000 + 本单 10000 = 20%，恰好在上限，放行
    await place_order(repo, market, _settings(), _buy(1000), now=NOW)

    repo2, market2 = _setup(cash="90000.00")
    repo2.positions[(PERSONAL_ACCOUNT_ID, "600000")] = Position(
        account_id=PERSONAL_ACCOUNT_ID,
        code="600000",
        qty_total=1000,
        qty_available=1000,
        cost_price=Decimal("10.00"),
        last_price=Decimal("10.00"),
    )
    with pytest.raises(Forbidden) as excinfo:
        await place_order(repo2, market2, _settings(), _buy(1100), now=NOW)  # 21%
    assert excinfo.value.code == CODE_POSITION


@pytest.mark.asyncio
async def test_mandate_gross_rejects():
    repo, market = _setup(cash="60000.00")
    repo.accounts[PERSONAL_ACCOUNT_ID].rules = AccountRules(
        mandate=MandateLimits(
            max_position_pct=Decimal("0.60"), max_gross_pct=Decimal("0.50")
        )
    )
    repo.positions[(PERSONAL_ACCOUNT_ID, "600000")] = Position(
        account_id=PERSONAL_ACCOUNT_ID,
        code="600000",
        qty_total=4000,
        qty_available=4000,
        cost_price=Decimal("10.00"),
        last_price=Decimal("10.00"),
    )
    with pytest.raises(Forbidden) as excinfo:
        await place_order(
            repo,
            market,
            _settings(),
            _buy(1500),  # 市值 40000 + 15000 = 55%
            now=NOW,
        )
    assert excinfo.value.code == CODE_GROSS


@pytest.mark.asyncio
async def test_mandate_daily_loss_rejects():
    repo, market = _setup(cash="96000.00")
    account = repo.accounts[PERSONAL_ACCOUNT_ID]
    account.day_start_equity = Decimal("100000.00")
    account.day_start_date = TODAY
    with pytest.raises(Forbidden) as excinfo:
        await place_order(repo, market, _settings(), _buy(100), now=NOW)
    assert excinfo.value.code == CODE_DAILY_LOSS
    assert excinfo.value.detail["day_start_equity"] == "100000.00"


@pytest.mark.asyncio
async def test_daily_loss_trips_breaker_then_only_sells_pass():
    """§三「触及即熔断」：第一单被 mandate 拒 + 置位；之后买单被熔断拦，卖单放行。"""
    repo, market = _setup(cash="96000.00")
    account = repo.accounts[PERSONAL_ACCOUNT_ID]
    account.day_start_equity = Decimal("100000.00")
    account.day_start_date = TODAY

    with pytest.raises(Forbidden) as first:
        await place_order(repo, market, _settings(), _buy(100), now=NOW)
    assert first.value.code == CODE_DAILY_LOSS  # 触发那一单仍报 mandate
    assert len(repo.breakers) == 1  # 并且置位
    assert [e.type for e in repo.events] == [
        "risk.daily_loss_limit",
        "trading.order_rejected",
    ]
    assert repo.events[0].payload["account_id"] == PERSONAL_ACCOUNT_ID

    with pytest.raises(Forbidden) as second:
        await place_order(repo, market, _settings(), _buy(100), now=NOW)
    assert second.value.code == CODE_DAILY_LOSS_BREAKER
    assert second.value.detail["breaker_id"] == 1

    # 卖出（平仓）不被熔断挡：需要可卖持仓
    repo.positions[(PERSONAL_ACCOUNT_ID, "600000")] = Position(
        account_id=PERSONAL_ACCOUNT_ID,
        code="600000",
        qty_total=500,
        qty_available=500,
        cost_price=Decimal("10.00"),
        last_price=Decimal("10.00"),
    )
    result = await place_order(
        repo, market, _settings(), _sell(200), now=NOW
    )
    assert result.fact["status"] == "submitted"


@pytest.mark.asyncio
async def test_kill_switch_rejects_both_sides():
    """§五 全局紧急停止：买卖都拒（撤单不经过place_order，另行验证）。"""
    repo, market = _setup()
    repo.kill_switch = KillSwitch(enabled=True, by="owner:dev", reason="演练")

    with pytest.raises(Frozen) as buy:
        await place_order(repo, market, _settings(), _buy(100), now=NOW)
    assert buy.value.code == CODE_KILL_SWITCH
    assert buy.value.detail["reason"] == "演练"

    repo.positions[(PERSONAL_ACCOUNT_ID, "600000")] = Position(
        account_id=PERSONAL_ACCOUNT_ID,
        code="600000",
        qty_total=500,
        qty_available=500,
        cost_price=Decimal("10.00"),
        last_price=Decimal("10.00"),
    )
    with pytest.raises(Frozen):
        await place_order(repo, market, _settings(), _sell(100), now=NOW)

    # 拒单照样落审计（事故态也要留痕），且没有产生委托
    assert repo.orders == {}
    assert any(a.result == "rejected" and a.action == "place_order" for a in repo.audits)


@pytest.mark.asyncio
async def test_mandate_lazy_baseline_written_on_first_buy():
    repo, market = _setup()
    await place_order(repo, market, _settings(), _buy(100), now=NOW)
    account = repo.accounts[PERSONAL_ACCOUNT_ID]
    assert account.day_start_equity == Decimal("100000.00")
    assert account.day_start_date == TODAY


@pytest.mark.asyncio
async def test_mandate_trades_rejects_over_limit():
    repo, market = _setup()
    # item 275：四档上限读账户规则（不再走 agent mandate / Settings）
    repo.accounts[PERSONAL_ACCOUNT_ID].rules = AccountRules(mandate=MandateLimits(max_trades_per_day=1))
    await place_order(repo, market, _settings(), _buy(100), now=NOW)
    with pytest.raises(Forbidden) as excinfo:
        await place_order(repo, market, _settings(), _buy(100), now=NOW)
    assert excinfo.value.code == CODE_TRADES
    assert excinfo.value.detail["orders_today"] == "1"


@pytest.mark.asyncio
async def test_mandate_never_blocks_sell():
    repo, market = _setup()
    repo.accounts[PERSONAL_ACCOUNT_ID].rules = AccountRules(
        mandate=MandateLimits(
            max_position_pct=Decimal("0.0001"),
            max_gross_pct=Decimal("0.0001"),
            max_daily_loss_pct=Decimal("0.0001"),
            max_trades_per_day=0,
        )
    )
    repo.positions[(PERSONAL_ACCOUNT_ID, "600000")] = Position(
        account_id=PERSONAL_ACCOUNT_ID,
        code="600000",
        qty_total=500,
        qty_available=500,
        cost_price=Decimal("10.00"),
        last_price=Decimal("10.00"),
    )
    result = await place_order(
        repo,
        market,
        _settings(),
        PlaceOrderCommand(code="600000", side="sell", price=Decimal("10.00"), qty=200),
        now=NOW,
    )
    assert result.fact["status"] == "submitted"
    assert repo.positions[(PERSONAL_ACCOUNT_ID, "600000")].frozen_qty == 200


@pytest.mark.asyncio
async def test_mandate_unpriced_position_fails_closed():
    repo, market = _setup(cash="90000.00")
    repo.positions[(PERSONAL_ACCOUNT_ID, "600000")] = Position(
        account_id=PERSONAL_ACCOUNT_ID,
        code="600000",
        qty_total=1000,
        qty_available=1000,
        cost_price=Decimal("10.00"),
        last_price=Decimal(0),
    )
    with pytest.raises(Conflict) as excinfo:
        await place_order(repo, market, _settings(), _buy(100), now=NOW)
    assert excinfo.value.code == CODE_UNPRICED
    assert excinfo.value.detail["codes"] == ["600000"]



async def test_mandate_defaults_used_when_not_configured():
    """账户没配规则时按 `AccountRules.default()`（与 Settings 缺省同值）兜底。"""
    repo, market = _setup()
    with pytest.raises(Forbidden) as excinfo:
        await place_order(repo, market, _settings(), _buy(2500), now=NOW)  # 25% > 默认 20%
    assert excinfo.value.code == CODE_POSITION
    assert Decimal(excinfo.value.detail["mandate_value"]) == Decimal("0.20")


@pytest.mark.asyncio
async def test_count_orders_since_counts_all_statuses():
    repo, _ = _setup()
    yesterday = datetime(2026, 11, 18, 10, 0, tzinfo=CN_TZ)
    for index, (status, submitted) in enumerate(
        [
            (OrderStatus.SUBMITTED, NOW),
            (OrderStatus.CANCELLED, NOW),
            (OrderStatus.FILLED, NOW),
            (OrderStatus.FILLED, yesterday),
        ]
    ):
        order = Order(
            account_id=PERSONAL_ACCOUNT_ID,
            code="600000",
            side=Side.BUY,
            price=Decimal("10.00"),
            qty=100,
            status=status,
            submitted_at=submitted,
        )
        repo.orders[index + 1] = order
    today_start = combine_cn(TODAY, time.min)
    assert await repo.count_orders_since(PERSONAL_ACCOUNT_ID, today_start) == 3  # 昨日那笔不算
    assert await repo.count_orders_since(PERSONAL_ACCOUNT_ID, today_start, until=NOW) == 0  # until 是开区间


# ---------------------------------------------------------------- 日终废单（收盘过期）


async def test_expire_buy_order_after_close_releases_frozen_cash():
    """收盘后买单作废：状态 expired，冻结资金全退，审计 + 事件各一条。"""
    repo, market = _setup()
    placed = await place_order(repo, market, _settings(), _buy(100), now=NOW)
    order_id = placed.to_dict()["fact"]["id"]
    account = repo.accounts[PERSONAL_ACCOUNT_ID]
    frozen_before = account.frozen_cash
    assert frozen_before > 0

    after_close = datetime(2026, 11, 19, 15, 6, tzinfo=CN_TZ)
    result = await expire_open_orders(repo, _settings(), now=after_close)

    assert result.fact["expired"] == 1
    assert repo.orders[order_id].status is OrderStatus.EXPIRED
    assert repo.orders[order_id].expired_at == after_close
    assert "收盘废单" in repo.orders[order_id].reason
    assert repo.accounts[PERSONAL_ACCOUNT_ID].frozen_cash == Decimal("0.00")
    assert repo.accounts[PERSONAL_ACCOUNT_ID].withdrawable_cash == repo.accounts[PERSONAL_ACCOUNT_ID].cash
    assert repo.audits[-1].action == "expire_order"  # 前面还有一条 place_order
    assert [e.type for e in repo.events] == ["trading.order_expired"]


async def test_expire_partial_sell_order_releases_frozen_qty():
    """部分成交的卖单作废：只解冻剩余未成交部分，已成交部分不动。"""
    repo, _ = _setup()
    repo.positions[(PERSONAL_ACCOUNT_ID, "600000")] = Position(
        account_id=PERSONAL_ACCOUNT_ID,
        code="600000",
        qty_total=1000,
        qty_available=400,
        frozen_qty=600,
        cost_price=Decimal("10.00"),
    )
    repo.orders[7] = Order(
        account_id=PERSONAL_ACCOUNT_ID,
        code="600000",
        side=Side.SELL,
        price=Decimal("10.20"),
        qty=1000,
        filled_qty=400,
        filled_amount=Decimal("4080.00"),
        status=OrderStatus.PARTIAL,
        submitted_at=NOW,
        id=7,
    )

    after_close = datetime(2026, 11, 19, 15, 6, tzinfo=CN_TZ)
    result = await expire_open_orders(repo, _settings(), now=after_close)

    assert result.fact["expired"] == 1
    assert repo.orders[7].status is OrderStatus.EXPIRED
    position = repo.positions[(PERSONAL_ACCOUNT_ID, "600000")]
    assert position.frozen_qty == 0
    assert position.qty_total == 1000  # 持仓数量不变，只是不再被占用


async def test_expire_skips_intraday_orders():
    """盘中不能废单——那等于替用户撤单；只有收盘后/隔夜残留才处理。"""
    repo, market = _setup()
    await place_order(repo, market, _settings(), _buy(100), now=NOW)

    result = await expire_open_orders(
        repo, _settings(), now=datetime(2026, 11, 19, 10, 30, tzinfo=CN_TZ)
    )

    assert result.fact["expired"] == 0
    assert result.fact["skipped"] == ["600000:not_closed"]
    assert repo.orders[1].status is OrderStatus.SUBMITTED


async def test_expire_yesterday_survivor_is_due_any_time():
    """隔夜残留（昨天下的单）不管几点都算到期，重启后能被补作废。"""
    repo, _ = _setup()
    repo.orders[9] = Order(
        account_id=PERSONAL_ACCOUNT_ID,
        code="600000",
        side=Side.BUY,
        price=Decimal("10.00"),
        qty=100,
        status=OrderStatus.SUBMITTED,
        submitted_at=datetime(2026, 11, 18, 14, 0, tzinfo=CN_TZ),
        id=9,
    )

    result = await expire_open_orders(
        repo, _settings(), now=datetime(2026, 11, 19, 9, 40, tzinfo=CN_TZ)
    )

    assert result.fact["expired"] == 1
    assert repo.orders[9].status is OrderStatus.EXPIRED


async def test_expire_is_idempotent():
    """重复跑没有副作用：第二次扫扫扫，废 0 笔，账务不再动。"""
    repo, market = _setup()
    await place_order(repo, market, _settings(), _buy(100), now=NOW)
    after_close = datetime(2026, 11, 19, 15, 6, tzinfo=CN_TZ)

    first = await expire_open_orders(repo, _settings(), now=after_close)
    cash_after_first = repo.accounts[PERSONAL_ACCOUNT_ID].withdrawable_cash
    second = await expire_open_orders(repo, _settings(), now=after_close)

    assert first.fact["expired"] == 1
    assert second.fact["expired"] == 0
    assert repo.accounts[PERSONAL_ACCOUNT_ID].withdrawable_cash == cash_after_first


# ------------------------------------------------- 订单归属鉴权（切片 R 批次 2 收尾）
#
# 原则：订单只对「该账户的绑定 agent」可见/可撤；无权限一律 404 `order.not_found`
# （不暴露「单号存在」），命令行脚本不带身份仍走旧路径。


def _bind(
    repo: FakeRepo, agent_id: UUID, account_id: UUID = PERSONAL_ACCOUNT_ID, *, default: bool = True
) -> None:
    repo.bindings[(agent_id, account_id)] = AccountBinding(
        id=len(repo.bindings) + 1,
        agent_id=agent_id,
        account_id=account_id,
        is_default=default,
    )


async def _buy_as(repo: FakeRepo, market: FakeMarket, agent_id: UUID) -> Order:
    result = await place_order(
        repo,
        market,
        _settings(),
        PlaceOrderCommand(
            code="600000",
            side="buy",
            price=Decimal("10.00"),
            qty=100,
            agent_id=agent_id,
        ),
        principal_id=OWNER_PRINCIPAL_ID,
        now=NOW,
    )
    return repo.orders[result.fact["id"]]


@pytest.mark.asyncio
async def test_cancel_rejects_without_binding_and_keeps_frozen_cash():
    repo, market = _setup()
    _bind(repo, TRADING_AGENT_ID)
    order = await _buy_as(repo, market, TRADING_AGENT_ID)
    frozen = repo.accounts[PERSONAL_ACCOUNT_ID].frozen_cash

    with pytest.raises(NotFound) as exc:
        await cancel_order(
            repo, _settings(), order.id, principal_id=OWNER_PRINCIPAL_ID, agent_id=agent_uuid(3), now=NOW
        )

    assert exc.value.code == "order.not_found"
    assert repo.orders[order.id].status is OrderStatus.SUBMITTED
    assert repo.accounts[PERSONAL_ACCOUNT_ID].frozen_cash == frozen


@pytest.mark.asyncio
async def test_cancel_own_order_records_agent_actor():
    repo, market = _setup()
    _bind(repo, TRADING_AGENT_ID)
    order = await _buy_as(repo, market, TRADING_AGENT_ID)

    await cancel_order(repo, _settings(), order.id, principal_id=OWNER_PRINCIPAL_ID, agent_id=TRADING_AGENT_ID, now=NOW)

    assert repo.orders[order.id].status is OrderStatus.CANCELLED
    assert repo.audits[-1].action == "cancel_order"
    assert repo.audits[-1].actor_id == str(TRADING_AGENT_ID)


@pytest.mark.asyncio
async def test_cancel_with_other_bound_account_is_still_not_found():
    """共享账户下 agent 有多个绑定，但用错 account_id 撤单也不能穿透。"""
    repo, market = _setup()
    _bind(repo, TRADING_AGENT_ID, PERSONAL_ACCOUNT_ID)
    _bind(repo, TRADING_AGENT_ID, CONTEST_ACCOUNT_ID, default=False)
    order = await _buy_as(repo, market, TRADING_AGENT_ID)

    with pytest.raises(NotFound) as exc:
        await cancel_order(
            repo,
            _settings(),
            order.id,
            principal_id=OWNER_PRINCIPAL_ID,
            agent_id=TRADING_AGENT_ID,
            account_id=CONTEST_ACCOUNT_ID,
            now=NOW,
        )

    assert exc.value.code == "order.not_found"
    assert repo.orders[order.id].status is OrderStatus.SUBMITTED


@pytest.mark.asyncio
async def test_get_order_hides_other_agents_order_but_returns_agent_id():
    repo, market = _setup()
    _bind(repo, TRADING_AGENT_ID)
    order = await _buy_as(repo, market, TRADING_AGENT_ID)

    with pytest.raises(NotFound) as exc:
        await get_order_uc(
            repo, _settings(), order.id, principal_id=OWNER_PRINCIPAL_ID, agent_id=agent_uuid(3)
        )
    assert exc.value.code == "order.not_found"

    result = await get_order_uc(repo, _settings(), order.id, principal_id=OWNER_PRINCIPAL_ID, agent_id=TRADING_AGENT_ID)
    assert result.fact["id"] == order.id
    assert result.fact["agent_id"] == TRADING_AGENT_ID


@pytest.mark.asyncio
async def test_get_order_principal_only_path_enforced():
    repo, market = _setup()
    _bind(repo, TRADING_AGENT_ID)
    order = await _buy_as(repo, market, TRADING_AGENT_ID)

    own = await get_order_uc(repo, _settings(), order.id, principal_id=OWNER_PRINCIPAL_ID)
    assert own.fact["id"] == order.id

    with pytest.raises(NotFound):
        await get_order_uc(repo, _settings(), order.id, principal_id=principal_uuid(99))


# ------------------------------------------------- 账户维度（item 159）


def _add_contest_account(
    repo: FakeRepo, cash: str = "100000.00", *, account_id: UUID = CONTEST_ACCOUNT_ID
) -> None:
    repo.add_account(
        Account(
            id=account_id,
            principal_id=OWNER_PRINCIPAL_ID,
            initial_capital=Decimal(cash),
            cash=Decimal(cash),
            withdrawable_cash=Decimal(cash),
            source="contest",
            contest_id=1,
        )
    )
    # item 361：比赛账户默认给一个「赛期内」的比赛行，账户维度用例才不用关心闸门；
    # 锁定/未开赛/已结束的用例在 test_contest_account_lock.py 里显式覆盖。
    from app.trading.domain.ports import ContestTradeGate

    repo.contest_gates[1] = ContestTradeGate(
        contest_id=1,
        name="测试赛",
        status="running",
        start_date=date(2026, 11, 1),
        end_date=date(2026, 12, 31),
        settled_at=None,
    )


@pytest.mark.asyncio
async def test_default_account_prefers_personal_over_contest():
    """不传 account_id → 默认户是**个人户**，即使比赛户被标成 is_default。"""
    repo, market = _setup()
    _add_contest_account(repo)
    _bind(repo, TRADING_AGENT_ID, PERSONAL_ACCOUNT_ID, default=False)  # 个人户
    _bind(repo, TRADING_AGENT_ID, CONTEST_ACCOUNT_ID, default=True)  # 比赛户（仓库排序会把它排第一）

    order = await _buy_as(repo, market, TRADING_AGENT_ID)

    assert order.account_id == PERSONAL_ACCOUNT_ID
    assert repo.accounts[PERSONAL_ACCOUNT_ID].frozen_cash > 0
    assert repo.accounts[CONTEST_ACCOUNT_ID].frozen_cash == Decimal("0.00")


@pytest.mark.asyncio
async def test_only_contest_bound_requires_explicit_account_id():
    """只绑比赛户 → 不传 account_id 报 `account.required`；显式传则正常下单（item 376）。"""
    repo = FakeRepo()
    _add_contest_account(repo)
    market = FakeMarket(_quote())
    _bind(repo, TRADING_AGENT_ID, CONTEST_ACCOUNT_ID)

    with pytest.raises(InvalidArgument) as exc:
        await place_order(
            repo,
            market,
            _settings(),
            PlaceOrderCommand(
                code="600000",
                side="buy",
                price=Decimal("10.00"),
                qty=100,
                agent_id=TRADING_AGENT_ID,
            ),
            principal_id=OWNER_PRINCIPAL_ID,
            now=NOW,
        )
    assert exc.value.code == "account.required"
    assert exc.value.detail["account_ids"] == [str(CONTEST_ACCOUNT_ID)]

    result = await place_order(
        repo,
        market,
        _settings(),
        PlaceOrderCommand(
            code="600000",
            side="buy",
            price=Decimal("10.00"),
            qty=100,
            agent_id=TRADING_AGENT_ID,
            account_id=CONTEST_ACCOUNT_ID,
        ),
        principal_id=OWNER_PRINCIPAL_ID,
        now=NOW,
    )

    assert result.fact["account_id"] == CONTEST_ACCOUNT_ID
    assert result.fact["source"] == "contest"
    assert repo.accounts[CONTEST_ACCOUNT_ID].frozen_cash > 0


@pytest.mark.asyncio
async def test_get_order_with_other_account_id_is_not_found():
    """多账户下用错 account_id 查委托 → 404 `order.not_found`（不暴露单号存在）。"""
    repo, market = _setup()
    _add_contest_account(repo)
    _bind(repo, TRADING_AGENT_ID, PERSONAL_ACCOUNT_ID)
    _bind(repo, TRADING_AGENT_ID, CONTEST_ACCOUNT_ID, default=False)
    order = await _buy_as(repo, market, TRADING_AGENT_ID)

    with pytest.raises(NotFound) as exc:
        await get_order_uc(
            repo, _settings(), order.id, principal_id=OWNER_PRINCIPAL_ID, agent_id=TRADING_AGENT_ID, account_id=CONTEST_ACCOUNT_ID
        )
    assert exc.value.code == "order.not_found"

    result = await get_order_uc(
        repo, _settings(), order.id, principal_id=OWNER_PRINCIPAL_ID, agent_id=TRADING_AGENT_ID, account_id=PERSONAL_ACCOUNT_ID
    )
    assert result.fact["account_id"] == PERSONAL_ACCOUNT_ID
    assert result.fact["account_name"] == repo.accounts[PERSONAL_ACCOUNT_ID].name
    assert result.fact["source"] == "personal"


@pytest.mark.asyncio
async def test_place_and_cancel_echo_account_dimension():
    """下单/撤单响应顶层回显 account_name 与 source（嵌套 account 保持原样）。"""
    repo, market = _setup()
    _add_contest_account(repo)
    _bind(repo, TRADING_AGENT_ID, CONTEST_ACCOUNT_ID)

    result = await place_order(
        repo,
        market,
        _settings(),
        PlaceOrderCommand(
            code="600000",
            side="buy",
            price=Decimal("10.00"),
            qty=100,
            agent_id=TRADING_AGENT_ID,
            account_id=CONTEST_ACCOUNT_ID,
        ),
        principal_id=OWNER_PRINCIPAL_ID,
        now=NOW,
    )

    assert result.fact["account_id"] == CONTEST_ACCOUNT_ID
    assert result.fact["account_name"] == repo.accounts[CONTEST_ACCOUNT_ID].name
    assert result.fact["source"] == "contest"
    assert result.fact["account"]["contest_id"] == 1

    cancelled = await cancel_order(
        repo, _settings(), result.fact["id"], principal_id=OWNER_PRINCIPAL_ID, agent_id=TRADING_AGENT_ID, account_id=CONTEST_ACCOUNT_ID, now=NOW
    )
    assert cancelled.fact["account_id"] == CONTEST_ACCOUNT_ID
    assert cancelled.fact["source"] == "contest"


@pytest.mark.asyncio
async def test_revoked_binding_loses_order_access():
    repo, market = _setup()
    _bind(repo, TRADING_AGENT_ID)
    order = await _buy_as(repo, market, TRADING_AGENT_ID)
    repo.bindings[(TRADING_AGENT_ID, PERSONAL_ACCOUNT_ID)] = replace(repo.bindings[(TRADING_AGENT_ID, PERSONAL_ACCOUNT_ID)], revoked_at=NOW)

    with pytest.raises(NotFound):
        await cancel_order(
            repo, _settings(), order.id, principal_id=OWNER_PRINCIPAL_ID, agent_id=TRADING_AGENT_ID, now=NOW
        )
    assert repo.orders[order.id].status is OrderStatus.SUBMITTED


@pytest.mark.asyncio
async def test_idempotency_key_cannot_cross_accounts():
    """幂等键全局唯一：撞到别的账户的单必须拒，不能当成自己的重复单返回。"""
    repo, market = _setup()
    repo.add_account(
        Account(
            id=None,
            principal_id=OWNER_PRINCIPAL_ID,
            initial_capital=Decimal("100000.00"),
            cash=Decimal("100000.00"),
            withdrawable_cash=Decimal("100000.00"),
        )
    )
    _bind(repo, TRADING_AGENT_ID, PERSONAL_ACCOUNT_ID)
    _bind(repo, agent_uuid(3), account_uuid(2))
    key = "shared-key"

    first = await place_order(
        repo,
        market,
        _settings(),
        PlaceOrderCommand(
            code="600000",
            side="buy",
            price=Decimal("10.00"),
            qty=100,
            agent_id=TRADING_AGENT_ID,
            idempotency_key=key,
        ),
        principal_id=OWNER_PRINCIPAL_ID,
        now=NOW,
    )
    events_before = len(repo.events)
    audits_before = len(repo.audits)
    with pytest.raises(Conflict) as exc:
        await place_order(
            repo,
            market,
            _settings(),
            PlaceOrderCommand(
                code="600000",
                side="buy",
                price=Decimal("10.00"),
                qty=100,
                agent_id=agent_uuid(3),
                idempotency_key=key,
            ),
            principal_id=OWNER_PRINCIPAL_ID,
            now=NOW,
        )
    assert exc.value.code == "order.idempotency_conflict"
    # 跨账户 key 冲突不是业务拒单：与竞态分支一致，不写 order_rejected 事件/审计
    assert len(repo.events) == events_before
    assert len(repo.audits) == audits_before

    repeated = await place_order(
        repo,
        market,
        _settings(),
        PlaceOrderCommand(
            code="600000",
            side="buy",
            price=Decimal("10.00"),
            qty=100,
            agent_id=TRADING_AGENT_ID,
            idempotency_key=key,
        ),
        principal_id=OWNER_PRINCIPAL_ID,
        now=NOW,
    )
    assert repeated.fact["id"] == first.fact["id"]


@pytest.mark.asyncio
async def test_script_without_identity_keeps_access():
    """内部任务/脚本不带身份：与 resolve_account 的 dev 兜底一致，不额外收紧。"""
    repo, market = _setup()
    _bind(repo, TRADING_AGENT_ID)
    order = await _buy_as(repo, market, TRADING_AGENT_ID)

    assert await can_access_account(repo, 1) is True
    await cancel_order(repo, _settings(), order.id, now=NOW)
    assert repo.orders[order.id].status is OrderStatus.CANCELLED


# ------------------------------------------------ 上市初期无涨跌幅（item 190）


@pytest.mark.asyncio
async def test_place_order_allowed_when_no_price_limit():
    """北交所上市首日无涨跌幅：真实成交价不能按板块比例判越界拒单。"""
    repo, market = _setup()
    # item 275：板块闸门放进下单路径后，买北交所必须先给账户开通 bse
    repo.accounts[PERSONAL_ACCOUNT_ID].rules = AccountRules(allowed_boards=ALL_BOARDS)
    repo.securities["920067"] = Security("920067", "某北交所新股", "BJ", "bse", False, "listed")
    market._quote = replace(
        _quote(),
        code="920067",
        name="某北交所新股",
        price=Decimal("39.10"),
        prev_close=Decimal("23.52"),
        limit_up=None,
        limit_down=None,
    )
    result = await place_order(
        repo,
        market,
        _settings(),
        PlaceOrderCommand(code="920067", side="buy", price=Decimal("39.10"), qty=100),
        now=NOW,
    )
    assert result.fact["status"] == "submitted"
    assert repo.orders[1].code == "920067"


@pytest.mark.asyncio
async def test_place_order_rejected_when_limits_known_and_price_out_of_range():
    """回归对照：同样的价格，有涨跌幅时仍然按越界拒单。"""
    repo, market = _setup()
    repo.accounts[PERSONAL_ACCOUNT_ID].rules = AccountRules(allowed_boards=ALL_BOARDS)
    repo.securities["920067"] = Security("920067", "某北交所新股", "BJ", "bse", False, "listed")
    market._quote = replace(
        _quote(),
        code="920067",
        name="某北交所新股",
        price=Decimal("39.10"),
        prev_close=Decimal("23.52"),
        limit_up=Decimal("30.58"),
        limit_down=Decimal("16.46"),
    )
    with pytest.raises(InvalidArgument) as exc:
        await place_order(
            repo,
            market,
            _settings(),
            PlaceOrderCommand(code="920067", side="buy", price=Decimal("39.10"), qty=100),
            now=NOW,
        )
    assert exc.value.code == "risk.price_out_of_cage"
    assert repo.orders == {}


# --------------------------------------------------------------------------- 撮合卖单路径
# item 207：卖单分支 `fresh.frozen_qty` 抛 AttributeError，被 _run_once 的兜底吞成
# `000678:error`，导致撮合引擎从未成交过任何卖单。下面三条把这条支路钉住。


def _matcher(repo: FakeRepo, market: FakeMarket) -> OrderMatcher:
    @asynccontextmanager
    async def scope():
        yield repo

    return OrderMatcher(
        repo_scope=scope,
        market=market,
        settings=Settings(dev_principal_id=OWNER_PRINCIPAL_ID, matcher_force_session=True),
    )


async def _sell_setup(
    *, qty_total: int = 3000, qty_available: int = 3000, frozen_qty: int = 3000
) -> tuple[FakeRepo, int, Order]:
    """账户 1 持 000678 那类历史持仓：已挂一张卖单把 `frozen_qty` 冻住。"""
    repo = FakeRepo()
    account = repo.add_account(
        Account(
            id=None,
            principal_id=OWNER_PRINCIPAL_ID,
            initial_capital=Decimal("100000.00"),
            cash=Decimal("0.00"),
            withdrawable_cash=Decimal("0.00"),
        )
    )
    assert account.id is not None
    repo.positions[(account.id, "600000")] = Position(
        account_id=account.id,
        code="600000",
        qty_total=qty_total,
        qty_available=qty_available,
        frozen_qty=frozen_qty,
        cost_price=Decimal("9.0000"),
        last_price=Decimal("9.9000"),
    )
    order = Order(
        account_id=account.id,
        code="600000",
        side=Side.SELL,
        price=Decimal("9.50"),
        qty=qty_total,
        submitted_at=NOW,
    )
    await repo.add_order(order)
    assert order.id is not None
    return repo, account.id, order


def _sell_book(*bids: tuple[str, int]) -> BookView:
    return BookView(
        code="600000",
        bids=tuple(BookLevel(price=Decimal(p), qty=q) for p, q in bids),
        asks=(),
        ts=NOW,
        ingested_at=NOW,
        trade_date=TODAY,
        source="test",
    )


@pytest.mark.asyncio
async def test_sell_limit_below_market_fills():
    """卖单限价低于买盘 → 必须成交（回归 AttributeError: frozen_qty）。"""
    repo, account_id, order = await _sell_setup()
    book = _sell_book(("9.99", 2000), ("9.98", 1000))
    matcher = _matcher(repo, FakeMarket(_quote(), book))
    summary = MatchSummary()

    await matcher._apply(order=order, quote=_quote(), book=book, now=NOW, summary=summary)

    filled = repo.orders[order.id]
    assert filled.status is OrderStatus.FILLED
    assert filled.filled_qty == 3000
    assert summary.filled_orders == 1
    assert summary.filled_trades == 2
    assert summary.skipped == {}
    position = repo.positions[(account_id, "600000")]
    assert (position.qty_total, position.qty_available, position.frozen_qty) == (0, 0, 0)
    # 卖出成交款进账：两档成交额 29960 − 费用
    assert repo.accounts[account_id].cash > Decimal("29000.00")


@pytest.mark.asyncio
async def test_sell_never_oversells_when_only_part_frozen():
    """冻结只覆盖 2000 股时，本单最多卖 2000（min 上限生效，不吃别人的量）。"""
    repo, account_id, order = await _sell_setup(frozen_qty=2000)  # sellable = 1000
    book = _sell_book(("9.99", 9000))
    matcher = _matcher(repo, FakeMarket(_quote(), book))
    summary = MatchSummary()

    await matcher._apply(order=order, quote=_quote(), book=book, now=NOW, summary=summary)

    filled = repo.orders[order.id]
    assert filled.filled_qty == 2000
    assert filled.status is OrderStatus.PARTIAL
    position = repo.positions[(account_id, "600000")]
    assert (position.qty_total, position.frozen_qty) == (1000, 0)


@pytest.mark.asyncio
async def test_matcher_error_keeps_exception_type_in_summary():
    """撮合兜底不再只留一个 `error`：异常类型要进本轮 summary（页面/库里能查）。"""

    async def boom(*_args, **_kwargs):
        raise RuntimeError("boom")

    repo, _account_id, _order = await _sell_setup()
    repo.get_position = boom  # type: ignore[method-assign]
    matcher = _matcher(repo, FakeMarket(_quote(), _book()))

    summary = await matcher._run_once(now=NOW)

    assert summary.scanned == 1
    assert summary.skipped == {"600000:error:RuntimeError": 1}
    assert summary.filled_orders == 0


# ------------------------------------------------------- 贴板排队（item 209）


def _limit_up_quote(volume: int | None) -> QuoteView:
    return QuoteView(
        code="600000",
        name="浦发银行",
        price=Decimal("10.00"),
        prev_close=Decimal("9.09"),
        limit_up=Decimal("10.00"),
        limit_down=Decimal("8.18"),
        as_of=NOW,
        ingested_at=NOW,
        trade_date=TODAY,
        volume=volume,
    )


def _sealed_book(seal: int) -> BookView:
    return BookView(
        code="600000",
        bids=(BookLevel(Decimal("10.00"), seal),),
        asks=(),
        ts=NOW,
        ingested_at=NOW,
        trade_date=TODAY,
        source="test",
    )


async def _limit_up_buy_setup(volume: int = 1_000_000, *, repo=None):
    repo = repo if repo is not None else FakeRepo()
    repo.add_account(
        Account(
            id=None,
            principal_id=OWNER_PRINCIPAL_ID,
            initial_capital=Decimal("100000.00"),
            cash=Decimal("100000.00"),
            withdrawable_cash=Decimal("100000.00"),
        )
    )
    quote = _limit_up_quote(volume)
    market = FakeMarket(quote)
    await place_order(
        repo,
        market,
        _settings(),
        PlaceOrderCommand(code="600000", side="buy", price=Decimal("10.00"), qty=1000),
        now=NOW,
    )
    order = repo.orders[1]
    return repo, market, order


@pytest.mark.asyncio
async def test_limit_up_buy_enters_queue_and_persists_state():
    """贴板首轮只入队：记下封单量与累计成交基准，不成交。"""
    repo, _market, order = await _limit_up_buy_setup(volume=1_000_000)
    book = _sealed_book(1000)
    matcher = _matcher(repo, FakeMarket(_limit_up_quote(1_000_000), book))
    summary = MatchSummary()

    await matcher._apply(
        order=order, quote=_limit_up_quote(1_000_000), book=book, now=NOW, summary=summary
    )

    fresh = repo.orders[order.id]
    assert fresh.status is OrderStatus.SUBMITTED
    assert fresh.filled_qty == 0
    assert fresh.queue_ahead == 1000
    assert fresh.queue_ref_volume == 1_000_000
    assert fresh.queue_ref_seal == 1000
    assert fresh.queued_at == NOW
    assert summary.filled_orders == 0
    assert summary.skipped == {"600000:book.limit_up_queued": 1}
    assert summary.queue_progress[0]["queue_ahead"] == 1000


@pytest.mark.asyncio
async def test_limit_up_buy_fills_after_queue_is_consumed():
    """第二轮区间成交 2000 股吃掉前面 1000 股，剩余 1000 股成交在涨停价。"""
    repo, _market, order = await _limit_up_buy_setup(volume=1_000_000)
    book = _sealed_book(1000)
    matcher = _matcher(repo, FakeMarket(_limit_up_quote(1_000_000), book))
    await matcher._apply(
        order=order,
        quote=_limit_up_quote(1_000_000),
        book=book,
        now=NOW,
        summary=MatchSummary(),
    )

    # 同一盘口快照、累计成交量前移 2000 股：只靠成交量推进（盘口 30 秒才更新一次）
    quote = _limit_up_quote(1_002_000)
    summary = MatchSummary()
    fresh = repo.orders[order.id]
    await matcher._apply(order=fresh, quote=quote, book=book, now=NOW, summary=summary)

    filled = repo.orders[order.id]
    assert filled.status is OrderStatus.FILLED
    assert filled.filled_qty == 1000
    assert filled.queue_ahead == 0
    assert summary.filled_orders == 1
    assert summary.filled_trades == 1
    (trade,) = repo.trades
    assert trade.price == Decimal("10.00")
    assert repo.accounts[PERSONAL_ACCOUNT_ID].cash < Decimal("91000.00")
    assert repo.positions[(PERSONAL_ACCOUNT_ID, "600000")].qty_total == 1000


@pytest.mark.asyncio
async def test_limit_up_buy_without_volume_never_advances():
    """累计成交量拿不到 → 队列不推进（不猜 0），仍不成交。"""
    repo, _market, order = await _limit_up_buy_setup(volume=None)
    book = _sealed_book(1000)
    matcher = _matcher(repo, FakeMarket(_limit_up_quote(None), book))

    await matcher._apply(
        order=order, quote=_limit_up_quote(None), book=book, now=NOW, summary=MatchSummary()
    )
    await matcher._apply(
        order=repo.orders[order.id],
        quote=_limit_up_quote(None),
        book=book,
        now=NOW,
        summary=MatchSummary(),
    )

    fresh = repo.orders[order.id]
    assert fresh.status is OrderStatus.SUBMITTED
    assert fresh.queue_ahead == 1000
    assert fresh.queue_ref_volume is None


@pytest.mark.asyncio
async def test_queue_disabled_restores_plain_limit_up_skip():
    """关闸后回到旧口径：贴板只记 book.limit_up，不入队。"""
    repo, _market, order = await _limit_up_buy_setup(volume=1_000_000)

    @asynccontextmanager
    async def scope():
        yield repo

    book = _sealed_book(1000)
    matcher = OrderMatcher(
        repo_scope=scope,
        market=FakeMarket(_limit_up_quote(1_000_000), book),
        settings=Settings(
            dev_principal_id=OWNER_PRINCIPAL_ID, matcher_force_session=True, match_queue_enabled=False
        ),
    )
    summary = MatchSummary()
    await matcher._apply(
        order=order, quote=_limit_up_quote(1_000_000), book=book, now=NOW, summary=summary
    )

    fresh = repo.orders[order.id]
    assert fresh.queue_ahead is None
    assert fresh.status is OrderStatus.SUBMITTED
    assert summary.skipped == {"600000:book.limit_up": 1}


class _FeatureRepo(FakeRepo):
    """带贴板概率特征的假仓储：记录特征被读了几次。"""

    def __init__(self, features: FillFeatures) -> None:
        super().__init__()
        self.features = features
        self.feature_calls = 0

    async def load_fill_features(self, code, *, trade_date, now):
        self.feature_calls += 1
        return self.features


@pytest.mark.asyncio
async def test_fill_probability_gates_front_of_queue(monkeypatch):
    """排到队首但骰子没中 → 本轮不成交，队列位置保持 0、基准前移，下轮重抽。"""
    repo = _FeatureRepo(FillFeatures(seal_ratio=0.02, sealed_minutes=10))
    repo, _market, order = await _limit_up_buy_setup(volume=1_000_000, repo=repo)
    book = _sealed_book(1000)
    matcher = _matcher(repo, FakeMarket(_limit_up_quote(1_000_000), book))
    monkeypatch.setattr(
        "app.trading.domain.matching.bernoulli_uniform", lambda *_a, **_kw: 0.99
    )

    await matcher._apply(
        order=order,
        quote=_limit_up_quote(1_000_000),
        book=book,
        now=NOW,
        summary=MatchSummary(),
    )
    summary = MatchSummary()
    await matcher._apply(
        order=repo.orders[order.id],
        quote=_limit_up_quote(1_002_000),
        book=book,
        now=NOW,
        summary=summary,
    )

    fresh = repo.orders[order.id]
    assert fresh.status is OrderStatus.SUBMITTED
    assert fresh.filled_qty == 0
    assert fresh.queue_ahead == 0            # 位置没丢：下一轮仍在队首
    assert fresh.queue_ref_volume == 1_002_000
    assert repo.trades == []
    assert repo.feature_calls == 2
    assert summary.queue_progress[-1]["fill_probability"] == 0.08
    assert summary.queue_progress[-1]["fill_gated"] is True


@pytest.mark.asyncio
async def test_fill_probability_switch_off_is_deterministic_queue():
    """关掉概率模型 → 不读特征、排到就成交（纯确定性队列）。"""
    repo = _FeatureRepo(FillFeatures(seal_ratio=0.5, sealed_minutes=240))
    repo, _market, order = await _limit_up_buy_setup(volume=1_000_000, repo=repo)
    book = _sealed_book(1000)

    @asynccontextmanager
    async def scope():
        yield repo

    matcher = OrderMatcher(
        repo_scope=scope,
        market=FakeMarket(_limit_up_quote(1_000_000), book),
        settings=Settings(
            dev_principal_id=OWNER_PRINCIPAL_ID,
            matcher_force_session=True,
            match_fill_probability_enabled=False,
        ),
    )
    await matcher._apply(
        order=order,
        quote=_limit_up_quote(1_000_000),
        book=book,
        now=NOW,
        summary=MatchSummary(),
    )
    await matcher._apply(
        order=repo.orders[order.id],
        quote=_limit_up_quote(1_002_000),
        book=book,
        now=NOW,
        summary=MatchSummary(),
    )

    fresh = repo.orders[order.id]
    assert repo.feature_calls == 0
    assert fresh.status is OrderStatus.FILLED
    assert fresh.filled_qty == 1000
