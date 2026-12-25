"""回放门槛（item 640 S2）——三条件判定、30 天有效期与失败不转状态。

纯领域 `evaluate_replay_gate` + 应用用例 `RecordReplayGate` / `GetReplayGate`（替身仓储/回放端口）。
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from typing import Any
from uuid import uuid4

import pytest

from app.core.config import Settings
from app.shared.kernel.errors import Conflict, InvalidArgument
from app.shared.kernel.result import ToolResult, ok
from app.strategy.application.journal import JournalViewer
from app.strategy.application.rule_replay import GetReplayGate, RecordReplayGate
from app.strategy.domain.errors import FeatureDisabled, RuleVersionNotFound
from app.strategy.domain.rule import StrategyRule, StrategyRuleVersion
from app.strategy.domain.rule_gate import (
    GATE_REASON_ENGINE_MISMATCH,
    GATE_REASON_INSUFFICIENT_TRADES,
    GATE_REASON_MISSING_FINGERPRINT,
    GATE_REASON_NOT_ALLOWED,
    GATE_REASON_SPEC_HASH_MISMATCH,
    evaluate_replay_gate,
    gate_expires_at,
    gate_is_valid,
)
from app.strategy.domain.rule_spec import (
    DSL_VERSION,
    spec_hash,
)
from app.strategy.domain.rule_state import RuleStateInvalidTransition

NOW = datetime(2026, 11, 20, 2, 0, tzinfo=UTC)
OWNER_ID = uuid4()
ACCOUNT_ID = uuid4()
AGENT_ID = uuid4()
HASH = "a" * 64


def _spec(codes: list[str] | None = None) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "dsl_version": DSL_VERSION,
        "feature_catalog_version": "strategy-features.v1",
        "universe": {"codes": codes or ["600000"]},
        "entry": {
            "window": {"start": "09:35", "end": "14:55"},
            "when": {"feature": "ret_30s", "op": "gt", "value": 0.5},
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


def _rule(status: str = "validated") -> StrategyRule:
    return StrategyRule(
        id=11,
        rule_key="rule_abcd1234",
        name="测试规则",
        account_id=ACCOUNT_ID,
        agent_id=AGENT_ID,
        user_id=OWNER_ID,
        created_by_type="owner",
        created_by_actor_id=f"user:{OWNER_ID}",
        current_version=1,
        status=status,
        retired_at=None,
        created_at=NOW,
        updated_at=NOW,
    )


def _version(status: str = "validated") -> StrategyRuleVersion:
    spec = _spec()
    return StrategyRuleVersion(
        id=21,
        rule_id=11,
        version=1,
        status=status,
        spec=spec,
        spec_hash=spec_hash(spec),
        validate_report={"ok": True},
        replay_gate_id=None,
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


class _FakeReplay:
    def __init__(self, *, payload: dict[str, Any] | None = None, days: list[date] | None = None):
        self.payload = payload or {}
        self.days = days or [
            date(2026, 11, 2) + timedelta(days=i) for i in range(20)
        ]
        self.calls: list[dict[str, Any]] = []

    async def trading_days(self, start_date: date, end_date: date) -> tuple[date, ...]:
        return tuple(d for d in self.days if start_date <= d <= end_date)

    async def execute(self, payload: Any) -> ToolResult:
        self.calls.append(dict(payload))
        merged = {
            "engine_version": "intraday-replay/1",
            "input": {
                "data_fingerprint": "0123456789abcdef",
                "engine_version": "intraday-replay/1",
                "spec_hash": _version().spec_hash,
            },
            "summary": {
                "conclusion_allowed": True,
                "closed_trades": 40,
                "trading_days": 20,
                "missing_data_ratio": 0.01,
                "warnings": [],
            },
        }
        if self.payload:
            merged.update(self.payload)
        return ok(merged, evidence="fake", as_of=NOW)


class _FakeRepo:
    def __init__(self, rule: StrategyRule | None = None, version: StrategyRuleVersion | None = None):
        self.rule = rule or _rule()
        self.version = version or _version()
        self.gates: list[Any] = []
        self.transitions: list[str] = []
        self.locks: list[int] = []
        self._next_gate = 100

    async def acquire_version_gate_lock(self, version_id: int) -> None:
        self.locks.append(version_id)

    async def fetch_rule(self, rule_id: int) -> StrategyRule | None:
        return self.rule if rule_id == self.rule.id else None

    async def fetch_version(self, rule_id: int, version: int, *, for_update: bool = False):
        if rule_id == self.rule.id and version == self.version.version:
            return self.version
        return None

    async def insert_replay_gate(self, **kwargs: Any):
        from app.strategy.domain.rule_gate import StrategyReplayGate

        now = kwargs.pop("now")
        gate = StrategyReplayGate(id=self._next_gate, created_at=now, **kwargs)
        self._next_gate += 1
        self.gates.append(gate)
        return gate

    async def record_replay_gate_result(
        self, *, version_id: int, gate_id: int, passed: bool, now: datetime
    ):
        self.transitions.append("passed" if passed else "failed")
        status = "replay_checked" if passed and self.version.status == "validated" else self.version.status
        self.version = replace(self.version, replay_gate_id=gate_id, status=status, updated_at=now)
        if status != "validated" or passed:
            self.rule = replace(self.rule, status=status, updated_at=now)
        return self.version

    async def fetch_latest_replay_gate(self, version_id: int):
        return self.gates[-1] if self.gates else None


class _FakeFacts:
    async def account_owned_by_user(self, account_id: Any, user_id: Any) -> bool:
        return account_id == ACCOUNT_ID and user_id == OWNER_ID

    async def account_owned_by_agent(self, account_id: Any, agent_id: Any) -> bool:
        return account_id == ACCOUNT_ID and agent_id == AGENT_ID

    async def account_rules(self, account_id: Any) -> dict[str, Any] | None:
        if account_id != ACCOUNT_ID:
            return None
        return {
            "mandate": {
                "max_position_pct": "0.2",
                "max_gross_pct": "1.0",
                "max_daily_loss_pct": "0.03",
                "max_trades_per_day": 5,
            },
            "allowed_boards": ["main"],
            "allowed_playbooks": [],
            "forbidden": [],
        }


def _owner() -> JournalViewer:
    return JournalViewer(kind="owner", user_id=OWNER_ID, label=f"user:{OWNER_ID}")


def _settings(enabled: bool = True) -> Settings:
    return Settings(strategy_rules_enabled=enabled)


# ---------------------------------------------------------------------------
# 纯领域：三条件 + 30 天有效期
# ---------------------------------------------------------------------------


def test_evaluate_replay_gate_three_conditions_in_order():
    ok_eval = evaluate_replay_gate(
        conclusion_allowed=True,
        engine_version="intraday-replay/1",
        spec_hash="abc",
        expected_spec_hash="abc",
        data_fingerprint="deadbeef",
        closed_trades=40,
    )
    assert ok_eval.passed is True
    assert ok_eval.reason_code is None

    engine = evaluate_replay_gate(
        conclusion_allowed=True,
        engine_version="intraday-replay/2",
        spec_hash="abc",
        expected_spec_hash="abc",
        data_fingerprint="deadbeef",
        closed_trades=40,
    )
    assert engine.passed is False
    assert engine.reason_code == GATE_REASON_ENGINE_MISMATCH

    spec = evaluate_replay_gate(
        conclusion_allowed=True,
        engine_version="intraday-replay/1",
        spec_hash="old",
        expected_spec_hash="new",
        data_fingerprint="deadbeef",
        closed_trades=40,
    )
    assert spec.reason_code == GATE_REASON_SPEC_HASH_MISMATCH

    missing = evaluate_replay_gate(
        conclusion_allowed=True,
        engine_version="intraday-replay/1",
        spec_hash="abc",
        expected_spec_hash="abc",
        data_fingerprint=None,
        closed_trades=40,
    )
    assert missing.reason_code == GATE_REASON_MISSING_FINGERPRINT

    not_allowed = evaluate_replay_gate(
        conclusion_allowed=False,
        engine_version="intraday-replay/1",
        spec_hash="abc",
        expected_spec_hash="abc",
        data_fingerprint="deadbeef",
        closed_trades=40,
    )
    assert not_allowed.reason_code == GATE_REASON_NOT_ALLOWED

    insufficient = evaluate_replay_gate(
        conclusion_allowed=False,
        engine_version="intraday-replay/1",
        spec_hash="abc",
        expected_spec_hash="abc",
        data_fingerprint="deadbeef",
        closed_trades=3,
    )
    assert insufficient.reason_code == GATE_REASON_INSUFFICIENT_TRADES


def test_gate_validity_30_natural_days():
    created = datetime(2026, 11, 1, 16, 0, tzinfo=UTC)
    expires = gate_expires_at(created, 30)
    assert expires == datetime(2026, 12, 1, 16, 0, tzinfo=UTC)
    assert gate_is_valid(created, created + timedelta(days=29), 30) is True
    assert gate_is_valid(created, expires, 30) is True
    assert gate_is_valid(created, expires + timedelta(seconds=1), 30) is False
    assert gate_is_valid(None, created, 30) is False


# ---------------------------------------------------------------------------
# 应用用例：通过转 replay_checked / 失败留 validated 并保存原结果
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_record_gate_passes_and_transitions_to_replay_checked():
    repo = _FakeRepo()
    replay = _FakeReplay()
    use_case = RecordReplayGate(repo, _FakeFacts(), replay, settings=_settings())
    result = await use_case.execute(_owner(), rule_id=11, version=1)

    assert result.fact["conclusion_allowed"] is True
    assert result.fact["reason_code"] is None
    assert result.fact["status"] == "replay_checked"
    assert repo.transitions == ["passed"]
    assert len(repo.gates) == 1
    gate = repo.gates[0]
    assert gate.conclusion_allowed is True
    assert gate.engine_version == "intraday-replay/1"
    assert gate.spec_hash == _version().spec_hash
    assert gate.data_fingerprint == "0123456789abcdef"
    assert gate.created_by_actor == f"user:{OWNER_ID}"
    assert gate.summary["closed_trades"] == 40

    # 回放请求符合设计 §5.3：kind=rule、codes 来自 spec、跨度 ≤36 天、含账户规则
    call = replay.calls[0]
    assert call["strategy"]["kind"] == "rule"
    assert call["strategy"]["spec_hash"] == _version().spec_hash
    assert call["codes"] == ["600000"]
    assert call["config"]["let_ratio"] == 1.0
    assert call["config"]["queue_enabled"] is True
    assert call["config"]["max_book_age_seconds"] == 10
    assert call["config"]["max_quote_age_seconds"] == 60
    assert call["config"]["max_orders"] == 6 * 20
    assert call["config"]["account_rules"]["allowed_boards"] == ["main"]
    assert (date.fromisoformat(call["end_date"]) - date.fromisoformat(call["start_date"])).days <= 36


@pytest.mark.asyncio
async def test_record_gate_failure_stays_validated_and_keeps_summary():
    repo = _FakeRepo()
    replay = _FakeReplay(
        payload={
            "summary": {
                "conclusion_allowed": False,
                "closed_trades": 2,
                "trading_days": 20,
                "missing_data_ratio": 0.3,
                "warnings": ["sample.too_small"],
            }
        }
    )
    use_case = RecordReplayGate(repo, _FakeFacts(), replay, settings=_settings())
    result = await use_case.execute(_owner(), rule_id=11, version=1)

    assert result.fact["conclusion_allowed"] is False
    assert result.fact["reason_code"] == GATE_REASON_INSUFFICIENT_TRADES
    assert result.fact["status"] == "validated"
    assert repo.transitions == ["failed"]
    assert repo.version.status == "validated"
    gate = repo.gates[0]
    assert gate.conclusion_allowed is False
    assert gate.reason_code == GATE_REASON_INSUFFICIENT_TRADES
    assert gate.summary["closed_trades"] == 2
    assert gate.warnings == ["sample.too_small"]
    # 复位：后续可再次运行门槛（失败不计限额、不改状态）
    assert repo.rule.status == "validated"


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["draft", "retired", "active"])
async def test_record_gate_wrong_status_raises_409(status):
    repo = _FakeRepo(version=_version(status=status))
    use_case = RecordReplayGate(repo, _FakeFacts(), _FakeReplay(), settings=_settings())
    with pytest.raises(RuleStateInvalidTransition) as excinfo:
        await use_case.execute(_owner(), rule_id=11, version=1)
    assert excinfo.value.http_status == 409
    assert repo.gates == []


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["replay_checked", "shadow", "paused", "auto_stopped"])
async def test_record_gate_rerun_allowed_states_keep_state_and_update_latest_gate(status):
    # 门槛过期/恢复前需重跑：非 validated 的可重跑状态保持原状态，但 replay_gate_id 指向新记录。
    first = [replace(_version(status="validated"), replay_gate_id=7)]
    repo = _FakeRepo(version=first[0])
    await RecordReplayGate(repo, _FakeFacts(), _FakeReplay(), settings=_settings()).execute(
        _owner(), rule_id=11, version=1
    )
    first_gate_id = repo.gates[-1].id
    repo.version = replace(repo.version, status=status, replay_gate_id=first_gate_id)
    repo.rule = replace(repo.rule, status=status)

    result = await RecordReplayGate(repo, _FakeFacts(), _FakeReplay(), settings=_settings()).execute(
        _owner(), rule_id=11, version=1
    )
    assert result.fact["status"] == status
    assert repo.version.status == status
    assert repo.version.replay_gate_id == repo.gates[-1].id > first_gate_id
    assert repo.transitions == ["passed", "passed"]
    assert repo.locks == [21, 21]


@pytest.mark.asyncio
async def test_record_gate_expired_rerun_on_replay_checked_succeeds():
    # 第一轮通过后转 replay_checked；门槛过期后在 replay_checked 上重跑通过，最新 gate 更新。
    repo = _FakeRepo()
    await RecordReplayGate(repo, _FakeFacts(), _FakeReplay(), settings=_settings()).execute(
        _owner(), rule_id=11, version=1
    )
    assert repo.version.status == "replay_checked"
    old_gate_id = repo.version.replay_gate_id
    result = await RecordReplayGate(repo, _FakeFacts(), _FakeReplay(), settings=_settings()).execute(
        _owner(), rule_id=11, version=1
    )
    assert result.fact["status"] == "replay_checked"
    assert result.fact["replay_gate"]["gate_valid"] is True
    assert repo.version.replay_gate_id == repo.gates[-1].id > old_gate_id
    assert repo.gates[-1].id == repo.version.replay_gate_id


@pytest.mark.asyncio
async def test_record_gate_failure_rerun_keeps_state_and_records_latest_gate():
    repo = _FakeRepo()
    await RecordReplayGate(repo, _FakeFacts(), _FakeReplay(), settings=_settings()).execute(
        _owner(), rule_id=11, version=1
    )
    assert repo.version.status == "replay_checked"
    failing = _FakeReplay(
        payload={
            "summary": {
                "conclusion_allowed": False,
                "closed_trades": 2,
                "trading_days": 20,
                "missing_data_ratio": 0.3,
                "warnings": [],
            }
        }
    )
    result = await RecordReplayGate(repo, _FakeFacts(), failing, settings=_settings()).execute(
        _owner(), rule_id=11, version=1
    )
    assert result.fact["conclusion_allowed"] is False
    assert result.fact["reason_code"] == GATE_REASON_INSUFFICIENT_TRADES
    assert result.fact["status"] == "replay_checked"
    assert repo.version.status == "replay_checked"
    assert repo.version.replay_gate_id == repo.gates[-1].id
    # 最新 gate 失败决定 gate_valid=False
    assert result.fact["replay_gate"]["gate_valid"] is False
    got = await GetReplayGate(repo, _FakeFacts(), settings=_settings()).execute(
        _owner(), rule_id=11, version=1
    )
    assert got.fact["gate_valid"] is False
    assert got.gap == f"门槛未通过：{GATE_REASON_INSUFFICIENT_TRADES}"


@pytest.mark.asyncio
async def test_record_gate_failed_post_reports_gate_valid_false():
    repo = _FakeRepo()
    failing = _FakeReplay(
        payload={
            "summary": {
                "conclusion_allowed": False,
                "closed_trades": 2,
                "trading_days": 20,
                "missing_data_ratio": 0.3,
                "warnings": [],
            }
        }
    )
    result = await RecordReplayGate(repo, _FakeFacts(), failing, settings=_settings()).execute(
        _owner(), rule_id=11, version=1
    )
    assert result.fact["conclusion_allowed"] is False
    assert result.fact["replay_gate"]["gate_valid"] is False
    got = await GetReplayGate(repo, _FakeFacts(), settings=_settings()).execute(
        _owner(), rule_id=11, version=1
    )
    assert got.fact["gate_valid"] is False


@pytest.mark.asyncio
async def test_record_gate_rejects_tampered_spec_hash():
    # version.spec_hash 与 spec 内容不一致：门槛必须直接失败而不是用版本 hash 冒充执行 hash
    bad_version = replace(_version(), spec_hash="f" * 64)
    repo = _FakeRepo(version=bad_version)
    use_case = RecordReplayGate(repo, _FakeFacts(), _FakeReplay(), settings=_settings())
    with pytest.raises(Conflict) as excinfo:
        await use_case.execute(_owner(), rule_id=11, version=1)
    assert excinfo.value.code == "strategy.state_conflict"
    assert excinfo.value.detail["reason"] == "version.spec_hash_mismatch"
    assert repo.gates == []


@pytest.mark.asyncio
async def test_record_gate_feature_disabled_raises_503():
    use_case = RecordReplayGate(
        _FakeRepo(), _FakeFacts(), _FakeReplay(), settings=_settings(enabled=False)
    )
    with pytest.raises(FeatureDisabled) as excinfo:
        await use_case.execute(_owner(), rule_id=11, version=1)
    assert excinfo.value.http_status == 503
    assert excinfo.value.code == "strategy.feature_disabled"


@pytest.mark.asyncio
async def test_record_gate_unknown_version_and_bad_window():
    use_case = RecordReplayGate(_FakeRepo(), _FakeFacts(), _FakeReplay(), settings=_settings())
    with pytest.raises(RuleVersionNotFound):
        await use_case.execute(_owner(), rule_id=11, version=9)
    with pytest.raises(InvalidArgument):
        await use_case.execute(_owner(), rule_id=11, version=1, start_date="2026-01-01", end_date="2026-03-01")
    with pytest.raises(InvalidArgument):
        await use_case.execute(_owner(), rule_id=11, version=1, end_date="2026-01-01", start_date="2026-02-01")
    # 审查修复 #15：门槛参数固定由服务端生成，任何非空 config 覆盖都拒绝（含 account_rules 与旧白名单字段）
    for bad_config in (
        {"account_rules": {}},
        {"unknown_key": 1},
        {"let_ratio": 0.0},
        {"queue_enabled": False},
        {"max_quote_age_seconds": 600},
        {"max_orders": 9999},
        {"initial_capital": 1},
        {"decision_lag_seconds": 60},
        {"max_book_age_seconds": 120},
        {"market_regimes": {}},
    ):
        with pytest.raises(InvalidArgument) as excinfo:
            await use_case.execute(_owner(), rule_id=11, version=1, config=bad_config)
        assert excinfo.value.code == "strategy.gate.invalid_config"
    # 空 config 等价于缺省
    result = await use_case.execute(_owner(), rule_id=11, version=1, config={})
    assert result.fact["conclusion_allowed"] is True


@pytest.mark.asyncio
async def test_record_gate_engine_version_mismatch_fails_gate():
    repo = _FakeRepo()
    replay = _FakeReplay(
        payload={
            "engine_version": "intraday-replay/0",
            "input": {
                "data_fingerprint": "0123456789abcdef",
                "engine_version": "intraday-replay/0",
                "spec_hash": _version().spec_hash,
            },
        }
    )
    use_case = RecordReplayGate(repo, _FakeFacts(), replay, settings=_settings())
    result = await use_case.execute(_owner(), rule_id=11, version=1)
    assert result.fact["reason_code"] == GATE_REASON_ENGINE_MISMATCH
    assert result.fact["status"] == "validated"


@pytest.mark.asyncio
async def test_get_replay_gate_returns_latest_summary_and_reason():
    repo = _FakeRepo()
    recorder = RecordReplayGate(repo, _FakeFacts(), _FakeReplay(), settings=_settings())
    await recorder.execute(_owner(), rule_id=11, version=1)

    getter = GetReplayGate(repo, _FakeFacts(), settings=_settings())
    result = await getter.execute(_owner(), rule_id=11, version=1)
    fact = result.fact
    assert fact["replay_gate"]["conclusion_allowed"] is True
    assert fact["replay_gate"]["id"] == repo.gates[-1].id
    assert fact["summary"]["closed_trades"] == 40
    assert fact["data_fingerprint"] == "0123456789abcdef"
    assert fact["gate_valid"] is True
    assert fact["gate_expires_at"] is not None
    assert result.gap is None


@pytest.mark.asyncio
async def test_get_replay_gate_without_record_reports_gap():
    getter = GetReplayGate(_FakeRepo(), _FakeFacts(), settings=_settings())
    result = await getter.execute(_owner(), rule_id=11, version=1)
    assert result.fact["replay_gate"] is None
    assert result.fact["gate_valid"] is False
    assert result.gap == "尚未运行回放门槛"


@pytest.mark.asyncio
async def test_record_gate_missing_account_rules_is_not_silent():
    class NoAccountFacts(_FakeFacts):
        async def account_rules(self, account_id: Any) -> dict[str, Any] | None:
            return None

    use_case = RecordReplayGate(_FakeRepo(), NoAccountFacts(), _FakeReplay(), settings=_settings())
    with pytest.raises(Exception) as excinfo:
        await use_case.execute(_owner(), rule_id=11, version=1)
    assert isinstance(excinfo.value, Exception)
    assert getattr(excinfo.value, "http_status", None) == 404


def test_conflict_reason_code_is_state_conflict():
    err = Conflict("x", code="strategy.state_conflict")
    assert err.http_status == 409
    assert err.code == "strategy.state_conflict"
