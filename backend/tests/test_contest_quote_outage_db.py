"""PR #314 P2 回归：行情源整体故障**不是**停牌/退市，不许写进 stale_codes（真库）。

correctness 评审 P2：#314 首版在 `quote.unavailable`（行情端口整体抛错）时，把整户每一只
票都当成「无行情」写进 `stale_codes` 并落库。新列只存代码数组、不含原因，事后与单只票
停牌/退市**完全无法区分**——与 docs/contest-config.md「人工确认流程」第 1 步（先看是哪种）
直接相反。

定案修法（不新增迁移列）：`quote.unavailable` 是**源故障**，用顶层 gap 表达；
`{code}:quote.missing` + `stale_codes` 只表示**单只票没有行情行**（停牌/退市/源里没有），
两者互斥。故障域按账户隔离的语义（#313 P1-1）保持不变。

为什么真库：要验证「收盘落进 `leaderboard_snapshot.stale_codes` 的是什么」以及
「重放结算回执怎么区分」——假 repo 只能证明字段赋值，证不出持久化列被污染没有。

造数沿用 `tests/test_competition_audit_p2b2_db.py` 的 harness。
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy import text

from app.competition.application.contest_autonomy import ContestSessionClose
from app.competition.application.contests import (
    GetLeaderboard,
    ScanContestBusts,
    SettleContest,
)
from app.competition.infrastructure.adapters import SqlAgentDirectory
from app.competition.infrastructure.sql_repository import SqlContestRepository
from app.marketdata.domain.models import Quote
from app.marketdata.domain.trading_days import previous_trading_day
from app.shared.infra.db import session_scope
from app.shared.kernel.time import now_cn
from app.trading.infrastructure.market_adapter import MarketDataMarketAdapter
from app.trading.infrastructure.quote_identity import (
    QuoteIdentityGuard,
    QuoteIdentityPolicy,
)
from tests.calendar_fixtures import FakeCalendarPort, close_round_gate
from tests.test_competition_audit_p2b2_db import (
    _cleanup,
    _create_contest,
    _end_contest,
    _insert_entries_accounts,
    _seed_agents,
    _trading,
    _write_snapshot,
)
from tests.test_contest_stale_valuation_db import _SparseQuotes
from tests.test_trading_market_adapter import _FakeAnchor

pytestmark = pytest.mark.asyncio(loop_scope="session")


def _code(idx: int) -> str:
    return f"{600000 + idx:06d}"


async def _snapshot_stale_codes(contest_id: int) -> list[tuple[uuid.UUID, list[str]]]:
    async with session_scope() as session:
        rows = (
            await session.execute(
                text(
                    "SELECT agent_id, stale_codes FROM leaderboard_snapshot "
                    "WHERE contest_id = :cid"
                ),
                {"cid": contest_id},
            )
        ).all()
    return [(row[0], list(row[1] or [])) for row in rows]


# ---------------------------------------------------------------- P2：两类缺口互斥


async def test_snapshot_outage_does_not_mark_every_position_as_suspended() -> None:
    """逐账户 `snapshot()`：行情整体抛错时只记 `quote.unavailable`，不写 stale_codes。

    红点：首版在 except 后仍对每只票走 `quote is None` 分支，
    既追加 `{code}:quote.missing`、又把代码写进 `stale_codes`，
    让一次源故障看起来像「这个账户全部持仓都停牌了」。
    """
    tag = f"i314p2outage-{uuid.uuid4().hex[:6]}"
    contest_id = 0
    try:
        seeded = await _seed_agents(tag, 2)
        contest_id = await _create_contest(tag, prize_pool=Decimal("0.00"))
        accounts = await _insert_entries_accounts(contest_id, seeded, with_accounts=True)

        class _AlwaysFail:
            async def quotes(self, codes: list[str]):
                raise RuntimeError("market source down")

        snap = await _trading(_AlwaysFail()).snapshot(accounts[1])
        assert snap is not None
        assert "quote.unavailable" in snap.gaps
        assert snap.stale_codes == (), "整体故障不应把每只票标成停牌/退市形态"
        assert snap.stale is False
        assert all(item.stale is False for item in snap.positions_detail)
        assert not any(":quote.missing" in gap for gap in snap.gaps), (
            "整体故障不该同时冒出单票缺行 gap（人工确认流程第 1 步要靠它区分）"
        )
        # 估值口径不变：仍按 last_price 计。
        assert snap.equity == Decimal("101000.00")
    finally:
        await _cleanup(tag, [contest_id] if contest_id else [])


async def test_bulk_outage_does_not_mark_accounts_as_suspended() -> None:
    """批量 `snapshots_bulk()`：整批失败 → 逐账户重试也失败时，同样不写 stale_codes。

    与逐账户路径同口径（#314 首版的一致性护栏要继续成立）；#313 的「毒码只降级毒户」
    故障域语义不动——这里用的是**所有账户都失败**的真整体故障。
    """
    tag = f"i314p2bulk-{uuid.uuid4().hex[:6]}"
    contest_id = 0
    try:
        seeded = await _seed_agents(tag, 2)
        contest_id = await _create_contest(tag, prize_pool=Decimal("0.00"))
        accounts = await _insert_entries_accounts(contest_id, seeded, with_accounts=True)

        class _AlwaysFail:
            def __init__(self) -> None:
                self.calls: list[list[str]] = []

            async def quotes(self, codes: list[str]):
                self.calls.append(list(codes))
                raise RuntimeError("market source down")

        market = _AlwaysFail()
        snaps = await _trading(market).snapshots_bulk([accounts[1], accounts[2]])
        for account_id in (accounts[1], accounts[2]):
            snap = snaps[account_id]
            assert snap is not None
            assert "quote.unavailable" in snap.gaps
            assert snap.stale_codes == (), f"账户 {account_id} 的整体故障被误标成停牌"
            assert snap.stale is False
            assert not any(":quote.missing" in gap for gap in snap.gaps)
        # 整批 1 次 + 每账户各 1 次重试（#313 故障域收窄结构未变）。
        assert len(market.calls) == 3
    finally:
        await _cleanup(tag, [contest_id] if contest_id else [])


async def test_partial_missing_still_marks_stale_after_outage_fix() -> None:
    """反向护栏：**部分缺失**（有别的代码拿得到价）仍照常标 stale_codes。

    不能为了修 P2 把 P2-15 一起砍掉。单持仓账户的唯一代码缺失在 P2-1 定案里归为
    「整批不可用」，由 `test_single_holding_whole_empty_is_outage_tradeoff` 钉反向缺口。
    """
    from tests.test_contest_stale_valuation_db import _add_position

    tag = f"i314p2partial-{uuid.uuid4().hex[:6]}"
    contest_id = 0
    try:
        seeded = await _seed_agents(tag, 1)
        contest_id = await _create_contest(tag, prize_pool=Decimal("0.00"))
        accounts = await _insert_entries_accounts(contest_id, seeded, with_accounts=True)
        await _add_position(accounts[1], _code(9))
        code = _code(1)
        snap = await _trading(_SparseQuotes({code})).snapshot(accounts[1])
        assert snap is not None
        assert snap.stale_codes == (code,)
        assert f"{code}:quote.missing" in snap.gaps
        assert "quote.unavailable" not in snap.gaps
        detail = {item.code: item for item in snap.positions_detail}
        assert detail[code].stale is True
        assert detail[_code(9)].stale is False
    finally:
        await _cleanup(tag, [contest_id] if contest_id else [])


async def test_close_job_does_not_persist_outage_as_suspension() -> None:
    """收盘作业：整体故障落库的 `stale_codes` 必须是 `[]`，gaps 只有 quote.unavailable。

    这是 P2 的核心危害——列一旦污染，结算与冻结榜事后就把它读成「那天全员停牌」。
    """
    tag = f"i314p2close-{uuid.uuid4().hex[:6]}"
    contest_id = 0
    try:
        seeded = await _seed_agents(tag, 2)
        contest_id = await _create_contest(tag, prize_pool=Decimal("0.00"), running=True)
        await _insert_entries_accounts(contest_id, seeded, with_accounts=True)

        class _AlwaysFail:
            async def quotes(self, codes: list[str]):
                raise RuntimeError("market source down")

        async with session_scope() as session:
            summary = await ContestSessionClose(
                SqlContestRepository(session),
                SqlAgentDirectory(),
                _trading(_AlwaysFail()),
            ).execute(**close_round_gate())
        assert "quote.unavailable" in summary["gaps"]
        assert not any(":quote.missing" in gap for gap in summary["gaps"])
        stored = dict(await _snapshot_stale_codes(contest_id))
        for row in seeded:
            assert stored.get(row["agent_id"]) == [], (
                "行情源整体故障被永久写成停牌/退市标记"
            )
    finally:
        await _cleanup(tag, [contest_id] if contest_id else [])


async def test_leaderboard_and_settlement_replay_distinguish_outage_from_suspension() -> None:
    """榜单与结算重放：整体故障只出 quote.unavailable，单票停牌仍出 {code}:quote.missing。

    两种形态在**同一张榜单/同一份结算回执**里共存时必须可区分，这正是人工确认流程
    第 1 步的依据。冻结榜读的是持久列，所以先把整批失败的账户写成空 `stale_codes`。
    """
    tag = f"i314p2replay-{uuid.uuid4().hex[:6]}"
    contest_id = 0
    try:
        seeded = await _seed_agents(tag, 2)
        contest_id = await _create_contest(tag, prize_pool=Decimal("6000.00"), running=True)
        await _insert_entries_accounts(contest_id, seeded, with_accounts=True)
        await _end_contest(contest_id)
        final_day = previous_trading_day(now_cn().date())
        suspended = _code(2)
        # idx1 整体故障（stale_codes 空）、idx2 单票停牌（stale_codes 有代码）。
        await _write_snapshot(
            contest_id,
            seeded[0]["agent_id"],
            trade_date=final_day,
            rank=1,
            return_pct="0.011000",
            equity="101100.00",
            stale_codes=[],
        )
        await _write_snapshot(
            contest_id,
            seeded[1]["agent_id"],
            trade_date=final_day,
            rank=2,
            return_pct="0.010000",
            equity="101000.00",
            stale_codes=[suspended],
        )
        async with session_scope() as session:
            receipt = await SettleContest(
                SqlContestRepository(session),
                SqlAgentDirectory(),
                _trading(_SparseQuotes(set())),
                FakeCalendarPort([final_day]),
            ).execute(contest_id=contest_id)
        assert f"{suspended}:quote.missing" in receipt["gaps"]
        assert "quote.unavailable" not in receipt["gaps"], (
            "结算只能从快照列还原降级代码；源故障没有随行标记，不该凭空出现"
        )
        paid_by_agent = {item["agent_id"]: item for item in receipt["paid"]}
        assert paid_by_agent[seeded[0]["agent_id"]]["stale_codes"] == []
        assert paid_by_agent[seeded[1]["agent_id"]]["stale_codes"] == [suspended]

        async with session_scope() as session:
            frozen = await GetLeaderboard(
                SqlContestRepository(session),
                SqlAgentDirectory(),
                _trading(_SparseQuotes(set())),
            ).execute(contest_id=contest_id, limit=200)
        assert f"{suspended}:quote.missing" in frozen.fact["gaps"]
        rows = {row["agent_id"]: row for row in frozen.fact["items"]}
        assert rows[seeded[0]["agent_id"]]["stale"] is False
        assert rows[seeded[1]["agent_id"]]["stale_codes"] == [suspended]
    finally:
        await _cleanup(tag, [contest_id] if contest_id else [])


async def test_bust_scan_outage_keeps_per_code_gap_out() -> None:
    """爆仓巡检：整体故障触线时同样只出 quote.unavailable，不把持仓代码写成停牌。"""
    tag = f"i314p2bust-{uuid.uuid4().hex[:6]}"
    contest_id = 0
    try:
        seeded = await _seed_agents(tag, 1)
        contest_id = await _create_contest(tag, prize_pool=Decimal("0.00"), running=True)
        accounts = await _insert_entries_accounts(contest_id, seeded, with_accounts=True)
        async with session_scope() as session:
            await session.execute(
                text("UPDATE capital_account SET cash = 0 WHERE id = :id"),
                {"id": accounts[1]},
            )
            await session.commit()

        class _AlwaysFail:
            async def quotes(self, codes: list[str]):
                raise RuntimeError("market source down")

        async with session_scope() as session:
            result = await ScanContestBusts(
                SqlContestRepository(session),
                SqlAgentDirectory(),
                _trading(_AlwaysFail()),
            ).execute()
        assert "quote.unavailable" in result["gaps"]
        assert not any(":quote.missing" in gap for gap in result["gaps"])
        assert len(result["eliminated"]) == 1
        hit = result["eliminated"][0]
        assert hit["stale"] is False
        assert hit["stale_codes"] == []
    finally:
        await _cleanup(tag, [contest_id] if contest_id else [])


# ------------------------------------------------ P2-1 增量复评：非抛错的整批空结果


class _EmptyQuotes:
    """不抛错的整批空结果：源正常返回、但一行可用行情都没有。

    这是生产 `MarketDataMarketAdapter.quotes()` 的真实形态：身份护栏整批拒光、
    逐行过滤 `price<=0`、端口未配置都会走到 `{}`，一路不抛。
    """

    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    async def quotes(self, codes: list[str]):
        self.calls.append(list(codes))
        return {}


class _RawPort:
    """最底层行情端口：按请求返回预设的 Quote（`MarketDataMarketAdapter` 的上游）。"""

    def __init__(self, build) -> None:
        self._build = build
        self.calls: list[list[str]] = []

    async def get_quotes(self, codes: list[str]) -> dict[str, Quote]:
        self.calls.append(list(codes))
        return self._build(codes)


def _raw_quote(code: str, *, price: str = "11.00", prev_close: str = "10.00") -> Quote:
    ts = datetime(2026, 12, 12, 2, 0, tzinfo=UTC)
    return Quote(
        code=code,
        name=code,
        price=Decimal(price),
        change_pct=Decimal(0),
        prev_close=Decimal(prev_close),
        limit_up=None,
        limit_down=None,
        volume=0,
        amount=Decimal("0.00"),
        as_of=ts,
        ingested_at=ts,
        source="fake",
    )


def _market(port) -> MarketDataMarketAdapter:
    container = SimpleNamespace(quote_port=port, eastmoney=None, listing=None)
    return MarketDataMarketAdapter(container)  # type: ignore[arg-type]


def _unconfigured_market() -> MarketDataMarketAdapter:
    """非抛错空结果通道 1：端口未配置（容器没起 / 源没装配）。"""
    return _market(None)


def _all_filtered_market() -> MarketDataMarketAdapter:
    """非抛错空结果通道 2：端口有返回，但每行 `price<=0` 被适配层逐行过滤。"""

    def _build(codes: list[str]) -> dict[str, Quote]:
        return {code: _raw_quote(code, price="0.00", prev_close="0.00") for code in codes}

    return _market(_RawPort(_build))


def _guard_rejected_market() -> MarketDataMarketAdapter:
    """非抛错空结果通道 3（最现实）：身份护栏整批拒光。

    上游把 600601 的行情当作请求的代码返回（2026-12-04 串号事故形态），
    `QuoteIdentityGuard.filter_batch` 剔除全部条目后返回 `{}`，不抛错。
    生产默认开启该护栏——这正是评审指出的「一次上游异常 → 整批被静默拒空」。
    """

    def _build(codes: list[str]) -> dict[str, Quote]:
        return {"600601": _raw_quote("600601")}

    guard = QuoteIdentityGuard(
        policy=QuoteIdentityPolicy(), anchor=_FakeAnchor({"600601": Decimal("10.00")})
    )
    container = SimpleNamespace(quote_port=_RawPort(_build), eastmoney=None, listing=None)
    return MarketDataMarketAdapter(container, quote_guard=guard)  # type: ignore[arg-type]


async def _seed_single_position(tag: str, n: int = 1):
    seeded = await _seed_agents(tag, n)
    contest_id = await _create_contest(tag, prize_pool=Decimal("0.00"))
    accounts = await _insert_entries_accounts(contest_id, seeded, with_accounts=True)
    return seeded, contest_id, accounts


async def _assert_outage_without_suspension(snap) -> None:
    assert snap is not None
    assert "quote.unavailable" in snap.gaps, "整批空结果应记为源故障"
    assert not any(":quote.missing" in gap for gap in snap.gaps)
    assert snap.stale_codes == (), "整批空结果不许把持仓写成停牌/退市"
    assert snap.stale is False
    assert all(item.stale is False for item in snap.positions_detail)


async def test_snapshot_unconfigured_quote_port_is_outage() -> None:
    """非抛错空结果 1/3：行情端口未装配 → 视同源故障（不是整户停牌）。"""
    tag = f"i314r2port-{uuid.uuid4().hex[:6]}"
    contest_id = 0
    try:
        _seeded, contest_id, accounts = await _seed_single_position(tag)
        snap = await _trading(_unconfigured_market()).snapshot(accounts[1])
        await _assert_outage_without_suspension(snap)
        assert snap is not None
        assert snap.equity == Decimal("101000.00")  # 仍按 last_price 估值
    finally:
        await _cleanup(tag, [contest_id] if contest_id else [])


async def test_snapshot_all_rows_filtered_is_outage() -> None:
    """非抛错空结果 2/3：端口返回的都是壳（price=0），过滤后为空 → 源故障。"""
    tag = f"i314r2shell-{uuid.uuid4().hex[:6]}"
    contest_id = 0
    try:
        _seeded, contest_id, accounts = await _seed_single_position(tag)
        snap = await _trading(_all_filtered_market()).snapshot(accounts[1])
        await _assert_outage_without_suspension(snap)
    finally:
        await _cleanup(tag, [contest_id] if contest_id else [])


async def test_snapshot_guard_wholesale_reject_is_outage() -> None:
    """非抛错空结果 3/3：身份护栏整批拒光（生产默认开启）→ 源故障，不是停牌。"""
    tag = f"i314r2guard-{uuid.uuid4().hex[:6]}"
    contest_id = 0
    try:
        _seeded, contest_id, accounts = await _seed_single_position(tag)
        snap = await _trading(_guard_rejected_market()).snapshot(accounts[1])
        await _assert_outage_without_suspension(snap)
    finally:
        await _cleanup(tag, [contest_id] if contest_id else [])


async def test_bulk_empty_batch_is_treated_as_outage() -> None:
    """批量路径：整批空结果按 #313 语义退化为逐账户请求，仍为空 → 每户源故障。"""
    tag = f"i314r2bulkempty-{uuid.uuid4().hex[:6]}"
    contest_id = 0
    try:
        seeded, contest_id, accounts = await _seed_single_position(tag, 2)
        market = _EmptyQuotes()
        snaps = await _trading(market).snapshots_bulk([accounts[1], accounts[2]])
        for account_id in (accounts[1], accounts[2]):
            await _assert_outage_without_suspension(snaps[account_id])
        # 一次整批 + 每户各一次重试（故障域收窄结构不变）。
        assert len(market.calls) == 3
        assert seeded
    finally:
        await _cleanup(tag, [contest_id] if contest_id else [])


async def test_bulk_nonempty_account_zero_coverage_is_outage() -> None:
    """直钉（item 110 / 增量复评 P3-B）：批量**非空**、本账户代码集零覆盖 → outage。

    新判据「在每个账户自己的代码集上算」的关键形状：`bulk_failed=False`（批量有其它
    账户的行，不走逐账户重试），outage 只可能来自 `snapshots_bulk` 里「本账户持仓全部
    缺席」这一条判定——此前红跑钉的是整批空/整批抛的重试路径，非空批量上这条仅靠代码
    注释背书（评审 P3-B①）。同一次调用里放三户对照、互不串味：零覆盖户只顶层 gap 且
    `stale_codes` 空、健康户完全正常、部分缺价户照常逐票 stale。**变异验证**：把该判定
    退回旧判据（批量非空 = 源正常 → 逐票 stale，即给条件加 `bulk_failed and` 前缀）时
    本用例转红。真库：走的是与排行榜同一条 `snapshots_bulk` 装配路径。
    """
    from tests.test_contest_stale_valuation_db import _add_position

    tag = f"i110bulkk-{uuid.uuid4().hex[:6]}"
    contest_id = 0
    try:
        _seeded, contest_id, accounts = await _seed_single_position(tag, 3)
        # 甲（accounts[1]）持 600001+600009，两只都无行 → 本账户零覆盖；
        # 乙（accounts[2]）持 600002，有行 → 保证批量结果非空；
        # 丙（accounts[3]）持 600003+600010，一只有一缺失 → 部分缺价对照。
        await _add_position(accounts[1], _code(9))
        await _add_position(accounts[3], _code(10))
        market = _SparseQuotes({_code(1), _code(9), _code(10)})
        snaps = await _trading(market).snapshots_bulk(
            [accounts[1], accounts[2], accounts[3]]
        )
        # 批量非空 → 不走整批失败兜底；缺的 3 个代码先走有界缺码补查（整批、至多 2 轮，
        # 这里真没行情两轮都空），补查用尽后**逐账户回退只补本户缺口**（增量复评 P2-b）：
        # 甲缺 2 码、丙缺 1 码、乙无缺口不请求——所以是 1 整批 + 2 补查 + 2 回退。
        assert len(market.calls) == 1 + 2 + 2, f"期望 1 整批 + 2 补查 + 2 回退，实际 {market.calls}"
        missing_codes = sorted({_code(1), _code(9), _code(10)})
        assert market.calls[0] == sorted({_code(1), _code(2), _code(3), _code(9), _code(10)})
        assert all(call == missing_codes for call in market.calls[1:3]), (
            f"补查应按缺码整批请求（不是逐账户）：{market.calls[1:3]}"
        )
        assert market.calls[3:] == [sorted({_code(1), _code(9)}), [_code(10)]], (
            f"逐账户回退应只补本户缺口：{market.calls[3:]}"
        )

        zero_cov = snaps[accounts[1]]
        await _assert_outage_without_suspension(zero_cov)
        assert zero_cov.equity == Decimal("102000.00")  # 两只仍按 last_price 10.00 估值

        clean = snaps[accounts[2]]
        assert clean is not None
        assert clean.gaps == (), "同批里有价的账户不该被零覆盖户传染"
        assert clean.stale is False and clean.stale_codes == ()
        assert clean.equity == Decimal("101100.00")  # 600002 按实时价 11.00

        partial = snaps[accounts[3]]
        assert partial is not None
        assert "quote.unavailable" not in partial.gaps, "部分缺价是形态 1，不是源故障"
        assert partial.stale_codes == (_code(10),)
        assert f"{_code(10)}:quote.missing" in partial.gaps
        detail = {item.code: item for item in partial.positions_detail}
        assert detail[_code(10)].stale is True
        assert detail[_code(3)].stale is False
        assert partial.equity == Decimal("102100.00")
    finally:
        await _cleanup(tag, [contest_id] if contest_id else [])


async def test_close_job_does_not_persist_nonthrow_empty_as_suspension() -> None:
    """收盘落库：护栏整批拒光时 `leaderboard_snapshot.stale_codes` 必须为空。

    这是评审探针复现的形态——比抛错型更隐蔽，因为连顶层 `quote.unavailable` 原先都没有。
    """
    tag = f"i314r2closeno-{uuid.uuid4().hex[:6]}"
    contest_id = 0
    try:
        seeded = await _seed_agents(tag, 2)
        contest_id = await _create_contest(tag, prize_pool=Decimal("0.00"), running=True)
        await _insert_entries_accounts(contest_id, seeded, with_accounts=True)
        async with session_scope() as session:
            summary = await ContestSessionClose(
                SqlContestRepository(session),
                SqlAgentDirectory(),
                _trading(_guard_rejected_market()),
            ).execute(**close_round_gate())
        assert "quote.unavailable" in summary["gaps"]
        assert not any(":quote.missing" in gap for gap in summary["gaps"])
        for row in seeded:
            assert dict(await _snapshot_stale_codes(contest_id)).get(row["agent_id"]) == []
    finally:
        await _cleanup(tag, [contest_id] if contest_id else [])


async def test_bust_scan_nonthrow_empty_is_outage() -> None:
    """爆仓巡检：整体拒光触线时 eliminated 行不带 stale（源故障非停牌）。"""
    tag = f"i314r2bustno-{uuid.uuid4().hex[:6]}"
    contest_id = 0
    try:
        seeded = await _seed_agents(tag, 1)
        contest_id = await _create_contest(tag, prize_pool=Decimal("0.00"), running=True)
        accounts = await _insert_entries_accounts(contest_id, seeded, with_accounts=True)
        async with session_scope() as session:
            await session.execute(
                text("UPDATE capital_account SET cash = 0 WHERE id = :id"),
                {"id": accounts[1]},
            )
            await session.commit()
        async with session_scope() as session:
            result = await ScanContestBusts(
                SqlContestRepository(session),
                SqlAgentDirectory(),
                _trading(_guard_rejected_market()),
            ).execute()
        assert "quote.unavailable" in result["gaps"]
        assert not any(":quote.missing" in gap for gap in result["gaps"])
        assert len(result["eliminated"]) == 1
        assert result["eliminated"][0]["stale"] is False
        assert result["eliminated"][0]["stale_codes"] == []
    finally:
        await _cleanup(tag, [contest_id] if contest_id else [])


async def test_single_holding_whole_empty_is_outage_tradeoff() -> None:
    """已知反向缺口（登记 roadmap）：单持仓账户 + 该票真停牌 = 与源故障不可区分。

    `QuotePort` 只表达「有价的代码」，一只票的请求返回空既可能是源故障、也可能是
    停牌；按定案「整批不可用 = outage」统一记 `quote.unavailable`、不落 stale_codes。
    代价是该户这次丢标记（估值仍按 last_price），换来的是一次源故障不会被永久写成停牌。
    """
    tag = f"i314r2single-{uuid.uuid4().hex[:6]}"
    contest_id = 0
    try:
        _seeded, contest_id, accounts = await _seed_single_position(tag)
        code = _code(1)
        snap = await _trading(_SparseQuotes({code})).snapshot(accounts[1])
        await _assert_outage_without_suspension(snap)
        assert snap is not None
        assert snap.equity == Decimal("101000.00")
    finally:
        await _cleanup(tag, [contest_id] if contest_id else [])
