"""策略规则实盘执行循环（item 641 S3）——fake repo / fake facts / fake 下单。

覆盖设计 §6.2–§6.5、§5.5–§5.8、§11 验收项：

- 入场 placed：认领 → place_order（origin/session_access/priority/trial 三件套/三列/protect/幂等键）→ 回写；
- 拒单分类：DomainError 映射 auto_stop（`trial_budget_inactive` 等）、非 DomainError → `order_error`；
- `rejects_limit`：超时 claimed 恢复（查到单补 placed、查不到记 `claim_unknown`）达阈值自动停用；
- 重复认领（duplicate）→ order_in_flight skip，不重复下单；
- 窗口外 `window_closed` 只走退出；`t1_locked` / `limit_down` / `no_position`；
- 五层总闸：kill_switch / account_switch skip（不改版本状态）；预检五类自动停用；
- 自动停用失败撤单（`auto_stop_cancel_failed`）不阻塞状态落库；
- runner 注入 live_executor 时每拍把 active 版本交给实盘执行器并合并统计。
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest

from app.core.config import Settings
from app.shared.kernel.errors import Conflict
from app.shared.kernel.result import ok
from app.strategy.application.rule_live import StrategyRuleLiveExecutor
from app.strategy.application.rule_runner import StrategyRuleRunner
from app.strategy.domain.rule import StrategyRule, StrategyRuleVersion
from app.strategy.domain.rule_gate import signal_idempotency_key
from app.strategy.domain.rule_spec import DSL_VERSION

NOW = datetime(2026, 11, 20, 2, 0, tzinfo=UTC)  # 10:00 北京时间
TRADE_DATE = date(2026, 11, 20)
ACCOUNT_ID = uuid4()
AGENT_ID = uuid4()
USER_ID = uuid4()


def _spec(
    *,
    codes: list[str] | None = None,
    entry_when: dict[str, Any] | None = None,
    window: dict[str, str] | None = None,
    exit_when: dict[str, Any] | None = None,
    exit_time: str | None = "14:50",
    protect: dict[str, Any] | None = None,
    max_rejects: int | None = 5,
) -> dict[str, Any]:
    spec: dict[str, Any] = {
        "schema_version": 1,
        "dsl_version": DSL_VERSION,
        "feature_catalog_version": "strategy-features.v1",
        "universe": {"codes": codes or ["600000"]},
        "entry": {
            "window": window or {"start": "09:35", "end": "14:55"},
            "when": entry_when or {"feature": "ret_30s", "op": "gt", "value": 0.5},
            "sizing_pct": 20,
            "price_offset_bps": 0,
            "cooldown_seconds": 300,
        },
        "limits": {
            "max_entries_per_day": 3,
            "max_entries_per_code_per_day": 1,
            "max_orders_per_day": 6,
            "max_rejects_per_day": max_rejects,
        },
        "binding": {"budget_id": 7, "playbook_key": "daban", "playbook_version": 2},
    }
    if exit_when is not None:
        spec["exit"] = {"when": exit_when, "price_offset_bps": 0, "cooldown_seconds": 60}
    elif exit_time is not None:
        spec["exit"] = {"time": exit_time, "price_offset_bps": 0, "cooldown_seconds": 60}
    else:
        spec["exit"] = {"price_offset_bps": 0, "cooldown_seconds": 60}
    if protect is not None:
        spec["protect"] = protect
    return spec


def _rule(rule_id: int = 11) -> StrategyRule:
    return StrategyRule(
        id=rule_id,
        rule_key=f"rule_{rule_id:08d}",
        name="实盘规则",
        account_id=ACCOUNT_ID,
        agent_id=AGENT_ID,
        user_id=USER_ID,
        created_by_type="owner",
        created_by_actor_id=f"user:{USER_ID}",
        current_version=1,
        status="active",
        retired_at=None,
        created_at=NOW,
        updated_at=NOW,
    )


def _version(
    version_id: int = 21, *, spec: dict[str, Any] | None = None
) -> StrategyRuleVersion:
    return StrategyRuleVersion(
        id=version_id,
        rule_id=11,
        version=1,
        status="active",
        spec=spec or _spec(protect={"stop_loss_pct": 5, "take_profit_pct": 10}),
        spec_hash="c" * 64,
        validate_report=None,
        replay_gate_id=1,
        trial_budget_id=7,
        playbook_key="daban",
        playbook_version=2,
        auto_stop_reason=None,
        auto_stop_detail=None,
        validated_at=NOW,
        activated_at=NOW,
        paused_at=None,
        auto_stopped_at=None,
        retired_at=None,
        created_at=NOW,
        updated_at=NOW,
    )


def _prev_entry(ts: datetime, prev_price: str = "9.80", price: str = "10.00") -> list[Any]:
    prev_ts = ts - timedelta(seconds=30)
    prev_tick = SimpleNamespace(
        code="600000",
        price=Decimal(prev_price),
        change_pct=Decimal(0),
        volume=10000,
        high=Decimal("10.50"),
        low=Decimal("9.60"),
        limit_up=Decimal("11.00"),
        limit_down=Decimal("9.00"),
        amount=Decimal(98000),
        source="test",
        as_of=prev_ts,
    )
    tick = SimpleNamespace(
        code="600000",
        price=Decimal(price),
        change_pct=Decimal("2.0"),
        volume=12000,
        high=Decimal("10.50"),
        low=Decimal("9.60"),
        limit_up=Decimal("11.00"),
        limit_down=Decimal("9.00"),
        amount=Decimal(120000),
        source="test",
        as_of=ts,
    )
    return [
        SimpleNamespace(
            seq=1, trade_date=prev_ts.date(), ts=prev_ts, as_of=prev_ts, tick=prev_tick, book=None
        ),
        SimpleNamespace(
            seq=2, trade_date=ts.date(), ts=ts, as_of=ts, tick=tick, book=None
        ),
    ]


class FakeRing:
    def __init__(self, series_by_code: dict[str, list[Any]] | None = None):
        self._series = series_by_code or {}
        self.last_frame: Any = SimpleNamespace(seq=1) if self._series else None

    def latest(self, code: str) -> Any | None:
        items = self._series.get(code) or []
        return items[-1] if items else None

    def series(self, code: str, limit: int | None = None) -> tuple[Any, ...]:
        items = self._series.get(code) or []
        return tuple(items[-limit:] if limit else items)


class FakeSession:
    def __init__(self) -> None:
        self.added: list[Any] = []
        self.commits = 0
        self.rollbacks = 0

    def add(self, row: Any) -> None:
        self.added.append(row)

    async def flush(self) -> None:
        return None

    async def commit(self) -> None:
        self.commits += 1

    async def rollback(self) -> None:
        self.rollbacks += 1

    def begin_nested(self) -> Any:
        @asynccontextmanager
        async def _sp() -> Any:
            yield self

        return _sp()


class FakeRepo:
    def __init__(
        self,
        *,
        rule: StrategyRule,
        version: StrategyRuleVersion,
        daily: SimpleNamespace | None = None,
        account_switch: Any = None,
        stale: list[Any] | None = None,
        position: dict[str, Any] | None = None,
        claim_reason: str | None = None,
    ) -> None:
        self.rule = rule
        self.version = version
        self.daily = daily or SimpleNamespace(
            entries=0,
            orders=0,
            rejects_autostop=0,
            rejects_other=0,
            evaluations=0,
            evaluated_codes=0,
            gap_ticks=0,
        )
        self.account_switch = account_switch
        self.stale = list(stale or ())
        self.position = position
        self.claim_reason = claim_reason
        self.claims: list[dict[str, Any]] = []
        self.finalized: list[dict[str, Any]] = []
        self.auto_stops: list[dict[str, Any]] = []
        self.skips: list[dict[str, Any]] = []
        self.daily_stats: list[dict[str, Any]] = []
        self.next_signal_id = 90
        self.version_status = version.status

    async def get_account_switch(self, account_id: Any) -> Any:
        return self.account_switch

    async def add_skip_stat(self, **kwargs: Any) -> None:
        self.skips.append(kwargs)

    async def fetch_daily_state(self, version_id: int, trade_date: date) -> Any:
        return self.daily

    async def list_stale_claimed(self, *, version_id: int, before: datetime) -> list[Any]:
        return list(self.stale)

    async def claim_live_trigger(self, **kwargs: Any) -> tuple[Any, str | None]:
        self.claims.append(kwargs)
        if self.claim_reason is not None:
            return None, self.claim_reason
        signal_id = self.next_signal_id
        self.next_signal_id += 1
        key = signal_idempotency_key(
            version_id=kwargs["version_id"],
            code=kwargs["code"],
            trade_date=kwargs["trade_date"],
            fire_seq=signal_id,
            leg=kwargs["leg"],
        )
        signal = SimpleNamespace(
            id=signal_id,
            version_id=kwargs["version_id"],
            rule_id=kwargs["rule_id"],
            account_id=kwargs["account_id"],
            code=kwargs["code"],
            trade_date=kwargs["trade_date"],
            fire_seq=1,
            leg=kwargs["leg"],
            mode="live",
            status="claimed",
            idempotency_key=key,
            order_id=None,
            reject_code=None,
        )
        return signal, None

    async def finalize_live_signal(
        self,
        *,
        signal_id: int,
        status: str,
        order_id: int | None,
        reject_code: str | None,
        counts_autostop: bool,
        now: datetime,
    ) -> Any:
        self.finalized.append(
            {
                "signal_id": signal_id,
                "status": status,
                "order_id": order_id,
                "reject_code": reject_code,
                "counts_autostop": counts_autostop,
            }
        )
        if status == "placed":
            self.daily.orders += 1
            self.daily.entries += 1
        else:
            self.daily.orders += 1
            if counts_autostop:
                self.daily.rejects_autostop += 1
            else:
                self.daily.rejects_other += 1
        return self.daily

    async def auto_stop_version(
        self,
        *,
        version_id: int,
        reason: str,
        detail: dict[str, Any] | None,
        now: datetime,
    ) -> StrategyRuleVersion | None:
        if self.version_status != "active":
            return None
        self.version_status = "auto_stopped"
        self.auto_stops.append({"reason": reason, "detail": detail})
        return replace(
            self.version,
            status="auto_stopped",
            auto_stop_reason=reason,
            auto_stop_detail=detail,
        )

    async def fetch_position(self, version_id: int, code: str) -> dict[str, Any] | None:
        return self.position

    async def add_live_daily_stats(self, **kwargs: Any) -> None:
        self.daily_stats.append(kwargs)


class FakeFacts:
    def __init__(self) -> None:
        self.agent: dict[str, Any] | None = {
            "id": AGENT_ID,
            "name": "agent",
            "status": "active",
            "autoexec_enabled": True,
            "owner_user_id": USER_ID,
            "deleted_at": None,
        }
        self.role: tuple[bool | None, str | None] = (True, None)
        self.budget: dict[str, Any] | None = {
            "id": 7,
            "account_id": ACCOUNT_ID,
            "agent_id": AGENT_ID,
            "user_id": USER_ID,
            "playbook_key": "daban",
            "playbook_version": 2,
            "status": "active",
        }
        self.account: dict[str, Any] | None = {
            "id": ACCOUNT_ID,
            "archived_at": None,
            "equity": Decimal(100000),
            "available_cash": Decimal(50000),
        }
        self.trading_pos: dict[str, Any] | None = None
        self.trading_pos_by_code: dict[str, dict[str, Any] | None] = {}
        self.open_buy = False
        self.open_sell = False

    async def agent_snapshot(self, agent_id: Any) -> Any:
        return self.agent

    async def role_can_open(self, agent_id: Any) -> tuple[bool | None, str | None]:
        return self.role

    async def budget_snapshot(self, budget_id: Any) -> Any:
        return self.budget

    async def account_snapshot(self, account_id: Any) -> Any:
        return self.account

    async def trading_position(self, account_id: Any, code: str) -> Any:
        if code in self.trading_pos_by_code:
            return self.trading_pos_by_code[code]
        return self.trading_pos

    async def has_open_strategy_order(
        self, account_id: Any, version_id: int, *, code: str, side: str
    ) -> bool:
        return self.open_buy if side == "buy" else self.open_sell


class FakeTradingRepo:
    def __init__(self, *, cancel_error: Exception | None = None) -> None:
        self.cancelled: list[dict[str, Any]] = []
        self.commits = 0
        self.cancel_error = cancel_error
        self.orders_by_key: dict[str, Any] = {}
        self.trial_guard = None
        self.strategy_guard = SimpleNamespace(cancel_open_buy_orders=self._cancel)

    async def _cancel(self, **kwargs: Any) -> list[int]:
        if self.cancel_error is not None:
            raise self.cancel_error
        self.cancelled.append(kwargs)
        return [1001]

    async def commit(self) -> None:
        self.commits += 1

    async def find_order_by_idempotency(self, key: str) -> Any:
        return self.orders_by_key.get(key)


def _executor(
    repo: FakeRepo,
    facts: FakeFacts,
    *,
    trading_repo: FakeTradingRepo | None = None,
    settings: Settings | None = None,
) -> StrategyRuleLiveExecutor:
    session = FakeSession()
    trading = trading_repo or FakeTradingRepo()

    @asynccontextmanager
    async def session_scope():
        yield session

    @asynccontextmanager
    async def trading_scope():
        yield trading

    ex = StrategyRuleLiveExecutor(
        session_scope=session_scope,
        trading_scope=trading_scope,
        market=SimpleNamespace(),
        settings=settings,
        clock=lambda: NOW,
        repo_factory=lambda _session: repo,
    )
    ex.session = session  # type: ignore[attr-defined]
    ex.trading = trading  # type: ignore[attr-defined]
    ex.facts = facts  # type: ignore[attr-defined]
    return ex


def _stats() -> Any:
    return SimpleNamespace(
        versions=0,
        evaluations=0,
        placed=0,
        rejected=0,
        auto_stopped=0,
        deferred_versions=0,
    )


async def _evaluate(
    ex: StrategyRuleLiveExecutor,
    repo: FakeRepo,
    facts: FakeFacts,
    *,
    ring: FakeRing,
    now: datetime = NOW,
    kill_switch: bool = False,
    settings: Settings | None = None,
) -> tuple[Any, Any]:
    stats = _stats()
    live = await ex.evaluate_version(
        repo=repo,
        facts=facts,
        rule=repo.rule,
        version=repo.version,
        ring=ring,
        now=now,
        trade_date=now.astimezone().date() if False else date(2026, 11, 20),
        kill_switch=kill_switch,
        account_switch_cache={},
        settings=settings or Settings(strategy_rules_enabled=True, quote_stream_enabled=True),
        temperature=None,
        temperature_gaps=[],
        lookback=360,
        quote_max_age=15.0,
        stats=stats,
        deadline=1e12,
        monotonic=lambda: 0.0,
    )
    return live, stats


# --------------------------------------------------------------------------- 入场


async def test_entry_placed_contract(monkeypatch: pytest.MonkeyPatch) -> None:
    rule = _rule()
    version = _version()

    repo = FakeRepo(rule=rule, version=version)
    facts = FakeFacts()
    ex = _executor(repo, facts)
    ring = FakeRing({"600000": _prev_entry(NOW)})
    captured: list[Any] = []

    async def fake_place_order(trading_repo: Any, market: Any, settings: Any, cmd: Any, **kwargs: Any) -> Any:
        captured.append((cmd, kwargs))
        return ok({"id": 501, "code": cmd.code}, evidence="test", as_of=NOW)

    monkeypatch.setattr("app.strategy.application.rule_live.place_order", fake_place_order)

    live, stats = await _evaluate(ex, repo, facts, ring=ring)

    assert live.placed == 1 and stats.placed == 1
    assert len(captured) == 1
    cmd, kwargs = captured[0]
    assert cmd.origin == "strategy"
    assert cmd.session_access == "held"
    assert cmd.priority == 50
    assert cmd.side == "buy"
    assert cmd.code == "600000" and cmd.qty == 2000
    assert cmd.price == Decimal("10.00")
    assert cmd.strategy_rule_id == rule.id
    assert cmd.strategy_version_id == version.id
    assert cmd.strategy_signal_id == 90
    assert cmd.trial_budget_id == 7
    assert cmd.playbook_key == "daban" and cmd.playbook_version == 2
    assert cmd.protect == {"stop_loss_pct": "-5", "take_profit_pct": "10", "qty": 2000}
    assert cmd.reason.startswith("策略规则 ")
    assert cmd.idempotency_key.startswith(f"srule:{version.id}:600000:20261120:")
    assert kwargs["now"] == NOW
    # 回写 + 审计
    assert repo.finalized[-1] == {
        "signal_id": 90,
        "status": "placed",
        "order_id": 501,
        "reject_code": None,
        "counts_autostop": False,
    }
    assert repo.daily_stats and repo.daily_stats[-1]["evaluations"] == 1
    assert not repo.auto_stops


async def test_entry_reject_maps_to_auto_stop_and_cancel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rule = _rule()
    version = _version()
    repo = FakeRepo(rule=rule, version=version)
    facts = FakeFacts()
    ex = _executor(repo, facts)
    ring = FakeRing({"600000": _prev_entry(NOW)})

    async def fake_place_order(*args: Any, **kwargs: Any) -> Any:
        raise Conflict("预算已暂停", code="strategy.trial_budget.paused")

    monkeypatch.setattr("app.strategy.application.rule_live.place_order", fake_place_order)

    live, stats = await _evaluate(ex, repo, facts, ring=ring)

    assert live.auto_stopped == 1
    assert stats.auto_stopped == 1 and stats.rejected == 1
    assert repo.finalized[-1]["status"] == "rejected"
    assert repo.finalized[-1]["reject_code"] == "strategy.trial_budget.paused"
    assert repo.finalized[-1]["counts_autostop"] is True
    assert repo.auto_stops == [
        {
            "reason": "trial_budget_inactive",
            "detail": {
                "reject_code": "strategy.trial_budget.paused",
                "code": "600000",
                "leg": "b",
                "signal_id": 90,
                "order_id": None,
            },
        }
    ]
    # 审计 append-only 记录
    audit_rows = [row for row in ex.session.added if getattr(row, "action", None) == "strategy.rule.auto_stopped"]
    assert len(audit_rows) == 1
    assert audit_rows[0].detail["reason"] == "trial_budget_inactive"
    assert audit_rows[0].detail["auto_stop_detail"]["reject_code"] == "strategy.trial_budget.paused"
    # B 步：best-effort 撤该版本未成交 BUY
    assert len(ex.trading.cancelled) == 1
    assert ex.trading.cancelled[0]["strategy_version_id"] == version.id
    assert "自动停用" in ex.trading.cancelled[0]["reason"]


async def test_non_domain_error_triggers_order_error_auto_stop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rule = _rule()
    version = _version()
    repo = FakeRepo(rule=rule, version=version)
    facts = FakeFacts()
    ex = _executor(repo, facts)
    ring = FakeRing({"600000": _prev_entry(NOW)})

    async def fake_place_order(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("boom")

    monkeypatch.setattr("app.strategy.application.rule_live.place_order", fake_place_order)

    live, stats = await _evaluate(ex, repo, facts, ring=ring)

    assert repo.finalized[-1]["status"] == "error"
    assert repo.finalized[-1]["reject_code"] == "strategy.internal_error"
    assert repo.finalized[-1]["counts_autostop"] is True
    assert repo.auto_stops[0]["reason"] == "order_error"
    assert live.auto_stopped == 1 and stats.auto_stopped == 1


async def test_auto_stop_cancel_failure_is_observable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rule = _rule()
    version = _version()
    repo = FakeRepo(rule=rule, version=version)
    facts = FakeFacts()
    ex = _executor(repo, facts, trading_repo=FakeTradingRepo(cancel_error=RuntimeError("down")))
    ring = FakeRing({"600000": _prev_entry(NOW)})

    async def fake_place_order(*args: Any, **kwargs: Any) -> Any:
        raise Conflict("角色停用", code="role.trading_disabled")

    monkeypatch.setattr("app.strategy.application.rule_live.place_order", fake_place_order)

    live, _stats = await _evaluate(ex, repo, facts, ring=ring)

    assert live.auto_stopped == 1
    assert repo.auto_stops[0]["reason"] == "role_trading_disabled"
    assert any(s["reason"] == "auto_stop_cancel_failed" for s in repo.skips)


# --------------------------------------------------------------------------- 认领 / 幂等


async def test_duplicate_claim_skips_without_placing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rule = _rule()
    version = _version()
    repo = FakeRepo(rule=rule, version=version, claim_reason="duplicate")
    facts = FakeFacts()
    ex = _executor(repo, facts)
    ring = FakeRing({"600000": _prev_entry(NOW)})
    called = False

    async def fake_place_order(*args: Any, **kwargs: Any) -> Any:
        nonlocal called
        called = True
        return ok({"id": 1}, evidence="t", as_of=NOW)

    monkeypatch.setattr("app.strategy.application.rule_live.place_order", fake_place_order)

    live, _stats = await _evaluate(ex, repo, facts, ring=ring)

    assert not called
    assert live.placed == 0
    assert live.skipped.get("order_in_flight") == 1
    assert repo.daily_stats  # 有评测就落日统计
    assert not repo.finalized


async def test_cooldown_claim_skip_maps_to_cooldown() -> None:
    rule = _rule()
    version = _version()
    repo = FakeRepo(rule=rule, version=version, claim_reason="cooldown")
    facts = FakeFacts()
    ex = _executor(repo, facts)
    ring = FakeRing({"600000": _prev_entry(NOW)})

    live, _stats = await _evaluate(ex, repo, facts, ring=ring)
    assert live.skipped.get("cooldown") == 1
    assert live.placed == 0


# --------------------------------------------------------------------------- 超时恢复 / rejects_limit


async def test_stale_claimed_recovery_and_rejects_limit() -> None:
    rule = _rule()
    version = _version()
    key_a = signal_idempotency_key(
        version_id=version.id, code="600000", trade_date=TRADE_DATE, fire_seq=1, leg="b"
    )
    key_b = signal_idempotency_key(
        version_id=version.id, code="600001", trade_date=TRADE_DATE, fire_seq=2, leg="b"
    )
    stale = [
        SimpleNamespace(id=31, idempotency_key=key_a, leg="b", code="600000"),
        SimpleNamespace(id=32, idempotency_key=key_b, leg="b", code="600001"),
    ]
    repo = FakeRepo(rule=rule, version=version, stale=stale)
    # 第一拍恢复完 stale 后不再触发新入场（daily 已满）
    repo.daily.entries = 3
    repo.daily.orders = 3
    facts = FakeFacts()
    ex = _executor(repo, facts)
    ex.trading.orders_by_key[key_a] = SimpleNamespace(id=777)
    # 配额阈值：第 2 条 claim_unknown 即达 max_rejects_per_day=1 → rejects_limit
    version2 = replace(version, spec=_spec(max_rejects=1))
    repo.version = version2
    ring = FakeRing({"600000": _prev_entry(NOW)})

    live, stats = await _evaluate(ex, repo, facts, ring=ring)

    assert [f["status"] for f in repo.finalized] == ["placed", "rejected"]
    assert repo.finalized[0]["order_id"] == 777
    assert repo.finalized[1]["reject_code"] == "claim_unknown"
    assert repo.finalized[1]["counts_autostop"] is True
    assert stats.placed == 1 and stats.rejected == 1
    assert repo.auto_stops and repo.auto_stops[0]["reason"] == "rejects_limit"
    assert stats.auto_stopped == 1 and live.auto_stopped == 1


# --------------------------------------------------------------------------- 总闸 / 预检


async def test_kill_switch_skips_without_auto_stop() -> None:
    rule = _rule()
    version = _version()
    repo = FakeRepo(rule=rule, version=version)
    facts = FakeFacts()
    ex = _executor(repo, facts)
    ring = FakeRing({"600000": _prev_entry(NOW)})

    live, _stats = await _evaluate(ex, repo, facts, ring=ring, kill_switch=True)

    assert live.skipped.get("kill_switch") == 1
    assert not repo.auto_stops and not repo.claims
    assert any(s["reason"] == "kill_switch" for s in repo.skips)


async def test_account_switch_skips_and_cancels_open_buys() -> None:
    rule = _rule()
    version = _version()
    repo = FakeRepo(
        rule=rule,
        version=version,
        account_switch=SimpleNamespace(enabled=True),
    )
    facts = FakeFacts()
    ex = _executor(repo, facts)
    ring = FakeRing({"600000": _prev_entry(NOW)})

    live, _stats = await _evaluate(ex, repo, facts, ring=ring)

    assert live.skipped.get("account_switch") == 1
    assert not repo.auto_stops and not repo.claims
    assert len(ex.trading.cancelled) == 1
    assert "账户开关" in ex.trading.cancelled[0]["reason"]


@pytest.mark.parametrize(
    ("mutate", "expected"),
    [
        ("agent_none", "autoexec_disabled"),
        ("agent_deleted", "autoexec_disabled"),
        ("agent_inactive", "autoexec_disabled"),
        ("autoexec_off", "autoexec_disabled"),
        ("role_none", "autoexec_disabled"),
        ("role_off", "role_trading_disabled"),
        ("budget_missing", "trial_budget_inactive"),
        ("budget_paused", "trial_budget_inactive"),
        ("budget_mismatch", "trial_budget_mismatch"),
        ("account_archived", "account_archived"),
    ],
)
async def test_preflight_auto_stop_table(mutate: str, expected: str) -> None:
    rule = _rule()
    version = _version()
    repo = FakeRepo(rule=rule, version=version)
    facts = FakeFacts()
    if mutate == "agent_none":
        facts.agent = None
    elif mutate == "agent_deleted":
        facts.agent["deleted_at"] = NOW
    elif mutate == "agent_inactive":
        facts.agent["status"] = "disabled"
    elif mutate == "autoexec_off":
        facts.agent["autoexec_enabled"] = False
    elif mutate == "role_none":
        facts.role = (None, "role.agent_missing")
    elif mutate == "role_off":
        facts.role = (False, "role.trading_disabled")
    elif mutate == "budget_missing":
        facts.budget = None
    elif mutate == "budget_paused":
        facts.budget["status"] = "paused"
    elif mutate == "budget_mismatch":
        facts.budget["playbook_key"] = "other"
    elif mutate == "account_archived":
        facts.account["archived_at"] = NOW
    ex = _executor(repo, facts)
    ring = FakeRing({"600000": _prev_entry(NOW)})

    live, stats = await _evaluate(ex, repo, facts, ring=ring)

    assert repo.auto_stops and repo.auto_stops[0]["reason"] == expected
    assert live.auto_stopped == 1 and stats.auto_stopped == 1
    assert not repo.claims


async def test_budget_binding_missing_mismatch() -> None:
    rule = _rule()
    version = replace(_version(), trial_budget_id=None)
    repo = FakeRepo(rule=rule, version=version)
    facts = FakeFacts()
    ex = _executor(repo, facts)
    ring = FakeRing({"600000": _prev_entry(NOW)})
    await _evaluate(ex, repo, facts, ring=ring)
    assert repo.auto_stops[0]["reason"] == "trial_budget_mismatch"


# --------------------------------------------------------------------------- 窗口 / 退出


async def test_outside_window_records_window_closed_and_runs_time_exit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rule = _rule()
    version = _version(
        spec=_spec(
            window={"start": "09:35", "end": "09:45"},
            exit_time="09:50",
            protect=None,
        )
    )
    repo = FakeRepo(
        rule=rule,
        version=version,
        position={"version_id": version.id, "code": "600000", "qty": 100, "avg_cost": "9.5"},
    )
    facts = FakeFacts()
    facts.trading_pos = {"qty_total": 100, "sellable_qty": 100}
    ex = _executor(repo, facts)
    ring = FakeRing({"600000": _prev_entry(NOW)})
    captured: list[Any] = []

    async def fake_place_order(trading_repo: Any, market: Any, settings: Any, cmd: Any, **kwargs: Any) -> Any:
        captured.append(cmd)
        return ok({"id": 601}, evidence="test", as_of=NOW)

    monkeypatch.setattr("app.strategy.application.rule_live.place_order", fake_place_order)

    live, _stats = await _evaluate(ex, repo, facts, ring=ring)

    assert live.skipped.get("window_closed") == 1
    assert len(captured) == 1
    sell = captured[0]
    assert sell.side == "sell" and sell.qty == 100
    assert sell.protect is None
    assert sell.leg if hasattr(sell, "leg") else True
    assert repo.claims and repo.claims[0]["leg"] == "x"
    assert repo.finalized[-1]["status"] == "placed"


async def test_exit_skips_t1_locked_and_limit_down(monkeypatch: pytest.MonkeyPatch) -> None:
    rule = _rule()
    version = _version(
        spec=_spec(
            codes=["600000", "600001"],
            window={"start": "09:35", "end": "09:45"},
            exit_time="09:50",
            protect=None,
        )
    )
    repo = FakeRepo(
        rule=rule,
        version=version,
        position={"version_id": version.id, "code": "600000", "qty": 100, "avg_cost": "9.5"},
    )
    facts = FakeFacts()
    facts.trading_pos_by_code = {
        "600000": {"qty_total": 100, "sellable_qty": 0},
        "600001": {"qty_total": 0, "sellable_qty": 0},
    }
    ex = _executor(repo, facts)
    entries = _prev_entry(NOW)
    limit_down_entry = _prev_entry(NOW, prev_price="9.50", price="9.00")
    ring = FakeRing({"600000": entries, "600001": limit_down_entry})
    called = False

    async def fake_place_order(*args: Any, **kwargs: Any) -> Any:
        nonlocal called
        called = True
        return ok({"id": 1}, evidence="t", as_of=NOW)

    monkeypatch.setattr("app.strategy.application.rule_live.place_order", fake_place_order)
    # 600001 无持仓 → no_position；600000 有持仓但 T+1 锁定 → t1_locked
    _live, _stats = await _evaluate(ex, repo, facts, ring=ring)
    assert not called
    reasons = {s["reason"] for s in repo.skips}
    assert "t1_locked" in reasons
    assert "no_position" in reasons

    # limit_down：可卖但盘口触及跌停 → 不发卖单
    facts.open_sell = False
    facts.trading_pos_by_code = {"600001": {"qty_total": 100, "sellable_qty": 100}}
    repo2 = FakeRepo(
        rule=rule,
        version=replace(version, spec=_spec(codes=["600001"], window={"start": "09:35", "end": "09:45"}, exit_time="09:50", protect=None)),
        position={"version_id": version.id, "code": "600001", "qty": 100, "avg_cost": "9.5"},
    )
    ex2 = _executor(repo2, facts)
    await _evaluate(ex2, repo2, facts, ring=ring)
    assert "limit_down" in {s["reason"] for s in repo2.skips}
    assert not called


async def test_exit_order_in_flight_skips(monkeypatch: pytest.MonkeyPatch) -> None:
    rule = _rule()
    version = _version(
        spec=_spec(
            window={"start": "09:35", "end": "09:45"},
            exit_time="09:50",
            protect=None,
        )
    )
    repo = FakeRepo(
        rule=rule,
        version=version,
        position={"version_id": version.id, "code": "600000", "qty": 100, "avg_cost": "9.5"},
    )
    facts = FakeFacts()
    facts.trading_pos = {"qty_total": 100, "sellable_qty": 100}
    facts.open_sell = True
    ex = _executor(repo, facts)
    ring = FakeRing({"600000": _prev_entry(NOW)})
    _live, _stats = await _evaluate(ex, repo, facts, ring=ring)
    assert "order_in_flight" in {s["reason"] for s in repo.skips}
    assert not repo.claims


async def test_no_quote_and_stale_source_skip() -> None:
    rule = _rule()
    version = _version()
    repo = FakeRepo(rule=rule, version=version)
    facts = FakeFacts()
    ex = _executor(repo, facts)
    # 无行情
    live, _ = await _evaluate(ex, repo, facts, ring=FakeRing({}))
    assert live.skipped.get("no_quote") == 1
    assert any(s["reason"] == "no_quote" for s in repo.skips)

    # 行情过旧（25s 前）
    old = _prev_entry(NOW - timedelta(seconds=25))
    repo2 = FakeRepo(rule=rule, version=version)
    ex2 = _executor(repo2, facts)
    live2, _ = await _evaluate(ex2, repo2, facts, ring=FakeRing({"600000": old}))
    assert live2.skipped.get("quote_stale") == 1
    assert not repo2.claims


async def test_sell_rejected_non_autostop_counts_rejects_other(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rule = _rule()
    version = _version(
        spec=_spec(
            window={"start": "09:35", "end": "09:45"},
            exit_time="09:50",
            protect=None,
        )
    )
    repo = FakeRepo(
        rule=rule,
        version=version,
        position={"version_id": version.id, "code": "600000", "qty": 100, "avg_cost": "9.5"},
    )
    facts = FakeFacts()
    facts.trading_pos = {"qty_total": 100, "sellable_qty": 100}
    ex = _executor(repo, facts)
    ring = FakeRing({"600000": _prev_entry(NOW)})

    async def fake_place_order(*args: Any, **kwargs: Any) -> Any:
        raise Conflict("非交易时段", code="risk.held_session_forbidden")

    monkeypatch.setattr("app.strategy.application.rule_live.place_order", fake_place_order)

    _live, stats = await _evaluate(ex, repo, facts, ring=ring)

    assert repo.finalized[-1]["status"] == "rejected"
    assert repo.finalized[-1]["counts_autostop"] is False
    assert stats.rejected == 1 and stats.auto_stopped == 0
    assert not repo.auto_stops


# --------------------------------------------------------------------------- runner 接线


class _RunnerRepo(FakeRepo):
    def __init__(self, rule: StrategyRule, version: StrategyRuleVersion) -> None:
        super().__init__(rule=rule, version=version)

    async def list_shadow_versions(self) -> list[Any]:
        return []

    async def list_active_versions(self) -> list[tuple[StrategyRule, StrategyRuleVersion]]:
        return [(self.rule, self.version)]


class _RunnerFacts:
    def __init__(self) -> None:
        self.facts = FakeFacts()

    async def kill_switch_enabled(self) -> bool:
        return False

    def __getattr__(self, name: str) -> Any:
        return getattr(self.facts, name)


async def test_runner_delegates_active_versions_to_live_executor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rule = _rule()
    version = _version()

    class _Session:
        async def execute(self, statement: Any) -> Any:
            return SimpleNamespace(scalar=lambda: True)

        async def commit(self) -> None:
            return None

        async def rollback(self) -> None:
            return None

        def begin_nested(self) -> Any:
            @asynccontextmanager
            async def _sp() -> Any:
                yield self

            return _sp()

    @asynccontextmanager
    async def session_scope():
        yield _Session()

    repo = _RunnerRepo(rule, version)
    facts = _RunnerFacts()
    ring = FakeRing({"600000": _prev_entry(NOW)})

    async def fake_place_order(*args: Any, **kwargs: Any) -> Any:
        return ok({"id": 901}, evidence="t", as_of=NOW)

    monkeypatch.setattr("app.strategy.application.rule_live.place_order", fake_place_order)

    @asynccontextmanager
    async def trading_scope():
        yield FakeTradingRepo()

    executor = StrategyRuleLiveExecutor(
        session_scope=session_scope,
        trading_scope=trading_scope,
        market=SimpleNamespace(),
        settings=Settings(strategy_rules_enabled=True, quote_stream_enabled=True),
        clock=lambda: NOW,
        repo_factory=lambda _s: repo,
    )
    runner = StrategyRuleRunner(
        session_scope,
        ring_provider=lambda: ring,
        settings=Settings(strategy_rules_enabled=True, quote_stream_enabled=True),
        clock=lambda: NOW,
        repo_factory=lambda _s: repo,
        facts_factory=lambda _s: facts,
        live_executor=executor,
    )

    result = await runner.run_tick()

    assert result["status"] == "ok"
    assert result["placed"] == 1
    assert repo.daily_stats and repo.daily_stats[0]["evaluated_codes"] == 1
    snap = runner.runtime_snapshot()
    assert snap["last_status"] == "ok"
    assert snap["last_tick_at"] is not None
