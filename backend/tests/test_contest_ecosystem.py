"""Phase 4 养蛊生态：域逻辑 / DB 评估 / API 权限测试。"""

from __future__ import annotations

import uuid
from datetime import date, datetime, time, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import text

from app.competition.application.contest_ecosystem import (
    EvaluateContestEcosystem,
    GetContestEcosystemHistory,
    GetContestEcosystemLatest,
)
from app.competition.domain.ecosystem import (
    POOL_INCUBATION,
    POOL_MAIN,
    TIER_CORE,
    TIER_INCUBATION,
    TIER_PROBATION,
    TIER_RELEGATED,
    TIER_STANDARD,
    EcosystemCandidate,
    assign_ecosystem,
    compute_metrics,
    default_ecosystem_config,
    normalize_ecosystem_config,
)
from app.competition.domain.models import Contest, ContestStatus, Duration
from app.competition.infrastructure.ecosystem_repository import SqlContestEcosystemRepository
from app.competition.infrastructure.sql_repository import SqlContestRepository
from app.shared.infra.db import session_scope
from app.shared.kernel.errors import InvalidArgument
from app.shared.kernel.time import CN_TZ
from tests.test_contest_entry_fee_pool import _drop, _seed_agent

TRADE_DAY = date(2026, 12, 30)


# ---------------------------------------------------------------------------
# 纯域逻辑
# ---------------------------------------------------------------------------


def test_normalize_ecosystem_config_defaults_and_validation():
    cfg = normalize_ecosystem_config(None)
    assert cfg == default_ecosystem_config()
    assert cfg["enabled"] is True
    assert cfg["evaluation_window_days"] == 20
    assert cfg["resource_multipliers"] == {
        TIER_CORE: 1.5,
        TIER_STANDARD: 1.0,
        TIER_PROBATION: 0.75,
        TIER_RELEGATED: 0.5,
        TIER_INCUBATION: 0.75,
    }
    merged = normalize_ecosystem_config({"resource_multipliers": {"core": 2.0}})
    assert merged["resource_multipliers"]["core"] == 2.0
    assert merged["resource_multipliers"]["standard"] == 1.0
    assert default_ecosystem_config()["resource_multipliers"]["core"] == 1.5

    with pytest.raises(InvalidArgument, match="未知"):
        normalize_ecosystem_config({"not_a_knob": 1})
    with pytest.raises(InvalidArgument):
        normalize_ecosystem_config({"exploration_quota_ratio": 1.5})
    with pytest.raises(InvalidArgument):
        normalize_ecosystem_config({"response_multipliers": {}})
    with pytest.raises(InvalidArgument):
        normalize_ecosystem_config({"resource_multipliers": {"core": -1}})
    with pytest.raises(InvalidArgument):
        normalize_ecosystem_config({"enabled": "yes"})


def test_compute_metrics_empty_and_drawdown():
    empty = compute_metrics([], trades_count=0)
    assert empty == {
        "return_pct": Decimal("0.000000"),
        "volatility": Decimal("0.000000"),
        "max_drawdown": Decimal("0.000000"),
        "risk_adjusted_score": Decimal("0.000000"),
    }
    d = [TRADE_DAY - timedelta(days=3 - i) for i in range(4)]
    flat = compute_metrics([(d[0], 100000.0), (d[3], 100000.0)], trades_count=0)
    assert flat["return_pct"] == 0
    assert flat["risk_adjusted_score"] == 0

    path = compute_metrics(
        [(d[0], 100.0), (d[1], 120.0), (d[2], 90.0), (d[3], 95.0)], trades_count=4
    )
    assert path["return_pct"] == Decimal("-0.050000")
    assert path["max_drawdown"] == Decimal("0.250000")
    assert path["volatility"] > 0
    assert path["risk_adjusted_score"] < 0

    single = compute_metrics(
        [(d[3], 100.0)], trades_count=1, fallback_return_pct=Decimal("0.05")
    )
    assert single["return_pct"] == Decimal("0.050000")
    assert single["max_drawdown"] == 0
    assert single["risk_adjusted_score"] > Decimal("0.05")


def _cand(name: str, *, score: float, joined_days_ago: int, trades: int = 10) -> EcosystemCandidate:
    # 用 constant-ish 序列构造指定收益；分高 = 收益高
    joined = datetime.combine(
        TRADE_DAY - timedelta(days=joined_days_ago), time(9, 0), tzinfo=CN_TZ
    )
    end = 100000.0 * (1.0 + score)
    series = [(TRADE_DAY - timedelta(days=5), 100000.0), (TRADE_DAY, end)]
    return EcosystemCandidate(
        agent_id=uuid.UUID(int=int(name.encode().hex(), 16)),
        account_id=uuid.uuid4(),
        joined_at=joined,
        equity_series=series,
        trades_count=trades,
    )


def test_assign_ecosystem_incubation_and_exploration_quota_unit():
    cfg = normalize_ecosystem_config(
        {
            "incubation_days": 30,
            "min_sample_trades": 3,
            "exploration_quota_ratio": 0.5,
            "promote_top_n": 1,
            "demote_bottom_n": 2,
        }
    )
    candidates = [
        _cand("a1", score=0.30, joined_days_ago=200),  # best → core
        _cand("a2", score=0.15, joined_days_ago=180),
        _cand("a3", score=0.02, joined_days_ago=90),
        _cand("a4", score=-0.05, joined_days_ago=40),  # newest main, protected
        _cand("a5", score=-0.20, joined_days_ago=20),  # incubation (20d < 30)
    ]
    rows = {str(r.agent_id): r for r in assign_ecosystem(candidates, cfg, trade_date=TRADE_DAY)}
    by_score = sorted(rows.values(), key=lambda r: r.rank)
    assert [r.rank for r in by_score] == [1, 2, 3, 4, 5]

    best = by_score[0]
    assert best.tier == TIER_CORE and best.pool == POOL_MAIN
    assert best.resource_multiplier == Decimal("1.5")
    assert best.exploration_quota is False

    new = by_score[-1]
    assert new.agent_id == candidates[-1].agent_id
    assert new.pool == POOL_INCUBATION and new.tier == TIER_INCUBATION
    assert new.exploration_quota is True
    assert new.resource_multiplier == Decimal("0.75")
    assert any("孵化" in x for x in new.reasons)

    second_worst = by_score[-2]
    assert second_worst.agent_id == candidates[3].agent_id
    # quota_slots=ceil(5*0.5)=3；孵化占 1，余 2 个保底给 main 中最新加入的
    assert second_worst.tier == TIER_PROBATION
    assert second_worst.exploration_quota is True
    assert second_worst.resource_multiplier == Decimal("0.75")

    # demote_bottom_n=2 的末尾两名（a4、a3）都在保底名单里 → 转 probation 而非 relegated
    assert by_score[2].tier == TIER_PROBATION
    assert by_score[2].resource_multiplier == Decimal("0.75")
    assert by_score[2].exploration_quota is True
    assert by_score[1].tier == TIER_STANDARD
    assert by_score[1].resource_multiplier == Decimal("1.0")


def test_assign_ecosystem_without_quota_demotes_bottom():
    cfg = normalize_ecosystem_config(
        {
            "min_sample_trades": 3,
            "exploration_quota_ratio": 0.0,
            "promote_top_n": 1,
            "demote_bottom_n": 1,
        }
    )
    candidates = [
        _cand("b1", score=0.20, joined_days_ago=60),
        _cand("b2", score=0.00, joined_days_ago=60),
        _cand("b3", score=-0.10, joined_days_ago=60),
    ]
    rows = sorted(
        assign_ecosystem(candidates, cfg, trade_date=TRADE_DAY), key=lambda r: r.rank
    )
    assert [r.tier for r in rows] == [TIER_CORE, TIER_STANDARD, TIER_RELEGATED]
    assert [r.resource_multiplier for r in rows] == [
        Decimal("1.5"),
        Decimal("1.0"),
        Decimal("0.5"),
    ]
    assert all(r.exploration_quota is False for r in rows)


# ---------------------------------------------------------------------------
# DB 评估服务
# ---------------------------------------------------------------------------

ENTRY_TAG = "p4-eco"


async def _create_contest(cfg: dict | None = None) -> int:
    eco = normalize_ecosystem_config(cfg)
    contest = Contest(
        id=None,
        name=f"{ENTRY_TAG}-{uuid.uuid4().hex[:8]}",
        start_date=TRADE_DAY - timedelta(days=120),
        end_date=TRADE_DAY + timedelta(days=60),
        duration=Duration.SEASON_90,
        status=ContestStatus.RUNNING,
        entry_fee=Decimal(0),
        initial_capital=Decimal("100000.00"),
        params={"ecosystem": eco},
    )
    async with session_scope() as session:
        created = await SqlContestRepository(session).create_contest(contest)
        assert created.id is not None
        return created.id


async def _seed_entry(
    contest_id: int, seeded, *, joined_days_ago: int, trade_date: date = TRADE_DAY
) -> uuid.UUID:
    account_id = uuid.uuid4()
    joined = datetime.combine(
        trade_date - timedelta(days=joined_days_ago), time(9, 0), tzinfo=CN_TZ
    )
    async with session_scope() as session:
        await session.execute(
            text(
                "INSERT INTO capital_account "
                "(id, principal_id, name, source, contest_id, owner_agent_id, "
                " initial_capital, cash) "
                "VALUES (:id, :pid, :name, 'contest', :cid, :aid, 100000.00, 100000.00)"
            ),
            {
                "id": account_id,
                "pid": seeded.agent_principal_id,
                "name": f"{contest_id}-{str(seeded.agent_id)[:8]}",
                "cid": contest_id,
                "aid": seeded.agent_id,
            },
        )
        await session.execute(
            text(
                "INSERT INTO contest_entry "
                "(contest_id, agent_id, status, account_id, joined_at) "
                "VALUES (:cid, :aid, 'active', :acc, :joined)"
            ),
            {
                "cid": contest_id,
                "aid": seeded.agent_id,
                "acc": account_id,
                "joined": joined,
            },
        )
    return account_id


async def _seed_equity(account_id: uuid.UUID, points: list[tuple[date, float]]) -> None:
    async with session_scope() as session:
        for day, equity in points:
            await session.execute(
                text(
                    "INSERT INTO account_equity_daily "
                    "(account_id, trade_date, equity_close, cash_close, net_flow) "
                    "VALUES (:acc, :day, :eq, :eq, 0)"
                ),
                {"acc": account_id, "day": day, "eq": equity},
            )


async def _seed_trades(account_id: uuid.UUID, trade_date: date, count: int) -> None:
    if count <= 0:
        return
    traded_at = datetime.combine(trade_date, time(10, 0), tzinfo=CN_TZ)
    async with session_scope() as session:
        for i in range(count):
            order_id = (
                await session.execute(
                    text(
                        "INSERT INTO oms_order "
                        "(account_id, code, side, price, qty, status) "
                        "VALUES (:acc, :code, 'buy', 10.00, 100, 'filled') RETURNING id"
                    ),
                    {"acc": account_id, "code": f"{600000 + i:06d}"},
                )
            ).scalar_one()
            await session.execute(
                text(
                    "INSERT INTO oms_trade "
                    "(order_id, account_id, code, side, price, qty, amount, fee, "
                    " commission, stamp_tax, transfer_fee, traded_at) "
                    "VALUES (:oid, :acc, :code, 'buy', 10.00, 100, 1000.00, 5.00, "
                    "        5.00, 0, 0, :ts)"
                ),
                {
                    "oid": order_id,
                    "acc": account_id,
                    "code": f"{600000 + i:06d}",
                    "ts": traded_at,
                },
            )


async def _cleanup(contest_id: int | None, seeds: list) -> None:
    async with session_scope() as session:
        if contest_id is not None:
            await session.execute(
                text("DELETE FROM contest_ecosystem_snapshot WHERE contest_id = :cid"),
                {"cid": contest_id},
            )
            await session.execute(
                text("DELETE FROM leaderboard_snapshot WHERE contest_id = :cid"),
                {"cid": contest_id},
            )
        for seeded in seeds:
            pids = [str(seeded.agent_principal_id), str(seeded.owner_principal_id)]
            account_ids = list(
                (
                    await session.execute(
                        text("SELECT id FROM capital_account WHERE principal_id = ANY(:pids)"),
                        {"pids": pids},
                    )
                )
                .scalars()
                .all()
            )
            if account_ids:
                await session.execute(
                    text("DELETE FROM oms_trade WHERE account_id = ANY(:ids)"),
                    {"ids": account_ids},
                )
        await session.commit()
    for i, seeded in enumerate(seeds):
        await _drop([contest_id] if (contest_id is not None and i == 0) else [], seeded)


@pytest.mark.asyncio
async def test_evaluate_db_flat_agent_idempotent_and_no_capital_mutation():
    seeds = []
    contest_id = None
    try:
        cfg = normalize_ecosystem_config(
            {
                "min_sample_trades": 0,
                "incubation_days": 30,
                "exploration_quota_ratio": 0.0,
                "promote_top_n": 1,
                "demote_bottom_n": 1,
                "evaluation_window_days": 20,
            }
        )
        contest_id = await _create_contest(cfg)
        winner, flat, loser = (
            await _seed_agent(pool_available=Decimal(0)),
            await _seed_agent(pool_available=Decimal(0)),
            await _seed_agent(pool_available=Decimal(0)),
        )
        seeds = [winner, flat, loser]
        winner_acc = await _seed_entry(contest_id, winner, joined_days_ago=60)
        flat_acc = await _seed_entry(contest_id, flat, joined_days_ago=60)
        loser_acc = await _seed_entry(contest_id, loser, joined_days_ago=60)
        days = [TRADE_DAY - timedelta(days=d) for d in (4, 3, 2, 1, 0)]
        await _seed_equity(
            winner_acc,
            [(d, eq) for d, eq in zip(days, [100000, 101000, 102000, 104000, 105000])],
        )
        await _seed_equity(flat_acc, [(d, 100000.0) for d in days])
        await _seed_equity(
            loser_acc,
            [(d, eq) for d, eq in zip(days, [100000, 99000, 98000, 97500, 97000])],
        )
        await _seed_trades(winner_acc, TRADE_DAY, 5)
        await _seed_trades(loser_acc, TRADE_DAY, 2)

        async def capital_snapshot() -> dict:
            async with session_scope() as session:
                rows = (
                    await session.execute(
                        text(
                            "SELECT id, initial_capital, cash, archived_at "
                            "FROM capital_account WHERE contest_id = :cid"
                        ),
                        {"cid": contest_id},
                    )
                ).mappings()
                return {str(r["id"]): (r["initial_capital"], r["cash"], r["archived_at"]) for r in rows}

        before = await capital_snapshot()
        async with session_scope() as session:
            repo = SqlContestRepository(session)
            eco_repo = SqlContestEcosystemRepository(session)
            result = await EvaluateContestEcosystem(repo, eco_repo).execute(
                contest_id,
                trade_date=TRADE_DAY,
                apply_resources=True,
            )
        assert result["persisted"] is True
        assert result["count"] == 3
        assert result["applied"] is False
        assert result["resource_plan"]
        assert all(plan["applied"] is False for plan in result["resource_plan"])
        items = {str(i["agent_id"]): i for i in result["items"]}
        assert items[str(winner.agent_id)]["rank"] == 1
        assert items[str(winner.agent_id)]["tier"] == TIER_CORE
        assert Decimal(str(items[str(winner.agent_id)]["resource_multiplier"])) == Decimal("1.5")
        assert items[str(winner.agent_id)]["trades_count"] == 5
        assert Decimal(items[str(winner.agent_id)]["risk_adjusted_score"]) > 0

        flat_item = items[str(flat.agent_id)]
        assert flat_item["rank"] == 2
        assert flat_item["tier"] == TIER_STANDARD
        assert flat_item["trades_count"] == 0
        assert Decimal(str(flat_item["return_pct"])) == Decimal("0.000000")
        assert Decimal(str(flat_item["max_drawdown"])) == Decimal("0.000000")
        assert Decimal(str(flat_item["volatility"])) == Decimal("0.000000")

        assert items[str(loser.agent_id)]["rank"] == 3
        assert items[str(loser.agent_id)]["tier"] == TIER_RELEGATED
        assert Decimal(str(items[str(loser.agent_id)]["resource_multiplier"])) == Decimal("0.5")
        assert Decimal(items[str(loser.agent_id)]["risk_adjusted_score"]) < 0
        # 无交易合法：不被报错、不被强制惩罚
        assert all("强制交易" not in r for r in flat_item["reasons"])

        assert await capital_snapshot() == before

        # 幂等重跑同 trade_date
        async with session_scope() as session:
            repo = SqlContestRepository(session)
            eco_repo = SqlContestEcosystemRepository(session)
            again = await EvaluateContestEcosystem(repo, eco_repo).execute(
                contest_id, trade_date=TRADE_DAY
            )
            assert again["count"] == 3
            rows = await eco_repo.list_snapshots(contest_id)
            assert len(rows) == 3
            latest = await GetContestEcosystemLatest(repo, eco_repo).execute(contest_id)
            assert latest["trade_date"] == TRADE_DAY.isoformat()
            assert latest["count"] == 3
            history = await GetContestEcosystemHistory(repo, eco_repo).execute(
                contest_id, agent_id=winner.agent_id
            )
            assert history["count"] == 1
            assert str(history["items"][0]["agent_id"]) == str(winner.agent_id)
        assert {str(i["agent_id"]): i["tier"] for i in again["items"]} == {
            k: v["tier"] for k, v in items.items()
        }

        # dry-run / persist=False 不写库
        next_day = TRADE_DAY + timedelta(days=1)
        async with session_scope() as session:
            repo = SqlContestRepository(session)
            eco_repo = SqlContestEcosystemRepository(session)
            dry = await EvaluateContestEcosystem(repo, eco_repo).execute(
                contest_id, trade_date=next_day, persist=False, commit=False
            )
            assert dry["persisted"] is False
            assert dry["count"] == 3
            await session.rollback()
        async with session_scope() as session:
            rows = await SqlContestEcosystemRepository(session).list_snapshots(contest_id)
            assert len(rows) == 3

        assert await capital_snapshot() == before
    finally:
        await _cleanup(contest_id, seeds)


@pytest.mark.asyncio
async def test_evaluate_db_incubation_and_exploration_protection():
    seeds = []
    contest_id = None
    try:
        cfg = normalize_ecosystem_config(
            {
                "min_sample_trades": 3,
                "incubation_days": 30,
                "exploration_quota_ratio": 0.5,
                "promote_top_n": 1,
                "demote_bottom_n": 2,
                "evaluation_window_days": 20,
            }
        )
        contest_id = await _create_contest(cfg)
        agents = []
        for _ in range(5):
            agents.append(await _seed_agent(pool_available=Decimal(0)))
        seeds = agents
        # joined ages: [200, 180, 90, 40, 5(new)]
        ages = [200, 180, 90, 40, 5]
        returns = [0.30, 0.15, 0.02, -0.05, -0.20]
        accounts = []
        for seeded, age, ret in zip(agents, ages, returns):
            acc = await _seed_entry(contest_id, seeded, joined_days_ago=age)
            accounts.append(acc)
            await _seed_equity(
                acc,
                [
                    (TRADE_DAY - timedelta(days=5), 100000.0),
                    (TRADE_DAY - timedelta(days=2), 100000.0 * (1 + ret * 0.9)),
                    (TRADE_DAY, 100000.0 * (1 + ret)),
                ],
            )
            await _seed_trades(acc, TRADE_DAY, 5)

        async with session_scope() as session:
            repo = SqlContestRepository(session)
            eco_repo = SqlContestEcosystemRepository(session)
            result = await EvaluateContestEcosystem(repo, eco_repo).execute(
                contest_id, trade_date=TRADE_DAY
            )
        items = {str(i["agent_id"]): i for i in result["items"]}

        top = items[str(agents[0].agent_id)]
        assert top["rank"] == 1 and top["tier"] == TIER_CORE
        assert top["pool"] == POOL_MAIN and Decimal(str(top["resource_multiplier"])) == Decimal("1.5")

        new = items[str(agents[4].agent_id)]
        assert new["pool"] == POOL_INCUBATION
        assert new["tier"] == TIER_INCUBATION
        assert new["exploration_quota"] is True
        assert Decimal(str(new["resource_multiplier"])) == Decimal("0.75")
        assert any("孵化" in r for r in new["reasons"])

        # 50% 探索配额 = ceil(5*0.5)=3，孵化占 1，余 2 个保底给 main 中最新加入的
        # ages 40 与 90（最差的两个 main 是 ages 40 与 40？ 排序：200(-),180(-)
        protected = items[str(agents[3].agent_id)]  # age 40, -0.05
        assert protected["tier"] == TIER_PROBATION
        assert protected["exploration_quota"] is True
        assert Decimal(str(protected["resource_multiplier"])) == Decimal("0.75")

        # 排名按分数：200(+.30):1, 180(+.15):2, 90(+.02):3, 40(-.05):4, 5(-.20):5
        # demote_bottom_n=2 针对非孵化/main 末尾两名（age 40 与 age 90），二者均在
        # 探索保底名单（最晚加入的 2 个 main）→ 转 probation，无 relegated。
        second_protected = items[str(agents[2].agent_id)]  # age 90, +0.02
        assert second_protected["tier"] == TIER_PROBATION
        assert second_protected["exploration_quota"] is True
        assert items[str(agents[1].agent_id)]["tier"] == TIER_STANDARD
        assert not any(i["tier"] == TIER_RELEGATED for i in items.values())
    finally:
        await _cleanup(contest_id, seeds)


# ---------------------------------------------------------------------------
# API 权限与路由
# ---------------------------------------------------------------------------


class _FakeAuth:
    def __init__(self, principal) -> None:
        self.principal = principal

    def __call__(self, repo):
        return self

    async def execute(self, token, *, policy=None, slide=None):
        return self.principal


def _admin_principal(*, permissions: tuple[str, ...] = ("*",)):
    from app.identity.domain.admin import AdminPrincipal, AdminRole, AdminStatus, AdminUser

    user = AdminUser(
        id="u-p4",
        username="p4-admin",
        display_name=None,
        role="super_admin",
        status=AdminStatus.ACTIVE,
        failed_attempts=0,
        locked_until=None,
        must_change_password=False,
        last_login_at=None,
        password_hash="x",
    )
    role = AdminRole("super_admin", None, ("*",)) if permissions == ("*",) else AdminRole(
        "contest_auditor", None, ("contest:contest:read",)
    )
    return AdminPrincipal(
        user=user,
        role=role,
        session_id="s-p4",
        permissions=permissions,
    )


def _admin_headers() -> dict[str, str]:
    from app.core.config import settings

    return {"cookie": f"{settings.admin_cookie_name}=tok", "x-admin-request": "1"}


@pytest.fixture()
def admin_auth(monkeypatch):
    from app.identity.api import admin_deps

    monkeypatch.setattr(admin_deps, "SqlAdminRepository", lambda session: object())
    monkeypatch.setattr(
        admin_deps, "AuthenticateAdminSession", _FakeAuth(_admin_principal())
    )


@pytest.mark.asyncio
async def test_ecosystem_api_requires_admin_and_roundtrips(api_client, admin_auth):
    contest_id = None
    seeds = []
    try:
        contest_id = await _create_contest({"min_sample_trades": 0, "exploration_quota_ratio": 0.0})
        a = await _seed_agent(pool_available=Decimal(0))
        seeds = [a]
        acc = await _seed_entry(contest_id, a, joined_days_ago=60)
        await _seed_equity(
            acc,
            [
                (TRADE_DAY - timedelta(days=1), 100000.0),
                (TRADE_DAY, 102000.0),
            ],
        )
        await _seed_trades(acc, TRADE_DAY, 3)

        body = {"trade_date": TRADE_DAY.isoformat()}
        # 未登录 → 401
        r = await api_client.post(
            f"/api/v1/contests/{contest_id}/ecosystem/evaluate", json=body
        )
        assert r.status_code in (401, 403), r.text

        # 管理员触发评估
        r = await api_client.post(
            f"/api/v1/contests/{contest_id}/ecosystem/evaluate",
            json=body,
            headers=_admin_headers(),
        )
        assert r.status_code == 200, r.text
        data = r.json()["data"]
        assert data["count"] == 1
        assert data["items"][0]["pool"] == POOL_MAIN

        # latest
        r = await api_client.get(
            f"/api/v1/contests/{contest_id}/ecosystem/latest",
            headers=_admin_headers(),
        )
        assert r.status_code == 200, r.text
        latest = r.json()["data"]
        assert latest["count"] == 1
        assert latest["trade_date"] == TRADE_DAY.isoformat()
        assert latest["items"][0]["tier"] == TIER_CORE

        # history by agent
        r = await api_client.get(
            f"/api/v1/contests/{contest_id}/ecosystem/history",
            params={"agent_id": str(a.agent_id)},
            headers=_admin_headers(),
        )
        assert r.status_code == 200, r.text
        assert r.json()["data"]["count"] == 1

        # 未知查询参数拒绝
        r = await api_client.get(
            f"/api/v1/contests/{contest_id}/ecosystem/latest",
            params={"bogus": "1"},
            headers=_admin_headers(),
        )
        assert r.status_code in (400, 422), r.text

        # 不存在的比赛 → 404
        r = await api_client.get(
            "/api/v1/contests/999999999/ecosystem/latest",
            headers=_admin_headers(),
        )
        assert r.status_code == 404, r.text
    finally:
        await _cleanup(contest_id, seeds)
