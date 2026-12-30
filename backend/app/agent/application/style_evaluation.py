"""风格评估应用服务（自主成长 Phase 3）。

负责三类用例：

- ``ComputeStyleSnapshots``：按交易日/窗口重算 agent 风格快照并 upsert。
- ``GetAgentStyleReport``：返回单个 agent 的只读风格报告（声明 vs 实际、置信度、
  样本量、窗口、模式、导师映射说明；无可靠映射时绝不输出数值相似度）。
- ``GetStyleEvaluationOverview``：管理端汇总（状态/置信度/模式/风格分布与熵、
  空仓/低仓比例、导师相似度覆盖情况）。

边界：只观察、不指导，不产生任何交易建议；所有查询只读交易/行情事实。
"""

from __future__ import annotations

import uuid
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

from sqlalchemy import func, or_, select, union
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.domain import style_fingerprint as fp
from app.agent.infrastructure.models import (
    AgentMemoryFile,
    AgentStyleSnapshot,
    MentorBenchmarkProfile,
)
from app.identity.infrastructure.models import Agent as AgentRow
from app.marketdata.infrastructure.models import (
    DtPool,
    KlineDaily,
    SectorMember,
    SectorMeta,
    ZbPool,
    ZtPool,
)
from app.shared.kernel.errors import NotFound
from app.shared.kernel.result import jsonable
from app.shared.kernel.time import CN_TZ
from app.strategy.infrastructure.models import RoleRow
from app.trading.infrastructure.models import (
    AccountEquityDaily,
    AgentAccountBinding,
    CapitalAccount,
    OmsPosition,
    OmsTrade,
)

#: 导师映射置信度达到该阈值才允许计算/展示数值相似度。
SIMILARITY_MIN_CONFIDENCE = 0.6
#: 低仓判定阈值（持仓市值 / 最新权益）。
LOW_POSITION_RATIO = 0.2
#: 空仓判定阈值。
EMPTY_POSITION_RATIO = 0.01
DEFAULT_WINDOW_DAYS = 20


@dataclass(slots=True)
class _AgentContext:
    agent: AgentRow
    role: RoleRow | None
    contract: dict[str, Any]
    mentor_benchmark: dict[str, Any]
    role_md: str | None
    mode: str
    mode_source: str
    declared: dict[str, Any]
    min_sample: int


@dataclass(slots=True)
class _MarketWindow:
    window_start: date
    window_end: date
    window_days: int


def _cn_day(ts: datetime) -> date:
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=UTC)
    return ts.astimezone(CN_TZ).date()


def _day_start_utc(day: date) -> datetime:
    return datetime.combine(day, time.min, tzinfo=CN_TZ).astimezone(UTC)


def _profile_payload(row: MentorBenchmarkProfile | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return {
        "id": row.id,
        "seat_code": row.seat_code,
        "seat_name": row.seat_name,
        "mentor_alias": row.mentor_alias,
        "style_tags": list(row.style_tags or []),
        "source": row.source,
        "confidence": round(float(row.confidence or 0.0), 4),
        "coverage_start": row.coverage_start,
        "coverage_end": row.coverage_end,
        "version": row.version,
        "notes": row.notes,
    }


def _mentor_identifiers(benchmark: Mapping[str, Any] | None) -> tuple[list[str], list[str]]:
    """从 role.mentor_benchmark 提取导师别名与席位标识（宽松兼容多种键名）。"""
    aliases: list[str] = []
    seats: list[str] = []
    if not isinstance(benchmark, Mapping):
        return aliases, seats

    def _add(target: list[str], value: Any) -> None:
        if isinstance(value, str):
            text = value.strip()
            if text and text not in target:
                target.append(text)
        elif isinstance(value, (list, tuple, set)):
            for item in value:
                _add(target, item)

    for key in ("mentor_alias", "alias", "mentor", "mentor_name", "name"):
        _add(aliases, benchmark.get(key))
    for key in ("seat_code", "seat_codes", "seat", "seats", "seat_name", "seat_names"):
        _add(seats, benchmark.get(key))
    nested = benchmark.get("mentor")
    if isinstance(nested, Mapping):
        for key in ("alias", "name"):
            _add(aliases, nested.get(key))
        for key in ("seat_code", "seats", "seat_name"):
            _add(seats, nested.get(key))
    return aliases, seats


async def resolve_latest_trade_date(session: AsyncSession) -> date:
    """取最近交易日：优先涨停池/涨跌停池，其次权益日表，最后当前中国日期。"""
    for column in (ZtPool.trade_date, AccountEquityDaily.trade_date):
        latest = await session.scalar(select(func.max(column)))
        if latest is not None:
            return latest
    return datetime.now(CN_TZ).date()


async def resolve_window_start(
    session: AsyncSession, trade_date: date, window_days: int
) -> date:
    """求窗口起始日：按真实交易日回数；数据不足时退化为自然日跨度。"""
    try:
        stmt = union(
            select(AccountEquityDaily.trade_date)
            .where(AccountEquityDaily.trade_date <= trade_date)
            .distinct(),
            select(ZtPool.trade_date).where(ZtPool.trade_date <= trade_date).distinct(),
        )
        rows = (await session.execute(stmt)).scalars().all()
    except Exception:  # noqa: BLE001  # pragma: no cover - 只读兜底：表缺失/不可用时退化为自然日
        rows = []
    dates = sorted({d for d in rows if d is not None}, reverse=True)
    if len(dates) >= window_days:
        return dates[window_days - 1]
    calendar_span = max(window_days, int(window_days * 1.6))
    fallback = trade_date - timedelta(days=calendar_span)
    if dates:
        return min(fallback, dates[-1])
    return fallback


async def _load_agent_context(session: AsyncSession, agent: AgentRow) -> _AgentContext:
    role: RoleRow | None = None
    if agent.role:
        role = await session.scalar(
            select(RoleRow).where(RoleRow.name == agent.role).limit(1)
        )
    contract = dict(role.evaluation_contract) if role and isinstance(role.evaluation_contract, Mapping) else {}
    mentor_benchmark = (
        dict(role.mentor_benchmark)
        if role and isinstance(role.mentor_benchmark, Mapping)
        else {}
    )
    role_md = await session.scalar(
        select(AgentMemoryFile.content).where(
            AgentMemoryFile.agent_id == agent.id,
            AgentMemoryFile.path == "ROLE.md",
        )
    )
    parsed = fp.parse_role_md(role_md)
    role_mode = parsed.get("mode")
    contract_mode = contract.get("mode")
    if role_mode in fp.EVALUATION_MODES:
        mode = role_mode
        mode_source = "ROLE.md"
    elif contract_mode in fp.EVALUATION_MODES:
        mode = contract_mode
        mode_source = "evaluation_contract"
    else:
        mode = fp.INCUBATING_MODE
        mode_source = "incubating"

    texts: list[tuple[str, str | None]] = [
        ("ROLE.md", role_md),
        ("role.style", role.style if role else None),
    ]
    labels: list[str] = []
    if role and isinstance(role.tags, list):
        labels.extend(str(tag) for tag in role.tags if tag)
    declared_contract = contract.get("declared_style")
    if isinstance(declared_contract, str):
        texts.append(("evaluation_contract.declared_style", declared_contract))
    elif isinstance(declared_contract, Mapping):
        if isinstance(declared_contract.get("text"), str):
            texts.append(
                ("evaluation_contract.declared_style", declared_contract.get("text"))
            )
        for key in ("labels", "tags"):
            if isinstance(declared_contract.get(key), list):
                labels.extend(str(v) for v in declared_contract[key] if v)
    elif isinstance(declared_contract, list):
        labels.extend(str(v) for v in declared_contract if v)
    declared = fp.detect_declared_style(
        texts=texts, labels=labels, labels_source="role.tags"
    )

    min_sample = contract.get("min_sample")
    if not isinstance(min_sample, int) or isinstance(min_sample, bool) or min_sample <= 0:
        min_sample = fp.DEFAULT_MIN_SAMPLE
    return _AgentContext(
        agent=agent,
        role=role,
        contract=contract,
        mentor_benchmark=mentor_benchmark,
        role_md=role_md,
        mode=mode,
        mode_source=mode_source,
        declared=declared,
        min_sample=min_sample,
    )


async def _agent_account_ids(session: AsyncSession, agent_id: uuid.UUID) -> list[uuid.UUID]:
    bound = (
        await session.execute(
            select(AgentAccountBinding.account_id).where(
                AgentAccountBinding.agent_id == agent_id,
                AgentAccountBinding.revoked_at.is_(None),
            )
        )
    ).scalars().all()
    owned = (
        await session.execute(
            select(CapitalAccount.id).where(
                CapitalAccount.owner_agent_id == agent_id,
                CapitalAccount.archived_at.is_(None),
            )
        )
    ).scalars().all()
    ids = set(bound) | set(owned)
    return sorted(ids, key=str)


async def _load_market_window(
    session: AsyncSession,
    agent_id: uuid.UUID,
    window: _MarketWindow,
) -> dict[str, Any]:
    account_ids = await _agent_account_ids(session, agent_id)
    trade_rows: list[Any] = []
    equity_series: list[tuple[date, float]] = []
    position_rows: list[Any] = []
    if account_ids:
        start_dt = _day_start_utc(window.window_start)
        end_dt = _day_start_utc(window.window_end + timedelta(days=1))
        trade_rows = (
            await session.execute(
                select(
                    OmsTrade.code,
                    OmsTrade.side,
                    OmsTrade.qty,
                    OmsTrade.price,
                    OmsTrade.amount,
                    OmsTrade.traded_at,
                    OmsTrade.realized_pnl,
                )
                .where(
                    OmsTrade.account_id.in_(account_ids),
                    OmsTrade.traded_at >= start_dt,
                    OmsTrade.traded_at < end_dt,
                )
                .order_by(OmsTrade.traded_at)
            )
        ).all()
        eq_rows = (
            await session.execute(
                select(
                    AccountEquityDaily.trade_date,
                    func.sum(AccountEquityDaily.equity_close),
                )
                .where(
                    AccountEquityDaily.account_id.in_(account_ids),
                    AccountEquityDaily.trade_date >= window.window_start,
                    AccountEquityDaily.trade_date <= window.window_end,
                )
                .group_by(AccountEquityDaily.trade_date)
                .order_by(AccountEquityDaily.trade_date)
            )
        ).all()
        equity_series = [
            (row[0], float(row[1])) for row in eq_rows if row[0] is not None and row[1] is not None
        ]
        position_rows = (
            await session.execute(
                select(
                    OmsPosition.code,
                    OmsPosition.qty_total,
                    OmsPosition.cost_price,
                    OmsPosition.last_price,
                ).where(
                    OmsPosition.account_id.in_(account_ids),
                    OmsPosition.qty_total > 0,
                )
            )
        ).all()

    codes = {str(row.code) for row in trade_rows if row.code}
    codes.update(str(row.code) for row in position_rows if row.code)
    trade_days = {_cn_day(row.traded_at) for row in trade_rows if row.traded_at}
    trade_days.add(window.window_end)

    pct_map: dict[tuple[str, date], float] = {}
    pool_sector: dict[str, str] = {}
    zt_keys: set[tuple[str, date]] = set()
    zb_keys: set[tuple[str, date]] = set()
    dt_keys: set[tuple[str, date]] = set()
    if codes and trade_days:
        kline_rows = (
            await session.execute(
                select(
                    KlineDaily.code,
                    KlineDaily.trade_date,
                    KlineDaily.change_pct,
                ).where(
                    KlineDaily.code.in_(codes),
                    KlineDaily.trade_date.in_(trade_days),
                )
            )
        ).all()
        for row in kline_rows:
            if row.change_pct is not None:
                pct_map[(str(row.code), row.trade_date)] = float(row.change_pct)
        for model, bucket in ((ZtPool, zt_keys), (ZbPool, zb_keys), (DtPool, dt_keys)):
            rows = (
                await session.execute(
                    select(
                        model.code,
                        model.trade_date,
                        model.change_pct,
                        model.sector,
                    ).where(
                        model.code.in_(codes),
                        model.trade_date.in_(trade_days),
                    )
                )
            ).all()
            for row in rows:
                key = (str(row.code), row.trade_date)
                bucket.add(key)
                if row.change_pct is not None and key not in pct_map:
                    pct_map[key] = float(row.change_pct)
                if row.sector and str(row.code) not in pool_sector:
                    pool_sector[str(row.code)] = str(row.sector)

    sector_map: dict[str, str] = {}
    if codes:
        try:
            sector_rows = (
                await session.execute(
                    select(SectorMember.code, SectorMember.board_name, SectorMeta.kind)
                    .join(SectorMeta, SectorMeta.board_code == SectorMember.board_code)
                    .where(
                        SectorMember.code.in_(codes),
                        SectorMeta.kind == "industry",
                        SectorMember.board_name.is_not(None),
                    )
                )
            ).all()
            for row in sector_rows:
                code = str(row.code)
                if code not in sector_map and row.board_name:
                    sector_map[code] = str(row.board_name)
        except Exception:  # noqa: BLE001  # pragma: no cover - 板块表不可用时仅用涨跌停池行业
            sector_map = {}

    trades: list[dict[str, Any]] = []
    for row in trade_rows:
        code = str(row.code)
        day = _cn_day(row.traded_at)
        key = (code, day)
        trades.append(
            {
                "code": code,
                "side": row.side,
                "qty": float(row.qty or 0),
                "price": float(row.price or 0),
                "amount": float(row.amount or 0),
                "traded_at": row.traded_at,
                "realized_pnl": float(row.realized_pnl) if row.realized_pnl is not None else None,
                "sector": pool_sector.get(code) or sector_map.get(code),
                "pct_chg": pct_map.get(key),
                "is_limit_up": key in zt_keys,
                "is_broken_board": key in zb_keys,
                "is_limit_down": key in dt_keys,
            }
        )

    pos_agg: dict[str, dict[str, float]] = {}
    for row in position_rows:
        code = str(row.code)
        qty = float(row.qty_total or 0)
        if qty <= 0:
            continue
        price = row.last_price if row.last_price is not None else row.cost_price
        price_value = float(price or 0)
        entry = pos_agg.setdefault(code, {"qty": 0.0, "market_value": 0.0})
        entry["qty"] += qty
        entry["market_value"] += qty * price_value
    positions = [
        {
            "code": code,
            "qty": values["qty"],
            "market_value": values["market_value"],
            "sector": pool_sector.get(code) or sector_map.get(code),
        }
        for code, values in pos_agg.items()
    ]
    return {
        "trades": trades,
        "equity_series": equity_series,
        "positions": positions,
    }


async def _previous_vector(
    session: AsyncSession,
    agent_id: uuid.UUID,
    trade_date: date,
    window_days: int,
) -> dict[str, float] | None:
    row = (
        await session.execute(
            select(AgentStyleSnapshot.style_vector)
            .where(
                AgentStyleSnapshot.agent_id == agent_id,
                AgentStyleSnapshot.window_days == window_days,
                AgentStyleSnapshot.trade_date < trade_date,
            )
            .order_by(AgentStyleSnapshot.trade_date.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    return dict(row) if isinstance(row, Mapping) and row else None


async def _existing_peer_vectors(
    session: AsyncSession, trade_date: date, window_days: int
) -> dict[uuid.UUID, dict[str, float]]:
    rows = (
        await session.execute(
            select(AgentStyleSnapshot.agent_id, AgentStyleSnapshot.style_vector).where(
                AgentStyleSnapshot.trade_date == trade_date,
                AgentStyleSnapshot.window_days == window_days,
            )
        )
    ).all()
    return {
        row.agent_id: dict(row.style_vector)
        for row in rows
        if isinstance(row.style_vector, Mapping) and row.style_vector
    }


async def _resolve_mentor(
    session: AsyncSession,
    ctx: _AgentContext,
    *,
    trade_date: date,
    evaluation_status: str,
    sample_size: int,
    style_vector: Mapping[str, float],
) -> dict[str, Any]:
    aliases, seats = _mentor_identifiers(ctx.mentor_benchmark)
    base: dict[str, Any] = {
        "status": "not_applicable",
        "alias": aliases[0] if aliases else None,
        "similarity": None,
        "note": "",
        "profile": None,
        "identifiers": {"aliases": aliases, "seats": seats},
    }
    if ctx.mode == "self_created":
        base["status"] = "not_applicable"
        base["note"] = "自创角色主指标不展示导师相似度；导师信息仅可作为案例参考"
        return base
    if ctx.mode == "hybrid":
        base["status"] = "not_applicable"
        base["note"] = "混合模式不强制导师相似度，导师仅作参考"
        return base
    if ctx.mode != "apprentice":
        base["status"] = "not_applicable"
        base["note"] = "孵化期/未声明模式，不做导师相似度评估"
        return base
    if not bool(ctx.contract.get("style_similarity_enabled", False)):
        base["status"] = "disabled"
        base["note"] = "角色契约未开启导师相似度评估（style_similarity_enabled=false）"
        return base
    if not aliases and not seats:
        base["status"] = "unmapped"
        base["note"] = "角色未配置可映射的导师别名或龙虎榜席位，无法评估相似度"
        return base

    conditions = []
    if aliases:
        conditions.append(MentorBenchmarkProfile.mentor_alias.in_(aliases))
    if seats:
        conditions.append(MentorBenchmarkProfile.seat_code.in_(seats))
        conditions.append(MentorBenchmarkProfile.seat_name.in_(seats))
    rows = (
        await session.execute(
            select(MentorBenchmarkProfile).where(
                MentorBenchmarkProfile.is_active.is_(True),
                or_(*conditions),
            )
        )
    ).scalars().all()
    if not rows:
        base["status"] = "unmapped"
        base["note"] = "导师基准库暂无该导师/席位的映射记录，不输出数值相似度"
        return base
    best = max(
        rows,
        key=lambda row: (float(row.confidence or 0.0), int(row.version or 0), int(row.id)),
    )
    profile = _profile_payload(best)
    base["profile"] = profile
    base["alias"] = best.mentor_alias or base["alias"]
    confidence = float(best.confidence or 0.0)
    if confidence < SIMILARITY_MIN_CONFIDENCE:
        base["status"] = "low_confidence"
        base["note"] = (
            f"导师映射置信度 {confidence:.2f} 低于阈值 {SIMILARITY_MIN_CONFIDENCE:.2f}，"
            "不输出数值相似度；需数据团队校准"
        )
        return base
    if best.coverage_start and trade_date < best.coverage_start:
        base["status"] = "out_of_coverage"
        base["note"] = "当前交易日早于导师基准覆盖区间，不输出数值相似度"
        return base
    if best.coverage_end and trade_date > best.coverage_end:
        base["status"] = "out_of_coverage"
        base["note"] = "当前交易日超出导师基准覆盖区间，不输出数值相似度"
        return base
    if evaluation_status != "evaluated" or sample_size < ctx.min_sample:
        base["status"] = "insufficient_sample"
        base["note"] = (
            f"样本量 {sample_size} < 最小样本 {ctx.min_sample} 或尚在孵化期，"
            "暂不输出导师相似度"
        )
        return base
    similarity = fp.benchmark_similarity(style_vector, best.feature_distribution)
    if similarity is None:
        base["status"] = "insufficient_profile"
        base["note"] = "导师基准缺少可比特征维度，暂不输出数值相似度"
        return base
    base["status"] = "computed"
    base["similarity"] = similarity
    base["note"] = (
        f"与导师 {best.mentor_alias or best.seat_code} 的分布层相似度（样本 {sample_size}，"
        f"映射置信度 {confidence:.2f}）；仅为统计参照，不代表逐笔复制"
    )
    return base


class ComputeStyleSnapshots:
    """计算并 upsert 指定交易日/窗口的风格快照。"""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def _select_agents(self, agent_id: uuid.UUID | None) -> list[AgentRow]:
        stmt = select(AgentRow).where(
            AgentRow.deleted_at.is_(None),
            AgentRow.status == "active",
        )
        if agent_id is not None:
            stmt = select(AgentRow).where(AgentRow.id == agent_id, AgentRow.deleted_at.is_(None))
        return list((await self.session.execute(stmt.order_by(AgentRow.created_at, AgentRow.id))).scalars().all())

    async def run(
        self,
        *,
        trade_date: date | None = None,
        agent_id: uuid.UUID | None = None,
        window_days: int = DEFAULT_WINDOW_DAYS,
    ) -> dict[str, Any]:
        session = self.session
        if window_days < 1:
            raise ValueError("window_days 必须 >= 1")
        resolved_date = trade_date or await resolve_latest_trade_date(session)
        window_start = await resolve_window_start(session, resolved_date, window_days)
        window = _MarketWindow(
            window_start=window_start, window_end=resolved_date, window_days=window_days
        )
        agents = await self._select_agents(agent_id)
        contexts = [await _load_agent_context(session, agent) for agent in agents]
        peer_pool = await _existing_peer_vectors(session, resolved_date, window_days)

        pending: list[tuple[_AgentContext, dict[str, Any]]] = []
        for ctx in contexts:
            data = await _load_market_window(session, ctx.agent.id, window)
            prev_vector = await _previous_vector(
                session, ctx.agent.id, resolved_date, window_days
            )
            evaluation = fp.evaluate_style(
                data["trades"],
                equity_series=data["equity_series"],
                positions=data["positions"],
                window_days=window_days,
                declared_style=ctx.declared,
                mode=ctx.mode,
                min_sample=ctx.min_sample,
                previous_vector=prev_vector,
                peer_vectors=None,
            )
            if evaluation["style_vector"]:
                peer_pool[ctx.agent.id] = dict(evaluation["style_vector"])
            pending.append((ctx, evaluation))

        summaries: list[dict[str, Any]] = []
        now = datetime.now(UTC)
        for ctx, evaluation in pending:
            peers = [
                vector
                for peer_id, vector in peer_pool.items()
                if peer_id != ctx.agent.id and vector
            ]
            if peers and evaluation["differentiation"] is None:
                evaluation["differentiation"] = fp.differentiation_from_vectors(
                    evaluation["style_vector"], peers
                )
            mentor = await _resolve_mentor(
                session,
                ctx,
                trade_date=resolved_date,
                evaluation_status=evaluation["evaluation_status"],
                sample_size=evaluation["sample_size"],
                style_vector=evaluation["style_vector"],
            )
            notes_payload = jsonable({
                "items": list(evaluation["notes"]),
                "mentor": mentor,
                "mode_source": ctx.mode_source,
                "role_name": ctx.agent.role,
                "min_sample": ctx.min_sample,
            })
            values = {
                "agent_id": ctx.agent.id,
                "trade_date": resolved_date,
                "window_days": window_days,
                "window_start": window_start,
                "window_end": resolved_date,
                "sample_size": int(evaluation["sample_size"]),
                "metrics": evaluation["metrics"],
                "style_vector": evaluation["style_vector"],
                "declared_style": evaluation["declared_style"],
                "self_consistency": evaluation["self_consistency"],
                "stability": evaluation["stability"],
                "differentiation": evaluation["differentiation"],
                "confidence": float(evaluation["confidence"]),
                "mode": evaluation["mode"],
                "evaluation_status": evaluation["evaluation_status"],
                "mentor_alias": mentor.get("alias"),
                "mentor_similarity": mentor.get("similarity"),
                "similarity_status": mentor.get("status") or "unmapped",
                "notes": notes_payload,
                "computed_at": now,
                "updated_at": now,
            }
            update_cols = {
                key: values[key]
                for key in values
                if key not in ("agent_id", "trade_date", "window_days")
            }
            statement = pg_insert(AgentStyleSnapshot).values(**values)
            statement = statement.on_conflict_do_update(
                constraint="uq_agent_style_snapshot_agent_date_window",
                set_=update_cols,
            )
            await session.execute(statement)
            summaries.append(
                {
                    "agent_id": str(ctx.agent.id),
                    "agent_name": ctx.agent.name,
                    "mode": evaluation["mode"],
                    "evaluation_status": evaluation["evaluation_status"],
                    "sample_size": evaluation["sample_size"],
                    "confidence": evaluation["confidence"],
                    "similarity_status": mentor.get("status"),
                    "mentor_similarity": mentor.get("similarity"),
                }
            )
        await session.flush()
        return {
            "trade_date": resolved_date,
            "window_start": window_start,
            "window_end": resolved_date,
            "window_days": window_days,
            "computed": len(summaries),
            "agents": summaries,
        }


def _snapshot_payload(row: AgentStyleSnapshot, *, include_vector: bool = False) -> dict[str, Any]:
    notes_raw = row.notes if isinstance(row.notes, Mapping) else {}
    mentor = notes_raw.get("mentor") if isinstance(notes_raw.get("mentor"), Mapping) else {}
    payload: dict[str, Any] = {
        "id": row.id,
        "agent_id": row.agent_id,
        "trade_date": row.trade_date,
        "window_days": row.window_days,
        "window_start": row.window_start,
        "window_end": row.window_end,
        "sample_size": row.sample_size,
        "metrics": dict(row.metrics or {}),
        "declared_style": dict(row.declared_style or {}),
        "self_consistency": row.self_consistency,
        "stability": row.stability,
        "differentiation": row.differentiation,
        "confidence": row.confidence,
        "mode": row.mode,
        "evaluation_status": row.evaluation_status,
        "mentor": {
            "alias": row.mentor_alias,
            "similarity": row.mentor_similarity,
            "status": row.similarity_status,
            "note": mentor.get("note") if isinstance(mentor, Mapping) else None,
            "profile": mentor.get("profile") if isinstance(mentor, Mapping) else None,
            "identifiers": mentor.get("identifiers") if isinstance(mentor, Mapping) else None,
        },
        "notes": list(notes_raw.get("items") or []),
        "mode_source": notes_raw.get("mode_source"),
        "min_sample": notes_raw.get("min_sample"),
        "computed_at": row.computed_at,
    }
    if include_vector:
        payload["style_vector"] = dict(row.style_vector or {})
    return payload


async def get_agent_style_report(
    session: AsyncSession,
    agent_id: uuid.UUID,
    *,
    history_limit: int = 10,
) -> dict[str, Any]:
    agent = await session.get(AgentRow, agent_id)
    if agent is None or agent.deleted_at is not None:
        raise NotFound("agent 不存在", code="agent.not_found")
    ctx = await _load_agent_context(session, agent)
    rows = list(
        (
            await session.execute(
                select(AgentStyleSnapshot)
                .where(AgentStyleSnapshot.agent_id == agent_id)
                .order_by(
                    AgentStyleSnapshot.trade_date.desc(),
                    AgentStyleSnapshot.window_days.desc(),
                    AgentStyleSnapshot.computed_at.desc(),
                )
                .limit(max(1, history_limit))
            )
        )
        .scalars()
        .all()
    )
    latest = rows[0] if rows else None
    if latest is None:
        undeclared = ctx.mode == fp.INCUBATING_MODE or not ctx.declared.get("declared")
        return {
            "agent_id": agent.id,
            "agent_name": agent.name,
            "role": agent.role,
            "mode": ctx.mode,
            "mode_source": ctx.mode_source,
            "declared_style": ctx.declared,
            "evaluation_status": "incubating" if undeclared else "pending",
            "sample_size": 0,
            "confidence": 0.0,
            "window_days": None,
            "trade_date": None,
            "window_start": None,
            "window_end": None,
            "metrics": {},
            "self_consistency": None,
            "stability": None,
            "differentiation": None,
            "mentor": {
                "alias": None,
                "similarity": None,
                "status": "unmapped",
                "note": "尚未计算风格快照；先运行风格评估任务",
                "profile": None,
                "identifiers": None,
            },
            "mentor_benchmark": ctx.mentor_benchmark,
            "notes": ["尚未计算风格快照，暂无评估结果"],
            "computed_at": None,
            "history": [],
        }
    payload = _snapshot_payload(latest, include_vector=True)
    payload.update(
        {
            "agent_name": agent.name,
            "role": agent.role,
            "mode_source": payload.get("mode_source") or ctx.mode_source,
            "mentor_benchmark": ctx.mentor_benchmark,
            "history": [
                {
                    "trade_date": row.trade_date,
                    "window_days": row.window_days,
                    "sample_size": row.sample_size,
                    "confidence": row.confidence,
                    "evaluation_status": row.evaluation_status,
                    "self_consistency": row.self_consistency,
                    "stability": row.stability,
                    "differentiation": row.differentiation,
                    "mentor_similarity": row.mentor_similarity,
                    "similarity_status": row.similarity_status,
                    "computed_at": row.computed_at,
                }
                for row in rows
            ],
        }
    )
    return payload


def _behavior_bucket(metrics: Mapping[str, Any]) -> str:
    buy_count = int(metrics.get("buy_count") or 0)
    limit_up = metrics.get("limit_up_participation")
    chasing = metrics.get("chasing_score")
    dip = metrics.get("dip_buy_score")
    holding = metrics.get("avg_holding_days")
    if buy_count > 0 and limit_up is not None and float(limit_up) >= 0.3:
        return "limit_up"
    if chasing is not None and float(chasing) >= 0.5:
        return "chase"
    if dip is not None and float(dip) >= 0.3:
        return "dip_buy"
    if holding is not None:
        if float(holding) >= 5:
            return "trend"
        if float(holding) <= 3:
            return "short_term"
    if int(metrics.get("trade_count") or 0) == 0:
        return "no_trade"
    return "other"


async def get_style_evaluation_overview(
    session: AsyncSession, *, trade_date: date | None = None
) -> dict[str, Any]:
    target_date = trade_date
    if target_date is None:
        target_date = await session.scalar(select(func.max(AgentStyleSnapshot.trade_date)))
    if target_date is None:
        return {
            "trade_date": None,
            "total": 0,
            "items": [],
            "distributions": {
                "evaluation_status": {},
                "mode": {},
                "confidence": {"low": 0, "medium": 0, "high": 0},
                "similarity_status": {},
                "strategy_entropy": 0.0,
                "style_entropy": 0.0,
                "declared_label_counts": {},
                "behavior_bucket_counts": {},
                "sector_top_counts": {},
                "empty_position_ratio": None,
                "low_position_ratio": None,
                "known_position_count": 0,
                "avg_confidence": None,
                "avg_self_consistency": None,
                "avg_stability": None,
                "avg_differentiation": None,
                "mentor_similarity_count": 0,
            },
        }
    rows = list(
        (
            await session.execute(
                select(AgentStyleSnapshot)
                .where(AgentStyleSnapshot.trade_date == target_date)
                .order_by(
                    AgentStyleSnapshot.computed_at.desc(),
                    AgentStyleSnapshot.window_days.desc(),
                    AgentStyleSnapshot.id.desc(),
                )
            )
        )
        .scalars()
        .all()
    )
    latest_by_agent: dict[uuid.UUID, AgentStyleSnapshot] = {}
    for row in rows:
        latest_by_agent.setdefault(row.agent_id, row)
    agent_ids = list(latest_by_agent.keys())
    agents = {
        row.id: row
        for row in (
            await session.execute(select(AgentRow).where(AgentRow.id.in_(agent_ids)))
        )
        .scalars()
        .all()
    } if agent_ids else {}

    items: list[dict[str, Any]] = []
    status_counts: Counter[str] = Counter()
    mode_counts: Counter[str] = Counter()
    similarity_counts: Counter[str] = Counter()
    declared_counts: Counter[str] = Counter()
    bucket_counts: Counter[str] = Counter()
    sector_counts: Counter[str] = Counter()
    confidence_buckets = {"low": 0, "medium": 0, "high": 0}
    confidences: list[float] = []
    self_scores: list[float] = []
    stabilities: list[float] = []
    differentiations: list[float] = []
    position_known = 0
    empty_positions = 0
    low_positions = 0
    mentor_similarities: list[float] = []

    for agent_id, snapshot in latest_by_agent.items():
        agent = agents.get(agent_id)
        metrics = snapshot.metrics if isinstance(snapshot.metrics, Mapping) else {}
        items.append(
            {
                "agent_id": agent_id,
                "agent_name": agent.name if agent else None,
                "role": agent.role if agent else None,
                "mode": snapshot.mode,
                "evaluation_status": snapshot.evaluation_status,
                "sample_size": snapshot.sample_size,
                "confidence": snapshot.confidence,
                "self_consistency": snapshot.self_consistency,
                "stability": snapshot.stability,
                "differentiation": snapshot.differentiation,
                "mentor_alias": snapshot.mentor_alias,
                "mentor_similarity": snapshot.mentor_similarity,
                "similarity_status": snapshot.similarity_status,
                "top_sector": metrics.get("top_sector"),
                "position_ratio": metrics.get("position_ratio"),
                "trade_count": metrics.get("trade_count"),
                "return_pct": metrics.get("return_pct"),
                "window_start": snapshot.window_start,
                "window_end": snapshot.window_end,
                "window_days": snapshot.window_days,
                "computed_at": snapshot.computed_at,
            }
        )
        status_counts[snapshot.evaluation_status] += 1
        mode_counts[snapshot.mode] += 1
        similarity_counts[snapshot.similarity_status] += 1
        confidence = float(snapshot.confidence or 0.0)
        confidences.append(confidence)
        if confidence < 0.5:
            confidence_buckets["low"] += 1
        elif confidence < 0.8:
            confidence_buckets["medium"] += 1
        else:
            confidence_buckets["high"] += 1
        if snapshot.self_consistency is not None:
            self_scores.append(float(snapshot.self_consistency))
        if snapshot.stability is not None:
            stabilities.append(float(snapshot.stability))
        if snapshot.differentiation is not None:
            differentiations.append(float(snapshot.differentiation))
        if snapshot.mentor_similarity is not None:
            mentor_similarities.append(float(snapshot.mentor_similarity))
        declared = snapshot.declared_style if isinstance(snapshot.declared_style, Mapping) else {}
        for label in declared.get("labels") or []:
            declared_counts[str(label)] += 1
        if metrics:
            bucket_counts[_behavior_bucket(metrics)] += 1
        if metrics.get("top_sector"):
            sector_counts[str(metrics["top_sector"])] += 1
        ratio = metrics.get("position_ratio")
        if ratio is not None:
            position_known += 1
            ratio_value = float(ratio)
            if ratio_value <= EMPTY_POSITION_RATIO:
                empty_positions += 1
            if ratio_value < LOW_POSITION_RATIO:
                low_positions += 1

    def _avg(values: Sequence[float]) -> float | None:
        return round(sum(values) / len(values), 4) if values else None

    distributions = {
        "evaluation_status": dict(status_counts),
        "mode": dict(mode_counts),
        "confidence": confidence_buckets,
        "similarity_status": dict(similarity_counts),
        "strategy_entropy": fp.entropy_from_counts(declared_counts),
        "style_entropy": fp.entropy_from_counts(bucket_counts),
        "declared_label_counts": dict(declared_counts),
        "behavior_bucket_counts": dict(bucket_counts),
        "sector_top_counts": dict(sector_counts.most_common(10)),
        "empty_position_ratio": (
            round(empty_positions / position_known, 4) if position_known else None
        ),
        "low_position_ratio": (
            round(low_positions / position_known, 4) if position_known else None
        ),
        "known_position_count": position_known,
        "avg_confidence": _avg(confidences),
        "avg_self_consistency": _avg(self_scores),
        "avg_stability": _avg(stabilities),
        "avg_differentiation": _avg(differentiations),
        "mentor_similarity_count": len(mentor_similarities),
    }
    items.sort(key=lambda item: item["agent_name"] or "")
    return {
        "trade_date": target_date,
        "total": len(items),
        "items": items,
        "distributions": distributions,
    }
