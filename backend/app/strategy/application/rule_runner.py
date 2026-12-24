"""策略规则影子 runner（item 640 S2，设计 §5.4 / §6.1–§6.2 / §6.4）。

S2 只实现 **shadow** 路径：读 `app.state.quote_stream_ring`（只读，不依赖订阅租约）→
按 `strategy-features.v1` 算特征 → `rule_condition` 三值求值 → 条件为 True 且影子冷却已过
→ 写 `strategy_signal(mode='shadow', status='shadow')`、推进 `fire_seq` / 每日上限 2000、
累计 `strategy_shadow_observation`（覆盖秒/评估数/触发数/gap/invariant_errors）。

硬约束：**任何路径都不调用 `place_order` / 下单 / 冻结 / 撤单**（本模块不 import 交易下单用例）。
多实例单飞：每拍 `SELECT pg_try_advisory_lock(hashtext('strategy-rule-runner'))`，拿不到即跳过。
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Mapping
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Protocol

from sqlalchemy import text

from app.core.config import Settings
from app.core.config import settings as app_settings
from app.shared.kernel.time import to_cn
from app.strategy.domain.rule import StrategyRule, StrategyRuleVersion
from app.strategy.domain.rule_condition import condition_outcome
from app.strategy.domain.rule_features import (
    FEATURE_CATALOG_VERSION,
    FeatureFrame,
    compute_features,
    feature_frame_from_ring_entry,
)
from app.strategy.domain.rule_gate import (
    SHADOW_SIGNAL_LEG,
    build_shadow_snapshot,
    gate_is_valid,
    signal_idempotency_key,
)
from app.strategy.domain.rule_spec import DSL_VERSION

logger = logging.getLogger(__name__)

ADVISORY_LOCK_KEY = "strategy-rule-runner"
ADVISORY_LOCK_SQL = "SELECT pg_try_advisory_lock(hashtext('strategy-rule-runner'))"
ADVISORY_UNLOCK_SQL = "SELECT pg_advisory_unlock(hashtext('strategy-rule-runner'))"
SESSION_START = "09:30"
SESSION_MORNING_END = "11:30"
SESSION_AFTERNOON_START = "13:00"
SESSION_END = "14:57"


class ShadowRingEntry(Protocol):
    seq: int
    trade_date: date
    ts: datetime
    as_of: datetime
    tick: Any
    book: Any


class ShadowRing(Protocol):
    def latest(self, code: str) -> Any | None: ...

    def series(self, code: str, limit: int | None = None) -> Any: ...

    @property
    def last_frame(self) -> Any | None: ...


class ShadowRepoPort(Protocol):
    async def list_shadow_versions(self) -> list[tuple[StrategyRule, StrategyRuleVersion]]: ...

    async def fetch_latest_replay_gate(self, version_id: int) -> Any | None: ...

    async def fetch_shadow_observation(self, version_id: int) -> Any | None: ...

    async def start_shadow_observation(self, *, rule_id: int, version_id: int, now: datetime) -> Any: ...

    async def update_shadow_observation(
        self,
        *,
        version_id: int,
        covered_seconds: int,
        evaluations: int,
        triggers: int,
        triggers_today: int,
        trade_date: date | None,
        gaps_count: int,
        invariant_errors: int,
        qualified_at: datetime | None,
        last_eval_at: datetime | None,
        last_code_tick_at: datetime | None,
        now: datetime,
    ) -> Any: ...

    async def fetch_daily_state(self, version_id: int, trade_date: date) -> Any | None: ...

    async def upsert_daily_state(
        self,
        *,
        version_id: int,
        trade_date: date,
        entries: int,
        orders: int,
        rejects_autostop: int,
        rejects_other: int,
        evaluations: int,
        evaluated_codes: int,
        gap_ticks: int,
        shadow_evals: int,
        shadow_triggers: int,
        duration_ms_total: int,
        duration_ms_max: int,
        last_run_at: datetime | None,
        now: datetime,
    ) -> Any: ...

    async def list_code_states(self, version_id: int) -> dict[str, Any]: ...

    async def fetch_code_state(self, version_id: int, code: str) -> Any | None: ...

    async def record_shadow_trigger(
        self, *, version_id: int, code: str, trade_date: date, now: datetime
    ) -> int: ...

    async def count_signals_for_day(
        self, *, version_id: int, trade_date: date, mode: str
    ) -> int: ...

    async def insert_shadow_signal(
        self,
        *,
        version_id: int,
        rule_id: int,
        account_id: Any,
        code: str,
        trade_date: date,
        fire_seq: int,
        leg: str,
        idempotency_key: str,
        ref_price: Any | None,
        features: Mapping[str, Any],
        snapshot: Mapping[str, Any],
        as_of: datetime,
        now: datetime,
    ) -> Any | None: ...

    async def add_skip_stat(
        self,
        *,
        version_id: int,
        trade_date: date,
        reason: str,
        count: int,
        first_at: datetime,
        last_at: datetime,
        sample: Mapping[str, Any] | None,
        now: datetime,
    ) -> None: ...

    async def get_account_switch(self, account_id: Any) -> Any | None: ...


class ShadowFactsPort(Protocol):
    async def kill_switch_enabled(self) -> bool: ...


@dataclass
class TickStats:
    """一拍的可观测统计（供日志/测试）。"""

    status: str = "ok"
    versions: int = 0
    evaluations: int = 0
    triggers: int = 0
    signals_written: int = 0
    skipped_reasons: dict[str, int] = field(default_factory=dict)
    deferred_versions: int = 0
    invariant_errors: int = 0

    def skip(self, reason: str, count: int = 1) -> None:
        self.skipped_reasons[reason] = self.skipped_reasons.get(reason, 0) + count


def _aware(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value


def _cn_hhmm(now: datetime) -> str:
    return to_cn(now).strftime("%H:%M")


def in_continuous_session(now: datetime) -> bool:
    """连续竞价 09:30–11:30 / 13:00–14:57（含边界；午休与集合竞价不算）。"""
    hhmm = _cn_hhmm(now)
    return (SESSION_START <= hhmm <= SESSION_MORNING_END) or (
        SESSION_AFTERNOON_START <= hhmm <= SESSION_END
    )


def _entry_trade_date(entry: Any, now: datetime) -> date:
    td = getattr(entry, "trade_date", None)
    if isinstance(td, date):
        return td
    return to_cn(now).date()


def _tick_value(tick: Any, name: str) -> Decimal | None:
    if tick is None:
        return None
    value = getattr(tick, name, None)
    if value is None:
        return None
    if isinstance(value, Decimal):
        return value
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):  # pragma: no cover - defensive
        return None


def _quote_snapshot(entry: Any) -> dict[str, Any]:
    tick = getattr(entry, "tick", None)
    book = getattr(entry, "book", None)

    def _num(value: Any) -> str | None:
        if value is None:
            return None
        if isinstance(value, Decimal):
            return str(value)
        return str(Decimal(str(value)))

    bid1 = None
    ask1 = None
    if book is not None:
        best_bid = getattr(book, "best_bid", None)
        best_ask = getattr(book, "best_ask", None)
        if best_bid is not None:
            bid1 = _num(getattr(best_bid, "price", None))
        if best_ask is not None:
            ask1 = _num(getattr(best_ask, "price", None))
    as_of = getattr(entry, "as_of", None) or getattr(tick, "as_of", None)
    return {
        "price": _num(_tick_value(tick, "price")),
        "bid1": bid1,
        "ask1": ask1,
        "limit_up": _num(_tick_value(tick, "limit_up")),
        "limit_down": _num(_tick_value(tick, "limit_down")),
        "pct_chg": _num(_tick_value(tick, "change_pct")),
        "as_of": as_of.isoformat() if isinstance(as_of, datetime) else None,
        "source": getattr(tick, "source", None) or getattr(entry, "source", None),
        "frame_ts": entry.ts.isoformat() if isinstance(entry.ts, datetime) else None,
        "frame_seq": int(getattr(entry, "seq", 0) or 0),
    }


class StrategyRuleRunner:
    """每拍评估 shadow 版本并写影子信号/观测（S2 不产生任何订单）。"""

    def __init__(
        self,
        session_scope: Callable[[], AbstractAsyncContextManager[Any]],
        *,
        ring_provider: Callable[[], Any | None] | None = None,
        settings: Settings | None = None,
        clock: Callable[[], datetime] | None = None,
        repo_factory: Callable[[Any], ShadowRepoPort] | None = None,
        facts_factory: Callable[[Any], ShadowFactsPort] | None = None,
        monotonic: Callable[[], float] | None = None,
    ) -> None:
        self._session_scope = session_scope
        self._ring_provider = ring_provider
        self._settings = settings or app_settings
        self._clock = clock or (lambda: datetime.now(UTC))
        self._repo_factory = repo_factory
        self._facts_factory = facts_factory
        self._monotonic = monotonic or time.monotonic
        self._last_skip_log_at: dict[tuple[int, str], float] = {}

    def _make_repo(self, session: Any) -> ShadowRepoPort:
        if self._repo_factory is not None:
            return self._repo_factory(session)
        from app.strategy.infrastructure.rule_repository import SqlRuleRepository

        return SqlRuleRepository(session)

    def _make_facts(self, session: Any) -> ShadowFactsPort:
        if self._facts_factory is not None:
            return self._facts_factory(session)
        from app.strategy.infrastructure.rule_repository import SqlRuleFacts

        return SqlRuleFacts(session)

    def _ring(self) -> Any | None:
        if self._ring_provider is not None:
            return self._ring_provider()
        return None

    def _now(self) -> datetime:
        now = self._clock()
        return _aware(now)

    @property
    def lookback_frames(self) -> int:
        interval = float(self._settings.strategy_rule_runner_interval_seconds or 3.0)
        seconds = float(self._settings.strategy_frame_lookback_seconds or 360.0)
        if interval <= 0:
            return 120
        return max(1, round(seconds / interval))

    async def _try_lock(self, session: Any) -> bool:
        result = await session.execute(text(ADVISORY_LOCK_SQL))
        scalar = getattr(result, "scalar", None)
        value = scalar() if callable(scalar) else result
        return bool(value)

    async def _unlock(self, session: Any) -> None:
        try:
            await session.execute(text(ADVISORY_UNLOCK_SQL))
        except Exception:  # pragma: no cover - 释放失败不掩盖主流程
            logger.warning("strategy_rule_runner.advisory_unlock_failed", exc_info=True)

    async def run_tick(self) -> dict[str, Any]:
        if not self._settings.strategy_rules_enabled:
            return {"status": "feature_disabled"}
        if not self._settings.quote_stream_enabled:
            logger.warning(
                "strategy_rule_runner.quote_stream_disabled strategy_rules_enabled=true but "
                "quote_stream_enabled=false — 影子评估跳过（只保留门槛接口）"
            )
            return {"status": "quote_stream_disabled"}
        ring = self._ring()
        if ring is None:
            return {"status": "ring_unavailable"}
        last_frame = getattr(ring, "last_frame", None)
        if callable(last_frame):
            last_frame = last_frame()
        if last_frame is None:
            return {"status": "ring_unavailable"}

        async with self._session_scope() as session:
            if not await self._try_lock(session):
                return {"status": "advisory_skipped"}
            try:
                stats = await self._evaluate(session, ring)
                commit = getattr(session, "commit", None)
                if callable(commit):
                    await commit()
                return {
                    "status": "ok",
                    "versions": stats.versions,
                    "evaluations": stats.evaluations,
                    "triggers": stats.triggers,
                    "signals_written": stats.signals_written,
                    "skipped": stats.skipped_reasons,
                    "deferred_versions": stats.deferred_versions,
                    "invariant_errors": stats.invariant_errors,
                }
            finally:
                await self._unlock(session)

    async def _evaluate(self, session: Any, ring: Any) -> TickStats:
        settings = self._settings
        repo = self._make_repo(session)
        facts = self._make_facts(session)
        stats = TickStats()
        now = self._now()
        trade_date = to_cn(now).date()
        deadline = self._monotonic() + float(settings.strategy_rule_runner_tick_budget_seconds)
        versions = await repo.list_shadow_versions()
        stats.versions = len(versions)
        if not versions:
            return stats
        kill_switch = await facts.kill_switch_enabled()
        account_switch_cache: dict[Any, bool] = {}
        interval_seconds = round(float(settings.strategy_rule_runner_interval_seconds or 3.0))
        max_signals = int(settings.strategy_shadow_max_signals_per_day)
        quote_max_age = float(settings.strategy_quote_max_age_seconds)
        lookback = self.lookback_frames

        for rule, version in versions:
            if self._monotonic() > deadline:
                stats.deferred_versions += 1
                continue
            stats.status = "ok"
            try:
                await self._evaluate_version(
                    repo=repo,
                    stats=stats,
                    rule=rule,
                    version=version,
                    ring=ring,
                    now=now,
                    trade_date=trade_date,
                    kill_switch=kill_switch,
                    account_switch_cache=account_switch_cache,
                    interval_seconds=interval_seconds,
                    max_signals=max_signals,
                    quote_max_age=quote_max_age,
                    lookback=lookback,
                    settings=settings,
                )
            except Exception:  # 任何版本异常只影响该版本
                stats.invariant_errors += 1
                logger.exception(
                    "strategy_rule_runner.version_failed rule_id=%s version=%s",
                    rule.id,
                    version.version,
                )
        return stats

    async def _evaluate_version(
        self,
        *,
        repo: ShadowRepoPort,
        stats: TickStats,
        rule: StrategyRule,
        version: StrategyRuleVersion,
        ring: Any,
        now: datetime,
        trade_date: date,
        kill_switch: bool,
        account_switch_cache: dict[Any, bool],
        interval_seconds: int,
        max_signals: int,
        quote_max_age: float,
        lookback: int,
        settings: Settings,
    ) -> None:
        spec = version.spec or {}
        codes = list((spec.get("universe") or {}).get("codes") or [])
        if not codes:
            return
        version_id = version.id

        # 总闸第 2/3 层：kill_switch / account_switch → 整版本只累计 skip，不评估
        if kill_switch:
            stats.skip("kill_switch", len(codes))
            await repo.add_skip_stat(
                version_id=version_id,
                trade_date=trade_date,
                reason="kill_switch",
                count=len(codes),
                first_at=now,
                last_at=now,
                sample={"codes": len(codes)},
                now=now,
            )
            return
        if rule.account_id not in account_switch_cache:
            switch = await repo.get_account_switch(rule.account_id)
            account_switch_cache[rule.account_id] = bool(switch is not None and switch.enabled)
        if account_switch_cache[rule.account_id]:
            stats.skip("account_switch", len(codes))
            await repo.add_skip_stat(
                version_id=version_id,
                trade_date=trade_date,
                reason="account_switch",
                count=len(codes),
                first_at=now,
                last_at=now,
                sample={"codes": len(codes)},
                now=now,
            )
            return

        entry = spec.get("entry") or {}
        when = entry.get("when")
        entry_cooldown = int(entry.get("cooldown_seconds") or 0)
        exit_spec = spec.get("exit") or {}
        exit_when = exit_spec.get("when") if isinstance(exit_spec, dict) else None
        exit_time = exit_spec.get("time") if isinstance(exit_spec, dict) else None

        observation = await repo.fetch_shadow_observation(version_id)
        if observation is None:
            observation = await repo.start_shadow_observation(
                rule_id=rule.id, version_id=version_id, now=now
            )
        daily = await repo.fetch_daily_state(version_id, trade_date)
        entries = int(daily.entries) if daily is not None else 0
        orders = int(daily.orders) if daily is not None else 0
        rejects_autostop = int(daily.rejects_autostop) if daily is not None else 0
        rejects_other = int(daily.rejects_other) if daily is not None else 0
        evaluations_day = int(daily.evaluations) if daily is not None else 0
        evaluated_codes_day = int(daily.evaluated_codes) if daily is not None else 0
        gap_ticks_day = int(daily.gap_ticks) if daily is not None else 0
        shadow_evals_day = int(daily.shadow_evals) if daily is not None else 0
        shadow_triggers_day = int(daily.shadow_triggers) if daily is not None else 0
        duration_total = int(daily.duration_ms_total) if daily is not None else 0
        duration_max = int(daily.duration_ms_max) if daily is not None else 0

        code_states = await repo.list_code_states(version_id)
        covered_seconds = int(observation.covered_seconds)
        evaluations = int(observation.evaluations)
        triggers = int(observation.triggers)
        triggers_today = int(observation.triggers_today or 0)
        if observation.trade_date != trade_date:
            triggers_today = 0
        gaps_count = int(observation.gaps_count)
        invariant_errors = int(observation.invariant_errors)
        qualified_at = observation.qualified_at
        last_eval_at = observation.last_eval_at
        last_code_tick_at = observation.last_code_tick_at

        skipped_this_tick: dict[str, int] = {}
        hot_skips: dict[str, int] = {}
        tick_evals = 0
        used_codes = 0

        for code in codes:
            code_str = str(code)
            latest = ring.latest(code_str)
            if latest is None:
                skipped_this_tick["no_quote"] = skipped_this_tick.get("no_quote", 0) + 1
                await self._record_skip(
                    repo,
                    version_id=version_id,
                    trade_date=trade_date,
                    reason="no_quote",
                    now=now,
                    sample={"code": code_str},
                )
                continue
            frame_ts = _aware(latest.ts)
            age = (now - frame_ts).total_seconds()
            if age > quote_max_age or age < -quote_max_age:
                skipped_this_tick["quote_stale"] = skipped_this_tick.get("quote_stale", 0) + 1
                gap_ticks_day += 1
                gaps_count += 1
                await self._record_skip(
                    repo,
                    version_id=version_id,
                    trade_date=trade_date,
                    reason="quote_stale",
                    now=now,
                    sample={"code": code_str, "age_seconds": round(age, 3)},
                )
                continue
            used_codes += 1
            tick_evals += 1
            evaluations += 1
            evaluations_day += 1
            shadow_evals_day += 1
            last_code_tick_at = now

            frames = tuple(ring.series(code_str, limit=lookback) or ())
            feature_frames: list[FeatureFrame] = [
                feature_frame_from_ring_entry(item) for item in frames
            ]
            features = compute_features(code_str, now, feature_frames, temperature=None)
            outcome = condition_outcome(when, features) if when is not None else "false"

            # 退出条件在影子里同样只判不产生意图（§6.2 shadow 例外）
            exit_outcome = "false"
            if exit_when is not None:
                exit_outcome = condition_outcome(exit_when, features)
            trigger_leg: str | None = None
            if outcome == "true":
                trigger_leg = SHADOW_SIGNAL_LEG
            elif exit_outcome == "true":
                trigger_leg = "s"

            if "unknown" in (outcome, exit_outcome):
                skipped_this_tick["feature_unknown"] = (
                    skipped_this_tick.get("feature_unknown", 0) + 1
                )
                await self._record_skip(
                    repo,
                    version_id=version_id,
                    trade_date=trade_date,
                    reason="feature_unknown",
                    now=now,
                    sample={"code": code_str},
                )
            if trigger_leg is None:
                continue

            # 冷却：仅当上次影子触发写信号时更新过 last_shadow_at
            state = code_states.get(code_str)
            if state is not None and state.last_shadow_at is not None:
                elapsed = (now - _aware(state.last_shadow_at)).total_seconds()
                if elapsed < entry_cooldown:
                    skipped_this_tick["cooldown"] = skipped_this_tick.get("cooldown", 0) + 1
                    await self._record_skip(
                        repo,
                        version_id=version_id,
                        trade_date=trade_date,
                        reason="cooldown",
                        now=now,
                        sample={"code": code_str, "elapsed_seconds": round(elapsed, 3)},
                    )
                    continue

            # 每日每版本影子信号上限（超额只累计 triggers，不落行）
            if triggers_today >= max_signals:
                triggers += 1
                triggers_today += 1
                shadow_triggers_day += 1
                skipped_this_tick["shadow_cap"] = skipped_this_tick.get("shadow_cap", 0) + 1
                hot_skips["shadow_cap"] = hot_skips.get("shadow_cap", 0) + 1
                await self._record_skip(
                    repo,
                    version_id=version_id,
                    trade_date=trade_date,
                    reason="shadow_cap",
                    now=now,
                    sample={"code": code_str, "max_signals": max_signals},
                )
                continue

            # 幂等写：先推进 fire_seq + last_shadow_at，再插 signal（on conflict do nothing）
            fire_seq = await repo.record_shadow_trigger(
                version_id=version_id,
                code=code_str,
                trade_date=trade_date,
                now=now,
            )
            idem = signal_idempotency_key(
                version_id=version_id,
                code=code_str,
                trade_date=trade_date,
                fire_seq=fire_seq,
                leg=trigger_leg,
            )
            snapshot = build_shadow_snapshot(
                quote=_quote_snapshot(latest),
                features=features,
                market_ctx={
                    "market_temperature_score": None,
                    "sector_temperature_score": None,
                    "feature_catalog_version": FEATURE_CATALOG_VERSION,
                    "dsl_version": DSL_VERSION,
                    "frame_lookback_seconds": float(settings.strategy_frame_lookback_seconds),
                },
                decision={
                    "leg": trigger_leg,
                    "rule_key": rule.rule_key,
                    "version": version.version,
                    "spec_hash": (version.spec_hash or "")[:12],
                    "entry_window": entry.get("window"),
                    "exit_time": exit_time,
                },
                shadow_mode=True,
            )
            signal = await repo.insert_shadow_signal(
                version_id=version_id,
                rule_id=rule.id,
                account_id=rule.account_id,
                code=code_str,
                trade_date=trade_date,
                fire_seq=fire_seq,
                leg=trigger_leg,
                idempotency_key=idem,
                ref_price=_tick_value(getattr(latest, "tick", None), "price"),
                features=features,
                snapshot=snapshot,
                as_of=frame_ts,
                now=now,
            )
            if signal is None:
                # 幂等键冲突 = 重复认领（不变量告警：同一拍 fire_seq 重复）
                invariant_errors += 1
                stats.invariant_errors += 1
                continue
            stats.signals_written += 1
            stats.triggers += 1
            triggers += 1
            triggers_today += 1
            shadow_triggers_day += 1

        # 覆盖秒数：本拍有效评估代码数 × 间隔上限
        if used_codes > 0:
            covered_seconds += used_codes * max(interval_seconds, 1)
            last_eval_at = now
        evaluations_day = int(evaluations_day)
        gap_ticks_day = int(gap_ticks_day)

        # 资格判定（§5.4）：covered_seconds / evaluations / invariant_errors==0 / 门槛有效
        gate_valid = False
        gate = await repo.fetch_latest_replay_gate(version_id)
        if gate is not None and gate.conclusion_allowed:
            gate_valid = gate_is_valid(
                gate.created_at, now, int(settings.strategy_gate_valid_days)
            )
        if (
            qualified_at is None
            and gate_valid
            and covered_seconds >= int(settings.strategy_shadow_min_seconds)
            and evaluations >= int(settings.strategy_shadow_min_evals)
            and invariant_errors == 0
        ):
            qualified_at = now

        await repo.update_shadow_observation(
            version_id=version_id,
            covered_seconds=covered_seconds,
            evaluations=evaluations,
            triggers=triggers,
            triggers_today=triggers_today,
            trade_date=trade_date,
            gaps_count=gaps_count,
            invariant_errors=invariant_errors,
            qualified_at=qualified_at,
            last_eval_at=last_eval_at,
            last_code_tick_at=last_code_tick_at,
            now=now,
        )
        await repo.upsert_daily_state(
            version_id=version_id,
            trade_date=trade_date,
            entries=entries,
            orders=orders,
            rejects_autostop=rejects_autostop,
            rejects_other=rejects_other,
            evaluations=evaluations_day,
            evaluated_codes=max(evaluated_codes_day, used_codes),
            gap_ticks=gap_ticks_day,
            shadow_evals=shadow_evals_day,
            shadow_triggers=shadow_triggers_day,
            duration_ms_total=duration_total,
            duration_ms_max=duration_max,
            last_run_at=now,
            now=now,
        )
        stats.evaluations += tick_evals
        for reason, count in skipped_this_tick.items():
            stats.skip(reason, count)
        self._log_hot_skips(version_id, hot_skips, now)

    async def _record_skip(
        self,
        repo: ShadowRepoPort,
        *,
        version_id: int,
        trade_date: date,
        reason: str,
        now: datetime,
        sample: Mapping[str, Any] | None,
    ) -> None:
        """逐次累加 skip 聚合（(version_id, trade_date, reason) upsert）。"""
        await repo.add_skip_stat(
            version_id=version_id,
            trade_date=trade_date,
            reason=reason,
            count=1,
            first_at=now,
            last_at=now,
            sample=dict(sample) if sample else None,
            now=now,
        )

    def _log_hot_skips(
        self, version_id: int, hot_skips: Mapping[str, int], now: datetime
    ) -> None:
        interval = float(self._settings.strategy_skip_log_interval_seconds or 300.0)
        now_mono = self._monotonic()
        for reason, count in hot_skips.items():
            key = (version_id, reason)
            last = self._last_skip_log_at.get(key)
            if last is not None and now_mono - last < interval:
                continue
            self._last_skip_log_at[key] = now_mono
            logger.info(
                "strategy_rule_runner.skip",
                extra={"version_id": version_id, "reason": reason, "count": count},
            )


__all__ = [
    "ADVISORY_LOCK_KEY",
    "ADVISORY_LOCK_SQL",
    "ADVISORY_UNLOCK_SQL",
    "StrategyRuleRunner",
    "TickStats",
    "in_continuous_session",
]
