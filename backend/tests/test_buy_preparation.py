"""买入前准备检查习惯（机械记忆）：提醒但不阻断；硬约束仍由 trade_rule 确定性执行。

钉住：
1. 只有存在适用的检查习惯才运行，结果写入返回 fact 与审计 `memory.prepare_check`；
2. 复盘建议/核心提醒仅作为提示返回，不当规则执行；
3. 检查习惯的 hit / unknown 不会阻断买入（提示层），有效约束才拒买；
4. 场景记忆读取失败不阻断成交（失败可恢复），错误写入 preparation.error；
5. SELL 不跑准备检查；改单同样执行；未配置任何习惯时原有行为完全不变。
"""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

import pytest

from app.shared.kernel.errors import Forbidden
from app.shared.kernel.time import CN_TZ
from app.trading.application import rules as rules_uc
from app.trading.application.orders import (
    PlaceOrderCommand,
    place_order,
    replace_order,
)
from app.trading.domain.models import Position
from app.trading.domain.ports import SceneCheckHabit, SceneMemorySnapshot
from app.trading.domain.trade_rule import RuleType
from tests.identity_fixtures import agent_uuid
from tests.test_trade_rules_limit_up import FakeHistoryPort
from tests.test_trading_order_flow import _bind, _settings, _setup

AGENT_ID = agent_uuid(2)
TRADE_DAY = date(2026, 11, 19)
NOW = datetime(2026, 11, 19, 10, 0, tzinfo=CN_TZ)


class FakeSceneMemory:
    def __init__(
        self,
        *,
        habits: list[SceneCheckHabit] | None = None,
        reminders: list[str] | None = None,
        suggestions: list[str] | None = None,
        constraints: list[dict] | None = None,
        error: Exception | None = None,
    ) -> None:
        self.habits = habits or []
        self.reminders = reminders or []
        self.suggestions = suggestions or []
        self.constraints = constraints or []
        self.error = error
        self.calls: list = []

    def _snapshot(self):
        if self.error is not None:
            raise self.error
        return SceneMemorySnapshot(
            reminders=tuple(self.reminders),
            check_habits=tuple(self.habits),
            suggestions=tuple(self.suggestions),
            constraints=tuple(self.constraints),
        )

    async def load_buy_scene(self, agent_id, today=None, *, scope=None):
        self.calls.append(agent_id)
        return self._snapshot()

    async def load_screen_scene(self, agent_id, today=None, *, scope=None):
        self.calls.append(agent_id)
        return self._snapshot()


def _habit(item_id: str = "d-habit", days: int = 60) -> SceneCheckHabit:
    return SceneCheckHabit(
        item_id=item_id,
        title="近60日收盘涨停过不追",
        check="limit_up_seal_within",
        check_params={"days": days, "min_times": 1},
    )


def _buy(code: str = "600000", side: str = "buy") -> PlaceOrderCommand:
    return PlaceOrderCommand(
        code=code,
        side=side,
        price=Decimal("10.00"),
        qty=100,
        agent_id=AGENT_ID,
        reason="preparation test",
    )


def _agent_without_rules():
    repo, market = _setup()
    _bind(repo, AGENT_ID)
    return repo, market


async def test_buy_runs_habit_and_records_audit_without_blocking() -> None:
    repo, market = _agent_without_rules()
    scene = FakeSceneMemory(
        habits=[_habit()],
        reminders=["别满仓"],
        suggestions=["复盘：追高易回落"],
    )
    port = FakeHistoryPort(sealed={date(2026, 11, 10)})
    result = await place_order(
        repo,
        market,
        _settings(),
        _buy(),
        now=NOW,
        limit_up_history=port,
        scene_memory=scene,
    )
    assert result.ok
    prep = result.fact["preparation"]
    assert prep["scene"] == "buy" and prep["code"] == "600000"
    assert prep["reminders"] == ["别满仓"]
    assert prep["suggestions"] == ["复盘：追高易回落"]
    check = prep["checks"][0]
    assert check["item_id"] == "d-habit"
    assert check["code"] == "600000"
    assert check["status"] == "hit"
    assert check["hit_dates"] == ["2026-11-10"]
    assert scene.calls == [AGENT_ID]
    audits = [a for a in repo.audits if a.action == "memory.prepare_check"]
    assert len(audits) == 1
    assert audits[0].actor_id == str(AGENT_ID)
    assert audits[0].subject_id == "600000"
    assert audits[0].detail["scene"] == "buy"
    assert audits[0].detail["preparation"]["checks"][0]["item_id"] == "d-habit"


async def test_habit_unknown_does_not_block_but_rule_still_blocks() -> None:
    repo, market = _agent_without_rules()
    scene = FakeSceneMemory(
        habits=[_habit()],
        constraints=[{"item_id": "d-rule", "title": "禁买", "rule_id": "1"}],
    )
    port = FakeHistoryPort(missing={date(2026, 11, 10)})
    allowed = await place_order(
        repo, market, _settings(), _buy(), now=NOW, limit_up_history=port, scene_memory=scene
    )
    assert allowed.ok
    check = allowed.fact["preparation"]["checks"][0]
    assert check["status"] == "unknown"
    assert check["gap"]
    assert allowed.fact["preparation"]["constraints"] == [
        {"item_id": "d-rule", "title": "禁买", "rule_id": "1"}
    ]

    # 同一场景，加了显式启用的有效约束（需要有过收盘涨停）后才拒买
    account_id = next(iter(repo.accounts))
    await rules_uc.add_rule(
        repo,
        agent_id=AGENT_ID,
        rule_type=RuleType.REQUIRE_LIMIT_UP_WITHIN,
        params={"days": 60, "account_ids": [str(account_id)]},
        source="owner",
    )
    port2 = FakeHistoryPort()  # 完整窗口无收盘涨停 → 不满足必要条件
    with pytest.raises(Forbidden) as excinfo:
        await place_order(
            repo, market, _settings(), _buy(), now=NOW, limit_up_history=port2, scene_memory=scene
        )
    assert excinfo.value.code == "rule.require_limit_up_within.not_met"


async def test_scene_memory_failure_does_not_block_and_is_recorded() -> None:
    repo, market = _agent_without_rules()
    scene = FakeSceneMemory(error=RuntimeError("db down"))
    result = await place_order(repo, market, _settings(), _buy(), now=NOW, scene_memory=scene)
    assert result.ok
    prep = result.fact["preparation"]
    assert prep["checks"] == []
    assert prep["error"]["code"] == "memory.load_failed"
    audits = [a for a in repo.audits if a.action == "memory.prepare_check"]
    assert len(audits) == 1


async def test_no_habits_means_no_audit_and_unchanged_behavior() -> None:
    repo, market = _agent_without_rules()
    scene = FakeSceneMemory(reminders=[], suggestions=[], habits=[])
    result = await place_order(repo, market, _settings(), _buy(), now=NOW, scene_memory=scene)
    assert result.ok
    assert result.fact.get("preparation") is None or result.fact["preparation"]["checks"] == []
    assert [a for a in repo.audits if a.action == "memory.prepare_check"] == []


async def test_sell_skips_preparation_and_replace_runs_it() -> None:
    repo, market = _agent_without_rules()
    account_id = next(iter(repo.accounts))
    repo.positions[(account_id, "600000")] = Position(
        account_id=account_id,
        code="600000",
        qty_total=100,
        qty_available=100,
        cost_price=Decimal("10.00"),
        last_price=Decimal("10.00"),
    )
    sell_scene = FakeSceneMemory(habits=[_habit()])
    sold = await place_order(
        repo, market, _settings(), _buy(side="sell"), now=NOW, scene_memory=sell_scene
    )
    assert sold.ok
    assert sell_scene.calls == []
    assert "preparation" not in sold.fact or sold.fact.get("preparation") is None

    first = await place_order(repo, market, _settings(), _buy(), now=NOW)
    assert first.ok
    order_id = first.fact["order_id"] if "order_id" in first.fact else first.fact["id"]
    scene = FakeSceneMemory(habits=[_habit()])
    replaced = await replace_order(
        repo,
        market,
        _settings(),
        order_id,
        Decimal("10.10"),
        100,
        agent_id=AGENT_ID,
        now=NOW,
        scene_memory=scene,
        limit_up_history=FakeHistoryPort(),
    )
    assert replaced.ok
    assert scene.calls == [AGENT_ID]
    check = replaced.fact["preparation"]["checks"][0]
    assert check["code"] == "600000" and check["status"] == "complete_no_hit"
