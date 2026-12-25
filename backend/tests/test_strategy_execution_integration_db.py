"""S3 实盘策略执行真实 PG 闭环集成测试（item 641 复核补充）。

覆盖设计 §10 S3 Done means 的「真实链路」：真实 `StrategyRuleRunner` +
`StrategyRuleLiveExecutor` + 真实 `place_order`（三列/held/origin=strategy/
priority=50/trial 三件套/protect）→ 真实 `OrderMatcher._apply` → `settle_fills`
→ `strategy_fill` / `strategy_position` / `oms_trade` / `oms_position` /
`capital_account` 账本；真实 `TriggerEngine.run_once` 保护 OCO 子单继承三列；
成交前守卫 fail-closed（paused drain-only 放行 vs 账户开关启用拒绝并撤单 +
`fill_rejected`）；账户开关 API 撤该账户所有未成交策略 BUY（含 paused）且
撤单失败不丢开关。
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import text

from app.core.config import settings
from app.shared.infra.db import session_scope
from app.shared.kernel.jwt import encode_token
from app.shared.kernel.time import CN_TZ
from app.strategy.application.rule_live import StrategyRuleLiveExecutor
from app.strategy.application.rule_runner import StrategyRuleRunner
from app.strategy.domain.rule_features import FEATURE_CATALOG_VERSION
from app.strategy.domain.rule_gate import signal_idempotency_key
from app.strategy.domain.rule_spec import DSL_VERSION
from app.strategy.infrastructure.models import (
    StrategyRuleRow,
    StrategyRuleVersionRow,
)
from app.strategy.infrastructure.strategy_execution_guard import (
    SqlStrategyExecutionGuard,
)
from app.trading.application.matching import MatchSummary, OrderMatcher
from app.trading.application.trigger_engine import TriggerEngine
from app.trading.domain.models import BookLevel, BookView, QuoteView
from app.trading.infrastructure.container import _guarded_repo_scope
from tests.test_role_gate_db import GateFixture, _create, _drop
from tests.test_trial_budget_order_flow_db import (
    CODE,
    _create_budget,
    _create_playbook,
    _load_order,
    _pin_session,
    _seed_security,
)

LOOP_SCOPE = "session"
pytestmark = pytest.mark.asyncio(loop_scope=LOOP_SCOPE)

NOW = datetime(2026, 11, 19, 2, 0, tzinfo=UTC)  # 10:00 北京时间
REVISION = "20261316_strategy_execution"


def _spec(
    *,
    budget_id: int,
    playbook_key: str,
    playbook_version: int,
    protect: bool = True,
) -> dict[str, Any]:
    spec: dict[str, Any] = {
        "schema_version": 1,
        "dsl_version": DSL_VERSION,
        "feature_catalog_version": FEATURE_CATALOG_VERSION,
        "universe": {"codes": [CODE]},
        "entry": {
            "window": {"start": "09:35", "end": "14:55"},
            "when": {"feature": "ret_30s", "op": "gt", "value": 0.5},
            "sizing_pct": 10,
            "price_offset_bps": 0,
            "cooldown_seconds": 300,
        },
        "exit": {"time": "14:50", "price_offset_bps": 0, "cooldown_seconds": 60},
        "limits": {
            "max_entries_per_day": 3,
            "max_entries_per_code_per_day": 1,
            "max_orders_per_day": 6,
            "max_rejects_per_day": 5,
        },
        "binding": {
            "budget_id": budget_id,
            "playbook_key": playbook_key,
            "playbook_version": playbook_version,
        },
    }
    if protect:
        spec["protect"] = {"stop_loss_pct": 5, "take_profit_pct": 10}
    return spec


class _FixedMarket:
    """固定时钟行情替身：quote/book 与 `_apply(now=NOW)` 同一时点。"""

    def __init__(
        self,
        *,
        price: Decimal,
        as_of: datetime = NOW,
        bid: Decimal | None = None,
        ask: Decimal | None = None,
        bid_qty: int = 5000,
        ask_qty: int = 5000,
    ) -> None:
        self.price = price
        self.quote_view = QuoteView(
            code=CODE,
            name="浦发银行",
            price=price,
            prev_close=Decimal("10.00"),
            limit_up=Decimal("11.00"),
            limit_down=Decimal("9.00"),
            as_of=as_of,
            ingested_at=as_of,
            trade_date=as_of.astimezone(CN_TZ).date(),
        )
        bid_price = bid if bid is not None else price
        ask_price = ask if ask is not None else price
        self.book_view = BookView(
            code=CODE,
            bids=(BookLevel(bid_price, bid_qty),),
            asks=(BookLevel(ask_price, ask_qty),),
            ts=as_of,
            ingested_at=as_of,
            trade_date=as_of.astimezone(CN_TZ).date(),
            source="test",
        )

    async def quote(self, code: str) -> QuoteView:
        return self.quote_view

    async def quote_for(self, code: str) -> QuoteView:
        return self.quote_view

    async def book(self, code: str) -> BookView:
        return self.book_view

    async def quotes(self, codes: list[str]) -> dict[str, QuoteView]:
        return {c: self.quote_view for c in codes}


class _FixedRing:
    def __init__(self, entries: list[Any]) -> None:
        self._entries = entries
        self.last_frame = SimpleNamespace(seq=entries[-1].seq if entries else 1)

    def latest(self, code: str) -> Any | None:
        return self._entries[-1] if self._entries else None

    def series(self, code: str, limit: int | None = None) -> tuple[Any, ...]:
        items = tuple(self._entries)
        return items[-limit:] if limit else items


def _entries(
    *,
    price: Decimal = Decimal("10.00"),
    prev_price: Decimal = Decimal("9.80"),
    bid: Decimal | None = None,
    ask: Decimal | None = None,
    ts: datetime = NOW,
) -> list[Any]:
    prev_ts = ts - timedelta(seconds=30)
    bid_price = bid if bid is not None else price
    ask_price = ask if ask is not None else price
    book = SimpleNamespace(
        best_bid=SimpleNamespace(price=bid_price),
        best_ask=SimpleNamespace(price=ask_price),
        imbalance=None,
        spread_bps=None,
        bids=(),
        asks=(),
    )

    def tick(at: datetime, px: Decimal, change: Decimal) -> Any:
        return SimpleNamespace(
            code=CODE,
            price=px,
            change_pct=change,
            volume=12000,
            high=max(px, Decimal("10.50")),
            low=min(px, Decimal("9.60")),
            limit_up=Decimal("11.00"),
            limit_down=Decimal("9.00"),
            amount=px * Decimal(12000),
            source="test",
            as_of=at,
        )

    return [
        SimpleNamespace(
            seq=1,
            trade_date=prev_ts.astimezone(CN_TZ).date(),
            ts=prev_ts,
            as_of=prev_ts,
            tick=tick(prev_ts, prev_price, Decimal(0)),
            book=book,
        ),
        SimpleNamespace(
            seq=2,
            trade_date=ts.astimezone(CN_TZ).date(),
            ts=ts,
            as_of=ts,
            tick=tick(ts, price, Decimal("2.0")),
            book=book,
        ),
    ]


async def _seed_rule(
    fixture: GateFixture,
    spec: dict[str, Any],
    *,
    status: str = "active",
    budget_id: int,
    playbook_key: str,
    playbook_version: int,
) -> tuple[int, int, str]:
    rule_key = f"s3rt{uuid.uuid4().hex[:8]}"
    async with session_scope() as session:
        rule = StrategyRuleRow(
            rule_key=rule_key,
            name="集成策略规则",
            account_id=fixture.account_id,
            agent_id=fixture.agent_id,
            user_id=fixture.owner_user_id,
            created_by_type="owner",
            created_by_actor_id=f"user:{fixture.owner_user_id}",
            current_version=1,
            status=status,
            created_at=NOW,
            updated_at=NOW,
        )
        session.add(rule)
        await session.flush()
        version = StrategyRuleVersionRow(
            rule_id=rule.id,
            version=1,
            status=status,
            spec=spec,
            spec_hash="a" * 64,
            trial_budget_id=budget_id,
            playbook_key=playbook_key,
            playbook_version=playbook_version,
            validated_at=NOW,
            activated_at=NOW if status == "active" else None,
            created_at=NOW,
            updated_at=NOW,
        )
        session.add(version)
        await session.execute(
            text("UPDATE agent SET autoexec_enabled = true WHERE id = :aid"),
            {"aid": fixture.agent_id},
        )
        await session.commit()
        return int(rule.id), int(version.id), rule_key


async def _run_tick(market: _FixedMarket, ring: _FixedRing) -> dict[str, Any]:
    executor = StrategyRuleLiveExecutor(
        session_scope=session_scope,
        trading_scope=_guarded_repo_scope,
        market=market,
        settings=settings,
        clock=lambda: NOW,
        protection_health=lambda: {"stale": False},
    )
    runner = StrategyRuleRunner(
        session_scope,
        ring_provider=lambda: ring,
        settings=settings,
        clock=lambda: NOW,
        live_executor=executor,
        temperature_provider=None,
    )
    return await runner.run_tick()


async def _row(sql: str, params: dict[str, Any]) -> dict[str, Any]:
    async with session_scope() as session:
        return dict((await session.execute(text(sql), params)).mappings().one())


async def _rows(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
    async with session_scope() as session:
        return [dict(r) for r in (await session.execute(text(sql), params)).mappings().all()]


@pytest_asyncio.fixture(loop_scope=LOOP_SCOPE)
async def strategy_env(
    api_client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[dict[str, Any]]:
    trading_agent = await _create("s3rt", kind="trading")
    _pin_session(monkeypatch)
    monkeypatch.setattr(settings, "strategy_rules_enabled", True)
    monkeypatch.setattr(settings, "quote_stream_enabled", True)
    monkeypatch.setattr(settings, "protection_enabled", True)
    await _seed_security()
    key = await _create_playbook(api_client, trading_agent)
    budget_id = await _create_budget(api_client, trading_agent, key)
    pv = int(
        (
            await _row(
                "SELECT playbook_version FROM trial_budget WHERE id = :bid",
                {"bid": budget_id},
            )
        )["playbook_version"]
    )
    created: dict[str, Any] = {
        "fixture": trading_agent,
        "market": _FixedMarket(price=Decimal("10.00")),
        "ring": _FixedRing(_entries()),
        "budget_id": budget_id,
        "playbook_key": key,
        "playbook_version": pv,
        "rule_keys": [],
        "version_ids": [],
    }
    try:
        yield created
    finally:
        async with session_scope() as session:
            for vid in created["version_ids"]:
                await session.execute(
                    text("DELETE FROM strategy_rule_version WHERE id = :vid"), {"vid": vid}
                )
            for rk in created["rule_keys"]:
                await session.execute(
                    text("DELETE FROM strategy_rule WHERE rule_key = :rk"), {"rk": rk}
                )
            await session.execute(
                text("DELETE FROM strategy_account_switch WHERE account_id = :aid"),
                {"aid": trading_agent.account_id},
            )
            await session.execute(
                text(
                    "DELETE FROM audit_log WHERE action LIKE 'strategy.rule.%' "
                    "AND (detail->>'account_id' = :aid OR detail->>'rule_key' = ANY(:rks))"
                ),
                {"aid": str(trading_agent.account_id), "rks": created["rule_keys"]},
            )
            await session.execute(
                text(
                    "DELETE FROM audit_log WHERE action = 'strategy.account_switch.set' "
                    "AND subject_id = :aid"
                ),
                {"aid": str(trading_agent.account_id)},
            )
            for sql, params in [
                ("DELETE FROM trial_budget_trade WHERE account_id = :aid", {"aid": trading_agent.account_id}),
                (
                    (
                        "DELETE FROM trial_budget_event WHERE budget_id IN "
                        "(SELECT id FROM trial_budget WHERE account_id = :aid)"
                    ),
                    {"aid": trading_agent.account_id},
                ),
                ("DELETE FROM trial_budget WHERE account_id = :aid", {"aid": trading_agent.account_id}),
                ("DELETE FROM oms_ledger WHERE account_id = :aid", {"aid": trading_agent.account_id}),
                ("DELETE FROM oms_trade WHERE account_id = :aid", {"aid": trading_agent.account_id}),
                ("DELETE FROM oms_order_trigger WHERE account_id = :aid", {"aid": trading_agent.account_id}),
                ("DELETE FROM oms_order_reject WHERE account_id = :aid", {"aid": trading_agent.account_id}),
                ("DELETE FROM oms_order WHERE account_id = :aid", {"aid": trading_agent.account_id}),
                ("DELETE FROM oms_position WHERE account_id = :aid", {"aid": trading_agent.account_id}),
                (
                    "DELETE FROM audit_log WHERE actor_id = :aid AND action IN ('place_order','replace_order')",
                    {"aid": str(trading_agent.agent_id)},
                ),
                (
                    (
                        "DELETE FROM audit_log WHERE subject_type = 'trial_budget' AND subject_id IN "
                        "(SELECT id::text FROM trial_budget WHERE account_id = :aid)"
                    ),
                    {"aid": trading_agent.account_id},
                ),
                ("DELETE FROM event WHERE payload->>'agent_id' = :aid", {"aid": str(trading_agent.agent_id)}),
            ]:
                await session.execute(text(sql), params)
            await session.commit()
        await _drop(trading_agent)


async def _seed(env: dict[str, Any], *, protect: bool = True, status: str = "active") -> tuple[int, int, str]:
    fixture: GateFixture = env["fixture"]
    spec = _spec(
        budget_id=env["budget_id"],
        playbook_key=env["playbook_key"],
        playbook_version=env["playbook_version"],
        protect=protect,
    )
    rule_id, version_id, rule_key = await _seed_rule(
        fixture,
        spec,
        status=status,
        budget_id=env["budget_id"],
        playbook_key=env["playbook_key"],
        playbook_version=env["playbook_version"],
    )
    env["rule_keys"].append(rule_key)
    env["version_ids"].append(version_id)
    return rule_id, version_id, rule_key


async def _apply(market: _FixedMarket, order_id: int) -> MatchSummary:
    matcher = OrderMatcher(
        repo_scope=_guarded_repo_scope,
        market=market,  # type: ignore[arg-type]
        settings=settings,
        calendar=None,
    )
    summary = MatchSummary()
    await matcher._apply(
        order=await _load_order(order_id),
        quote=market.quote_view,
        book=market.book_view,
        now=NOW,
        summary=summary,
    )
    return summary


async def test_live_entry_fills_attributes_and_oco_child_inherits(
    strategy_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """真实 runner → place_order → matcher 成交 → strategy_fill/position/账本；
    保护 OCO 子单继承三列并由 trigger_engine 真实触发成交。"""
    fixture: GateFixture = strategy_env["fixture"]
    rule_id, version_id, _rk = await _seed(strategy_env, protect=True)
    market: _FixedMarket = strategy_env["market"]
    ring: _FixedRing = strategy_env["ring"]

    result = await _run_tick(market, ring)
    assert result["status"] == "ok", result
    assert result["placed"] == 1, result
    assert result["auto_stopped"] == 0, result

    orders = await _rows(
        "SELECT * FROM oms_order WHERE account_id = :aid ORDER BY id",
        {"aid": fixture.account_id},
    )
    assert len(orders) == 1
    order = orders[0]
    assert order["strategy_rule_id"] == rule_id
    assert order["strategy_version_id"] == version_id
    assert order["strategy_signal_id"] is not None
    assert order["origin"] == "strategy"
    assert order["priority"] == 50
    assert order["trial_budget_id"] == strategy_env["budget_id"]
    assert order["playbook_key"] == strategy_env["playbook_key"]
    assert order["playbook_version"] == strategy_env["playbook_version"]
    assert order["side"] == "buy"
    assert order["qty"] == 1000
    assert order["status"] == "submitted"

    signal = await _row(
        "SELECT * FROM strategy_signal WHERE id = :sid",
        {"sid": order["strategy_signal_id"]},
    )
    assert signal["status"] == "placed"
    assert signal["order_id"] == order["id"]
    assert signal["leg"] == "b"
    assert signal["mode"] == "live"
    assert signal["idempotency_key"] == signal_idempotency_key(
        version_id=version_id,
        code=CODE,
        trade_date=NOW.astimezone(CN_TZ).date(),
        fire_seq=signal["fire_seq"],
        leg="b",
    )
    # D：as_of 取帧时间而非评估时间
    assert signal["as_of"] == NOW

    # 真实撮合成交
    await _apply(market, int(order["id"]))
    filled = await _row("SELECT * FROM oms_order WHERE id = :id", {"id": order["id"]})
    assert filled["status"] == "filled"
    assert filled["filled_qty"] == 1000
    assert filled["strategy_rule_id"] == rule_id
    assert filled["strategy_version_id"] == version_id

    buy_trade = await _row(
        "SELECT * FROM oms_trade WHERE order_id = :oid", {"oid": order["id"]}
    )
    assert buy_trade["side"] == "buy"
    assert buy_trade["qty"] == 1000
    assert Decimal(buy_trade["price"]) == Decimal("10.00")

    fill = await _row(
        "SELECT * FROM strategy_fill WHERE version_id = :vid", {"vid": version_id}
    )
    assert fill["trade_id"] == buy_trade["id"]
    assert fill["order_id"] == order["id"]
    assert fill["rule_id"] == rule_id
    assert fill["signal_id"] == order["strategy_signal_id"]
    assert fill["side"] == "buy"
    assert fill["qty"] == 1000
    assert Decimal(fill["amount"]) == Decimal(buy_trade["amount"])
    assert Decimal(fill["fee"]) == Decimal(buy_trade["fee"])
    assert fill["realized_pnl"] is None

    pos = await _row(
        "SELECT * FROM strategy_position WHERE version_id = :vid", {"vid": version_id}
    )
    assert pos["qty"] == 1000
    expected_avg = (
        (Decimal(fill["amount"]) + Decimal(fill["fee"])) / Decimal(1000)
    ).quantize(Decimal("0.0001"))
    assert Decimal(pos["avg_cost"]) == expected_avg

    oms_pos = await _row(
        "SELECT * FROM oms_position WHERE account_id = :aid AND code = :c",
        {"aid": fixture.account_id, "c": CODE},
    )
    assert oms_pos["qty_total"] == 1000
    account = await _row(
        "SELECT * FROM capital_account WHERE id = :aid", {"aid": fixture.account_id}
    )
    assert Decimal(account["frozen_cash"]) == Decimal(0)
    assert Decimal(account["cash"]) == Decimal(100000) - Decimal(fill["amount"]) - Decimal(fill["fee"])
    ledger = await _rows(
        "SELECT * FROM oms_ledger WHERE account_id = :aid ORDER BY id",
        {"aid": fixture.account_id},
    )
    assert len(ledger) >= 2

    # ---- 保护 OCO 子单：BUY 成交后触发器 armed ----
    triggers = await _rows(
        "SELECT * FROM oms_order_trigger WHERE parent_order_id = :pid ORDER BY id",
        {"pid": order["id"]},
    )
    assert len(triggers) == 2
    assert {t["status"] for t in triggers} == {"armed"}
    assert all(t["side"] == "sell" for t in triggers)

    # T+1 解冻（次日可卖），价格跌破止损价 9.50 → trigger_engine 真实触发
    async with session_scope() as session:
        await session.execute(
            text(
                "UPDATE oms_position SET qty_available = qty_total "
                "WHERE account_id = :aid AND code = :c"
            ),
            {"aid": fixture.account_id, "c": CODE},
        )
        await session.commit()
    crash = _FixedMarket(price=Decimal("9.05"))
    engine = TriggerEngine(_guarded_repo_scope, crash, settings, calendar=None)  # type: ignore[arg-type]
    trigger_run = await engine.run_once(now=NOW)
    assert trigger_run.fired == 1, trigger_run

    children = await _rows(
        "SELECT * FROM oms_order WHERE account_id = :aid AND parent_trigger_id IS NOT NULL",
        {"aid": fixture.account_id},
    )
    assert len(children) == 1
    child = children[0]
    assert child["origin"] == "risk_trigger"
    assert child["side"] == "sell"
    assert child["qty"] == 1000
    assert child["strategy_rule_id"] == rule_id
    assert child["strategy_version_id"] == version_id
    assert child["strategy_signal_id"] == order["strategy_signal_id"]
    assert child["trial_budget_id"] == strategy_env["budget_id"]

    # 子单成交 → 卖出归因写 strategy_fill / 更新 strategy_position（清仓）
    await _apply(crash, int(child["id"]))
    sell_trade = await _row(
        "SELECT * FROM oms_trade WHERE order_id = :oid", {"oid": child["id"]}
    )
    fill_rows = await _rows(
        "SELECT * FROM strategy_fill WHERE version_id = :vid ORDER BY id",
        {"vid": version_id},
    )
    assert len(fill_rows) == 2
    sell_fill = fill_rows[1]
    assert sell_fill["trade_id"] == sell_trade["id"]
    assert sell_fill["side"] == "sell"
    assert sell_fill["qty"] == 1000
    assert sell_fill["signal_id"] == order["strategy_signal_id"]
    realized = Decimal(sell_fill["realized_pnl"])
    expected_realized = (
        Decimal(sell_fill["amount"])
        - Decimal(sell_fill["fee"])
        - Decimal(1000) * expected_avg
    ).quantize(Decimal("0.01"))
    assert realized == expected_realized
    assert realized < 0

    pos2 = await _row(
        "SELECT * FROM strategy_position WHERE version_id = :vid", {"vid": version_id}
    )
    assert pos2["qty"] == 0
    assert Decimal(pos2["avg_cost"]) == Decimal(0)
    daily = await _row(
        "SELECT * FROM strategy_daily_state WHERE version_id = :vid", {"vid": version_id}
    )
    assert daily["entries"] == 1
    assert daily["orders"] == 1


async def test_paused_drain_only_allows_fill_but_account_switch_rejects(
    strategy_env: dict[str, Any],
) -> None:
    """§5.6 / §5.5：paused drain-only 在途 BUY 可成交；账户开关启用后成交前守卫
    fail-closed（撤单 + fill_rejected + 不落 strategy_fill/持仓变化）。"""
    fixture: GateFixture = strategy_env["fixture"]
    market: _FixedMarket = strategy_env["market"]
    ring: _FixedRing = strategy_env["ring"]

    # 子用例 1：paused + 开关关闭 → 在途 BUY 成交（drain-only）
    _rule_id, version_id, _ = await _seed(strategy_env, protect=False)
    result = await _run_tick(market, ring)
    assert result["placed"] == 1, result
    order = await _row(
        "SELECT * FROM oms_order WHERE account_id = :aid", {"aid": fixture.account_id}
    )
    async with session_scope() as session:
        await session.execute(
            text("UPDATE strategy_rule_version SET status = 'paused' WHERE id = :vid"),
            {"vid": version_id},
        )
        await session.commit()
    await _apply(market, int(order["id"]))
    filled = await _row("SELECT * FROM oms_order WHERE id = :id", {"id": order["id"]})
    assert filled["status"] == "filled"
    fills = await _rows(
        "SELECT * FROM strategy_fill WHERE version_id = :vid", {"vid": version_id}
    )
    assert len(fills) == 1

    # 子用例 2：新开一次（独立 fixture）paused + 账户开关启用 → 拒成交
    # 由下方独立测试覆盖，避免同租户状态互扰。


async def test_paused_with_account_switch_fails_closed_before_fill(
    strategy_env: dict[str, Any],
) -> None:
    fixture: GateFixture = strategy_env["fixture"]
    market: _FixedMarket = strategy_env["market"]
    ring: _FixedRing = strategy_env["ring"]
    _rule_id, version_id, _ = await _seed(strategy_env, protect=False)
    result = await _run_tick(market, ring)
    assert result["placed"] == 1, result
    order = await _row(
        "SELECT * FROM oms_order WHERE account_id = :aid", {"aid": fixture.account_id}
    )
    async with session_scope() as session:
        await session.execute(
            text("UPDATE strategy_rule_version SET status = 'paused' WHERE id = :vid"),
            {"vid": version_id},
        )
        await session.execute(
            text(
                "INSERT INTO strategy_account_switch "
                "(account_id, enabled, reason, by_type, by_actor_id, updated_at) "
                "VALUES (:aid, true, '止血', 'owner', :actor, :now) "
                "ON CONFLICT (account_id) DO UPDATE SET enabled = true"
            ),
            {"aid": fixture.account_id, "actor": str(fixture.owner_user_id), "now": NOW},
        )
        await session.commit()

    await _apply(market, int(order["id"]))
    after = await _row("SELECT * FROM oms_order WHERE id = :id", {"id": order["id"]})
    assert after["status"] == "cancelled"
    assert after["filled_qty"] == 0
    trades = await _rows(
        "SELECT * FROM oms_trade WHERE order_id = :oid", {"oid": order["id"]}
    )
    assert trades == []
    fills = await _rows(
        "SELECT * FROM strategy_fill WHERE version_id = :vid", {"vid": version_id}
    )
    assert fills == []
    pos = await _rows(
        "SELECT * FROM strategy_position WHERE version_id = :vid", {"vid": version_id}
    )
    assert pos == []
    skip = await _row(
        "SELECT * FROM strategy_skip_stat WHERE version_id = :vid AND reason = 'fill_rejected'",
        {"vid": version_id},
    )
    assert skip["count"] >= 1
    assert skip["sample"]["version_status"] == "account_switch"


async def test_account_switch_api_cancels_open_strategy_buy_for_paused_version(
    api_client: AsyncClient,
    strategy_env: dict[str, Any],
) -> None:
    """开启账户开关（真实 API）必须 best-effort 撤该账户所有未成交策略 BUY（含 paused），
    且开关状态持久化、fact/审计可查。"""
    fixture: GateFixture = strategy_env["fixture"]
    market: _FixedMarket = strategy_env["market"]
    ring: _FixedRing = strategy_env["ring"]
    _rule_id, version_id, _ = await _seed(strategy_env, protect=False)
    result = await _run_tick(market, ring)
    assert result["placed"] == 1, result
    order = await _row(
        "SELECT * FROM oms_order WHERE account_id = :aid", {"aid": fixture.account_id}
    )
    async with session_scope() as session:
        await session.execute(
            text("UPDATE strategy_rule_version SET status = 'paused' WHERE id = :vid"),
            {"vid": version_id},
        )
        await session.commit()

    # 用户 JWT 在「名下有活跃 agent」时会解析成 agent 凭证；账户开关写口要求
    # owner 身份，先把该临时 agent 置停用（写接口回退 owner actor）。
    async with session_scope() as session:
        await session.execute(
            text("UPDATE agent SET status = 'disabled' WHERE id = :aid"),
            {"aid": fixture.agent_id},
        )
        await session.commit()
    token, _ = encode_token(
        subject=fixture.owner_principal_id,
        claims={"uid": str(fixture.owner_user_id), "name": "owner"},
        secret=settings.user_jwt_secret,
        ttl_hours=1,
    )
    resp = await api_client.put(
        f"/api/v1/strategy/account-switches/{fixture.account_id}",
        headers={"Authorization": f"Bearer {token}"},
        json={"enabled": True, "reason": "账户止血"},
    )
    assert resp.status_code == 200, resp.text
    fact = resp.json()["data"]["fact"]
    assert fact["account_switch"]["enabled"] is True
    assert fact["cancelled_orders"] == 1

    switch = await _row(
        "SELECT * FROM strategy_account_switch WHERE account_id = :aid",
        {"aid": fixture.account_id},
    )
    assert switch["enabled"] is True
    after = await _row("SELECT * FROM oms_order WHERE id = :id", {"id": order["id"]})
    assert after["status"] == "cancelled"
    assert Decimal(after["filled_qty"]) == Decimal(0)
    # 撤单释放冻结
    account = await _row(
        "SELECT * FROM capital_account WHERE id = :aid", {"aid": fixture.account_id}
    )
    assert Decimal(account["frozen_cash"]) == Decimal(0)
    audits = await _rows(
        "SELECT * FROM audit_log WHERE action = 'strategy.account_switch.set' AND subject_id = :aid",
        {"aid": str(fixture.account_id)},
    )
    assert len(audits) == 1


async def test_account_switch_persists_when_cancel_raises(
    api_client: AsyncClient,
    strategy_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """撤单异常不得回滚开关落库：开关已 enabled、gap 可观测、订单仍在途（守卫仍 fail-closed）。"""
    fixture: GateFixture = strategy_env["fixture"]
    market: _FixedMarket = strategy_env["market"]
    ring: _FixedRing = strategy_env["ring"]
    _rule_id, version_id, _ = await _seed(strategy_env, protect=False)
    result = await _run_tick(market, ring)
    assert result["placed"] == 1, result
    order = await _row(
        "SELECT * FROM oms_order WHERE account_id = :aid", {"aid": fixture.account_id}
    )
    async with session_scope() as session:
        await session.execute(
            text("UPDATE strategy_rule_version SET status = 'paused' WHERE id = :vid"),
            {"vid": version_id},
        )
        await session.commit()

    async def boom(self: Any, **kwargs: Any) -> list[int]:
        raise RuntimeError("cancel backend down")

    monkeypatch.setattr(
        SqlStrategyExecutionGuard, "cancel_account_open_buy_orders", boom
    )
    # 用户 JWT 在「名下有活跃 agent」时会解析成 agent 凭证；账户开关写口要求
    # owner 身份，先把该临时 agent 置停用（写接口回退 owner actor）。
    async with session_scope() as session:
        await session.execute(
            text("UPDATE agent SET status = 'disabled' WHERE id = :aid"),
            {"aid": fixture.agent_id},
        )
        await session.commit()
    token, _ = encode_token(
        subject=fixture.owner_principal_id,
        claims={"uid": str(fixture.owner_user_id), "name": "owner"},
        secret=settings.user_jwt_secret,
        ttl_hours=1,
    )
    resp = await api_client.put(
        f"/api/v1/strategy/account-switches/{fixture.account_id}",
        headers={"Authorization": f"Bearer {token}"},
        json={"enabled": True, "reason": "止血"},
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert data["fact"]["account_switch"]["enabled"] is True
    assert data["gap"] and "撤" in data["gap"]

    switch = await _row(
        "SELECT * FROM strategy_account_switch WHERE account_id = :aid",
        {"aid": fixture.account_id},
    )
    assert switch["enabled"] is True
    after = await _row("SELECT * FROM oms_order WHERE id = :id", {"id": order["id"]})
    assert after["status"] == "submitted"

    # 即便撤单没做成，成交前守卫仍 fail-closed
    await _apply(market, int(order["id"]))
    after2 = await _row("SELECT * FROM oms_order WHERE id = :id", {"id": order["id"]})
    assert after2["status"] == "cancelled"
    trades = await _rows(
        "SELECT * FROM oms_trade WHERE order_id = :oid", {"oid": order["id"]}
    )
    assert trades == []
