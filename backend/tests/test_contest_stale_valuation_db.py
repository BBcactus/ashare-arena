"""竞赛估值标记（审计 P2-15 / Orca 跟踪项 109 收尾）真库回归：无行情按 last_price 估值但显式标记。

**定案口径**（主人决策，见 docs/contest-config.md「估值口径」）：停牌 / 退市 / 无行情时
A 股模拟盘赛期短、停牌常见，按 0 计会把人误杀出局，所以**继续按持仓 `last_price` 估值**，
但必须**显式标记**而不是静默——名次/奖金/爆仓阈值语义一律不变，只补可追溯性：

- 排行榜（live 与批量路径）行级 `stale` + `stale_codes`，`gaps` 含 `{code}:quote.missing`；
- 每日名次快照（`leaderboard_snapshot`）落 `stale_codes`，结算回执 `gaps` 与冻结榜行级都能看到；
- 爆仓巡检/结算仍按该估值判定（不是 0），但结果与 `contest.eliminated` 事件带出被降级的代码；
- 逐账户 `snapshot()` 与批量 `snapshots_bulk()` 两条路径的 stale/gap 标记必须一致（对照 #313
  的故障域隔离语义：一条票无行情只影响持有它的那个账户）。

为什么必须真库：`stale_codes` 要真落 `leaderboard_snapshot` 列并被结算读回（跨用例、跨事务），
假 repo 只能证明「字段被赋值」，证不出「冻结榜与结算拿得到昨天的降级痕迹」。

造数沿用 `tests/test_competition_audit_p2b2_db.py` 的 harness：每人一只唯一代码
（`600000+idx`）、比赛账户现金与初始资金各 100000、持仓 100 股 `last_price=10.00`。
"""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal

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
from app.marketdata.domain.trading_days import previous_trading_day
from app.shared.infra.db import session_scope
from app.shared.kernel.time import CN_TZ, now_cn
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

pytestmark = pytest.mark.asyncio(loop_scope="session")

#: 有行情的账户按实时价估值：100 股 × 11.00 = 市值 1100 → 净值 101100。
LIVE_EQUITY = Decimal("101100.00")
#: 无行情的账户降级到持仓 last_price：100 股 × 10.00 = 市值 1000 → 净值 101000。
STALE_EQUITY = Decimal("101000.00")


class _SparseQuotes:
    """行情源对 `missing` 里的代码**直接不返回该行**（停牌/退市/源里没有）——其余代码正常给价。

    与 `_PoisonQuotes`（整批抛错）区别开：那是「行情源故障」，走 `quote.unavailable` +
    按账户隔离；本片管的是「源正常返回，但这只票没有行情」，只该降级这一只票。
    """

    def __init__(self, missing: set[str], price: str = "11.00") -> None:
        self.missing = set(missing)
        self.calls: list[list[str]] = []
        self._price = Decimal(price)

    async def quotes(self, codes: list[str]):
        from datetime import datetime

        from app.marketdata.domain.models import Quote

        self.calls.append(list(codes))
        now = datetime.now()
        out = {}
        for code in codes:
            if code in self.missing:
                continue  # 源里没有这只票：返回的 dict 少一行，而不是报错
            out[code] = Quote(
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
        return out


def _code(idx: int) -> str:
    return f"{600000 + idx:06d}"


async def _add_position(account_id: uuid.UUID, code: str, *, last_price: str = "10.00") -> None:
    """给账户追加一条持仓。

    为什么需要：P2-1 定案把「该账户请求的整批代码零可用行」判为源故障（整批不可用），
    所以「单持仓账户唯一代码缺失」与源故障不可区分、不再标 stale_codes。要钉住单票
    标记语义，账户必须持有 ≥2 只（一只缺行、一只健康 → 部分缺失）。
    """
    async with session_scope() as session:
        await session.execute(
            text(
                "INSERT INTO oms_position "
                "(account_id, code, qty_total, qty_available, cost_price, last_price) "
                "VALUES (:acc, :code, 100, 100, 10.0000, :lp)"
            ),
            {"acc": account_id, "code": code, "lp": Decimal(last_price)},
        )
        await session.commit()


# ------------------------------------------------ 1. 快照层：两条路径同口径


async def test_snapshot_marks_missing_quote_stale() -> None:
    """逐账户 `snapshot()`：缺行情的票降级 last_price 估值，同时带出行级 stale 标记。

    红点：基线只有 `{code}:quote.missing` gap，行级没有任何 stale 字段，
    调用方（排行榜/结算/agent）只能自己解析 gap 字符串才知道这行估值是降级的。
    """
    tag = f"i109p15snap-{uuid.uuid4().hex[:6]}"
    contest_id = 0
    try:
        seeded = await _seed_agents(tag, 1)
        contest_id = await _create_contest(tag, prize_pool=Decimal("0.00"))
        accounts = await _insert_entries_accounts(contest_id, seeded, with_accounts=True)
        missing = _code(1)
        # 追加一只健康持仓：单持仓账户的唯一代码缺失按 P2-1 定案归为整批不可用（outage），
        # 要用「部分缺失」形态钉单票标记语义。
        await _add_position(accounts[1], _code(9))
        snap = await _trading(_SparseQuotes({missing})).snapshot(accounts[1])
        assert snap is not None
        # 估值口径不变：缺行那只按 last_price 10.00 计，健康那只按实时价 11.00 计。
        assert snap.equity == Decimal("102100.00"), f"应按 last_price 估值，实际 {snap.equity}"
        assert f"{missing}:quote.missing" in snap.gaps
        # 新增：行级标记（账户级 + 持仓级）。
        assert snap.stale is True
        assert snap.stale_codes == (missing,)
        detail = {item.code: item for item in snap.positions_detail}
        assert detail[missing].stale is True
        assert detail[missing].last_price == Decimal("10.00")
        assert detail[_code(9)].stale is False
    finally:
        await _cleanup(tag, [contest_id] if contest_id else [])


async def test_snapshot_without_gap_is_not_marked_stale() -> None:
    """有行情的账户不受标记影响：`stale=False`、`stale_codes` 空、按实时价估值。"""
    tag = f"i109p15clean-{uuid.uuid4().hex[:6]}"
    contest_id = 0
    try:
        seeded = await _seed_agents(tag, 1)
        contest_id = await _create_contest(tag, prize_pool=Decimal("0.00"))
        accounts = await _insert_entries_accounts(contest_id, seeded, with_accounts=True)
        snap = await _trading(_SparseQuotes(set())).snapshot(accounts[1])
        assert snap is not None
        assert snap.equity == LIVE_EQUITY
        assert snap.stale is False
        assert snap.stale_codes == ()
        assert snap.positions_detail[0].stale is False
        assert snap.gaps == ()
    finally:
        await _cleanup(tag, [contest_id] if contest_id else [])


async def test_bulk_and_per_account_stale_markers_agree() -> None:
    """批量 `snapshots_bulk()` 与逐账户 `snapshot()` 的 stale/gap 标记必须逐字段一致。

    排行榜走批量、爆仓巡检走逐账户，两条路径给出的「这行估值是否降级」不能各说各话
    （#313 已把行情故障域收在单账户，标记语义也要同样对齐）。
    """
    tag = f"i109p15agree-{uuid.uuid4().hex[:6]}"
    contest_id = 0
    try:
        seeded = await _seed_agents(tag, 3)
        contest_id = await _create_contest(tag, prize_pool=Decimal("0.00"))
        accounts = await _insert_entries_accounts(contest_id, seeded, with_accounts=True)
        for idx in (1, 2, 3):
            await _add_position(accounts[idx], _code(9))
        ids = [accounts[1], accounts[2], accounts[3]]
        missing = {_code(2)}
        bulk = await _trading(_SparseQuotes(missing)).snapshots_bulk(ids)
        per_account = {}
        for account_id in ids:
            per_account[account_id] = await _trading(_SparseQuotes(missing)).snapshot(
                account_id
            )
        for account_id in ids:
            one, many = per_account[account_id], bulk[account_id]
            assert one is not None and many is not None
            assert (many.stale, many.stale_codes) == (one.stale, one.stale_codes), (
                f"账户 {account_id} 两条路径 stale 标记不一致："
                f"bulk={many.stale, many.stale_codes} per={one.stale, one.stale_codes}"
            )
            assert many.gaps == one.gaps, "两条路径 gap 不一致"
            assert many.equity == one.equity
        # 只有缺行情那只票被标记，且不影响别的账户。
        assert bulk[accounts[2]].stale_codes == (_code(2),)
        assert bulk[accounts[2]].equity == Decimal("102100.00")
        for idx in (1, 3):
            assert bulk[accounts[idx]].stale is False
            assert bulk[accounts[idx]].equity == Decimal("102200.00")
    finally:
        await _cleanup(tag, [contest_id] if contest_id else [])


# ------------------------------------------------ 2. 排行榜行级标记


async def test_leaderboard_marks_stale_row_without_moving_ranks() -> None:
    """排行榜（批量路径）：无行情账户行级标 stale、gaps 含该代码；净值按 last_price 算。

    「有行情」账户不受标记影响。停牌户按 `last_price` 估出 101000，低于两只实时价的
    101100 → 排第 3，但**不是**按 0 估的 100000、也不被判爆仓——这正是定案要保护的形态。
    """
    tag = f"i109p15board-{uuid.uuid4().hex[:6]}"
    contest_id = 0
    try:
        seeded = await _seed_agents(tag, 3)
        contest_id = await _create_contest(tag, prize_pool=Decimal("6000.00"), running=True)
        accounts = await _insert_entries_accounts(contest_id, seeded, with_accounts=True)
        for idx in (1, 2, 3):
            await _add_position(accounts[idx], _code(9))
        stale_code = _code(2)
        missing = {stale_code}
        market = _SparseQuotes(missing)
        # 显式注入一个**交易日盘中**时刻（2026-11-30 10:00，与 item 375 的可见性用例同款）：
        # 不能用默认 `now_cn()`（非交易日/收盘后跑用例会变成「可见」，掩盖盘中闸门）。
        intraday = datetime(2026, 11, 30, 10, 0, tzinfo=CN_TZ)
        async with session_scope() as session:
            result = await GetLeaderboard(
                SqlContestRepository(session), SqlAgentDirectory(), _trading(market)
            ).execute(contest_id=contest_id, limit=200, now=intraday)
        rows = {row["agent_name"]: row for row in result.fact["items"]}
        # 停牌户：仍按 last_price 估值排在中间，不出局、不掉到榜尾当 0。
        stale_row = rows[f"{tag}.a.2"]
        assert stale_row["stale"] is True, "行级 stale 标记缺失"
        # 盘中（显式注入 10:00）别人持仓只给数量、不给标的：stale_codes 同样隐藏，
        # 只留布尔标记 —— 否则可借 stale_codes 绕过 item 375 的抄作业防护（P2-15 评审）。
        assert stale_row["stale_codes"] == [], "盘中不应暴露别人持仓代码"
        assert Decimal(stale_row["equity"]) == Decimal("102100.00")  # 1000 + 1100
        assert stale_row["bust"] is False, "停牌不该被当成爆仓"
        # 有行情的两户不受影响。
        for idx in (1, 3):
            row = rows[f"{tag}.a.{idx}"]
            assert row["stale"] is False
            assert row["stale_codes"] == []
            assert Decimal(row["equity"]) == Decimal("102200.00")  # 1100 + 1100
        # 三户都占名次；停牌户按 last_price 估 → 第 3（不是按 0 估的垫底 -100%）。
        assert sorted(row["rank"] for row in rows.values()) == [1, 2, 3]
        assert stale_row["rank"] == 3
        # 盘中代码级 gap 同样按 item 375 闸门收起（P2-2 增量复评）：不能从 fact.gaps
        # 拿到「谁的哪个代码」。无代码的源故障 gap 保留；逐票缺行折叠成账户级无代码标记。
        gaps = result.fact["gaps"]
        assert not any(gap.endswith(f"{stale_code}:quote.missing") for gap in gaps), (
            f"盘中 gaps 泄露他人持仓代码：{gaps}"
        )
        assert f"agent:{seeded[1]['agent_id']}.quote.missing" in gaps
        # 批量路径：1 次整批 + 至多 2 轮缺码补查（PR #316 对抗评审 P2 引入）＋补查用尽后的
        # 逐账户回退（增量复评 P2-b，只补本户缺口）。这里 600002 真没行情：两轮补查都空、
        # 只有持它的那一户回退一次——共 4 次，仍是有界常数、不随人数增长。
        assert len(market.calls) == 1 + 2 + 1, market.calls
    finally:
        await _cleanup(tag, [contest_id] if contest_id else [])


async def test_intraday_board_has_no_held_code_anywhere() -> None:
    """盘中整份榜单响应里不出现任何他人持仓代码（含 gaps / stale 布尔可还原的归属）。

    红点（P2-2 增量复评）：盘中只堵了 `stale_codes`，同一代码仍从 `fact.gaps` 的
    `{code}:quote.missing` 出去，配合本 PR 新增的行级 `stale` 布尔可拼出「谁的哪个代码」。
    这里把「代码从所有字段消失」钉死：逐票 gap 折叠成不含代码的账户级标记，布尔只表达
    「这行估值降级」不指向具体票。
    """
    tag = f"i109p15nocode-{uuid.uuid4().hex[:6]}"
    contest_id = 0
    try:
        seeded = await _seed_agents(tag, 3)
        contest_id = await _create_contest(tag, prize_pool=Decimal("0.00"), running=True)
        accounts = await _insert_entries_accounts(contest_id, seeded, with_accounts=True)
        for idx in (1, 2, 3):
            await _add_position(accounts[idx], _code(9))
        stale_code = _code(2)
        intraday = datetime(2026, 11, 30, 10, 0, tzinfo=CN_TZ)
        async with session_scope() as session:
            result = await GetLeaderboard(
                SqlContestRepository(session),
                SqlAgentDirectory(),
                _trading(_SparseQuotes({stale_code})),
            ).execute(contest_id=contest_id, limit=200, now=intraday)
        assert result.fact["visibility"]["others_positions_visible"] is False
        gaps = result.fact["gaps"]
        # 代码级 gap（`{code}:quote.missing`）一律不得出现。
        assert not any(gap.endswith(":quote.missing") for gap in gaps), (
            f"盘中 gaps 含代码级缺口：{gaps}"
        )
        # 无代码的源故障 gap 与账户级折叠标记可以出现；代码本身不出现。
        assert all(stale_code not in gap for gap in gaps), f"盘中 gaps 含持仓代码：{gaps}"
        for row in result.fact["items"]:
            assert row["stale_codes"] == [], "盘中不应下发 stale_codes"
            assert row["positions_detail"] is None, "盘中不应下发明细"
        # 折叠标记到位：停牌户有一条不含代码的账户级 gap，其余户没有。
        holder = f"agent:{seeded[1]['agent_id']}.quote.missing"
        assert holder in gaps
        assert len([gap for gap in gaps if gap.endswith(".quote.missing")]) == 1
    finally:
        await _cleanup(tag, [contest_id] if contest_id else [])


async def test_leaderboard_positions_detail_marks_stale_after_close() -> None:
    """收盘后可见持仓明细时，明细行同样带 stale（agent 看得到「这价是降级的」）。"""
    tag = f"i109p15detail-{uuid.uuid4().hex[:6]}"
    contest_id = 0
    try:
        seeded = await _seed_agents(tag, 1)
        today = now_cn().date()
        contest_id = await _create_contest(tag, prize_pool=Decimal("0.00"), running=True)
        accounts = await _insert_entries_accounts(contest_id, seeded, with_accounts=True)
        await _add_position(accounts[1], _code(9))
        missing = {_code(1)}
        # 收盘后（15:00 之后）才下发持仓明细。
        closed = now_cn().replace(hour=16, minute=0, second=0, microsecond=0)
        assert closed.date() == today
        async with session_scope() as session:
            result = await GetLeaderboard(
                SqlContestRepository(session),
                SqlAgentDirectory(),
                _trading(_SparseQuotes(missing)),
            ).execute(contest_id=contest_id, limit=200, now=closed)
        row = result.fact["items"][0]
        assert row["positions_detail"] is not None, "用例前提：收盘后应下发持仓明细"
        detail = {item["code"]: item for item in row["positions_detail"]}
        assert detail[_code(1)]["stale"] is True
        assert Decimal(detail[_code(1)]["last_price"]) == Decimal("10.00")
        assert detail[_code(9)]["stale"] is False
        # 收盘后标的可见，stale_codes 与代码级 gap 随之可见（盘中隐藏的那份，
        # 见 test_leaderboard_marks_... 与 test_intraday_board_has_no_held_code_anywhere）。
        assert row["stale"] is True
        assert row["stale_codes"] == [_code(1)]
        assert f"{_code(1)}:quote.missing" in result.fact["gaps"]
    finally:
        await _cleanup(tag, [contest_id] if contest_id else [])


# ------------------------------------------------ 3. 每日快照与结算可追溯


async def test_session_close_persists_stale_codes() -> None:
    """15:10 收盘作业：把当日的降级代码写进 `leaderboard_snapshot.stale_codes`。

    结算是读这份冻结快照重放的（不看实时行情），不落库就永远追不回「那天有几只票
    是按 last_price 估的」。红点：基线表里根本没有这一列。
    """
    tag = f"i109p15close-{uuid.uuid4().hex[:6]}"
    contest_id = 0
    try:
        seeded = await _seed_agents(tag, 2)
        contest_id = await _create_contest(tag, prize_pool=Decimal("0.00"), running=True)
        accounts = await _insert_entries_accounts(contest_id, seeded, with_accounts=True)
        # idx2 加一只健康持仓：单持仓账户的唯一代码缺失按整批不可用处理（P2-1 定案）。
        await _add_position(accounts[2], _code(9))
        missing = _code(2)
        async with session_scope() as session:
            summary = await ContestSessionClose(
                SqlContestRepository(session),
                SqlAgentDirectory(),
                _trading(_SparseQuotes({missing})),
            ).execute(**close_round_gate())
        assert f"{missing}:quote.missing" in summary["gaps"], "收盘作业 gaps 应含该代码"
        stored = await _snapshot_stale_codes(contest_id)
        by_agent = {row["agent_id"]: row["stale_codes"] for row in stored}
        stale_agent = seeded[1]["agent_id"]
        healthy_agent = seeded[0]["agent_id"]
        assert by_agent.get(stale_agent) == [missing], "降级代码没落进名次快照"
        assert by_agent.get(healthy_agent) == [], "有行情的账户不该被标记"
    finally:
        await _cleanup(tag, [contest_id] if contest_id else [])


async def test_settlement_reports_stale_codes_and_frozen_row_shows_them() -> None:
    """结算回执 gaps 含被降级的代码，且结算后的冻结榜行级仍标 stale。

    口径不变：结算仍按冻结快照的净值发奖/判爆仓，只是把「这个净值里含降级估值」透出。
    """
    tag = f"i109p15settle-{uuid.uuid4().hex[:6]}"
    contest_id = 0
    try:
        seeded = await _seed_agents(tag, 2)
        contest_id = await _create_contest(tag, prize_pool=Decimal("6000.00"), running=True)
        await _insert_entries_accounts(contest_id, seeded, with_accounts=True)
        await _end_contest(contest_id)
        final_day = previous_trading_day(now_cn().date())
        missing = _code(2)
        # 冻结日净值按 last_price 算出（101000），健康户按实时价（101100）。
        await _write_snapshot(
            contest_id,
            seeded[0]["agent_id"],
            trade_date=final_day,
            rank=1,
            return_pct="0.011000",
            equity=str(LIVE_EQUITY),
        )
        await _write_snapshot(
            contest_id,
            seeded[1]["agent_id"],
            trade_date=final_day,
            rank=2,
            return_pct="0.010000",
            equity=str(STALE_EQUITY),
            stale_codes=[missing],
        )
        async with session_scope() as session:
            receipt = await SettleContest(
                SqlContestRepository(session),
                SqlAgentDirectory(),
                _trading(_SparseQuotes(set())),
                FakeCalendarPort([final_day]),
            ).execute(contest_id=contest_id)
        assert f"{missing}:quote.missing" in receipt["gaps"], "结算 gaps 看不到被降级的代码"
        # 停牌户名次 2 就在发奖档位内，必须真发一笔——否则下面的 for 会空转（P3 评审）。
        stale_paid = [item for item in receipt["paid"] if item["agent_id"] == seeded[1]["agent_id"]]
        assert len(stale_paid) == 1, f"停牌户应恰有一笔奖金，实际 {receipt['paid']}"
        assert stale_paid[0]["stale"] is True
        assert stale_paid[0]["stale_codes"] == [missing]

        async with session_scope() as session:
            frozen = await GetLeaderboard(
                SqlContestRepository(session),
                SqlAgentDirectory(),
                _trading(_SparseQuotes({missing})),
            ).execute(contest_id=contest_id, limit=200)
        rows = {row["agent_id"]: row for row in frozen.fact["items"]}
        assert rows[seeded[1]["agent_id"]]["stale"] is True
        assert rows[seeded[1]["agent_id"]]["stale_codes"] == [missing]
        assert rows[seeded[0]["agent_id"]]["stale"] is False
        assert rows[seeded[0]["agent_id"]]["stale_codes"] == []
        # 冻结榜净值仍是按 last_price 冻结的那份，没被重估。
        assert Decimal(rows[seeded[1]["agent_id"]]["equity"]) == STALE_EQUITY
        assert f"{missing}:quote.missing" in frozen.fact["gaps"]
    finally:
        await _cleanup(tag, [contest_id] if contest_id else [])


# ------------------------------------------------ 4. 爆仓判定口径不变、可追溯


async def test_bust_scan_keeps_last_price_valuation_and_flags_stale() -> None:
    """爆仓巡检：仍按 last_price 估值判（不按 0），但回执/事件带出被降级的代码。

    账户现金 0、持仓 100 股 last_price 10.00（缺行情）+ 100 股 11.00（健康）→ 净值 2100、
    收益 -97.9% → 触线爆仓。若把缺行情那只按 0 估就是净值 1100、收益 -98.9%：判定结果
    都是出局，但净值与收益率会被写错，所以这里断净值 2100.00 / 收益率 -0.979000 来钉住
    「按该估值」的口径。（两只是必须的：单持仓账户的唯一代码缺失按 P2-1 定案归为整批
    不可用，不会走 stale 标记。）
    """
    tag = f"i109p15bust-{uuid.uuid4().hex[:6]}"
    contest_id = 0
    try:
        seeded = await _seed_agents(tag, 2)
        contest_id = await _create_contest(tag, prize_pool=Decimal("0.00"), running=True)
        accounts = await _insert_entries_accounts(contest_id, seeded, with_accounts=True)
        # 停牌户补一只健康持仓（部分缺失才走 stale 标记），再现金清 0 使其触爆仓线。
        await _add_position(accounts[2], _code(9))
        await _set_cash(accounts[2], Decimal("0.00"))
        missing = _code(2)
        async with session_scope() as session:
            result = await ScanContestBusts(
                SqlContestRepository(session),
                SqlAgentDirectory(),
                _trading(_SparseQuotes({missing})),
            ).execute()
        hit = [item for item in result["eliminated"] if item["agent_id"] == seeded[1]["agent_id"]]
        assert len(hit) == 1, f"停牌户应照旧按 last_price 触线爆仓，实际 {result['eliminated']}"
        assert hit[0]["stale"] is True
        assert hit[0]["stale_codes"] == [missing]
        assert f"{missing}:quote.missing" in result["gaps"], "巡检 gaps 丢掉降级痕迹"
        # 有行情的账户既没被爆仓也没被标记。
        assert all(item["agent_id"] != seeded[0]["agent_id"] for item in result["eliminated"])
        payload = await _eliminated_payload(contest_id, seeded[1]["agent_id"])
        assert payload is not None, "contest.eliminated 事件未落库"
        assert payload["equity"] == "2100.00", "估值口径被改成按 0 计（或漏了健康持仓）"
        assert payload["return_pct"] == "-0.979000"
        assert payload["stale"] is True
        assert payload["stale_codes"] == [missing]
    finally:
        await _cleanup(tag, [contest_id] if contest_id else [])


# ---------------------------------------------------------------- 真库探针


async def _snapshot_stale_codes(contest_id: int) -> list[dict]:
    async with session_scope() as session:
        rows = (
            await session.execute(
                text(
                    "SELECT agent_id, trade_date, stale_codes FROM leaderboard_snapshot "
                    "WHERE contest_id = :cid"
                ),
                {"cid": contest_id},
            )
        ).all()
    return [{"agent_id": r[0], "trade_date": r[1], "stale_codes": list(r[2] or [])} for r in rows]


async def _set_cash(account_id: uuid.UUID, cash: Decimal) -> None:
    async with session_scope() as session:
        await session.execute(
            text("UPDATE capital_account SET cash = :cash WHERE id = :id"),
            {"cash": cash, "id": account_id},
        )
        await session.commit()


async def _eliminated_payload(contest_id: int, agent_id: uuid.UUID) -> dict | None:
    async with session_scope() as session:
        row = (
            await session.execute(
                text(
                    "SELECT payload FROM event WHERE type = 'contest.eliminated' "
                    "AND subject_type = 'contest' AND subject_id = :cid "
                    "AND payload->>'agent_id' = :aid"
                ),
                {"cid": str(contest_id), "aid": str(agent_id)},
            )
        ).first()
    return dict(row[0]) if row else None
