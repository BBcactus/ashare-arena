"""影子观察 runner（item 640 S2）——fake ring / fake repo / 不调 place_order。

覆盖：覆盖秒、评估数、达标/不达标 qualified_at、每日 2000 上限、skip 聚合、
feature_unknown、多实例 advisory lock、幂等，及「源码不含任何下单/冻结/撤单调用」。
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace, TracebackType
from typing import Any, Self
from uuid import uuid4

import pytest

from app.core.config import Settings
from app.strategy.application.rule_runner import (
    ADVISORY_LOCK_SQL,
    StrategyRuleRunner,
)
from app.strategy.domain.rule import StrategyRule, StrategyRuleVersion
from app.strategy.domain.rule_gate import (
    StrategyCodeState,
    StrategyDailyState,
    StrategyReplayGate,
    StrategyShadowObservation,
)
from app.strategy.domain.rule_spec import DSL_VERSION

NOW = datetime(2026, 11, 20, 2, 0, tzinfo=UTC)  # 10:00 北京时间
ACCOUNT_ID = uuid4()
USER_ID = uuid4()


def _spec(
    *,
    codes: list[str] | None = None,
    when: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "dsl_version": DSL_VERSION,
        "feature_catalog_version": "strategy-features.v1",
        "universe": {"codes": codes or ["600000"]},
        "entry": {
            "window": {"start": "09:35", "end": "14:55"},
            "when": when or {"feature": "ret_30s", "op": "gt", "value": 0.5},
            "sizing_pct": 20,
            "price_offset_bps": 0,
            "cooldown_seconds": 300,
        },
        "exit": {"price_offset_bps": 0, "cooldown_seconds": 60, "time": "14:50"},
        "limits": {
            "max_entries_per_day": 3,
            "max_entries_per_code_per_day": 1,
            "max_orders_per_day": 6,
            "max_rejects_per_day": 5,
        },
        "binding": {"budget_id": 1, "playbook_key": "daban", "playbook_version": 1},
    }


def _rule(rule_id: int = 11) -> StrategyRule:
    return StrategyRule(
        id=rule_id,
        rule_key=f"rule_{rule_id:08d}",
        name="影子规则",
        account_id=ACCOUNT_ID,
        agent_id=None,
        user_id=USER_ID,
        created_by_type="owner",
        created_by_actor_id=f"user:{USER_ID}",
        current_version=1,
        status="shadow",
        retired_at=None,
        created_at=NOW,
        updated_at=NOW,
    )


def _version(version_id: int = 21, *, spec: dict[str, Any] | None = None) -> StrategyRuleVersion:
    return StrategyRuleVersion(
        id=version_id,
        rule_id=11,
        version=1,
        status="shadow",
        spec=spec or _spec(),
        spec_hash="b" * 64,
        validate_report=None,
        replay_gate_id=1,
        trial_budget_id=1,
        playbook_key="daban",
        playbook_version=1,
        auto_stop_reason=None,
        auto_stop_detail=None,
        validated_at=NOW,
        activated_at=None,
        paused_at=None,
        auto_stopped_at=None,
        retired_at=None,
        created_at=NOW,
        updated_at=NOW,
    )


def _gate(*, created_at: datetime | None = None, allowed: bool = True) -> StrategyReplayGate:
    return StrategyReplayGate(
        id=1,
        rule_id=11,
        version_id=21,
        account_id=ACCOUNT_ID,
        spec_hash="b" * 64,
        engine_version="intraday-replay/1",
        conclusion_allowed=allowed,
        exit_count=40,
        trading_days=20,
        missing_data_ratio=Decimal("0.01"),
        reason_code=None if allowed else "gate.not_allowed",
        data_fingerprint="deadbeef",
        request={},
        summary={},
        warnings=[],
        as_of=NOW,
        created_by_actor="user:x",
        created_at=created_at or NOW,
    )


def _entry(
    ts: datetime,
    *,
    price: str = "10.00",
    prev_price: str | None = None,
    volume: int = 10000,
    seq: int = 1,
) -> SimpleNamespace:
    tick = SimpleNamespace(
        code="600000",
        price=Decimal(price),
        change_pct=Decimal("1.0"),
        volume=volume,
        high=Decimal("10.50"),
        low=Decimal("9.60"),
        limit_up=Decimal("11.00"),
        limit_down=Decimal("9.00"),
        source="test",
        as_of=ts,
    )
    if prev_price is None:
        return SimpleNamespace(
            seq=seq,
            trade_date=ts.date(),
            ts=ts,
            as_of=ts,
            tick=tick,
            book=None,
        )
    prev_ts = ts - timedelta(seconds=30)
    prev_tick = SimpleNamespace(
        code="600000",
        price=Decimal(prev_price),
        change_pct=Decimal(0),
        volume=volume,
        high=Decimal("10.50"),
        low=Decimal("9.60"),
        limit_up=Decimal("11.00"),
        limit_down=Decimal("9.00"),
        source="test",
        as_of=prev_ts,
    )
    return SimpleNamespace(
        seq=seq,
        trade_date=ts.date(),
        ts=ts,
        as_of=ts,
        tick=tick,
        book=None,
    ), SimpleNamespace(
        seq=seq - 1,
        trade_date=prev_ts.date(),
        ts=prev_ts,
        as_of=prev_ts,
        tick=prev_tick,
        book=None,
    )


class FakeRing:
    """ring 替身：latest → 最后一帧；series → 全部帧尾部 limit；last_frame → 非 None。"""

    def __init__(self, series_by_code: dict[str, list[SimpleNamespace]]):
        self._series = {code: list(items) for code, items in series_by_code.items()}
        self.last_frame: Any = SimpleNamespace(seq=1) if self._series else None

    def latest(self, code: str) -> Any | None:
        items = self._series.get(code) or []
        return items[-1] if items else None

    def series(self, code: str, limit: int | None = None) -> tuple[Any, ...]:
        items = self._series.get(code) or []
        return tuple(items[-limit:] if limit else items)


class SharedLock:
    """进程级 advisory lock 状态（同一 PG 上多实例共享）。"""

    def __init__(self) -> None:
        self.held = False


class FakeSavepoint:
    def __init__(self, session: FakeSession):
        self._session = session

    async def __aenter__(self) -> Self:
        self._session.savepoints += 1
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> bool:
        if exc_type is not None:
            self._session.savepoint_rollbacks += 1
        return False


class FakeSession:
    """事务级 advisory lock 替身：xact lock 随 commit/rollback 自动释放。"""

    def __init__(self, locked: bool = True, lock_state: SharedLock | None = None):
        self.lock_available = locked
        self.lock_state = lock_state
        self.executed: list[str] = []
        self.commits = 0
        self.rollbacks = 0
        self.savepoints = 0
        self.savepoint_rollbacks = 0
        self.lock_held = False

    def _release_lock(self) -> None:
        if not self.lock_held:
            return
        self.lock_held = False
        if self.lock_state is not None:
            self.lock_state.held = False
        else:
            self.lock_available = True

    async def execute(self, statement: Any) -> Any:
        sql = str(statement)
        self.executed.append(sql)
        if "pg_advisory_unlock" in sql:
            self._release_lock()
            return SimpleNamespace(scalar=lambda: True)
        if "pg_try_advisory" in sql:
            if self.lock_state is not None:
                ok = not self.lock_state.held
                if ok:
                    self.lock_state.held = True
            else:
                ok = self.lock_available
                if ok:
                    self.lock_available = False
            self.lock_held = ok
            return SimpleNamespace(scalar=lambda: ok)
        return SimpleNamespace(scalar=lambda: None)

    def begin_nested(self) -> FakeSavepoint:
        return FakeSavepoint(self)

    async def commit(self) -> None:
        self.commits += 1
        self._release_lock()

    async def rollback(self) -> None:
        self.rollbacks += 1
        self._release_lock()


class FakeRepo:
    def __init__(self, *, rule: StrategyRule | None = None, version: StrategyRuleVersion | None = None):
        self.rule = rule or _rule()
        self.version = version or _version()
        self.gate: StrategyReplayGate | None = _gate()
        self.observation: StrategyShadowObservation | None = None
        self.daily: dict[date, StrategyDailyState] = {}
        self.code_states: dict[str, StrategyCodeState] = {}
        self.signals: dict[str, dict[str, Any]] = {}
        self.skips: dict[tuple[int, date, str], dict[str, Any]] = {}
        self.kill_switch = False
        self.account_switch: Any = None
        self.trigger_calls = 0
        self.next_signal_id = 1

    # ---- versions / gate ----
    async def list_shadow_versions(self):
        return [(self.rule, self.version)]

    async def fetch_latest_replay_gate(self, version_id: int):
        return self.gate

    async def get_account_switch(self, account_id: Any):
        return self.account_switch

    # ---- observation ----
    async def fetch_shadow_observation(self, version_id: int):
        return self.observation

    async def start_shadow_observation(self, *, rule_id: int, version_id: int, now: datetime):
        self.observation = StrategyShadowObservation(
            version_id=version_id,
            rule_id=rule_id,
            started_at=now,
            last_eval_at=None,
            last_code_tick_at=None,
            covered_seconds=0,
            evaluations=0,
            triggers=0,
            triggers_today=0,
            trade_date=None,
            gaps_count=0,
            invariant_errors=0,
            qualified_at=None,
            updated_at=now,
        )
        return self.observation

    async def update_shadow_observation(self, **kwargs: Any):
        assert self.observation is not None
        kwargs.pop("now", None)
        self.observation = replace(self.observation, **kwargs)
        return self.observation

    # ---- daily ----
    async def fetch_daily_state(self, version_id: int, trade_date: date):
        return self.daily.get(trade_date)

    async def upsert_daily_state(self, **kwargs: Any):
        now = kwargs.pop("now")
        kwargs["updated_at"] = now
        self.daily[kwargs["trade_date"]] = StrategyDailyState(**kwargs)
        return self.daily[kwargs["trade_date"]]

    # ---- code state ----
    async def list_code_states(self, version_id: int):
        return dict(self.code_states)

    async def fetch_code_state(self, version_id: int, code: str):
        return self.code_states.get(code)

    async def record_shadow_trigger(
        self, *, version_id: int, code: str, trade_date: date, now: datetime
    ) -> int:
        self.trigger_calls += 1
        state = self.code_states.get(code)
        fire_seq = (state.fire_seq if state is not None else 0) + 1
        self.code_states[code] = StrategyCodeState(
            version_id=version_id,
            code=code,
            trade_date=trade_date,
            fire_seq=fire_seq,
            entries_today=state.entries_today if state else 0,
            last_entry_at=state.last_entry_at if state else None,
            last_exit_at=state.last_exit_at if state else None,
            last_shadow_at=now,
            updated_at=now,
        )
        return fire_seq

    async def count_signals_for_day(self, *, version_id: int, trade_date: date, mode: str):
        return sum(
            1
            for s in self.signals.values()
            if s["version_id"] == version_id and s["trade_date"] == trade_date and s["mode"] == mode
        )

    async def insert_shadow_signal(self, **kwargs: Any):
        key = kwargs["idempotency_key"]
        if key in self.signals:
            return None
        row = {
            "order_id": None,
            "intent_price": None,
            "intent_qty": None,
            "sizing_pct": None,
            **kwargs,
            "id": self.next_signal_id,
            "mode": "shadow",
            "status": "shadow",
        }
        self.next_signal_id += 1
        self.signals[key] = row
        return row

    # ---- skip stats ----
    async def add_skip_stat(self, **kwargs: Any):
        key = (kwargs["version_id"], kwargs["trade_date"], kwargs["reason"])
        existing = self.skips.get(key)
        if existing is None:
            self.skips[key] = {
                "count": kwargs["count"],
                "first_at": kwargs["first_at"],
                "last_at": kwargs["last_at"],
                "sample": kwargs.get("sample"),
            }
        else:
            existing["count"] += kwargs["count"]
            existing["last_at"] = kwargs["last_at"]
            # 审查修复 #5：sample 保留「最近一次」上下文（非首次）
            if kwargs.get("sample") is not None:
                existing["sample"] = kwargs.get("sample")
        return self.skips[key]


class FakeFacts:
    def __init__(self, repo: FakeRepo):
        self._repo = repo

    async def kill_switch_enabled(self) -> bool:
        return self._repo.kill_switch


class FakeScope:
    def __init__(self, session: FakeSession):
        self._session = session

    async def __aenter__(self) -> FakeSession:
        return self._session

    async def __aexit__(self, *exc: object) -> None:
        return None


def _settings(**overrides: Any) -> Settings:
    base: dict[str, Any] = {
        "strategy_rules_enabled": True,
        "quote_stream_enabled": True,
        "strategy_rule_runner_interval_seconds": 3.0,
        "strategy_quote_max_age_seconds": 15.0,
        "strategy_shadow_min_seconds": 1800,
        "strategy_shadow_min_evals": 20,
        "strategy_shadow_max_signals_per_day": 2000,
        "strategy_gate_valid_days": 30,
    }
    base.update(overrides)
    return Settings(**base)


def _runner(
    repo: FakeRepo,
    session: FakeSession,
    ring: FakeRing | None,
    *,
    now: datetime = NOW,
    settings: Settings | None = None,
    monotonic: Any = None,
    temperature_provider: Any = None,
) -> StrategyRuleRunner:
    return StrategyRuleRunner(
        lambda: FakeScope(session),
        ring_provider=lambda: ring,
        settings=settings or _settings(),
        clock=lambda: now,
        repo_factory=lambda _session: repo,
        facts_factory=lambda _session: FakeFacts(repo),
        monotonic=monotonic or (lambda: 0.0),
        temperature_provider=temperature_provider,
    )


def _triggering_ring(code: str = "600000", *, now: datetime = NOW, price: str = "10.20") -> FakeRing:
    """30 秒前 10.00 → 现在 10.20（ret_30s=+2% > 0.5%）。"""
    prev_ts = now - timedelta(seconds=30)
    prev = SimpleNamespace(
        seq=1,
        trade_date=prev_ts.date(),
        ts=prev_ts,
        as_of=prev_ts,
        tick=SimpleNamespace(
            code=code,
            price=Decimal("10.00"),
            volume=10000,
            change_pct=Decimal(0),
            high=Decimal("10.50"),
            low=Decimal("9.60"),
            limit_up=Decimal("11.00"),
            limit_down=Decimal("9.00"),
            source="test",
            as_of=prev_ts,
        ),
        book=None,
    )
    cur = SimpleNamespace(
        seq=2,
        trade_date=now.date(),
        ts=now,
        as_of=now,
        tick=SimpleNamespace(
            code=code,
            price=Decimal(price),
            volume=12000,
            change_pct=Decimal("2.0"),
            high=Decimal("10.50"),
            low=Decimal("9.60"),
            limit_up=Decimal("11.00"),
            limit_down=Decimal("9.00"),
            source="test",
            as_of=now,
        ),
        book=None,
    )
    return FakeRing({code: [prev, cur]})


# ---------------------------------------------------------------------------
# 开关与 ring 可用性
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_feature_disabled_skips_everything():
    repo, session = FakeRepo(), FakeSession()
    runner = _runner(repo, session, _triggering_ring(), settings=_settings(strategy_rules_enabled=False))
    assert await runner.run_tick() == {"status": "feature_disabled"}
    assert session.executed == []


@pytest.mark.asyncio
async def test_quote_stream_disabled_only_reports_gap_no_eval():
    repo, session = FakeRepo(), FakeSession()
    runner = _runner(
        repo, session, _triggering_ring(), settings=_settings(quote_stream_enabled=False)
    )
    assert await runner.run_tick() == {"status": "quote_stream_disabled"}
    assert repo.observation is None
    assert repo.signals == {}


@pytest.mark.asyncio
async def test_ring_unavailable_when_none_or_empty():
    repo, session = FakeRepo(), FakeSession()
    assert await _runner(repo, session, None).run_tick() == {"status": "ring_unavailable"}
    assert await _runner(repo, session, FakeRing({})).run_tick() == {"status": "ring_unavailable"}
    assert session.executed == []


# ---------------------------------------------------------------------------
# advisory lock（多实例单飞）
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_advisory_lock_skips_when_held_by_other_instance():
    repo, session = FakeRepo(), FakeSession(locked=False)
    runner = _runner(repo, session, _triggering_ring())
    assert await runner.run_tick() == {"status": "advisory_skipped"}
    assert any(ADVISORY_LOCK_SQL in sql for sql in session.executed)
    assert repo.observation is None
    # 另一实例同拍拿锁成功并正常评估
    session2 = FakeSession(locked=True)
    result = await _runner(repo, session2, _triggering_ring()).run_tick()
    assert result["status"] == "ok"
    assert session2.lock_held is False  # finally 已释放


@pytest.mark.asyncio
async def test_two_runners_share_lock_single_flight():
    repo = FakeRepo()
    lock_state = SharedLock()
    a = _runner(repo, FakeSession(lock_state=lock_state), _triggering_ring())
    b = _runner(repo, FakeSession(lock_state=lock_state), _triggering_ring())
    first = await a.run_tick()
    assert first["status"] == "ok"
    assert lock_state.held is False  # 拍末 finally 释放

    # 模拟另一实例正在评估：锁被占用时本实例跳过（单飞）
    lock_state.held = True
    blocked = await b.run_tick()
    assert blocked["status"] == "advisory_skipped"
    assert repo.trigger_calls == 1
    lock_state.held = False

    # 冷却过后第二拍写第二条信号，idempotency_key 不同（fire_seq 递增）
    later = NOW + timedelta(seconds=301)
    b2 = _runner(repo, FakeSession(lock_state=lock_state), _triggering_ring(now=later), now=later)
    second = await b2.run_tick()
    assert second["status"] == "ok"
    assert repo.trigger_calls == 2
    assert len(repo.signals) == 2
    keys = sorted(repo.signals)
    assert keys[0] != keys[1]
    assert keys[0].endswith(":1:b") and keys[1].endswith(":2:b")


# ---------------------------------------------------------------------------
# 评估数 / 覆盖秒 / 触发写影子信号
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_single_tick_counts_evals_coverage_and_writes_shadow_signal():
    repo, session = FakeRepo(), FakeSession()
    runner = _runner(repo, session, _triggering_ring())
    result = await runner.run_tick()

    assert result["status"] == "ok"
    assert result["versions"] == 1
    assert result["evaluations"] == 1
    assert result["triggers"] == 1
    assert result["signals_written"] == 1
    assert session.commits == 1

    obs = repo.observation
    assert obs is not None
    assert obs.evaluations == 1
    assert obs.covered_seconds == 3  # 1 个有效代码 × 3s
    assert obs.triggers == 1
    assert obs.triggers_today == 1
    assert obs.qualified_at is None
    assert obs.invariant_errors == 0

    daily = repo.daily[NOW.date()]
    assert daily.evaluations == 1
    assert daily.evaluated_codes == 1
    assert daily.shadow_evals == 1
    assert daily.shadow_triggers == 1
    assert daily.entries == 0 and daily.orders == 0  # 影子不记账

    (signal,) = repo.signals.values()
    assert signal["mode"] == "shadow"
    assert signal["status"] == "shadow"
    assert signal["leg"] == "b"
    assert signal["fire_seq"] == 1
    assert signal["code"] == "600000"
    assert signal["idempotency_key"] == f"srule:21:600000:{NOW.date():%Y%m%d}:1:b"
    assert signal["intent_qty"] is None  # 影子不算手数、不下单
    assert signal["intent_price"] is None
    assert signal["order_id"] is None
    assert signal["as_of"] == NOW
    assert signal["snapshot"]["shadow_mode"] is True
    assert signal["snapshot"]["features"]["ret_30s"] == "2.000000"
    assert signal["snapshot"]["features"]["market_temperature_score"] is None
    assert signal["snapshot"]["decision"]["leg"] == "b"
    assert signal["snapshot"]["quote"]["price"] == "10.20"
    assert repo.code_states["600000"].last_shadow_at == NOW


@pytest.mark.asyncio
async def test_cooldown_blocks_second_trigger_within_window():
    repo, session = FakeRepo(), FakeSession()
    runner = _runner(repo, session, _triggering_ring())
    await runner.run_tick()
    # 10 秒后再跑：冷却 300s 未过 → 只累计 skip cooldown，不再写信号
    later = NOW + timedelta(seconds=10)
    ring = _triggering_ring(now=later)
    result = await _runner(repo, session, ring, now=later).run_tick()
    assert result["signals_written"] == 0
    assert result["triggers"] == 0
    assert result["skipped"]["cooldown"] == 1
    assert len(repo.signals) == 1
    assert repo.skips[(21, later.date(), "cooldown")]["count"] == 1
    obs = repo.observation
    assert obs is not None
    assert obs.evaluations == 2
    assert obs.covered_seconds == 6
    assert obs.triggers == 1


@pytest.mark.asyncio
async def test_covered_seconds_is_wall_clock_not_multiplied_by_codes():
    # 审查修复 #20：covered_seconds 是墙钟覆盖（30 分钟连续竞价），不按代码数放大——20 码 90 秒不得达标。
    settings = _settings(strategy_shadow_min_seconds=1800, strategy_shadow_min_evals=2)
    repo, session = FakeRepo(), FakeSession()
    ring = FakeRing(
        {
            "600000": _triggering_ring("600000").series("600000"),
            "600001": _triggering_ring("600001").series("600001"),
        }
    )
    repo.version = _version(spec=_spec(codes=["600000", "600001"]))
    runner = _runner(repo, session, ring, settings=settings)
    r1 = await runner.run_tick()
    assert r1["evaluations"] == 2
    obs = repo.observation
    assert obs is not None
    assert obs.covered_seconds == 3  # 1 拍 × 3s，不乘 2 个代码
    assert obs.evaluations == 2
    assert obs.qualified_at is None
    # 30 拍后也只覆盖 90s（3s/拍），仍不达标 1800s
    for _ in range(29):
        await _runner(repo, FakeSession(), ring, settings=settings).run_tick()
    assert repo.observation is not None
    assert repo.observation.covered_seconds == 90
    assert repo.observation.qualified_at is None


@pytest.mark.asyncio
async def test_qualified_at_set_only_when_thresholds_and_gate_valid():
    # 墙钟口径：每拍 +3s、2 evals（2 codes）；4 拍 = 12s / 8 evals → 达标。
    settings = _settings(strategy_shadow_min_seconds=12, strategy_shadow_min_evals=8)
    repo, session = FakeRepo(), FakeSession()
    ring = FakeRing(
        {
            "600000": _triggering_ring("600000").series("600000"),
            "600001": _triggering_ring("600001").series("600001"),
        }
    )
    repo.version = _version(spec=_spec(codes=["600000", "600001"]))
    runner = _runner(repo, session, ring, settings=settings)

    for expected_covered in (3, 6, 9):
        r = await runner.run_tick()
        assert r["evaluations"] == 2
        assert repo.observation is not None
        assert repo.observation.covered_seconds == expected_covered
        assert repo.observation.qualified_at is None

    r4 = await runner.run_tick()
    assert r4["evaluations"] == 2
    assert repo.observation is not None
    assert repo.observation.covered_seconds == 12
    assert repo.observation.evaluations == 8
    assert repo.observation.qualified_at == NOW


@pytest.mark.asyncio
async def test_evaluated_codes_accumulates_per_tick():
    # 审查修复 #3：strategy_daily_state.evaluated_codes 是「有效评估代码拍数」，逐拍累加 used_codes。
    repo = FakeRepo()
    repo.version = _version(spec=_spec(codes=["600000", "600001"]))
    both = FakeRing(
        {
            "600000": _triggering_ring("600000").series("600000"),
            "600001": _triggering_ring("600001").series("600001"),
        }
    )
    only_one = FakeRing({"600000": _triggering_ring("600000").series("600000")})
    only_two = FakeRing({"600001": _triggering_ring("600001").series("600001")})

    await _runner(repo, FakeSession(), both).run_tick()  # used=2
    assert repo.daily[NOW.date()].evaluated_codes == 2
    await _runner(repo, FakeSession(), only_one).run_tick()  # used=1 → 3
    assert repo.daily[NOW.date()].evaluated_codes == 3
    await _runner(repo, FakeSession(), only_two).run_tick()  # used=1 → 4
    assert repo.daily[NOW.date()].evaluated_codes == 4
    await _runner(repo, FakeSession(), both).run_tick()  # used=2 → 6
    assert repo.daily[NOW.date()].evaluated_codes == 6
    assert repo.observation is not None
    assert repo.observation.evaluations == 6
    assert repo.observation.covered_seconds == 12  # 4 拍 × 3s 墙钟


@pytest.mark.asyncio
async def test_qualified_at_not_set_when_gate_expired():
    settings = _settings(strategy_shadow_min_seconds=3, strategy_shadow_min_evals=1)
    repo = FakeRepo()
    repo.gate = _gate(created_at=NOW - timedelta(days=31))  # 30 天有效期已过
    runner = _runner(repo, FakeSession(), _triggering_ring(), settings=settings)
    await runner.run_tick()
    assert repo.observation is not None
    assert repo.observation.covered_seconds >= 3
    assert repo.observation.qualified_at is None


@pytest.mark.asyncio
async def test_qualified_at_not_set_when_gate_missing_or_not_allowed():
    settings = _settings(strategy_shadow_min_seconds=3, strategy_shadow_min_evals=1)
    for gate in (None, _gate(allowed=False)):
        repo = FakeRepo()
        repo.gate = gate
        runner = _runner(repo, FakeSession(), _triggering_ring(), settings=settings)
        await runner.run_tick()
        assert repo.observation is not None
        assert repo.observation.qualified_at is None


# ---------------------------------------------------------------------------
# 每日上限（每版本每日 2000，可配）+ skip 聚合
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_daily_signal_cap_counts_triggers_without_writing_rows():
    settings = _settings(strategy_shadow_max_signals_per_day=1)
    repo, session = FakeRepo(), FakeSession()
    repo.version = _version(spec=_spec(codes=["600000", "600001"]))
    ring = FakeRing(
        {
            "600000": _triggering_ring("600000").series("600000"),
            "600001": _triggering_ring("600001").series("600001"),
        }
    )
    runner = _runner(repo, session, ring, settings=settings)
    result = await runner.run_tick()

    assert result["signals_written"] == 1
    assert result["triggers"] == 1  # 只计真正写行的触发；超额不写行
    assert result["skipped"]["shadow_cap"] == 1
    assert len(repo.signals) == 1
    obs = repo.observation
    assert obs is not None
    # 审查修复 #19：达日上限后不虚增 triggers（只在冷却节流后按一次窗口记 skip）
    assert obs.triggers == 1
    assert obs.triggers_today == 1
    assert repo.skips[(21, NOW.date(), "shadow_cap")]["count"] == 1
    assert repo.daily[NOW.date()].shadow_triggers == 1


@pytest.mark.asyncio
async def test_default_daily_cap_is_2000():
    settings = _settings()
    assert settings.strategy_shadow_max_signals_per_day == 2000


@pytest.mark.asyncio
async def test_no_quote_and_stale_are_aggregated_and_not_evaluated():
    repo, session = FakeRepo(), FakeSession()
    repo.version = _version(spec=_spec(codes=["600000", "600001"]))
    stale_now = NOW
    stale_entry = _triggering_ring(now=NOW - timedelta(seconds=60)).latest("600000")
    ring = FakeRing({"600000": [stale_entry]})  # 600001 无报价
    runner = _runner(repo, session, ring, now=stale_now)
    result = await runner.run_tick()

    assert result["evaluations"] == 0
    assert result["triggers"] == 0
    assert result["skipped"] == {"no_quote": 1, "quote_stale": 1}
    assert repo.signals == {}
    obs = repo.observation
    assert obs is not None
    assert obs.evaluations == 0
    assert obs.covered_seconds == 0
    assert obs.gaps_count == 1
    assert obs.last_eval_at is None
    assert repo.skips[(21, NOW.date(), "no_quote")]["count"] == 1
    assert repo.skips[(21, NOW.date(), "quote_stale")]["count"] == 1
    assert repo.skips[(21, NOW.date(), "quote_stale")]["sample"]["age_seconds"] == 60.0
    assert repo.daily[NOW.date()].gap_ticks == 1


@pytest.mark.asyncio
async def test_feature_unknown_is_recorded_and_does_not_trigger():
    unknown_when = {"feature": "market_temperature_score", "op": "gt", "value": 50}
    repo, session = FakeRepo(), FakeSession()
    repo.version = _version(spec=_spec(when=unknown_when))
    ring = _triggering_ring()
    runner = _runner(repo, session, ring)
    result = await runner.run_tick()

    assert result["evaluations"] == 1
    assert result["signals_written"] == 0
    assert result["skipped"]["feature_unknown"] == 1
    assert repo.signals == {}
    assert repo.skips[(21, NOW.date(), "feature_unknown")]["count"] == 1
    assert repo.observation is not None
    assert repo.observation.triggers == 0


@pytest.mark.asyncio
async def test_kill_switch_and_account_switch_skip_whole_version():
    repo, session = FakeRepo(), FakeSession()
    repo.kill_switch = True
    result = await _runner(repo, session, _triggering_ring()).run_tick()
    assert result["evaluations"] == 0
    assert result["skipped"]["kill_switch"] == 1
    assert repo.skips[(21, NOW.date(), "kill_switch")]["count"] == 1
    assert repo.observation is None

    repo2 = FakeRepo()
    repo2.account_switch = SimpleNamespace(enabled=True)
    result2 = await _runner(repo2, FakeSession(), _triggering_ring()).run_tick()
    assert result2["skipped"]["account_switch"] == 1
    assert repo2.signals == {}


@pytest.mark.asyncio
async def test_tick_budget_defers_versions():
    repo, session = FakeRepo(), FakeSession()
    ticks = iter([0.0, 100.0, 100.0])
    runner = _runner(
        repo, session, _triggering_ring(), monotonic=lambda: next(ticks)
    )
    result = await runner.run_tick()
    assert result["deferred_versions"] == 1
    assert result["evaluations"] == 0


@pytest.mark.asyncio
async def test_duplicate_signal_key_marks_invariant_error():
    class DupRepo(FakeRepo):
        async def insert_shadow_signal(self, **kwargs: Any):
            return None  # on conflict do nothing → 重复幂等键

    repo = DupRepo()
    result = await _runner(repo, FakeSession(), _triggering_ring()).run_tick()
    assert result["signals_written"] == 0
    assert result["invariant_errors"] == 1
    assert repo.observation is not None
    assert repo.observation.invariant_errors == 1
    # 有 invariant_errors 时不置 qualified_at
    assert repo.observation.qualified_at is None


# ---------------------------------------------------------------------------
# 审查修复回归：#6 连续竞价时段 / #8 入场窗口与退出腿 / #2 633 温度 /
# #9 #12 版本异常隔离与 SAVEPOINT / #11 eval 预算 / #13 duration / #19 冷却 / 墙钟
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "moment",
    [
        datetime(2026, 11, 20, 3, 45, tzinfo=UTC),  # 11:45 午休
        datetime(2026, 11, 20, 1, 25, tzinfo=UTC),  # 09:25 集合竞价
        datetime(2026, 11, 20, 6, 58, tzinfo=UTC),  # 14:58 收盘集合竞价
        datetime(2026, 11, 20, 7, 5, tzinfo=UTC),  # 15:05 盘后
        datetime(2026, 11, 21, 2, 0, tzinfo=UTC),  # 周六非交易日
    ],
)
async def test_non_continuous_session_skips_whole_tick(moment):
    # 审查修复 #6/#14：非连续竞价（09:30–11:30、13:00–14:57 之外）或非交易日整拍 skip，
    # 不评估、不写信号、不累计覆盖秒。
    repo, session = FakeRepo(), FakeSession()
    ring = _triggering_ring(now=moment)
    result = await _runner(repo, session, ring, now=moment).run_tick()
    assert result == {"status": "ring_unavailable"}
    assert repo.observation is None
    assert repo.signals == {}
    assert repo.daily == {}
    assert session.commits == 0


@pytest.mark.asyncio
async def test_continuous_session_boundaries_evaluate():
    # 09:30 与 14:57 前一秒在连续竞价内，正常评估
    for moment in (
        datetime(2026, 11, 20, 1, 30, tzinfo=UTC),  # 09:30 CST
        datetime(2026, 11, 20, 6, 56, 59, tzinfo=UTC),  # 14:56:59 CST
    ):
        repo = FakeRepo()
        result = await _runner(
            repo, FakeSession(), _triggering_ring(now=moment), now=moment
        ).run_tick()
        assert result["status"] == "ok"
        assert result["evaluations"] == 1


@pytest.mark.asyncio
async def test_entry_window_closed_records_window_closed_and_exit_time_leg():
    # 09:32 在连续竞价内但早于 entry.window(09:35–14:55)：入场不评估、记 window_closed；
    # exit.time=09:31 已到点 → 走 s 腿（影子只判条件）。
    moment = datetime(2026, 11, 20, 1, 32, tzinfo=UTC)  # 09:32 CST
    spec = _spec()
    spec["exit"]["time"] = "09:31"
    repo, session = FakeRepo(), FakeSession()
    repo.version = _version(spec=spec)
    result = await _runner(
        repo, session, _triggering_ring(now=moment), now=moment
    ).run_tick()
    assert result["signals_written"] == 1
    assert result["skipped"].get("window_closed") == 1
    assert result["skipped"].get("feature_unknown") is None
    (signal,) = repo.signals.values()
    assert signal["leg"] == "s"
    stats = repo.skips[(21, moment.date(), "window_closed")]
    assert stats["count"] == 1
    assert stats["sample"]["now"] == "09:32"


@pytest.mark.asyncio
async def test_entry_window_boundaries_are_inclusive():
    # entry.window 端点闭区间：09:35 与 14:55 都在窗内 → b 腿
    for moment in (
        datetime(2026, 11, 20, 1, 35, tzinfo=UTC),  # 09:35 CST
        datetime(2026, 11, 20, 6, 55, tzinfo=UTC),  # 14:55 CST
    ):
        repo = FakeRepo()
        result = await _runner(
            repo, FakeSession(), _triggering_ring(now=moment), now=moment
        ).run_tick()
        assert result["signals_written"] == 1
        (signal,) = repo.signals.values()
        assert signal["leg"] == "b"


@pytest.mark.asyncio
async def test_window_closed_does_not_block_exit_when_condition():
    # 窗口外 exit.when 仍独立评估（不因 window_closed 混淆）
    moment = datetime(2026, 11, 20, 1, 32, tzinfo=UTC)  # 09:32 CST，窗外
    spec = _spec()
    spec["entry"]["when"] = {"feature": "ret_30s", "op": "gt", "value": 99}
    spec["exit"]["when"] = {"feature": "ret_30s", "op": "gt", "value": 0.5}
    spec["exit"]["time"] = "14:50"
    repo, session = FakeRepo(), FakeSession()
    repo.version = _version(spec=spec)
    result = await _runner(
        repo, session, _triggering_ring(now=moment), now=moment
    ).run_tick()
    assert result["signals_written"] == 1
    (signal,) = repo.signals.values()
    assert signal["leg"] == "s"
    assert result["skipped"].get("window_closed") == 1


@pytest.mark.asyncio
async def test_exit_leg_uses_exit_cooldown_not_entry_cooldown():
    moment = datetime(2026, 11, 20, 1, 32, tzinfo=UTC)  # 09:32 CST
    spec = _spec()
    spec["exit"]["time"] = "09:31"
    spec["exit"]["cooldown_seconds"] = 30
    repo = FakeRepo()
    repo.version = _version(spec=spec)
    r1 = await _runner(
        repo, FakeSession(), _triggering_ring(now=moment), now=moment
    ).run_tick()
    assert r1["signals_written"] == 1
    # +40s：entry 冷却 300s 未过，但 exit 冷却 30s 已过 → 允许再触发
    later = moment + timedelta(seconds=40)
    r2 = await _runner(
        repo, FakeSession(), _triggering_ring(now=later), now=later
    ).run_tick()
    assert r2["signals_written"] == 1
    # +10s：exit 冷却 30s 内 → cooldown skip
    later2 = later + timedelta(seconds=10)
    r3 = await _runner(
        repo, FakeSession(), _triggering_ring(now=later2), now=later2
    ).run_tick()
    assert r3["signals_written"] == 0
    assert r3["skipped"]["cooldown"] == 1


@pytest.mark.asyncio
async def test_temperature_provider_populates_features_and_market_ctx():
    when = {"feature": "market_temperature_score", "op": "gt", "value": 50}
    repo, session = FakeRepo(), FakeSession()
    repo.version = _version(spec=_spec(when=when))

    async def provider(now, codes):
        assert codes == ("600000",)
        return {
            "market_temperature_score": "65.5",
            "sector_temperature_score": "48.0",
            "stock_microstructure_score": {"600000": "72.25"},
            "source": "633:test",
            "gaps": [],
        }

    result = await _runner(
        repo, session, _triggering_ring(), temperature_provider=provider
    ).run_tick()
    assert result["signals_written"] == 1
    (signal,) = repo.signals.values()
    snapshot = signal["snapshot"]
    assert snapshot["features"]["market_temperature_score"] == "65.5"
    assert snapshot["features"]["sector_temperature_score"] == "48.0"
    assert snapshot["features"]["stock_microstructure_score"] == "72.25"
    ctx = snapshot["market_ctx"]
    assert ctx["market_temperature_score"] == "65.5"
    assert ctx["sector_temperature_score"] == "48.0"
    assert ctx["stock_microstructure_score"] == "72.25"
    assert ctx["temperature_source"] == "633:test"
    assert ctx["temperature_gaps"] == []
    assert repo.observation is not None
    assert repo.observation.gaps_count == 0


@pytest.mark.asyncio
async def test_temperature_missing_is_null_gap_not_zero():
    # 无 provider：温度三项为 None（Unknown，不补 0），且记 temperature.unavailable gap
    when = {"feature": "market_temperature_score", "op": "gt", "value": 0}
    repo, session = FakeRepo(), FakeSession()
    repo.version = _version(spec=_spec(when=when))
    result = await _runner(repo, session, _triggering_ring()).run_tick()
    assert result["signals_written"] == 0
    assert result["skipped"]["feature_unknown"] == 1
    sample = repo.skips[(21, NOW.date(), "feature_unknown")]["sample"]
    assert "market_temperature_score" in sample["missing"]
    assert repo.observation is not None
    assert repo.observation.gaps_count == 1
    assert repo.daily[NOW.date()].gap_ticks == 1


@pytest.mark.asyncio
async def test_temperature_provider_error_records_gap_and_continues():
    def provider(now, codes):
        raise RuntimeError("633 down")

    repo, session = FakeRepo(), FakeSession()
    result = await _runner(
        repo, session, _triggering_ring(), temperature_provider=provider
    ).run_tick()
    # 温度失败不阻断其它特征：ret_30s 仍可触发
    assert result["signals_written"] == 1
    (signal,) = repo.signals.values()
    ctx = signal["snapshot"]["market_ctx"]
    assert ctx["market_temperature_score"] is None
    assert ctx["sector_temperature_score"] is None
    assert ctx["temperature_gaps"] == ["temperature.provider_error"]
    assert signal["snapshot"]["features"]["market_temperature_score"] is None
    assert signal["snapshot"]["features"]["ret_30s"] == "2.000000"
    assert repo.observation is not None
    assert repo.observation.gaps_count == 1


@pytest.mark.asyncio
async def test_version_exception_isolated_by_savepoint_and_persisted():
    class TwoVersionRepo(FakeRepo):
        def __init__(self) -> None:
            super().__init__()
            self.observations: dict[int, StrategyShadowObservation] = {}
            self.fail_second = True

        async def list_shadow_versions(self):
            second_rule = replace(self.rule, id=12, rule_key="rule_b")
            second_version = replace(
                self.version, id=22, rule_id=12, spec=_spec(codes=["600001"])
            )
            return [(self.rule, self.version), (second_rule, second_version)]

        async def fetch_daily_state(self, version_id: int, trade_date: date):
            if version_id == 22 and self.fail_second:
                self.fail_second = False
                raise RuntimeError("db exploded for v22")
            return self.daily.get((version_id, trade_date))

        async def upsert_daily_state(self, **kwargs: Any):
            now = kwargs.pop("now")
            kwargs["updated_at"] = now
            row = StrategyDailyState(**kwargs)
            self.daily[(kwargs["version_id"], kwargs["trade_date"])] = row
            return row

        async def fetch_shadow_observation(self, version_id: int):
            return self.observations.get(version_id)

        async def start_shadow_observation(self, *, rule_id: int, version_id: int, now: datetime):
            obs = StrategyShadowObservation(
                version_id=version_id,
                rule_id=rule_id,
                started_at=now,
                last_eval_at=None,
                last_code_tick_at=None,
                covered_seconds=0,
                evaluations=0,
                triggers=0,
                triggers_today=0,
                trade_date=None,
                gaps_count=0,
                invariant_errors=0,
                qualified_at=None,
                updated_at=now,
            )
            self.observations[version_id] = obs
            return obs

        async def update_shadow_observation(self, **kwargs: Any):
            kwargs.pop("now", None)
            version_id = kwargs.pop("version_id")
            obs = replace(self.observations[version_id], **kwargs)
            self.observations[version_id] = obs
            return obs

    repo = TwoVersionRepo()
    ring = FakeRing(
        {
            "600000": _triggering_ring("600000").series("600000"),
            "600001": _triggering_ring("600001").series("600001"),
        }
    )
    session = FakeSession()
    result = await _runner(repo, session, ring).run_tick()

    # 失败的 v22 只影响自己：v21 正常评估；SAVEPOINT 回滚；invariant_errors 持久化
    assert result["status"] == "ok"
    assert result["evaluations"] == 1
    assert result["invariant_errors"] == 1
    assert session.savepoints == 2
    assert session.savepoint_rollbacks == 1
    assert repo.observations[21].evaluations == 1
    assert repo.observations[21].invariant_errors == 0
    assert repo.observations[22].invariant_errors == 1
    assert repo.observations[22].qualified_at is None
    assert repo.daily[(21, NOW.date())].evaluations == 1

    # 下一拍锁已释放可重新获得，两个版本都成功，invariant_errors 仍为 1 → 不达标
    session2 = FakeSession()
    result2 = await _runner(
        repo, session2, ring, settings=_settings(strategy_shadow_min_seconds=3, strategy_shadow_min_evals=1)
    ).run_tick()
    assert result2["status"] == "ok"
    assert result2["evaluations"] == 2
    assert repo.observations[22].invariant_errors == 1
    assert repo.observations[22].qualified_at is None


@pytest.mark.asyncio
async def test_eval_budget_stops_remaining_codes_and_marks_deferred():
    settings = _settings(strategy_rule_runner_eval_budget_seconds=1.5)
    repo, session = FakeRepo(), FakeSession()
    repo.version = _version(spec=_spec(codes=["600000", "600001"]))
    ring = FakeRing(
        {
            "600000": _triggering_ring("600000").series("600000"),
            "600001": _triggering_ring("600001").series("600001"),
        }
    )
    # 调用顺序：tick deadline(0.0) → 版本 deadline(0.0) → started(0.0)
    # → code1 预算检查(0.0) → code2 预算检查(5.0) → elapsed(5.0)
    seq = iter([0.0, 0.0, 0.0, 0.0, 5.0, 5.0])
    value = [0.0]
    def monotonic() -> float:
        try:
            value[0] = next(seq)
        except StopIteration:
            pass
        return value[0]

    result = await _runner(
        repo, session, ring, settings=settings, monotonic=monotonic
    ).run_tick()
    assert result["evaluations"] == 1
    assert result["deferred_versions"] == 1
    assert repo.observation is not None
    assert repo.observation.evaluations == 1
    assert repo.daily[NOW.date()].evaluated_codes == 1
    assert repo.daily[NOW.date()].duration_ms_total == 5000


@pytest.mark.asyncio
async def test_duration_ms_accumulates_and_tracks_max():
    repo = FakeRepo()
    ring = _triggering_ring()

    def make_clock(elapsed_seconds: float):
        # deadline / 版本 deadline / started 均为 0.0；code 预算检查 0.0；elapsed = elapsed_seconds
        calls = iter([0.0, 0.0, 0.0, 0.0, elapsed_seconds])
        last = [0.0]

        def monotonic() -> float:
            try:
                last[0] = next(calls)
            except StopIteration:
                pass
            return last[0]

        return monotonic

    # 第一拍 250ms → 第二拍 400ms → 累计 650ms，最大 400ms
    await _runner(repo, FakeSession(), ring, monotonic=make_clock(0.25)).run_tick()
    daily = repo.daily[NOW.date()]
    assert daily.duration_ms_total == 250
    assert daily.duration_ms_max == 250
    await _runner(repo, FakeSession(), ring, monotonic=make_clock(0.40)).run_tick()
    daily = repo.daily[NOW.date()]
    assert daily.duration_ms_total == 650
    assert daily.duration_ms_max == 400


@pytest.mark.asyncio
async def test_skip_stat_sample_keeps_latest_context():
    repo, session = FakeRepo(), FakeSession()
    runner = _runner(repo, session, _triggering_ring())
    await runner.run_tick()  # 写第一条信号，last_shadow_at = NOW
    later1 = NOW + timedelta(seconds=10)
    await _runner(
        repo, FakeSession(), _triggering_ring(now=later1), now=later1
    ).run_tick()
    later2 = NOW + timedelta(seconds=20)
    await _runner(
        repo, FakeSession(), _triggering_ring(now=later2), now=later2
    ).run_tick()
    stats = repo.skips[(21, NOW.date(), "cooldown")]
    assert stats["count"] == 2
    # 审查修复 #5：sample 保存最近一次上下文（19.5/20s），而不是首次（10s）
    assert stats["sample"]["elapsed_seconds"] == 20.0


def _four_frame_ring(now: datetime = NOW) -> FakeRing:
    """4 帧覆盖 130s：动量/量比/回撤三项可用（覆盖 60% ≥ 50%），可算出个股微观分。"""
    def frame(offset_seconds: int, price: str, volume: int, seq: int) -> SimpleNamespace:
        ts = now - timedelta(seconds=offset_seconds)
        tick = SimpleNamespace(
            code="600000",
            price=Decimal(price),
            change_pct=Decimal("2.0"),
            volume=volume,
            high=Decimal("10.50"),
            low=Decimal("9.60"),
            limit_up=Decimal("11.00"),
            limit_down=Decimal("9.00"),
            source="test",
            as_of=ts,
        )
        return SimpleNamespace(
            seq=seq, trade_date=ts.date(), ts=ts, as_of=ts, tick=tick, book=None
        )

    return FakeRing(
        {
            "600000": [
                frame(130, "9.95", 9000, 1),
                frame(70, "10.00", 10000, 2),
                frame(35, "10.10", 12000, 3),
                frame(0, "10.20", 14000, 4),
            ]
        }
    )


@pytest.mark.asyncio
async def test_shadow_signal_stock_microstructure_score_computed_from_frames():
    # 不传 633 provider 时，个股微观分仍由可见帧纯函数算出（与回放同函数）
    repo, session = FakeRepo(), FakeSession()
    result = await _runner(repo, session, _four_frame_ring()).run_tick()
    assert result["signals_written"] == 1
    (signal,) = repo.signals.values()
    feature_score = signal["snapshot"]["features"]["stock_microstructure_score"]
    assert feature_score is not None
    assert Decimal(feature_score) >= Decimal(50)
    assert signal["snapshot"]["market_ctx"]["stock_microstructure_score"] == feature_score
    # 温度缺失不补 0：market/sector 为 null 且记 gap
    assert signal["snapshot"]["market_ctx"]["market_temperature_score"] is None
    assert signal["snapshot"]["market_ctx"]["temperature_gaps"] == ["temperature.unavailable"]


@pytest.mark.asyncio
async def test_stock_microstructure_score_insufficient_coverage_is_unknown():
    # 只有 2 帧（30s）：可用覆盖 40% < 50% → Unknown，不补 0（宁缺毋滥）
    repo, session = FakeRepo(), FakeSession()
    result = await _runner(repo, session, _triggering_ring()).run_tick()
    assert result["signals_written"] == 1
    (signal,) = repo.signals.values()
    assert signal["snapshot"]["features"]["stock_microstructure_score"] is None


# ---------------------------------------------------------------------------
# 源码闸：影子路径绝不调用下单 / 冻结 / 撤单（AST 扫真实调用与导入，非注释）
# ---------------------------------------------------------------------------

FORBIDDEN_CALL_NAMES = (
    "place_order",
    "PlaceOrder",
    "cancel_order",
    "CancelOrder",
    "freeze_cash",
    "unfreeze",
    "submit_order",
    "freeze",
)


def _called_names(source: str) -> tuple[set[str], set[str]]:
    import ast

    tree = ast.parse(source)
    calls: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Name):
                calls.add(func.id)
            elif isinstance(func, ast.Attribute):
                calls.add(func.attr)
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                modules.add(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module:
            modules.add(node.module)
    return calls, modules


def test_shadow_code_never_calls_order_placement():
    app_dir = Path(__file__).resolve().parents[1] / "app"
    targets = [
        app_dir / "strategy" / "application" / "rule_runner.py",
        app_dir / "strategy" / "application" / "rule_shadow.py",
        app_dir / "strategy" / "domain" / "rule_gate.py",
        app_dir / "strategy" / "domain" / "rule_replay.py",
    ]
    for path in targets:
        calls, _modules = _called_names(path.read_text(encoding="utf-8"))
        forbidden = calls & set(FORBIDDEN_CALL_NAMES)
        assert not forbidden, f"{path.name} 调用了禁用函数 {sorted(forbidden)}"


def test_runner_imports_no_trading_execution_modules():
    path = Path(__file__).resolve().parents[1] / "app" / "strategy" / "application" / "rule_runner.py"
    _calls, modules = _called_names(path.read_text(encoding="utf-8"))
    for module in modules:
        assert not module.startswith("app.trading.application"), module
        assert not module.startswith("app.trading.infrastructure"), module
    assert "app.strategy.application.rule_lifecycle" not in modules


@pytest.mark.asyncio
async def test_shadow_runner_with_633_temperature_provider_end_to_end():
    """真实 StrategyTemperatureProvider 注入：633 三源分数进特征与 market_ctx，gap 为空。"""
    from contextlib import asynccontextmanager

    from app.marketdata.application.strategy_temperature import StrategyTemperatureProvider
    from app.shared.kernel.result import ToolResult

    class _UseCase:
        def __init__(self, result):
            self._result = result
            self.calls = 0

        async def execute(self, *args, **kwargs):
            self.calls += 1
            return self._result

    class _Repo:
        async def sector_members_by_board(self, *, kind=None):
            return {"BK001": ["600000"]}

    @asynccontextmanager
    async def _scope():
        yield _Repo()

    micro = {
        "available": True,
        "ret_30s": 0.005,
        "volume_ratio_60s": 1.5,
        "book": {"available": True, "imbalance_top1": 0.2, "spread_bps": 10.0},
        "pullback_from_high": -0.01,
    }
    provider = StrategyTemperatureProvider(
        market=_UseCase(ToolResult.ok_result({"temperature": {"available": True, "score": 65.5}})),
        stock=_UseCase(ToolResult.ok_result({"microstructure": micro})),
        sector=_UseCase(
            ToolResult.ok_result(
                {"sector_temperature": {"available": True, "strength": {"rank_pct": 0.9}}}
            )
        ),
        repo_scope=_scope,
    )
    when = {"feature": "market_temperature_score", "op": "gt", "value": 50}
    repo, session = FakeRepo(), FakeSession()
    repo.version = _version(spec=_spec(when=when))

    result = await _runner(
        repo, session, _triggering_ring(), temperature_provider=provider.snapshot
    ).run_tick()

    assert result["signals_written"] == 1
    (signal,) = repo.signals.values()
    snapshot = signal["snapshot"]
    assert snapshot["features"]["market_temperature_score"] == "65.5"
    assert snapshot["features"]["sector_temperature_score"] == "90.0"
    assert snapshot["features"]["stock_microstructure_score"] is not None
    ctx = snapshot["market_ctx"]
    assert ctx["market_temperature_score"] == "65.5"
    assert ctx["sector_temperature_score"] == "90.0"
    assert ctx["stock_microstructure_score"] == snapshot["features"]["stock_microstructure_score"]
    assert ctx["temperature_source"] == "633"
    assert ctx["temperature_gaps"] == []
    assert repo.observation is not None
    assert repo.observation.gaps_count == 0
