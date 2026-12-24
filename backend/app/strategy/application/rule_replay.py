"""策略规则回放门槛用例（item 640 S2，设计 §5.3 / §9.1 #9、#10）。

- `RecordReplayGate`：调 636 盘中回放（`strategy.kind="rule"`）→ 三条件判定 → append-only
  写 `strategy_replay_gate` → 通过时版本 `validated → replay_checked`，失败留 `validated`
  并返回 200 + `conclusion_allowed=false` + `reason_code`（不是错误）。
- `GetReplayGate`：读最新门槛记录 + 636 summary/gap + 有效期。

636 回放经端口 `RuleReplayPort` 注入（实现见 `strategy/infrastructure/rule_replay_adapter.py`），
本模块不 import `analysis` 的 infrastructure。
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date, datetime, timedelta
from typing import Any, Protocol

from app.core.config import Settings
from app.core.config import settings as app_settings
from app.shared.kernel.errors import Conflict, InvalidArgument
from app.shared.kernel.result import ToolResult, ok
from app.strategy.application.journal import JournalViewer
from app.strategy.application.rule_lifecycle import _WriteAuth
from app.strategy.application.rules import (
    RuleFactsPort,
    RuleRepositoryPort,
    can_view_rule,
    require_rule_viewer,
    utcnow,
)
from app.strategy.domain.errors import (
    FeatureDisabled,
    RuleNotFound,
    RuleVersionNotFound,
)
from app.strategy.domain.rule_gate import (
    evaluate_replay_gate,
    gate_expires_at,
    gate_is_valid,
)
from app.strategy.domain.rule_state import RuleStateInvalidTransition

REPLAY_GATE_EVIDENCE = "strategy_replay_gate: 636 intraday-replay/1（三条件判定 + 30 天有效期）"

#: 门槛窗口约束（设计 §5.3）
DEFAULT_GATE_TRADING_DAYS = 20
MAX_GATE_RANGE_DAYS = 36
#: 默认窗口向前找交易日时的自然日回溯（20 个交易日 ≈ 28–30 自然日，留足长假余量）
_TRADING_DAY_LOOKBACK_DAYS = 60

#: 调用方可在 config 里覆盖的 636 回放参数；`account_rules` 恒由用例按账户规则注入，不接受覆盖。
_ALLOWED_CONFIG_OVERRIDES = frozenset(
    {
        "initial_capital",
        "max_book_age_seconds",
        "max_quote_age_seconds",
        "decision_lag_seconds",
        "let_ratio",
        "queue_enabled",
        "max_orders",
        "market_regimes",
    }
)
_DEFAULT_GATE_CONFIG: dict[str, Any] = {
    "let_ratio": 1.0,
    "queue_enabled": True,
    "max_book_age_seconds": 10,
    "max_quote_age_seconds": 60,
}


class RuleReplayPort(Protocol):
    """636 回放能力端口（实现：`SqlRuleReplayRunner`）。"""

    async def trading_days(self, start_date: date, end_date: date) -> tuple[date, ...]:
        ...

    async def execute(self, payload: Mapping[str, Any]) -> ToolResult:
        ...


def _parse_date(value: Any, field: str) -> date | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            return date.fromisoformat(text)
        except ValueError:
            raise InvalidArgument(
                f"{field} 必须是 YYYY-MM-DD 日期",
                code="strategy.gate.invalid_request",
                detail={"field": field},
            ) from None
    raise InvalidArgument(
        f"{field} 必须是 YYYY-MM-DD 日期",
        code="strategy.gate.invalid_request",
        detail={"field": field},
    )


class RecordReplayGate:
    """#9：跑 636 回放并按三条件写门槛记录。"""

    def __init__(
        self,
        repo: RuleRepositoryPort,
        facts: RuleFactsPort,
        replay: RuleReplayPort,
        *,
        settings: Settings | None = None,
    ) -> None:
        self._repo = repo
        self._facts = facts
        self._replay = replay
        self._settings = settings or app_settings

    async def execute(
        self,
        viewer: JournalViewer,
        *,
        rule_id: int,
        version: int,
        start_date: Any = None,
        end_date: Any = None,
        config: Mapping[str, Any] | None = None,
    ) -> ToolResult:
        require_rule_viewer(viewer)
        if not self._settings.strategy_rules_enabled:
            raise FeatureDisabled(
                "策略规则功能未启用（strategy_rules_enabled=false）",
                detail={"setting": "strategy_rules_enabled"},
            )
        rule = await self._repo.fetch_rule(rule_id)
        if rule is None:
            raise RuleNotFound(f"策略规则 {rule_id} 不存在")
        await _WriteAuth(self._facts).check(rule, viewer)
        version_row = await self._repo.fetch_version(rule_id, version)
        if version_row is None:
            raise RuleVersionNotFound(f"策略规则 {rule_id} 版本 {version} 不存在")
        if version_row.status != "validated":
            raise RuleStateInvalidTransition(
                f"当前状态 {version_row.status} 不允许动作 record_gate",
                detail={"action": "record_gate", "from": version_row.status, "to": "replay_checked"},
            )
        spec = version_row.spec
        if not spec or not version_row.spec_hash:
            raise Conflict(
                "版本缺少已校验的 spec，无法运行回放门槛",
                code="strategy.state_conflict",
                detail={"reason": "version.spec_missing"},
            )

        now = utcnow()
        start, end, trading_days = await self._resolve_window(start_date, end_date, now)
        overrides = _validate_config_overrides(config)
        account_rules = await self._facts.account_rules(rule.account_id)
        if account_rules is None:
            raise RuleNotFound(f"账户 {rule.account_id} 不存在")

        codes = list((spec.get("universe") or {}).get("codes") or [])
        limits = spec.get("limits") or {}
        max_orders_per_day = int(limits.get("max_orders_per_day") or 1)
        replay_config: dict[str, Any] = {
            **_DEFAULT_GATE_CONFIG,
            "max_orders": max_orders_per_day * max(len(trading_days), 1),
            "account_rules": account_rules,
        }
        replay_config.update(overrides)

        payload: dict[str, Any] = {
            "start_date": start.isoformat(),
            "end_date": end.isoformat(),
            "codes": codes,
            "strategy": {
                "kind": "rule",
                "name": f"rule:{rule.rule_key}:v{version_row.version}",
                "rule_spec": spec,
                "spec_hash": version_row.spec_hash,
            },
            "config": replay_config,
        }
        result = await self._replay.execute(payload)
        fact = result.fact if isinstance(result.fact, Mapping) else None
        if not fact or not isinstance(fact.get("summary"), Mapping):
            raise InvalidArgument(
                "636 回放未返回可用的 summary",
                code="replay.no_result",
                detail={"gap": result.gap},
            )
        summary = dict(fact["summary"])
        input_payload = dict(fact.get("input") or {})
        warnings = list(summary.get("warnings") or [])
        data_fingerprint = input_payload.get("data_fingerprint")
        evaluation = evaluate_replay_gate(
            conclusion_allowed=bool(summary.get("conclusion_allowed")),
            engine_version=input_payload.get("engine_version"),
            spec_hash=input_payload.get("spec_hash"),
            expected_spec_hash=version_row.spec_hash,
            data_fingerprint=data_fingerprint if isinstance(data_fingerprint, str) else None,
            closed_trades=int(summary.get("closed_trades") or 0),
        )
        # 636 回放允许把 engine_version 放在 fact 顶层（_compact_result）或 input 内；
        # 这里统一按契约取 input.engine_version，缺失时回退 fact.engine_version。
        if evaluation.reason_code == "gate.engine_mismatch" and not input_payload.get(
            "engine_version"
        ):
            evaluation = evaluate_replay_gate(
                conclusion_allowed=bool(summary.get("conclusion_allowed")),
                engine_version=str(fact.get("engine_version") or ""),
                spec_hash=input_payload.get("spec_hash"),
                expected_spec_hash=version_row.spec_hash,
                data_fingerprint=data_fingerprint if isinstance(data_fingerprint, str) else None,
                closed_trades=int(summary.get("closed_trades") or 0),
            )

        stored_request = {
            "start_date": start.isoformat(),
            "end_date": end.isoformat(),
            "codes": codes,
            "config": {k: v for k, v in replay_config.items() if k != "account_rules"},
        }
        exit_count = int(summary.get("closed_trades") or 0)
        gate = await self._repo.insert_replay_gate(
            rule_id=rule.id,
            version_id=version_row.id,
            account_id=rule.account_id,
            spec_hash=version_row.spec_hash,
            engine_version=str(
                input_payload.get("engine_version") or fact.get("engine_version") or ""
            ),
            conclusion_allowed=evaluation.passed,
            exit_count=exit_count,
            trading_days=int(summary.get("trading_days") or len(trading_days)),
            missing_data_ratio=_decimal_or_none(summary.get("missing_data_ratio")),
            reason_code=evaluation.reason_code,
            data_fingerprint=data_fingerprint if isinstance(data_fingerprint, str) else None,
            request=stored_request,
            summary=summary,
            warnings=warnings,
            as_of=result.as_of,
            created_by_actor=viewer.label,
            now=now,
        )
        updated = await self._repo.record_replay_gate_result(
            version_id=version_row.id,
            gate_id=gate.id,
            passed=evaluation.passed,
            now=now,
        )
        gate_payload = gate.to_payload()
        gate_payload["gate_valid"] = gate_is_valid(
            gate.created_at, now, int(self._settings.strategy_gate_valid_days)
        )
        gate_payload["gate_expires_at"] = gate_expires_at(
            gate.created_at, int(self._settings.strategy_gate_valid_days)
        ).isoformat()
        return ok(
            {
                "rule_id": rule.id,
                "rule_key": rule.rule_key,
                "version_id": updated.id,
                "version": updated.version,
                "status": updated.status,
                "spec_hash": version_row.spec_hash,
                "conclusion_allowed": evaluation.passed,
                "reason_code": evaluation.reason_code,
                "replay_gate": gate_payload,
                "summary": summary,
                "input": input_payload,
                "warnings": warnings,
                "data_fingerprint": gate.data_fingerprint,
                "as_of": gate.as_of,
            },
            evidence=REPLAY_GATE_EVIDENCE,
            as_of=now,
        )

    async def _resolve_window(
        self, start_raw: Any, end_raw: Any, now: datetime
    ) -> tuple[date, date, tuple[date, ...]]:
        start_date = _parse_date(start_raw, "start_date")
        end_date = _parse_date(end_raw, "end_date")
        if start_date is None and end_date is None:
            end_date = now.date()
            lookback = await self._replay.trading_days(
                end_date - timedelta(days=_TRADING_DAY_LOOKBACK_DAYS), end_date
            )
            if not lookback:
                raise InvalidArgument(
                    "回放窗口内没有交易日数据（交易日历为空）",
                    code="strategy.gate.no_trading_days",
                )
            window = lookback[-DEFAULT_GATE_TRADING_DAYS:]
            start_date, end_date = window[0], window[-1]
        elif end_date is None:
            assert start_date is not None
            end_date = start_date + timedelta(days=MAX_GATE_RANGE_DAYS)
        elif start_date is None:
            start_date = end_date - timedelta(days=_TRADING_DAY_LOOKBACK_DAYS)
            lookback = await self._replay.trading_days(start_date, end_date)
            if not lookback:
                raise InvalidArgument(
                    "回放窗口内没有交易日数据（交易日历为空）",
                    code="strategy.gate.no_trading_days",
                )
            window = lookback[-DEFAULT_GATE_TRADING_DAYS:]
            start_date = window[0]
        if end_date < start_date:
            raise InvalidArgument(
                "end_date 必须不早于 start_date",
                code="strategy.gate.invalid_range",
                detail={"start_date": start_date.isoformat(), "end_date": end_date.isoformat()},
            )
        if (end_date - start_date).days > MAX_GATE_RANGE_DAYS:
            raise InvalidArgument(
                f"回放窗口跨度不能超过 {MAX_GATE_RANGE_DAYS} 自然日",
                code="strategy.gate.range_too_wide",
                detail={"start_date": start_date.isoformat(), "end_date": end_date.isoformat()},
            )
        days = await self._replay.trading_days(start_date, end_date)
        if not days:
            raise InvalidArgument(
                "回放窗口内没有交易日数据（交易日历为空）",
                code="strategy.gate.no_trading_days",
                detail={"start_date": start_date.isoformat(), "end_date": end_date.isoformat()},
            )
        return start_date, end_date, days


class GetReplayGate:
    """#10：读最新门槛记录 + 636 summary/gap + 有效期。"""

    def __init__(
        self,
        repo: RuleRepositoryPort,
        facts: RuleFactsPort,
        *,
        settings: Settings | None = None,
    ) -> None:
        self._repo = repo
        self._facts = facts
        self._settings = settings or app_settings

    async def execute(
        self, viewer: JournalViewer, *, rule_id: int, version: int
    ) -> ToolResult:
        require_rule_viewer(viewer)
        now = utcnow()
        rule = await self._repo.fetch_rule(rule_id)
        if rule is None:
            raise RuleNotFound(f"策略规则 {rule_id} 不存在")
        if not await can_view_rule(rule, viewer, self._facts):
            raise RuleNotFound(f"策略规则 {rule_id} 不存在")
        version_row = await self._repo.fetch_version(rule_id, version)
        if version_row is None:
            raise RuleVersionNotFound(f"策略规则 {rule_id} 版本 {version} 不存在")
        gate = await self._repo.fetch_latest_replay_gate(version_row.id)
        base: dict[str, Any] = {
            "rule_id": rule.id,
            "version": version_row.version,
            "status": version_row.status,
            "spec_hash": version_row.spec_hash,
            "replay_gate": None,
            "gate_valid": False,
            "gate_expires_at": None,
        }
        if gate is None:
            return ToolResult(
                fact=base,
                gap="尚未运行回放门槛",
                evidence=REPLAY_GATE_EVIDENCE,
                as_of=now,
            )
        valid_days = int(self._settings.strategy_gate_valid_days)
        valid = gate.conclusion_allowed and gate_is_valid(gate.created_at, now, valid_days)
        expires_at = gate_expires_at(gate.created_at, valid_days).isoformat()
        payload = gate.to_payload()
        payload["gate_valid"] = valid
        payload["gate_expires_at"] = expires_at
        base["replay_gate"] = payload
        base["gate_valid"] = valid
        base["gate_expires_at"] = expires_at
        base["summary"] = dict(gate.summary)
        base["warnings"] = list(gate.warnings)
        base["data_fingerprint"] = gate.data_fingerprint
        gap: str | None = None
        if gate.reason_code:
            gap = f"门槛未通过：{gate.reason_code}"
        elif not valid:
            gap = "门槛已过期，需要重跑回放门槛"
        if gap is None:
            return ok(base, evidence=REPLAY_GATE_EVIDENCE, as_of=now)
        return ToolResult(
            fact=base, gap=gap, evidence=REPLAY_GATE_EVIDENCE, as_of=now
        )


def _validate_config_overrides(config: Mapping[str, Any] | None) -> dict[str, Any]:
    if config is None:
        return {}
    if not isinstance(config, Mapping):
        raise InvalidArgument(
            "config 必须是对象",
            code="strategy.gate.invalid_config",
            detail={"field": "config"},
        )
    unknown = sorted(set(config) - _ALLOWED_CONFIG_OVERRIDES)
    if unknown:
        raise InvalidArgument(
            f"config 不允许字段：{', '.join(unknown)}（account_rules 由账户规则自动注入）",
            code="strategy.gate.invalid_config",
            detail={"unknown_fields": unknown},
        )
    if "account_rules" in config:
        raise InvalidArgument(
            "config.account_rules 由服务端按账户规则注入，不接受调用方传入",
            code="strategy.gate.invalid_config",
        )
    return dict(config)


def _decimal_or_none(value: Any) -> Any:
    from decimal import Decimal, InvalidOperation

    if value is None:
        return None
    if isinstance(value, Decimal):
        return value
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None


__all__ = [
    "DEFAULT_GATE_TRADING_DAYS",
    "MAX_GATE_RANGE_DAYS",
    "REPLAY_GATE_EVIDENCE",
    "GetReplayGate",
    "RecordReplayGate",
    "RuleReplayPort",
]
