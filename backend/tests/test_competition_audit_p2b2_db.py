"""竞赛审计 P2 第二批 B2（item 109）真库回归：结算全量排名 / 排行榜批量查询。

覆盖两件事（Fake 证明不了，必须真库）：

- **P2-09 结算不再只取前 200 名**：250 人报名 → 结算写满 250 条 `agent_record`、
  201 名之后照常参与爆仓判定与战绩落库，奖金只按 `prize_split` 档位发放（不在档位内的
  名次不发钱，但战绩不丢）。旧路径 `SettleContest` 用 `limit=200` 拉榜，第 201 名之后
  既没战绩也不进爆仓判定；#312 之后改成读全量冻结快照，本用例把这条口径钉死成回归护栏。
  同时验证建赛/改赛对 `prize_split` 档位数超过排行榜可见上限（200）直接 422。
- **P2-10 排行榜 O(N) → O(1)**：一次榜单请求的 DB 查询次数与行情请求次数不随参赛人数
  增长——50 人榜与 200 人榜的 SELECT 次数相同、行情只请求一次（`snapshots_bulk` 把所有
  持仓代码合进单次 `market.quotes`）。旧路径逐报名各查一次 identity、各开一次交易会话
  + 一次行情，10s 轮询下放大成几百次网络请求。

临时库由 `ARENA_TEST_DATABASE_URL` 指定；每个用例自带 tag 造数、`finally` 清干净。
"""

from __future__ import annotations

import json
import uuid
from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy import event, text

from app.competition.application.contests import (
    MAX_LEADERBOARD_ROWS,
    CancelContest,
    CreateContest,
    GetLeaderboard,
    SettleContest,
    UpdateContest,
)
from app.competition.domain.models import Contest, ContestStatus, Duration, Eligibility
from app.competition.infrastructure.adapters import SqlAgentDirectory, TradingAccountAdapter
from app.competition.infrastructure.sql_repository import SqlContestRepository
from app.core.config import settings
from app.marketdata.domain.trading_days import previous_trading_day
from app.shared.infra.db import get_engine, session_scope
from app.shared.kernel.errors import Conflict, InvalidArgument
from app.shared.kernel.time import now_cn
from tests.calendar_fixtures import FakeCalendarPort

pytestmark = pytest.mark.asyncio(loop_scope="session")


def _final_day_calendar() -> FakeCalendarPort:
    """本文件的结算日都是 `now_cn().date() - 1`；假日历把那天视为交易日。

    末日缺失的语义（结算应按交易日历拒绝）由
    `tests/test_contest_final_day_guard_db.py` 专门覆盖。
    """
    return FakeCalendarPort([previous_trading_day(now_cn().date())])


# ---------------------------------------------------------------- 造数 / 清理


async def _seed_agents(tag: str, n: int) -> list[dict]:
    """批量造 n 个 agent（每个一条 agent principal），返回 [{agent_id, principal_id, idx}]。

    只造身份，不建本金池——结算的爆仓判定/战绩路径不需要池子；发奖那几档由
    `ensure_personal_account` 现场建个人账户即可。
    """
    async with session_scope() as session:
        await session.execute(
            text(
                "INSERT INTO principal (id, kind, display_name) "
                "SELECT gen_random_uuid(), 'agent', :tag || '.p.' || g "
                "FROM generate_series(1, :n) g"
            ),
            {"tag": tag, "n": n},
        )
        await session.execute(
            text(
                "INSERT INTO agent (id, principal_id, name, role, memory_namespace, status) "
                "SELECT gen_random_uuid(), p.id, :tag || '.a.' || split_part(p.display_name, '.p.', 2), "
                "       '稳健打板手', 'ns.' || p.display_name, 'active' "
                "FROM principal p WHERE p.display_name LIKE :like"
            ),
            {"tag": tag, "like": f"{tag}.p.%"},
        )
        await session.commit()
        rows = (
            await session.execute(
                text(
                    "SELECT a.id, a.principal_id, split_part(a.name, '.a.', 2)::int AS idx "
                    "FROM agent a JOIN principal p ON p.id = a.principal_id "
                    "WHERE a.name LIKE :like ORDER BY idx"
                ),
                {"like": f"{tag}.a.%"},
            )
        ).all()
    return [{"agent_id": r[0], "principal_id": r[1], "idx": r[2]} for r in rows]


async def _create_contest(tag: str, *, prize_pool: Decimal, prize_split=None, running=True) -> int:
    today = now_cn().date()
    contest = Contest(
        id=None,
        name=f"{tag} 结算/榜单用例赛",
        start_date=today - timedelta(days=10),
        end_date=today + (timedelta(days=20) if running else timedelta(days=-1)),
        duration=Duration.SPRINT_30,
        status=ContestStatus.RUNNING if running else ContestStatus.SETTLING,
        eligibility=Eligibility.OPEN,
        entry_fee=Decimal("0.00"),
        initial_capital=Decimal("100000.00"),
        prize_pool=prize_pool,
        prize_split=list(prize_split) if prize_split else [0.5, 0.3, 0.2],
    )
    async with session_scope() as session:
        created = await SqlContestRepository(session).create_contest(contest)
        await session.commit()
    assert created.id is not None
    return created.id


async def _end_contest(contest_id: int) -> None:
    async with session_scope() as session:
        await session.execute(
            text("UPDATE contest SET end_date = :end WHERE id = :cid"),
            {"end": previous_trading_day(now_cn().date()), "cid": contest_id},
        )
        await session.commit()


async def _insert_entries_accounts(
    contest_id: int, seeded: list[dict], *, with_accounts: bool
) -> dict[int, uuid.UUID]:
    """落报名行；with_accounts=True 时每人一个比赛账户（持仓代码唯一，逼出行情批量化）。

    返回 idx → account_id（无账户时值 None）。
    """
    accounts: dict[int, uuid.UUID] = {}
    async with session_scope() as session:
        for row in seeded:
            account_id = None
            if with_accounts:
                account_id = uuid.uuid4()
                code = f"{600000 + row['idx']:06d}"
                # creation_order 是 Identity 列，交给序列生成——手写会打乱序列、
                # 让后续 ensure_personal_account 建户撞键。
                await session.execute(
                    text(
                        "INSERT INTO capital_account "
                        "(id, principal_id, name, source, contest_id, owner_agent_id, "
                        " initial_capital, cash) "
                        "VALUES (:id, :pid, :name, 'contest', :cid, :aid, "
                        "        100000.00, 100000.00)"
                    ),
                    {
                        "id": account_id,
                        "pid": row["principal_id"],
                        "name": f"{contest_id}-{row['idx']}",
                        "cid": contest_id,
                        "aid": row["agent_id"],
                    },
                )
                await session.execute(
                    text(
                        "INSERT INTO oms_position "
                        "(account_id, code, qty_total, qty_available, cost_price, last_price) "
                        "VALUES (:acc, :code, 100, 100, 10.0000, 10.000)"
                    ),
                    {"acc": account_id, "code": code},
                )
                accounts[row["idx"]] = account_id
            else:
                accounts[row["idx"]] = None
            await session.execute(
                text(
                    "INSERT INTO contest_entry (contest_id, agent_id, status, account_id) "
                    "VALUES (:cid, :aid, 'active', :acc)"
                ),
                {"cid": contest_id, "aid": row["agent_id"], "acc": account_id},
            )
        await session.commit()
    return accounts


async def _write_snapshot(
    contest_id: int,
    agent_id: uuid.UUID,
    *,
    trade_date,
    rank: int,
    return_pct: str,
    equity: str,
    stale_codes: list[str] | None = None,
) -> None:
    """写一行名次快照；`stale_codes` 是当日按 `last_price` 降序估值的代码（审计 P2-15）。

    不传时交给列默认（空数组），保持既有调用点不变。
    """
    async with session_scope() as session:
        await session.execute(
            text(
                "INSERT INTO leaderboard_snapshot "
                "(contest_id, agent_id, trade_date, rank, return_pct, equity, stale_codes) "
                "VALUES (:cid, :aid, :day, :rank, :ret, :equity, CAST(:stale AS jsonb))"
            ),
            {
                "cid": contest_id,
                "aid": agent_id,
                "day": trade_date,
                "rank": rank,
                "ret": Decimal(return_pct),
                "equity": Decimal(equity),
                "stale": json.dumps(list(stale_codes or [])),
            },
        )
        await session.commit()


async def _records(contest_id: int) -> dict[uuid.UUID, tuple]:
    async with session_scope() as session:
        rows = (
            await session.execute(
                text(
                    "SELECT agent_id, return_pct, rank, win_rate, bust_rate "
                    "FROM agent_record WHERE contest_id = :cid"
                ),
                {"cid": contest_id},
            )
        ).all()
    return {r[0]: (Decimal(str(r[1])), r[2], Decimal(str(r[3])), Decimal(str(r[4]))) for r in rows}


async def _entry_status_map(contest_id: int) -> dict[uuid.UUID, str]:
    async with session_scope() as session:
        rows = (
            await session.execute(
                text("SELECT agent_id, status FROM contest_entry WHERE contest_id = :cid"),
                {"cid": contest_id},
            )
        ).all()
    return {r[0]: r[1] for r in rows}


async def _archive_contest_accounts(contest_id: int) -> None:
    """把本场所有比赛账户置成已归档（模拟「账户已归档但报名仍 ACTIVE」的两段收口异常）。"""
    async with session_scope() as session:
        await session.execute(
            text(
                "UPDATE capital_account SET archived_at = now(), cash = 0, initial_capital = 0 "
                "WHERE contest_id = :cid"
            ),
            {"cid": contest_id},
        )
        await session.commit()


async def _settled_at(contest_id: int):
    async with session_scope() as session:
        return (
            await session.execute(
                text("SELECT settled_at FROM contest WHERE id = :cid"), {"cid": contest_id}
            )
        ).scalar_one()


async def _prize_ledger(contest_id: int) -> list[tuple[uuid.UUID, Decimal]]:
    async with session_scope() as session:
        rows = (
            await session.execute(
                text(
                    "SELECT g.id, l.delta_cash FROM oms_ledger l "
                    "JOIN capital_account a ON a.id = l.account_id "
                    "JOIN agent g ON g.principal_id = a.principal_id "
                    "WHERE l.note = :note ORDER BY l.id"
                ),
                {"note": f"contest:{contest_id}:prize"},
            )
        ).all()
    return [(r[0], r[1]) for r in rows]


async def _cleanup(tag: str, contest_ids: list[int]) -> None:
    """按 contest_id 精确删、tag 兜底反查清库：战绩 → 快照 → 报名 → 事件 → 账户/流水/持仓 → agent → principal。

    删除口径（评审 P3-3）：所有 DELETE 都按 id 集合 `= ANY(:ids)` 精确指定，
    没有 LIKE 删除、更没有无 `WHERE` 的裸删；`LIKE` 只承担**查找兜底**——调用方
    没追踪到的赛事/principal（造数中途异常、误创建）先按前缀匹配查出 id，并入
    精确删除的 id 列表，优先信调用方给的 `contest_ids`。

    约束：`tag` **必须含随机段**（本仓惯例是固定前缀 + `uuid4().hex[:6]`）。兜底
    查找是前缀匹配 `LIKE tag%` / `LIKE tag.p.%`，纯固定前缀会同时命中其它用例
    的同族行——精确删除就会删到不该删的行。
    """
    async with session_scope() as session:
        # 兜底查找（口径见 docstring）：本 tag 命名、没被 id 追踪的赛事并入精确删除。
        named_ids = list(
            (
                await session.execute(
                    text("SELECT id FROM contest WHERE name LIKE :like"),
                    {"like": f"{tag}%"},
                )
            )
            .scalars()
            .all()
        )
        contest_ids = list(dict.fromkeys([*contest_ids, *(int(cid) for cid in named_ids)]))
        principal_ids = list(
            (
                await session.execute(
                    text("SELECT id FROM principal WHERE display_name LIKE :like"),
                    {"like": f"{tag}.p.%"},
                )
            )
            .scalars()
            .all()
        )
        account_ids: list[uuid.UUID] = []
        if principal_ids:
            account_ids = list(
                (
                    await session.execute(
                        text("SELECT id FROM capital_account WHERE principal_id = ANY(:pids)"),
                        {"pids": principal_ids},
                    )
                )
                .scalars()
                .all()
            )
        if contest_ids:
            event_ids = list(
                (
                    await session.execute(
                        text(
                            "SELECT id FROM event WHERE subject_type='contest' "
                            "AND subject_id = ANY(:ids)"
                        ),
                        {"ids": [str(c) for c in contest_ids]},
                    )
                )
                .scalars()
                .all()
            )
            if event_ids:
                await session.execute(
                    text("DELETE FROM wake_queue WHERE event_id = ANY(:ids)"), {"ids": event_ids}
                )
                await session.execute(
                    text("DELETE FROM event WHERE id = ANY(:ids)"), {"ids": event_ids}
                )
            await session.execute(
                text("DELETE FROM agent_record WHERE contest_id = ANY(:ids)"),
                {"ids": contest_ids},
            )
            await session.execute(
                text("DELETE FROM leaderboard_snapshot WHERE contest_id = ANY(:ids)"),
                {"ids": contest_ids},
            )
            await session.execute(
                text("DELETE FROM contest_entry WHERE contest_id = ANY(:ids)"),
                {"ids": contest_ids},
            )
            await session.execute(
                text("DELETE FROM contest WHERE id = ANY(:ids)"), {"ids": contest_ids}
            )
        if account_ids:
            # 账户级事件（结算收口/退款会发 `trading.capital_changed`）+ 本金池流水（release 归档
            # 把现金退回池子）：都要在删账户/principal 之前清掉，否则留孤儿事件与流水
            # （`test_labels_inventory` 等跨用例口径会被污染）。
            account_event_ids = list(
                (
                    await session.execute(
                        text(
                            "SELECT id FROM event WHERE subject_type='account' "
                            "AND subject_id = ANY(:ids)"
                        ),
                        {"ids": [str(aid) for aid in account_ids]},
                    )
                )
                .scalars()
                .all()
            )
            if account_event_ids:
                await session.execute(
                    text("DELETE FROM wake_queue WHERE event_id = ANY(:ids)"),
                    {"ids": account_event_ids},
                )
                await session.execute(
                    text("DELETE FROM event WHERE id = ANY(:ids)"), {"ids": account_event_ids}
                )
            for tbl in (
                "oms_ledger",
                "oms_position",
                "oms_roll",
                "account_equity_daily",
                "oms_order",
                "agent_account_binding",
            ):
                await session.execute(
                    text(f"DELETE FROM {tbl} WHERE account_id = ANY(:ids)"), {"ids": account_ids}
                )
            await session.execute(
                text("DELETE FROM capital_transfer WHERE account_id = ANY(:ids)"),
                {"ids": account_ids},
            )
            await session.execute(
                text("DELETE FROM capital_account WHERE id = ANY(:ids)"), {"ids": account_ids}
            )
        if principal_ids:
            await session.execute(
                text("DELETE FROM capital_transfer WHERE principal_id = ANY(:pids)"),
                {"pids": principal_ids},
            )
            agent_ids = list(
                (
                    await session.execute(
                        text("SELECT id FROM agent WHERE principal_id = ANY(:pids)"),
                        {"pids": principal_ids},
                    )
                )
                .scalars()
                .all()
            )
            if agent_ids:
                await session.execute(
                    text("DELETE FROM wake_policy WHERE agent_id = ANY(:ids)"), {"ids": agent_ids}
                )
                await session.execute(
                    text("DELETE FROM agent WHERE id = ANY(:ids)"), {"ids": agent_ids}
                )
            await session.execute(
                text("DELETE FROM principal WHERE id = ANY(:pids)"), {"pids": principal_ids}
            )
        await session.commit()


def _trading(market: object) -> TradingAccountAdapter:
    return TradingAccountAdapter(settings, market)  # type: ignore[arg-type]


class _CountingQuotes:
    """记录调用次数与每次请求的代码集合的最小行情源：返回请求里全部价格。"""

    def __init__(self, price: str = "11.00") -> None:
        self.calls: list[list[str]] = []
        self._price = Decimal(price)

    async def quotes(self, codes: list[str]):
        from datetime import datetime

        from app.marketdata.domain.models import Quote

        self.calls.append(list(codes))
        now = datetime.now()
        return {
            code: Quote(
                code=code,
                name=code,
                price=self._price,
                change_pct=Decimal(0),
                prev_close=self._price,
                limit_up=None,
                limit_down=None,
                volume=0,
                amount=Decimal(0),
                as_of=now,
                ingested_at=now,
            )
            for code in codes
        }


class _PoisonQuotes:
    """按批次内容选择性失败的行情源（PR #313 对抗评审 P1-1 的攻击形态）。

    请求里含 `poison` 就整批抛错（模拟上游按 50 只分批、任一批失败即整调用抛），
    否则正常返回实时价——用来验证批量快照的故障域仍收在单账户内、没扩成整榜降级。
    """

    def __init__(self, poison: str, price: str = "11.00") -> None:
        self.poison = poison
        self.calls: list[list[str]] = []
        self._price = Decimal(price)

    async def quotes(self, codes: list[str]):
        from datetime import datetime

        from app.marketdata.domain.models import Quote

        self.calls.append(list(codes))
        if self.poison in codes:
            raise RuntimeError(f"quote source failed on batch containing {self.poison}")
        now = datetime.now()
        return {
            code: Quote(
                code=code,
                name=code,
                price=self._price,
                change_pct=Decimal(0),
                prev_close=self._price,
                limit_up=None,
                limit_down=None,
                volume=0,
                amount=Decimal(0),
                as_of=now,
                ingested_at=now,
            )
            for code in codes
        }


# ---------------------------------------------------------------- P2-09


async def test_settlement_writes_records_for_all_beyond_200() -> None:
    """250 人报名 → 结算写满 250 条战绩，201 名之后不丢；奖金只落 prize_split 档位。"""
    tag = f"i109b2-{uuid.uuid4().hex[:8]}"
    contest_id = 0
    try:
        seeded = await _seed_agents(tag, 250)
        assert len(seeded) == 250
        contest_id = await _create_contest(tag, prize_pool=Decimal("6000.00"))
        await _insert_entries_accounts(contest_id, seeded, with_accounts=True)
        await _end_contest(contest_id)
        final_day = previous_trading_day(now_cn().date())
        # idx 越小 return_pct 越高 → 名次 = idx+1；idx≥210 压到爆仓线（-0.90）以下。
        for row in seeded:
            idx = row["idx"]  # 1..250
            if idx <= 210:
                ret = Decimal("0.30") - Decimal(idx - 1) * Decimal("0.001")
            else:
                ret = Decimal("-0.91") - Decimal(idx - 211) * Decimal("0.001")
            await _write_snapshot(
                contest_id,
                row["agent_id"],
                trade_date=final_day,
                rank=idx,
                return_pct=str(ret),
                equity=str((Decimal(100000) * (Decimal(1) + ret)).quantize(Decimal("0.01"))),
            )
        async with session_scope() as session:
            result = await SettleContest(
                SqlContestRepository(session), SqlAgentDirectory(), _trading(_CountingQuotes()),
                _final_day_calendar(),
            ).execute(contest_id=contest_id)
        assert result["already_settled"] is False

        records = await _records(contest_id)
        # 全量：250 条战绩，一条不少（旧路径这里只有 200 条）。
        assert len(records) == 250, f"期望 250 条战绩，实际 {len(records)}"
        by_rank = {rec[1]: (aid, rec) for aid, rec in records.items()}
        # 201 名及以后仍有名次与战绩行。
        for want_rank in (201, 250):
            assert want_rank in by_rank, f"名次 {want_rank} 的战绩被丢弃"
        # 201 名之后参与爆仓判定：idx 211..250（名次 211..250）return_pct ≤ -0.90 → bust_rate=1。
        statuses = await _entry_status_map(contest_id)
        bust_ranks = [r for r in range(211, 251)]
        for br in bust_ranks:
            aid = by_rank[br][0]
            assert statuses[aid] == "eliminated", f"名次 {br} 应被淘汰却仍 active"
            assert by_rank[br][1][3] == Decimal("1.0000"), f"名次 {br} bust_rate 应为 1"
        # 名次 4..250 不在 prize_split（三档）内：不发钱，但战绩照写（上面已验 250 条）。
        ledger = await _prize_ledger(contest_id)
        assert len(ledger) == 3, f"奖金档位数外的名次不应发钱，实际 {len(ledger)} 笔"
        assert sum((amt for _aid, amt in ledger), Decimal(0)) == Decimal("6000.00")
        paid_agents = {aid for aid, _ in ledger}
        top3 = {by_rank[1][0], by_rank[2][0], by_rank[3][0]}
        assert paid_agents == top3
    finally:
        await _cleanup(tag, [contest_id] if contest_id else [])


async def test_prize_split_longer_than_board_is_rejected() -> None:
    """prize_split 档位数超过接口可返回上限（200）→ 建赛/改赛 422；空列表 → 明确 422。

    口径：200 是排行榜接口 `limit` 的上限（默认 50、前端不传），不是「当前 UI 只看 200」。
    """
    tag = f"i109b2v-{uuid.uuid4().hex[:8]}"
    contest_id = 0
    today = now_cn().date()
    too_long = [round(1.0 / 250, 6)] * 250  # 250 档，合计≈1，但长度越界
    assert len(too_long) > MAX_LEADERBOARD_ROWS
    try:
        async with session_scope() as session:
            with pytest.raises(InvalidArgument) as exc:
                await CreateContest(SqlContestRepository(session)).execute(
                    name=f"{tag} 越界奖档赛",
                    start_date=today,
                    duration=Duration.SPRINT_30,
                    prize_split=too_long,
                )
            assert exc.value.code == "contest.prize_split_too_long"

        # 空列表是明确的非法输入（0 档），建赛/改赛都给 `contest.prize_split_empty`，
        # 不再「建赛静默换默认三档、改赛报比例错」两套口径（评审 P3-4）。
        async with session_scope() as session:
            with pytest.raises(InvalidArgument) as empty_create:
                await CreateContest(SqlContestRepository(session)).execute(
                    name=f"{tag} 空奖档赛",
                    start_date=today,
                    duration=Duration.SPRINT_30,
                    prize_split=[],
                )
            assert empty_create.value.code == "contest.prize_split_empty"

        # 合法建赛（默认三档，未开赛）后再改赛越界，也应 422。
        async with session_scope() as session:
            created = await CreateContest(SqlContestRepository(session)).execute(
                name=f"{tag} 改赛越界赛",
                start_date=today + timedelta(days=5),
                duration=Duration.SPRINT_30,
                prize_pool=Decimal("0.00"),
            )
        contest_id = created["id"]
        async with session_scope() as session:
            with pytest.raises(InvalidArgument) as exc2:
                await UpdateContest(SqlContestRepository(session)).execute(
                    contest_id=contest_id, prize_split=too_long
                )
            assert exc2.value.code == "contest.prize_split_too_long"
        async with session_scope() as session:
            with pytest.raises(InvalidArgument) as empty_update:
                await UpdateContest(SqlContestRepository(session)).execute(
                    contest_id=contest_id, prize_split=[]
                )
            assert empty_update.value.code == "contest.prize_split_empty"
    finally:
        await _cleanup(tag, [contest_id] if contest_id else [])


async def _create_legacy_contest(
    tag: str, tiers: int, *, prize_pool: Decimal = Decimal("0.00"), started: bool = False
) -> int:
    """直造一个「存量 >200 档」赛事（绕过建赛校验，模拟新约束上线前已存在）。

    started=False → 未开赛（APPLYING，赛期在未来，用于改赛校验矩阵）；
    started=True → 已开赛在跑（RUNNING，赛期在过去，可 `_end_contest` 推成可结算）。
    """
    today = now_cn().date()
    if started:
        start_date, end_date = today - timedelta(days=10), today + timedelta(days=20)
    else:
        start_date, end_date = today + timedelta(days=5), today + timedelta(days=35)
    legacy = Contest(
        id=None,
        name=f"{tag} 存量超档赛",
        start_date=start_date,
        end_date=end_date,
        duration=Duration.SPRINT_30,
        status=ContestStatus.RUNNING if started else ContestStatus.APPLYING,
        initial_capital=Decimal("100000.00"),
        prize_pool=prize_pool,
        prize_split=[round(1.0 / tiers, 6)] * tiers,
    )
    async with session_scope() as session:
        created = await SqlContestRepository(session).create_contest(legacy)
        await session.commit()
    assert created.id is not None
    return created.id


async def test_legacy_prize_split_is_editable_grandfathered() -> None:
    """存量 >200 档赛事不再被新校验锁死（PR #313 评审 P2-1 核心）。

    旧实现无条件校验存量值：改名被 422、缩短又撞开赛锁定，无出口。修后：不传 prize_split
    时任何编辑放行；维持/缩短奖档放行（grandfather）；只有再增长才 422。
    """
    tag = f"i109b2lg-{uuid.uuid4().hex[:8]}"
    contest_id = 0
    try:
        contest_id = await _create_legacy_contest(tag, 250)
        # 只改名：不校验存量奖档 → 成功（旧实现这里 422）。
        async with session_scope() as session:
            renamed = await UpdateContest(SqlContestRepository(session)).execute(
                contest_id=contest_id, name=f"{tag} 改名成功"
            )
        assert renamed["name"] == f"{tag} 改名成功"
        # 维持 250 档（不增长）：grandfather 放行。
        async with session_scope() as session:
            same = await UpdateContest(SqlContestRepository(session)).execute(
                contest_id=contest_id, prize_split=[round(1.0 / 250, 6)] * 250
            )
        assert len(same["prize_split"]) == 250
        # 再增长（260 档）：拦。
        async with session_scope() as session:
            with pytest.raises(InvalidArgument) as grow:
                await UpdateContest(SqlContestRepository(session)).execute(
                    contest_id=contest_id, prize_split=[round(1.0 / 260, 6)] * 260
                )
            assert grow.value.code == "contest.prize_split_too_long"
    finally:
        await _cleanup(tag, [contest_id] if contest_id else [])


async def test_legacy_250_tier_settlement_pays_all_and_flags_beyond_board() -> None:
    """存量 250 档赛事结算口径与校验一致：按实际档位给 250 名都发奖（含 201~250），
    同时记 `settlement.prize_tiers_beyond_board:250` gap 让「榜上取不到的名次也发了钱」可见。

    PR #313 评审 P2-1：不能一边对存量 grandfather 放行、一边对 201~250 发奖却零提示。
    """
    tag = f"i109b2ls-{uuid.uuid4().hex[:6]}"
    contest_id = 0
    try:
        contest_id = await _create_legacy_contest(
            tag, 250, prize_pool=Decimal("6000.00"), started=True
        )
        seeded = await _seed_agents(tag, 250)
        await _insert_entries_accounts(contest_id, seeded, with_accounts=True)
        # 已开赛存量超档赛事改名：不传 prize_split 就不校验存量值 → 成功（旧实现这里 422 死锁）。
        async with session_scope() as session:
            renamed = await UpdateContest(SqlContestRepository(session)).execute(
                contest_id=contest_id, name=f"{tag} 开赛后改名"
            )
        assert renamed["name"] == f"{tag} 开赛后改名"
        await _end_contest(contest_id)
        final_day = previous_trading_day(now_cn().date())
        for row in seeded:
            idx = row["idx"]  # 1..250
            ret = Decimal("0.30") - Decimal(idx - 1) * Decimal("0.001")  # 全部为正，不爆仓
            await _write_snapshot(
                contest_id,
                row["agent_id"],
                trade_date=final_day,
                rank=idx,
                return_pct=str(ret),
                equity=str((Decimal(100000) * (Decimal(1) + ret)).quantize(Decimal("0.01"))),
            )
        async with session_scope() as session:
            result = await SettleContest(
                SqlContestRepository(session), SqlAgentDirectory(), _trading(_CountingQuotes()),
                _final_day_calendar(),
            ).execute(contest_id=contest_id)
        assert "settlement.prize_tiers_beyond_board:250" in result["gaps"]
        assert len(await _records(contest_id)) == 250
        ledger = await _prize_ledger(contest_id)
        assert len(ledger) == 250, "250 档奖档应对 250 名都发奖（含 201~250）"
        assert sum((amt for _aid, amt in ledger), Decimal(0)) == Decimal("6000.00")
    finally:
        await _cleanup(tag, [contest_id] if contest_id else [])


# ---------------------------------------------------------------- P2-10


async def _count_selects(fn) -> tuple[int, int]:
    """跑一次 fn()，返回（本次会话内读查询语句数, market.quotes 调用数）。

    用 SQLAlchemy engine 的 before_cursor_execute 计数。**CTE（`WITH`）与前导 `/ * * /`
    注释也算读查询**（PR #313 评审 P3-1：旧实现只看 `select` 开头，改成 CTE 或带注释的
    读语句会从护栏下漏过去）；与行情源调用计数一起断言「O(1)」——榜越大，若仍是 N+1
    则计数会随人数增长。
    """
    engine = get_engine().sync_engine
    counter = {"reads": 0}

    def _listen(conn, cursor, statement, *args, **kwargs):
        sql = statement.lstrip()
        while sql.startswith("/*"):
            end = sql.find("*/")
            if end < 0:
                break
            sql = sql[end + 2 :].lstrip()
        low = sql.lower()
        if low.startswith(("select", "with")):
            counter["reads"] += 1

    event.listen(engine, "before_cursor_execute", _listen)
    try:
        quotes = await fn()
    finally:
        event.remove(engine, "before_cursor_execute", _listen)
    return counter["reads"], quotes


async def test_leaderboard_query_count_is_constant() -> None:
    """50 人榜与 200 人榜的 DB 查询次数一致、行情各只请求一次（O(N)→O(1)）。"""
    sizes = {}
    # 先登记 tag、拿到 contest_id 后回填：任一步失败都能在 finally 里按 tag 清干净，
    # 不留脏赛/脏 agent（曾因 tags.append 在造数之后漏清过 200+ 人的残留赛）。
    tags: list[list] = []
    try:
        for n in (50, 200):
            tag = f"i109b2n{n}-{uuid.uuid4().hex[:6]}"
            tags.append([tag, 0])
            seeded = await _seed_agents(tag, n)
            contest_id = await _create_contest(tag, prize_pool=Decimal("0.00"), running=True)
            tags[-1][1] = contest_id
            await _insert_entries_accounts(contest_id, seeded, with_accounts=True)
            market = _CountingQuotes()
            trading = _trading(market)

            async def _run(contest_id=contest_id, trading=trading, n=n, market=market):
                async with session_scope() as session:
                    await GetLeaderboard(
                        SqlContestRepository(session), SqlAgentDirectory(), trading
                    ).execute(contest_id=contest_id, limit=n)
                return len(market.calls)

            selects, quote_calls = await _count_selects(_run)
            sizes[n] = (selects, quote_calls)
            # 每人持有一只唯一代码：批量实现应把所有代码合进一次行情请求。
            assert quote_calls == 1, f"{n} 人榜行情请求 {quote_calls} 次（应恰为 1）"
            assert sorted(market.calls[0]) == sorted(
                f"{600000 + r['idx']:06d}" for r in seeded
            ), "单次行情应覆盖全部持仓代码"
        # O(1)：查询次数不随人数增长（50 与 200 相同）。
        assert sizes[50][0] == sizes[200][0], (
            f"查询次数随人数变化：50→{sizes[50][0]} 200→{sizes[200][0]}（疑似 N+1）"
        )
        assert sizes[50][0] <= 12, f"单次榜单查询次数异常：{sizes[50][0]}"
    finally:
        for tag, cid in tags:
            await _cleanup(tag, [cid] if cid else [])


# ------------------------------------------------ P1-1：行情故障域按账户隔离


async def test_snapshots_bulk_isolates_quote_failure_per_account() -> None:
    """PR #313 对抗 P1-1：一个账户的毒码只降级持有它的账户，其余账户保留真实报价。

    旧批量实现整批抛错会把所有有持仓的账户一起降到 `last_price`；这里用「批次含毒码就
    整批抛错」的假源复现攻击，断言只有毒户降级、正常户拿实时价。
    """
    tag = f"i109b2iso-{uuid.uuid4().hex[:6]}"
    contest_id = 0
    try:
        seeded = await _seed_agents(tag, 3)
        contest_id = await _create_contest(tag, prize_pool=Decimal("0.00"))
        accounts = await _insert_entries_accounts(contest_id, seeded, with_accounts=True)
        # idx 1→600001、2→600002(毒)、3→600003；持仓 last_price=10.00（seeder 固定）。
        poison = f"{600000 + 2:06d}"
        market = _PoisonQuotes(poison, price="11.00")
        snaps = await TradingAccountAdapter(settings, market).snapshots_bulk(
            [accounts[1], accounts[2], accounts[3]]
        )
        for idx in (1, 3):
            snap = snaps[accounts[idx]]
            assert snap is not None
            assert "quote.unavailable" not in snap.gaps, f"idx{idx} 正常户不应被降级"
            assert snap.positions_detail[0].last_price == Decimal("11.00")
        poisoned = snaps[accounts[2]]
        assert poisoned is not None
        assert "quote.unavailable" in poisoned.gaps
        assert poisoned.positions_detail[0].last_price == Decimal("10.00")  # 降级到 last_price
        # 整批先失败一次、再逐账户重试；毒户那次同样失败。
        assert [poison] in market.calls
    finally:
        await _cleanup(tag, [contest_id] if contest_id else [])


async def test_leaderboard_quote_failure_stays_per_account() -> None:
    """PR #313 对抗 P1-1 护栏（故障域形态）：混合账户 + 毒码 → 只有毒户 stale，
    其他账户名次/净值不受影响。旧实现会让整榜降级，此断言即红。"""
    tag = f"i109b2blast-{uuid.uuid4().hex[:6]}"
    contest_id = 0
    try:
        seeded = await _seed_agents(tag, 3)
        contest_id = await _create_contest(tag, prize_pool=Decimal("0.00"), running=True)
        await _insert_entries_accounts(contest_id, seeded, with_accounts=True)
        poison = f"{600000 + 2:06d}"
        market = _PoisonQuotes(poison, price="11.00")
        async with session_scope() as session:
            result = await GetLeaderboard(
                SqlContestRepository(session), SqlAgentDirectory(), _trading(market)
            ).execute(contest_id=contest_id, limit=200)
        rows = result.fact["items"]
        by_name = {row["agent_name"]: row for row in rows}
        # 现价 11 → 市值 1100、净值 101100；毒户降级 last_price 10 → 净值 101000。
        for idx in (1, 3):
            row = by_name[f"{tag}.a.{idx}"]
            assert Decimal(row["equity"]) == Decimal("101100.00"), f"idx{idx} 净值被毒户牵连"
        poisoned_row = by_name[f"{tag}.a.2"]
        assert Decimal(poisoned_row["equity"]) == Decimal("101000.00")
        # 故障域恰好一个账户：整榜只出现一次 quote.unavailable。
        assert result.fact["gaps"].count("quote.unavailable") == 1
        # 正常户收益更高、毒品户更低（名次随之变化，但不互相牵连）。
        assert Decimal(by_name[f"{tag}.a.1"]["return_pct"]) > Decimal(
            poisoned_row["return_pct"]
        )
    finally:
        await _cleanup(tag, [contest_id] if contest_id else [])


# ------------------------------------------------ P3-ii：结算两条零覆盖分支


async def test_settlement_refuses_when_active_entry_has_no_snapshot() -> None:
    """在册报名没有任何合格冻结快照 → 409 `settlement.snapshot_missing`，不写 settled_at。

    评审 P3-ii：这条拒结算分支此前全仓零用例（缺数据不当 0、不回落实时行情是铁律）。
    """
    tag = f"i109b2sm-{uuid.uuid4().hex[:6]}"
    contest_id = 0
    try:
        seeded = await _seed_agents(tag, 1)
        contest_id = await _create_contest(tag, prize_pool=Decimal("1000.00"))
        await _insert_entries_accounts(contest_id, seeded, with_accounts=True)
        await _end_contest(contest_id)
        # 不写任何 leaderboard_snapshot：在册 active 报名没有赛末冻结快照。
        async with session_scope() as session:
            with pytest.raises(Conflict) as exc:
                await SettleContest(
                    SqlContestRepository(session),
                    SqlAgentDirectory(),
                    _trading(_CountingQuotes()),
                    _final_day_calendar(),
                ).execute(contest_id=contest_id)
        assert exc.value.code == "settlement.snapshot_missing"
        # 拒绝发生在 settled_at 写入之前——不可逆锚点不能被一次失败结算污染。
        assert await _settled_at(contest_id) is None
    finally:
        await _cleanup(tag, [contest_id] if contest_id else [])


async def test_settlement_only_archived_entries_falls_back_and_flags() -> None:
    """全员「账户已归档但报名仍 ACTIVE」：退回用归档者快照定冻结日、记 only_archived 缺口，
    能完成重放收口（不发奖、不写战绩），而非卡在 snapshot_missing。评审 P3-ii。
    """
    tag = f"i109b2oa-{uuid.uuid4().hex[:6]}"
    contest_id = 0
    try:
        seeded = await _seed_agents(tag, 2)
        contest_id = await _create_contest(tag, prize_pool=Decimal("1000.00"))
        await _insert_entries_accounts(contest_id, seeded, with_accounts=True)
        await _end_contest(contest_id)
        final_day = previous_trading_day(now_cn().date())
        for row in seeded:
            await _write_snapshot(
                contest_id,
                row["agent_id"],
                trade_date=final_day,
                rank=row["idx"],
                return_pct="0.1000",
                equity="110000.00",
            )
        # 账户全部归档（清零）——上次结算在收口提交后、末次 commit 前崩溃留下的形态。
        await _archive_contest_accounts(contest_id)
        async with session_scope() as session:
            result = await SettleContest(
                SqlContestRepository(session),
                SqlAgentDirectory(),
                _trading(_CountingQuotes()),
                _final_day_calendar(),
            ).execute(contest_id=contest_id)
        assert "settlement.only_archived_entries" in result["gaps"]
        # 归档异常者不发奖、不写战绩，但重放能收口：settled_at 落定，无奖金流水、无战绩行。
        assert await _settled_at(contest_id) is not None
        assert await _records(contest_id) == {}
        assert await _prize_ledger(contest_id) == []
    finally:
        await _cleanup(tag, [contest_id] if contest_id else [])


# ------------------------------------------------ P3-i / P3-iv：补偿补发与反向闸门


async def _cancel_event_count(contest_id: int) -> int:
    async with session_scope() as session:
        return int(
            (
                await session.execute(
                    text(
                        "SELECT count(*) FROM event WHERE type='contest.cancelled' "
                        "AND subject_type='contest' AND subject_id = :cid"
                    ),
                    {"cid": str(contest_id)},
                )
            ).scalar_one()
        )


async def test_cancelled_contest_reconcile_backfills_cancel_event() -> None:
    """已提交取消态但漏发事件时，重入补偿段补发 `contest.cancelled`（评审 P3-i）。

    模拟「第二段 commit（终态+清池）已过、emit 前崩溃」：直接把赛事置 cancelled，
    再调 CancelContest → 走 `_reconcile_cancelled`，必须补上这条事件。dedupe_key
    与首次取消相同，重复补发被幂等拦掉（本用例断言恰好落一条）。
    """
    tag = f"i109b2ci-{uuid.uuid4().hex[:6]}"
    contest_id = 0
    try:
        seeded = await _seed_agents(tag, 1)
        contest_id = await _create_contest(tag, prize_pool=Decimal("0.00"))
        await _insert_entries_accounts(contest_id, seeded, with_accounts=True)
        async with session_scope() as session:
            await session.execute(
                text("UPDATE contest SET status='cancelled', prize_pool=0 WHERE id=:cid"),
                {"cid": contest_id},
            )
            await session.commit()
        assert await _cancel_event_count(contest_id) == 0  # 尚未有取消事件（崩溃点）
        async with session_scope() as session:
            result = await CancelContest(
                SqlContestRepository(session), _trading(_CountingQuotes())
            ).execute(contest_id=contest_id, reason="补发核对")
        assert result["already_cancelled"] is True
        # 补发一条（且仅一条，幂等）——通知/审计缺口被补上。
        assert await _cancel_event_count(contest_id) == 1
    finally:
        await _cleanup(tag, [contest_id] if contest_id else [])


async def test_settlement_flags_underfunded_prize_pool_without_blocking() -> None:
    """实收报名费 > 奖金池（奖池累加中断、钱滞留）：记 `prize_pool_underfunded` 缺口，
    但**不拒结算**（反向不会多发钱），仍写战绩与 settled_at。评审 P3-iv。
    """
    tag = f"i109b2uf-{uuid.uuid4().hex[:6]}"
    contest_id = 0
    try:
        seeded = await _seed_agents(tag, 1)
        contest_id = await _create_contest(tag, prize_pool=Decimal("0.00"))
        await _insert_entries_accounts(contest_id, seeded, with_accounts=True)
        await _end_contest(contest_id)
        final_day = previous_trading_day(now_cn().date())
        await _write_snapshot(
            contest_id,
            seeded[0]["agent_id"],
            trade_date=final_day,
            rank=1,
            return_pct="0.1000",
            equity="110000.00",
        )
        # 造「已扣报名费、但没进奖池」的形态：capital_transfer 记一笔 fee 流水，
        # 赛事 prize_pool 仍为 0 → net_fees(>0) > prize_pool → 触发反向缺口。
        async with session_scope() as session:
            await session.execute(
                text(
                    "INSERT INTO capital_transfer "
                    "(principal_id, kind, amount, pool_balance_after, dedupe_key, note) "
                    "VALUES (:pid, 'fee', 5000.00, 0.00, :dk, :note)"
                ),
                {
                    "pid": seeded[0]["principal_id"],
                    "dk": f"contest:{contest_id}:entry:{seeded[0]['agent_id']}:charge:1",
                    "note": f"contest:{contest_id}:entry",
                },
            )
            await session.commit()
        async with session_scope() as session:
            result = await SettleContest(
                SqlContestRepository(session),
                SqlAgentDirectory(),
                _trading(_CountingQuotes()),
                _final_day_calendar(),
            ).execute(contest_id=contest_id)
        assert "settlement.prize_pool_underfunded" in result["gaps"]
        # 未被拒：settled_at 落定，唯一在册选手仍拿到战绩（反向缺口只是账实提示，不阻断结算）。
        assert await _settled_at(contest_id) is not None
        assert len(await _records(contest_id)) == 1
    finally:
        await _cleanup(tag, [contest_id] if contest_id else [])


