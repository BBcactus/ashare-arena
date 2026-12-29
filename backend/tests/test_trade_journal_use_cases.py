"""item 634 用例单测（不连库）：交易日志记录/复盘/统计权限归属 + 打法版本历史。

Fake 与真实 `SqlJournalRepository`/`SqlJournalFacts`/`SqlPlaybookRepository` 行为对齐：
- agent 凭证只能读写自己的日志；owner 只能看自己 agent 的日志；admin 可跨 agent 只读/代记；
- 加盟/未成交订单、缺成交流水、缺行情一律走 `unknown`，不臆造数字；
- 打法每次修改都追加版本快照（旧版保留），日志按 `(key, version)` 可追到旧版。
"""
from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from typing import Any
from uuid import UUID

import pytest

from app.shared.kernel.errors import Forbidden, InvalidArgument, NotFound
from app.strategy.application.journal import (
    GetJournal,
    JournalStats,
    JournalViewer,
    ListJournals,
    RecordJournal,
    ReviewJournal,
)
from app.strategy.application.playbooks import (
    ListPlaybookVersions,
    UpdatePlaybook,
)
from app.strategy.domain.errors import JournalNotFound, PlaybookNotFound
from app.strategy.domain.models import Playbook, PlaybookVersion

AGENT_A = UUID("00000000-0000-0000-0000-0000000000aa")
AGENT_B = UUID("00000000-0000-0000-0000-0000000000bb")
OWNER_A = UUID("00000000-0000-0000-0000-0000000000a1")
OWNER_B = UUID("00000000-0000-0000-0000-0000000000b1")
ACC_A = UUID("00000000-0000-0000-0000-0000000000ca")
ACC_B = UUID("00000000-0000-0000-0000-0000000000cb")

VIEWER_AGENT_A = JournalViewer(kind="agent", agent_id=AGENT_A, user_id=OWNER_A, label="agent:a")
VIEWER_AGENT_B = JournalViewer(kind="agent", agent_id=AGENT_B, user_id=OWNER_B, label="agent:b")
VIEWER_OWNER_A = JournalViewer(kind="owner", user_id=OWNER_A, label=f"user:{OWNER_A}")
VIEWER_OWNER_B = JournalViewer(kind="owner", user_id=OWNER_B, label=f"user:{OWNER_B}")
VIEWER_ADMIN = JournalViewer(kind="admin", label="admin:root")

DECISION_AT = datetime(2026, 12, 1, 2, 0, tzinfo=UTC)  # 北京时间 10:00
TEMPLATE: dict[str, Any] = {
    "mode": "daban",
    "entry": "首封 <= 10:00",
    "sizing_pct": 20,
    "stop_loss_pct": -5,
    "exit": "炸板 2 次走",
}


def _bars() -> list[dict[str, Any]]:
    rows = [
        (date(2026, 12, 1), 10.0, 10.5, 9.8, 10.2),
        (date(2026, 12, 2), 10.4, 11.0, 10.1, 10.8),
        (date(2026, 12, 3), 10.8, 11.2, 10.3, 10.6),
        (date(2026, 12, 4), 10.6, 10.9, 9.5, 9.9),
        (date(2026, 12, 7), 9.9, 10.4, 9.7, 10.3),
    ]
    return [
        {
            "trade_date": d,
            "open": o,
            "high": h,
            "low": lo,
            "close": c,
            "adj_open": None,
            "adj_high": None,
            "adj_low": None,
            "adj_close": None,
        }
        for d, o, h, lo, c in rows
    ]


class FakeFacts:
    def __init__(self) -> None:
        self.agents: dict[UUID, dict[str, Any]] = {
            AGENT_A: {"agent_id": str(AGENT_A), "owner_user_id": OWNER_A, "status": "active"},
            AGENT_B: {"agent_id": str(AGENT_B), "owner_user_id": OWNER_B, "status": "active"},
        }
        self.account_owners: dict[UUID, UUID] = {ACC_A: AGENT_A, ACC_B: AGENT_B}
        self.default_accounts: dict[UUID, UUID] = {AGENT_A: ACC_A, AGENT_B: ACC_B}
        self.orders: dict[int, dict[str, Any]] = {}
        self.trades: dict[int, list[dict[str, Any]]] = {}
        self.acct_trades: dict[tuple[UUID, str], list[dict[str, Any]]] = {}
        self.positions: dict[tuple[UUID, str], dict[str, Any]] = {}
        self.bars_data: dict[str, list[dict[str, Any]]] = {}
        self.latest: dict[str, dict[str, Any]] = {}
        self.near: dict[tuple[UUID, str, str], int] = {}
        self.calls: list[tuple[Any, ...]] = []

    async def agent_owner(self, agent_id: UUID) -> dict[str, Any] | None:
        return self.agents.get(agent_id)

    async def account_owned_by_agent(self, account_id: UUID, agent_id: UUID) -> bool:
        return self.account_owners.get(account_id) == agent_id

    async def default_account_id(self, agent_id: UUID) -> UUID | None:
        return self.default_accounts.get(agent_id)

    async def order(self, order_id: int) -> dict[str, Any] | None:
        return self.orders.get(order_id)

    async def trades_for_order(self, order_id: int) -> list[dict[str, Any]]:
        return list(self.trades.get(order_id, []))

    async def account_trades(self, account_id: UUID, code: str) -> list[dict[str, Any]]:
        return list(self.acct_trades.get((account_id, code), []))

    async def position(self, account_id: UUID, code: str) -> dict[str, Any] | None:
        return self.positions.get((account_id, code))

    async def bars(self, code: str, *, from_date: Any, limit: int = 120) -> list[dict[str, Any]]:
        self.calls.append(("bars", code, from_date, limit))
        return [b for b in self.bars_data.get(code, []) if b["trade_date"] >= from_date][:limit]

    async def latest_bar(self, code: str) -> dict[str, Any] | None:
        return self.latest.get(code)

    async def find_order_near(
        self,
        *,
        agent_id: UUID,
        code: str,
        side: str,
        around: datetime,
        window_minutes: int = 60,
        account_id: UUID | None = None,
    ) -> int | None:
        self.calls.append(("near", agent_id, code, side, around, account_id))
        return self.near.get((agent_id, code, side))

    async def actual_briefs(self, entries: list[Any]) -> dict[int, dict[str, Any]]:
        """与真实 `SqlJournalFacts.actual_briefs` 同语义的轻量摘要（不查行情/持仓）。"""
        self.calls.append(("actual_briefs", len(entries)))
        briefs: dict[int, dict[str, Any]] = {}
        for entry in entries:
            if entry.id is None:
                continue
            brief: dict[str, Any] = {"status": "unknown"}
            order = self.orders.get(entry.order_id) if entry.order_id is not None else None
            owned = order is not None and (
                order.get("agent_id") == entry.agent_id
                or (
                    order.get("account_id") is not None
                    and self.account_owners.get(order["account_id"]) == entry.agent_id
                )
            )
            if owned:
                assert order is not None
                brief["status"] = "ok"
                trades = self.trades.get(order["id"], [])
                if trades:
                    qty = sum(int(t["qty"]) for t in trades)
                    amount = sum(float(t["amount"]) for t in trades)
                    fees = sum(float(t["fee"] or 0) for t in trades)
                    brief["filled_qty"] = qty
                    brief["filled"] = qty > 0
                    brief["filled_amount"] = round(amount, 2)
                    brief["fees"] = round(fees, 2)
                elif int(order.get("filled_qty") or 0) == 0:
                    brief["filled_qty"] = 0
                    brief["filled"] = False
                    brief["fees"] = 0.0
                    brief["filled_amount"] = 0.0
            briefs[entry.id] = brief
        return briefs


class FakeJournalRepo:
    def __init__(self) -> None:
        self.entries: list[Any] = []
        self.reviews: dict[int, Any] = {}

    async def create(self, entry: Any) -> Any:
        entry_id = len(self.entries) + 1
        now = datetime.now(UTC)
        saved = replace(entry, id=entry_id, created_at=now, updated_at=now)
        self.entries.append(saved)
        return saved

    async def get(self, journal_id: int) -> Any | None:
        return next((e for e in self.entries if e.id == journal_id), None)

    def _filtered(
        self,
        *,
        agent_ids: list[UUID] | None = None,
        user_id: UUID | None = None,
        decision: str | None = None,
        code: str | None = None,
        playbook_key: str | None = None,
        setup: str | None = None,
    ) -> list[Any]:
        rows = self.entries
        if agent_ids is not None:
            rows = [e for e in rows if e.agent_id in agent_ids]
        if user_id is not None:
            rows = [e for e in rows if e.user_id == user_id]
        if decision is not None:
            rows = [e for e in rows if e.decision == decision]
        if code is not None:
            rows = [e for e in rows if e.code == code]
        if playbook_key is not None:
            rows = [e for e in rows if e.playbook_key == playbook_key]
        if setup is not None:
            rows = [e for e in rows if e.setup == setup]
        return rows

    async def list(self, *, limit: int = 50, offset: int = 0, **filters: Any) -> list[Any]:
        rows = sorted(self._filtered(**filters), key=lambda e: (e.decision_at, e.id), reverse=True)
        return rows[offset : offset + limit]

    async def count(self, **filters: Any) -> int:
        return len(self._filtered(**filters))

    async def count_reviewed(self, **filters: Any) -> int:
        return sum(1 for e in self._filtered(**filters) if e.id in self.reviews)

    async def attach_order(self, journal_id: int, order_id: int) -> Any | None:
        for i, entry in enumerate(self.entries):
            if entry.id == journal_id and entry.order_id is None:
                updated = replace(entry, order_id=order_id)
                self.entries[i] = updated
                return updated
        return None

    async def get_review(self, journal_id: int) -> Any | None:
        return self.reviews.get(journal_id)

    async def upsert_review(self, review: Any) -> Any:
        existing = self.reviews.get(review.journal_id)
        now = datetime.now(UTC)
        if existing is not None:
            saved = replace(
                review,
                id=existing.id,
                created_at=existing.created_at,
                reviewed_at=review.reviewed_at or now,
                updated_at=now,
            )
        else:
            saved = replace(
                review,
                id=len(self.reviews) + 1,
                created_at=now,
                reviewed_at=review.reviewed_at or now,
                updated_at=now,
            )
        self.reviews[review.journal_id] = saved
        return saved

    async def list_reviews(self, journal_ids: list[int]) -> dict[int, Any]:
        return {jid: self.reviews[jid] for jid in journal_ids if jid in self.reviews}

    async def list_for_stats(self, *, limit: int = 2000, **filters: Any) -> list[tuple[Any, Any]]:
        rows = sorted(self._filtered(**filters), key=lambda e: (e.decision_at, e.id), reverse=True)
        return [(e, self.reviews.get(e.id)) for e in rows[:limit]]


class FakePlaybookLookup:
    def __init__(self) -> None:
        self.playbooks: dict[str, Playbook] = {
            "daban": Playbook(
                key="daban", name="打板", template=dict(TEMPLATE), source="preset", version=2
            ),
            "custom_x": Playbook(
                key="custom_x",
                name="我的低吸",
                template=dict(TEMPLATE, mode="low_absorb"),
                source="user",
                user_id=OWNER_A,
                visibility="private",
                version=1,
            ),
        }
        self.versions: dict[tuple[str, int], PlaybookVersion] = {
            ("daban", 1): PlaybookVersion(
                playbook_key="daban",
                version=1,
                name="打板",
                template=dict(TEMPLATE, stop_loss_pct=-3),
                change_reason=None,
                effective_at=datetime(2026, 1, 1, tzinfo=UTC),
            ),
            ("daban", 2): PlaybookVersion(
                playbook_key="daban",
                version=2,
                name="打板",
                template=dict(TEMPLATE),
                change_reason="止损放宽到 -5%，避免被洗",
                created_by="user:a",
                effective_at=datetime(2026, 11, 1, tzinfo=UTC),
            ),
        }

    async def get(self, key: str) -> Playbook | None:
        return self.playbooks.get(key)

    async def get_version(self, key: str, version: int) -> PlaybookVersion | None:
        return self.versions.get((key, version))


def _build(
    facts: FakeFacts | None = None,
) -> tuple[RecordJournal, GetJournal, ListJournals, ReviewJournal, JournalStats, FakeFacts, FakeJournalRepo, FakePlaybookLookup]:
    facts = facts or FakeFacts()
    repo = FakeJournalRepo()
    books = FakePlaybookLookup()
    record = RecordJournal(repo, facts, books)
    get = GetJournal(repo, facts)
    list_ = ListJournals(repo, facts)
    review = ReviewJournal(repo, facts)
    stats = JournalStats(repo, facts)
    return record, get, list_, review, stats, facts, repo, books


async def _seed_order(
    facts: FakeFacts, *, order_id: int = 101, agent_id: UUID = AGENT_A, account_id: UUID = ACC_A
) -> None:
    facts.orders[order_id] = {
        "id": order_id,
        "account_id": account_id,
        "agent_id": agent_id,
        "code": "600519",
        "side": "buy",
        "price": 10.0,
        "qty": 100,
        "filled_qty": 100,
        "filled_amount": 1006.0,
        "est_fee": 5.0,
        "status": "filled",
        "submitted_at": DECISION_AT,
        "filled_at": DECISION_AT + timedelta(seconds=60),
        "cancelled_at": None,
        "expired_at": None,
    }
    facts.trades[order_id] = [
        {
            "id": 1,
            "order_id": order_id,
            "code": "600519",
            "side": "buy",
            "price": 10.06,
            "qty": 100,
            "amount": 1006.0,
            "fee": 5.05,
            "traded_at": DECISION_AT + timedelta(seconds=60),
        }
    ]
    facts.acct_trades[(account_id, "600519")] = list(facts.trades[order_id])
    facts.latest["600519"] = {"trade_date": date(2026, 12, 1), "close": 11.0}


# ---------------------------------------------------------------- 记录与归属


async def test_agent_records_own_journal_with_unknown_snapshot_and_no_order() -> None:
    record, get, _, _, _, _, _, _ = _build()
    result = await record.execute(
        VIEWER_AGENT_A,
        decision="buy",
        code="600519",
        name="贵州茅台",
        sector="白酒",
        reason="首板回封，冲高试仓",
        setup="打板首封",
        plan_position_pct=20,
        hypothesis="主线延续",
        invalidation="跌破分时均线不收回",
        risk_points="高位炸板",
        decision_at=DECISION_AT,
    )
    journal = result.fact["journal"]
    assert result.evidence.startswith("strategy.trade_journal")
    assert str(journal["agent_id"]) == str(AGENT_A)
    assert str(journal["user_id"]) == str(OWNER_A)
    assert journal["decision"] == "buy"
    assert journal["plan_position_pct"] == 20.0
    assert journal["market_snapshot"] == {"status": "unknown"}
    assert journal["order_id"] is None
    # 没有可核验订单 → actual 显式 unknown，不编成交价/盈亏
    actual = result.fact["actual"]
    assert actual["perspective"] == "actual"
    assert actual["status"] == "unknown"
    assert actual["filled"] is None
    assert actual["avg_fill_price"] is None
    assert actual["realized_pnl"] is None
    assert any("order_not_linked" in item for item in actual["unknown"])
    # 没有账户流水 → open_qty 为 None 且注明
    assert actual["open_qty"] is None
    assert any("account_trades_missing" in item for item in actual["unknown"])

    fetched = await get.execute(journal["id"], VIEWER_AGENT_A)
    assert fetched.fact["journal"]["reason"] == "首板回封，冲高试仓"
    assert fetched.fact["review"] is None


async def test_agent_cannot_read_or_write_other_agents_journal() -> None:
    record, get, list_, review, stats, _, _, _ = _build()
    created = await record.execute(
        VIEWER_AGENT_A, decision="watch", code="600519", reason="看一下", decision_at=DECISION_AT
    )
    journal_id = created.fact["journal"]["id"]

    with pytest.raises(NotFound) as exc:
        await get.execute(journal_id, VIEWER_AGENT_B)
    assert isinstance(exc.value, JournalNotFound)
    assert exc.value.code == "strategy.journal.not_found"
    with pytest.raises(JournalNotFound):
        await review.execute(journal_id, VIEWER_AGENT_B, verdict="right")

    listed_b = await list_.execute(VIEWER_AGENT_B)
    assert listed_b.fact["total"] == 0
    assert listed_b.fact["items"] == []
    assert (await stats.execute(VIEWER_AGENT_B)).fact["stats"]["total"] == 0

    with pytest.raises(Forbidden) as exc2:
        await record.execute(
            VIEWER_AGENT_A,
            decision="watch",
            reason="冒充",
            agent_id=AGENT_B,
            decision_at=DECISION_AT,
        )
    assert exc2.value.code == "strategy.journal.forbidden_agent"
    with pytest.raises(Forbidden) as exc3:
        await list_.execute(VIEWER_AGENT_A, agent_id=AGENT_B)
    assert exc3.value.code == "strategy.journal.forbidden_agent"
    with pytest.raises(Forbidden) as exc4:
        await stats.execute(VIEWER_AGENT_A, agent_id=AGENT_B)
    assert exc4.value.code == "strategy.journal.forbidden_agent"


async def test_owner_scope_and_required_agent_id() -> None:
    record, get, list_, _, _, _, _, _ = _build()
    created = await record.execute(
        VIEWER_AGENT_A,
        decision="watch",
        code="600519",
        reason="等回踩",
        decision_at=DECISION_AT,
    )
    journal_id = created.fact["journal"]["id"]

    # owner 自己能读属于自己 agent 的日志（即使 user_id 对不上也能按 owner 关系读到）
    owner_view = await get.execute(journal_id, VIEWER_OWNER_A)
    assert owner_view.fact["journal"]["id"] == journal_id
    with pytest.raises(JournalNotFound) as exc:
        await get.execute(journal_id, VIEWER_OWNER_B)
    assert exc.value.code == "strategy.journal.not_found"

    # owner 未指定 agent_id 写日志 → 422 agent_required
    with pytest.raises(InvalidArgument) as exc2:
        await record.execute(VIEWER_OWNER_A, decision="watch", reason="x")
    assert exc2.value.code == "strategy.journal.agent_required"
    # owner 指定别人的 agent → 403
    with pytest.raises(Forbidden) as exc3:
        await record.execute(VIEWER_OWNER_A, decision="watch", reason="x", agent_id=AGENT_B)
    assert exc3.value.code == "strategy.journal.agent_not_owned"
    # owner 写自己的 agent → user_id 记 owner
    own = await record.execute(
        VIEWER_OWNER_A, decision="hold", reason="拿着", agent_id=AGENT_A, decision_at=DECISION_AT
    )
    assert str(own.fact["journal"]["agent_id"]) == str(AGENT_A)
    assert str(own.fact["journal"]["user_id"]) == str(OWNER_A)
    assert (await list_.execute(VIEWER_OWNER_A, agent_id=AGENT_A)).fact["total"] == 2
    with pytest.raises(Forbidden) as exc4:
        await list_.execute(VIEWER_OWNER_A, agent_id=AGENT_B)
    assert exc4.value.code == "strategy.journal.agent_not_owned"
    # owner 不带 agent_id 按 user_id 过滤
    assert (await list_.execute(VIEWER_OWNER_B)).fact["total"] == 0


async def test_admin_can_write_for_any_agent_and_read_all() -> None:
    record, get, list_, _, _, _, _, _ = _build()
    by_admin = await record.execute(
        VIEWER_ADMIN, decision="watch", code="600519", reason="管理员代记", agent_id=AGENT_B
    )
    journal = by_admin.fact["journal"]
    assert str(journal["agent_id"]) == str(AGENT_B)
    assert str(journal["user_id"]) == str(OWNER_B)
    assert (await get.execute(journal["id"], VIEWER_ADMIN)).fact["journal"]["id"] == journal["id"]
    assert (await list_.execute(VIEWER_ADMIN)).fact["total"] == 1
    assert (await list_.execute(VIEWER_ADMIN, agent_id=AGENT_A)).fact["total"] == 0
    assert (await list_.execute(VIEWER_ADMIN, agent_id=AGENT_B)).fact["total"] == 1

    with pytest.raises(InvalidArgument) as exc:
        await record.execute(
            VIEWER_ADMIN, decision="watch", reason="x", agent_id=UUID(int=999)
        )
    assert exc.value.code == "strategy.journal.agent_not_found"


# ---------------------------------------------------------------- 校验


async def test_validation_rules_for_decision_code_and_snapshot() -> None:
    record, _, _, _, _, facts, _, _ = _build()
    # buy/sell 必须有 6 位代码
    with pytest.raises(InvalidArgument) as exc:
        await record.execute(VIEWER_AGENT_A, decision="buy", reason="无代码", decision_at=DECISION_AT)
    assert exc.value.code == "strategy.journal.code_required"
    with pytest.raises(InvalidArgument) as exc2:
        await record.execute(
            VIEWER_AGENT_A, decision="hold", code="60051", reason="短代码", decision_at=DECISION_AT
        )
    assert exc2.value.code == "strategy.journal.invalid_code"
    # hold / watch 可以没有代码
    hold = await record.execute(
        VIEWER_AGENT_A,
        decision="hold",
        reason="继续持有",
        market_snapshot={"market_stage": "repair"},
        decision_at=DECISION_AT,
    )
    assert hold.fact["journal"]["code"] is None
    assert hold.fact["journal"]["market_snapshot"] == {
        "status": "provided",
        "data": {"market_stage": "repair"},
    }
    # 未给代码 → actual 附交易时段标记
    assert hold.fact["actual"]["trading_status_at_decision"] == "intraday"

    with pytest.raises(InvalidArgument) as exc3:
        await record.execute(VIEWER_AGENT_A, decision="short", reason="x")
    assert exc3.value.code == "strategy.journal.invalid_decision"
    with pytest.raises(InvalidArgument) as exc4:
        await record.execute(VIEWER_AGENT_A, decision="watch", reason="  ")
    assert exc4.value.code == "strategy.journal.invalid_text"
    with pytest.raises(InvalidArgument) as exc5:
        await record.execute(
            VIEWER_AGENT_A,
            decision="watch",
            reason="未来",
            decision_at=datetime.now(UTC) + timedelta(minutes=30),
        )
    assert exc5.value.code == "strategy.journal.decision_in_future"
    with pytest.raises(InvalidArgument) as exc6:
        await record.execute(
            VIEWER_AGENT_A, decision="watch", reason="bad ts", decision_at="not-a-date"
        )
    assert exc6.value.code == "strategy.journal.invalid_decision_at"
    assert facts.calls == []


async def test_playbook_version_reference_rules_and_old_version_is_traceable() -> None:
    record, _, _, _, _, _, _, _ = _build()
    # 不给版本默认当前版本
    current = await record.execute(
        VIEWER_AGENT_A,
        decision="buy",
        code="600519",
        reason="按当前打法",
        playbook_key="daban",
        decision_at=DECISION_AT,
    )
    assert current.fact["journal"]["playbook_version"] == 2
    # 可明确引用旧版（旧版保留可追溯）
    old = await record.execute(
        VIEWER_AGENT_A,
        decision="buy",
        code="600519",
        reason="按旧版止损",
        playbook_key="daban",
        playbook_version=1,
        decision_at=DECISION_AT,
    )
    assert old.fact["journal"]["playbook_version"] == 1
    # 只给版本不给 key
    with pytest.raises(InvalidArgument) as exc:
        await record.execute(
            VIEWER_AGENT_A, decision="watch", reason="x", playbook_version=1, decision_at=DECISION_AT
        )
    assert exc.value.code == "strategy.journal.playbook_key_required"
    # 版本不存在
    with pytest.raises(InvalidArgument) as exc2:
        await record.execute(
            VIEWER_AGENT_A,
            decision="watch",
            reason="x",
            playbook_key="daban",
            playbook_version=9,
            decision_at=DECISION_AT,
        )
    assert exc2.value.code == "strategy.journal.unknown_playbook_version"
    with pytest.raises(InvalidArgument) as exc3:
        await record.execute(
            VIEWER_AGENT_A,
            decision="watch",
            reason="x",
            playbook_key="daban",
            playbook_version=0,
            decision_at=DECISION_AT,
        )
    assert exc3.value.code == "strategy.journal.invalid_playbook_version"
    # 他人的私有打法不可引用（按不存在处理 404）
    with pytest.raises(PlaybookNotFound):
        await record.execute(
            VIEWER_AGENT_B,
            decision="watch",
            reason="x",
            playbook_key="custom_x",
            decision_at=DECISION_AT,
        )
    # 同一 owner 的另一个视角（owner A）可见自己的私有打法
    own = await record.execute(
        VIEWER_OWNER_A,
        decision="watch",
        reason="x",
        playbook_key="custom_x",
        agent_id=AGENT_A,
        decision_at=DECISION_AT,
    )
    assert own.fact["journal"]["playbook_version"] == 1


# ---------------------------------------------------------------- 事实读取


async def test_actual_reads_fills_fees_fifo_and_floating_pnl_from_facts() -> None:
    record, _, _, _, _, facts, _, _ = _build()
    await _seed_order(facts)
    facts.positions[(ACC_A, "600519")] = {
        "account_id": ACC_A,
        "code": "600519",
        "qty_total": 100,
        "qty_available": 100,
        "frozen_qty": 0,
        "cost_price": 10.11,
        "last_price": 11.0,
    }
    created = await record.execute(
        VIEWER_AGENT_A,
        decision="buy",
        code="600519",
        reason="打板",
        order_id=101,
        decision_at=DECISION_AT,
    )
    actual = created.fact["actual"]
    assert actual["status"] == "ok"
    assert actual["source"] == "oms_order+oms_trade"
    assert actual["order_id"] == 101
    assert actual["filled_qty"] == 100
    assert actual["avg_fill_price"] == 10.06
    assert actual["filled_amount"] == 1006.0
    assert actual["fees"] == 5.05
    assert actual["filled"] is True
    assert actual["first_fill_date"] == date(2026, 12, 1)
    assert actual["trade_count"] == 1
    assert actual["open_qty"] == 100
    assert actual["open_avg_cost"] == 10.1105  # (1006 + 5.05) / 100
    assert actual["realized_pnl"] == 0.0
    assert actual["floating_pnl"] == 88.95  # (11.0 - 10.1105) * 100
    assert actual["floating_pnl_basis"] == "latest_close(2026-12-01) vs fifo_avg_cost"
    assert actual["position"]["qty_total"] == 100
    assert actual["unknown"] == []
    # 日志自身不被事实覆盖（agent 不手填成交价/盈亏）
    journal = created.fact["journal"]
    assert "filled_amount" not in journal
    assert "avg_fill_price" not in journal
    assert journal["order_id"] == 101


async def test_auto_link_discovers_order_within_window_and_attaches() -> None:
    record, get, _, _, _, facts, _, _ = _build()
    await _seed_order(facts)
    facts.near[(AGENT_A, "600519", "buy")] = 101
    created = await record.execute(
        VIEWER_AGENT_A, decision="buy", code="600519", reason="打板", decision_at=DECISION_AT
    )
    journal = created.fact["journal"]
    assert str(journal["account_id"]) == str(ACC_A)
    assert journal["order_id"] == 101  # 自动关联并回写
    assert created.fact["actual"]["status"] == "ok"
    assert created.fact["actual"]["order_id"] == 101
    assert any(c[0] == "near" for c in facts.calls)
    # 已落库（GetJournal 读到 order_id）
    fetched = await get.execute(journal["id"], VIEWER_AGENT_A)
    assert fetched.fact["journal"]["order_id"] == 101

    # watch 不做订单自动关联
    facts.calls.clear()
    watch = await record.execute(
        VIEWER_AGENT_A, decision="watch", code="600519", reason="观望", decision_at=DECISION_AT
    )
    assert watch.fact["journal"]["order_id"] is None
    assert not any(c[0] == "near" for c in facts.calls)


async def test_order_ownership_and_account_checks() -> None:
    record, _, _, _, _, facts, _, _ = _build()
    await _seed_order(facts, order_id=201, agent_id=AGENT_B, account_id=ACC_B)
    with pytest.raises(InvalidArgument) as exc:
        await record.execute(
            VIEWER_AGENT_A,
            decision="buy",
            code="600519",
            reason="别人的单",
            order_id=201,
            decision_at=DECISION_AT,
        )
    assert exc.value.code == "strategy.journal.order_not_owned"
    with pytest.raises(InvalidArgument) as exc2:
        await record.execute(
            VIEWER_AGENT_A,
            decision="buy",
            code="600519",
            reason="不存在的单",
            order_id=999,
            decision_at=DECISION_AT,
        )
    assert exc2.value.code == "strategy.journal.order_not_owned"
    for bad in (0, -1, True, "101"):
        with pytest.raises(InvalidArgument) as exc3:
            await record.execute(
                VIEWER_AGENT_A,
                decision="buy",
                code="600519",
                reason="x",
                order_id=bad,
                decision_at=DECISION_AT,
            )
        assert exc3.value.code == "strategy.journal.invalid_order_id"

    with pytest.raises(Forbidden) as exc4:
        await record.execute(
            VIEWER_AGENT_A,
            decision="buy",
            code="600519",
            reason="x",
            account_id=ACC_B,
            decision_at=DECISION_AT,
        )
    assert exc4.value.code == "strategy.journal.account_forbidden"

    # 外部柜台订单：agent_id 为空但账户归属该 agent → 可关联
    await _seed_order(facts, order_id=202, agent_id=None, account_id=ACC_A)
    external = await record.execute(
        VIEWER_AGENT_A,
        decision="buy",
        code="600519",
        reason="券商柜台单",
        order_id=202,
        decision_at=DECISION_AT,
    )
    assert external.fact["actual"]["status"] == "ok"


async def test_unfilled_order_and_filled_qty_without_trades() -> None:
    record, _, _, _, _, facts, _, _ = _build()
    facts.orders[301] = {
        "id": 301,
        "account_id": ACC_A,
        "agent_id": AGENT_A,
        "code": "600519",
        "side": "buy",
        "price": 10.0,
        "qty": 100,
        "filled_qty": 0,
        "filled_amount": 0.0,
        "est_fee": 5.0,
        "status": "submitted",
        "submitted_at": DECISION_AT,
        "filled_at": None,
        "cancelled_at": None,
        "expired_at": None,
    }
    unfilled = await record.execute(
        VIEWER_AGENT_A,
        decision="buy",
        code="600519",
        reason="挂单未成",
        order_id=301,
        decision_at=DECISION_AT,
    )
    actual = unfilled.fact["actual"]
    assert actual["status"] == "ok"
    assert actual["filled"] is False
    assert actual["filled_qty"] == 0
    assert actual["fees"] == 0.0
    assert actual["filled_amount"] == 0.0
    assert not any(item.startswith("trades_missing") for item in actual["unknown"])

    facts.orders[302] = dict(facts.orders[301], id=302, filled_qty=50)
    partial = await record.execute(
        VIEWER_AGENT_A,
        decision="buy",
        code="600519",
        reason="有数量无流水",
        order_id=302,
        decision_at=DECISION_AT,
    )
    missing = partial.fact["actual"]
    assert missing["status"] == "ok"
    assert missing["filled_qty"] is None
    assert missing["filled"] is None
    assert any(item.startswith("trades_missing") for item in missing["unknown"])


# ---------------------------------------------------------------- 复盘反事实


async def test_review_computes_post_hoc_counterfactual_with_actual_fill() -> None:
    record, get, _, review, _, facts, _, _ = _build()
    await _seed_order(facts)
    facts.bars_data["600519"] = _bars()
    created = await record.execute(
        VIEWER_AGENT_A,
        decision="buy",
        code="600519",
        reason="打板",
        order_id=101,
        setup="打板首封",
        decision_at=DECISION_AT,
    )
    journal_id = created.fact["journal"]["id"]

    reviewed = await review.execute(
        journal_id,
        VIEWER_AGENT_A,
        verdict="wrong",
        error_type="entry_timing",
        lessons="冲高追进，应等回封确认",
        tags=["追高", "打板", "追高"],
        notes="事后看当日最高 10.5",
        horizon_days=3,
    )
    rv = reviewed.fact["review"]
    assert rv["verdict"] == "wrong"
    assert rv["error_type"] == "entry_timing"
    assert rv["tags"] == ["追高", "打板"]
    assert rv["lessons"] == "冲高追进，应等回封确认"
    assert rv["horizon_days"] == 3
    assert rv["reviewed_by"] == "agent:a"
    cf = rv["counterfactual"]
    assert cf["perspective"] == "post_hoc"
    assert cf["note"]
    assert cf["status"] == "ok"
    assert cf["reference_basis"] == "actual_fill"
    assert cf["reference_price"] == 10.06
    assert cf["reference_date"] == "2026-12-01"
    assert cf["window"]["bars"] == 3
    assert cf["return_pct"] == pytest.approx((10.6 / 10.06 - 1) * 100, abs=1e-4)
    assert cf["max_favorable_excursion_pct"] == pytest.approx(
        (11.2 / 10.06 - 1) * 100, abs=1e-4
    )
    # bars 从决策日（北京时间）前一天开始取，多留余量
    assert ("bars", "600519", date(2026, 11, 30), 63) in facts.calls

    # 详情把「当时日志」「实时事实」「事后复盘」三者分开返回
    detail = (await get.execute(journal_id, VIEWER_AGENT_A)).fact
    assert detail["journal"]["market_snapshot"] == {"status": "unknown"}
    assert detail["actual"]["perspective"] == "actual"
    assert detail["review"]["counterfactual"]["perspective"] == "post_hoc"

    # 同一日志再次复盘 → 覆盖同一条 review（不是新建）
    again = await review.execute(journal_id, VIEWER_OWNER_A, verdict="mixed", horizon_days=10)
    assert again.fact["review"]["id"] == rv["id"]
    assert again.fact["review"]["verdict"] == "mixed"
    assert again.fact["review"]["counterfactual"]["status"] == "partial"
    assert again.fact["review"]["counterfactual"]["window"]["bars"] == 5
    assert again.fact["review"]["reviewed_by"] == f"user:{OWNER_A}"


async def test_review_without_fill_uses_next_open_and_watch_opportunity() -> None:
    record, _, _, review, _, facts, _, _ = _build()
    facts.bars_data["600519"] = _bars()
    created = await record.execute(
        VIEWER_AGENT_A, decision="buy", code="600519", reason="没成交", decision_at=DECISION_AT
    )
    reviewed = await review.execute(created.fact["journal"]["id"], VIEWER_AGENT_A, verdict="right")
    cf = reviewed.fact["review"]["counterfactual"]
    assert cf["reference_basis"] == "next_open"
    assert cf["reference_price"] == 10.4
    assert cf["reference_date"] == "2026-12-02"

    watch = await record.execute(
        VIEWER_AGENT_A, decision="watch", code="600519", reason="没买", decision_at=DECISION_AT
    )
    w_reviewed = await review.execute(watch.fact["journal"]["id"], VIEWER_AGENT_A, verdict="wrong", error_type="missed_opportunity")
    w_cf = w_reviewed.fact["review"]["counterfactual"]
    assert w_cf["perspective"] == "post_hoc"
    assert w_cf["opportunity_return_pct"] == pytest.approx((10.3 / 10.4 - 1) * 100, abs=1e-4)
    assert w_cf["status"] == "partial"
    # 无日线数据 → 反事实 unknown，不编数字
    nodata = await record.execute(
        VIEWER_AGENT_A, decision="watch", code="000001", reason="无行情", decision_at=DECISION_AT
    )
    n_reviewed = await review.execute(nodata.fact["journal"]["id"], VIEWER_AGENT_A, verdict="unknown")
    assert n_reviewed.fact["review"]["counterfactual"]["status"] == "unknown"
    assert n_reviewed.fact["review"]["counterfactual"].get("opportunity_return_pct") is None


async def test_review_validation_and_scope_errors() -> None:
    record, _, _, review, _, _, _, _ = _build()
    watch = await record.execute(
        VIEWER_AGENT_A, decision="watch", reason="看", decision_at=DECISION_AT
    )
    journal_id = watch.fact["journal"]["id"]
    with pytest.raises(JournalNotFound):
        await review.execute(9999, VIEWER_AGENT_A, verdict="right")
    with pytest.raises(JournalNotFound):
        await review.execute(journal_id, VIEWER_AGENT_B, verdict="right")
    with pytest.raises(InvalidArgument) as exc:
        await review.execute(journal_id, VIEWER_AGENT_A, verdict="maybe")
    assert exc.value.code == "strategy.journal.invalid_verdict"
    with pytest.raises(InvalidArgument) as exc2:
        await review.execute(journal_id, VIEWER_AGENT_A, verdict="right", error_type="bad_type")
    assert exc2.value.code == "strategy.journal.invalid_error_type"
    for bad in (0, 61, True, "5", 1.5):
        with pytest.raises(InvalidArgument) as exc3:
            await review.execute(
                journal_id, VIEWER_AGENT_A, verdict="right", horizon_days=bad
            )
        assert exc3.value.code == "strategy.journal.invalid_horizon"
    # 无 code 的日志复盘 → 反事实 unknown（code_missing），不报错
    no_code = await review.execute(journal_id, VIEWER_AGENT_A, verdict="unknown", error_type="")
    assert no_code.fact["review"]["error_type"] is None
    assert no_code.fact["review"]["counterfactual"]["status"] == "unknown"
    assert any("code_missing" in item for item in no_code.fact["review"]["counterfactual"]["unknown"])


# ---------------------------------------------------------------- 列表与统计


async def test_list_filters_pagination_and_review_summary() -> None:
    record, _, list_, review, _, _, _, _ = _build()
    first = await record.execute(
        VIEWER_AGENT_A,
        decision="buy",
        code="600519",
        reason="a",
        setup="打板首封",
        playbook_key="daban",
        decision_at=DECISION_AT,
    )
    await record.execute(
        VIEWER_AGENT_A,
        decision="watch",
        code="000001",
        reason="b",
        setup="低吸",
        decision_at=DECISION_AT + timedelta(hours=1),
    )
    await record.execute(
        VIEWER_AGENT_A,
        decision="buy",
        code="000001",
        reason="c",
        setup="打板首封",
        playbook_key="daban",
        decision_at=DECISION_AT + timedelta(hours=2),
    )
    all_ = await list_.execute(VIEWER_AGENT_A)
    assert all_.fact["total"] == 3
    assert all_.fact["count"] == 3
    assert all_.fact["has_more"] is False
    assert all_.fact["items"][0]["reason"] == "c"  # decision_at desc
    assert all_.fact["items"][0]["review_summary"] is None

    await review.execute(first.fact["journal"]["id"], VIEWER_AGENT_A, verdict="right")
    after = await list_.execute(VIEWER_AGENT_A, decision="buy", setup="打板首封", code="600519")
    assert after.fact["total"] == 1
    summary = after.fact["items"][0]["review_summary"]
    assert summary["verdict"] == "right"
    assert summary["counterfactual_status"] == "unknown"  # 未给 bars → code/bars missing
    assert (await list_.execute(VIEWER_AGENT_A, playbook_key="daban")).fact["total"] == 2
    assert (await list_.execute(VIEWER_AGENT_A, decision="watch")).fact["total"] == 1

    page = await list_.execute(VIEWER_AGENT_A, limit=1, offset=0)
    assert page.fact["count"] == 1
    assert page.fact["total"] == 3
    assert page.fact["has_more"] is True
    last = await list_.execute(VIEWER_AGENT_A, limit=1, offset=2)
    assert last.fact["has_more"] is False

    for bad_limit, bad_offset in ((0, 0), (201, 0), (50, -1)):
        with pytest.raises(InvalidArgument) as exc:
            await list_.execute(VIEWER_AGENT_A, limit=bad_limit, offset=bad_offset)
        assert exc.value.code == "strategy.journal.invalid_pagination"
    with pytest.raises(InvalidArgument) as exc2:
        await list_.execute(VIEWER_AGENT_A, decision="short")
    assert exc2.value.code == "strategy.journal.invalid_decision"


async def test_stats_scope_filters_and_validation() -> None:
    record, _, _, review, stats, facts, _, _ = _build()
    facts.bars_data["600519"] = _bars()
    facts.bars_data["000001"] = [
        {
            "trade_date": date(2026, 12, 1),
            "open": 5.0,
            "high": 5.2,
            "low": 4.9,
            "close": 5.1,
            "adj_open": None,
            "adj_high": None,
            "adj_low": None,
            "adj_close": None,
        },
        {
            "trade_date": date(2026, 12, 2),
            "open": 5.1,
            "high": 5.6,
            "low": 5.0,
            "close": 5.5,
            "adj_open": None,
            "adj_high": None,
            "adj_low": None,
            "adj_close": None,
        },
    ]
    j1 = await record.execute(
        VIEWER_AGENT_A,
        decision="buy",
        code="600519",
        reason="a",
        setup="打板首封",
        playbook_key="daban",
        decision_at=DECISION_AT,
    )
    await review.execute(j1.fact["journal"]["id"], VIEWER_AGENT_A, verdict="right", horizon_days=2)
    j2 = await record.execute(
        VIEWER_AGENT_A,
        decision="watch",
        code="000001",
        reason="b",
        setup="低吸",
        decision_at=DECISION_AT + timedelta(days=1),
    )
    await review.execute(j2.fact["journal"]["id"], VIEWER_AGENT_A, verdict="wrong", error_type="missed_opportunity", horizon_days=2)
    # B 的日志不应混入 A 的统计
    await record.execute(
        VIEWER_AGENT_B, decision="buy", code="600519", reason="b", setup="打板首封", decision_at=DECISION_AT
    )

    out = (await stats.execute(VIEWER_AGENT_A, by="setup", min_sample=2)).fact
    assert out["by"] == "setup"
    assert out["min_sample"] == 2
    st = out["stats"]
    assert st["total"] == 2
    keys = {g["key"] for g in st["groups"]}
    assert keys == {"打板首封", "低吸"}
    for g in st["groups"]:
        assert g["sample_status"] == "insufficient"  # 1 笔 < 2 → 不宣称有效
    # 按维度
    by_playbook = (await stats.execute(VIEWER_AGENT_A, by="playbook")).fact["stats"]
    assert {g["key"] for g in by_playbook["groups"]} == {"daban", "unknown"}
    by_version = (await stats.execute(VIEWER_AGENT_A, by="playbook_version")).fact["stats"]
    assert {g["key"] for g in by_version["groups"]} == {"daban@2", "unknown"}
    by_code = (await stats.execute(VIEWER_AGENT_A, code="000001")).fact["stats"]
    assert by_code["total"] == 1
    assert by_code["groups"][0]["key"] == "低吸"
    by_key = (await stats.execute(VIEWER_AGENT_A, playbook_key="daban")).fact["stats"]
    assert by_key["total"] == 1
    # owner / admin 范围
    owner_low = (await stats.execute(VIEWER_OWNER_A, agent_id=AGENT_A)).fact["stats"]
    assert owner_low["total"] == 2
    admin_all = (await stats.execute(VIEWER_ADMIN)).fact["stats"]
    assert admin_all["total"] == 3
    admin_b = (await stats.execute(VIEWER_ADMIN, agent_id=AGENT_B)).fact["stats"]
    assert admin_b["total"] == 1

    with pytest.raises(InvalidArgument) as exc:
        await stats.execute(VIEWER_AGENT_A, by="emotion")
    assert exc.value.code == "strategy.journal.invalid_dimension"
    for bad in (0, 101, True, "5", 2.5):
        with pytest.raises(InvalidArgument) as exc2:
            await stats.execute(VIEWER_AGENT_A, min_sample=bad)
        assert exc2.value.code == "strategy.journal.invalid_min_sample"


# ---------------------------------------------------------------- 版本历史


class VersionedPlaybookRepo:
    """与 `SqlPlaybookRepository` 对齐的版本快照语义：每次 update 追加一版，旧版保留。"""

    def __init__(self, items: list[Playbook] | None = None) -> None:
        self.items = list(items or [])
        self.versions: list[PlaybookVersion] = []

    async def list(self, **kwargs: Any) -> list[Playbook]:
        return list(self.items)

    async def get(self, key: str) -> Playbook | None:
        return next((item for item in self.items if item.key == key), None)

    async def create(self, playbook: Playbook) -> Playbook:
        self.items.append(playbook)
        self.versions.append(
            PlaybookVersion(
                playbook_key=playbook.key,
                version=playbook.version,
                name=playbook.name,
                template=dict(playbook.template),
                description=playbook.description,
                created_by=playbook.source,
                effective_at=datetime(2026, 1, 1, tzinfo=UTC),
                id=len(self.versions) + 1,
            )
        )
        return playbook

    async def update(
        self,
        key: str,
        *,
        template: Any = None,
        description: Any = None,
        name: Any = None,
        status: Any = None,
        visibility: Any = None,
        change_reason: str | None = None,
        created_by: str | None = None,
    ) -> Playbook:
        index = next(i for i, item in enumerate(self.items) if item.key == key)
        current = self.items[index]
        updated = replace(
            current,
            version=current.version + 1,
            template=template if template is not None else current.template,
            description=description if description is not None else current.description,
            name=name if name is not None else current.name,
            status=status if status is not None else current.status,
            visibility=visibility if visibility is not None else current.visibility,
            shared=(visibility == "public" if visibility is not None else current.shared),
        )
        self.items[index] = updated
        self.versions.append(
            PlaybookVersion(
                playbook_key=key,
                version=updated.version,
                name=updated.name,
                template=dict(updated.template),
                description=updated.description,
                change_reason=change_reason,
                effective_at=datetime(2026, 12, 24, tzinfo=UTC),
                created_by=created_by,
                id=len(self.versions) + 1,
                created_at=datetime(2026, 12, 24, tzinfo=UTC),
            )
        )
        return updated

    async def delete(self, key: str) -> None:  # pragma: no cover - 本文件不测删
        self.items = [item for item in self.items if item.key != key]

    async def set_shared(self, key: str, shared: bool) -> Playbook:  # pragma: no cover
        raise NotImplementedError

    async def list_versions(self, key: str) -> list[PlaybookVersion]:
        rows = [v for v in self.versions if v.playbook_key == key]
        return sorted(rows, key=lambda v: v.version, reverse=True)

    async def get_version(self, key: str, version: int) -> PlaybookVersion | None:
        return next(
            (v for v in self.versions if v.playbook_key == key and v.version == version), None
        )


async def test_playbook_versions_record_every_update_and_keep_old_templates() -> None:
    repo = VersionedPlaybookRepo(
        [
            Playbook(
                key="mine",
                name="我的打板",
                template=dict(TEMPLATE),
                source="user",
                user_id=OWNER_A,
                version=1,
            )
        ]
    )
    # 创建基线版本快照（真实仓储在 create 时写 v1）
    await repo.create(repo.items[0])
    repo.items.clear()
    repo.items.append(
        Playbook(
            key="mine",
            name="我的打板",
            template=dict(TEMPLATE),
            source="user",
            user_id=OWNER_A,
            version=1,
        )
    )

    first = await UpdatePlaybook(repo).execute(
        "mine",
        template=dict(TEMPLATE, stop_loss_pct=-3),
        change_reason="止损从 -5% 收紧到 -3%",
        created_by="user:a",
        actor_user_id=OWNER_A,
    )
    assert first.fact["playbook"]["version"] == 2

    second = await UpdatePlaybook(repo).execute(
        "mine", name="我的打板 2", actor_user_id=OWNER_A
    )
    assert second.fact["playbook"]["version"] == 3
    # 空白 change_reason 视为未填，不写脏字符串
    third = await UpdatePlaybook(repo).execute(
        "mine", description="d", change_reason="   ", actor_user_id=OWNER_A
    )
    assert third.fact["playbook"]["version"] == 4

    history = await ListPlaybookVersions(repo).execute("mine", viewer_user_id=OWNER_A)
    fact = history.fact
    assert fact["key"] == "mine"
    assert fact["current_version"] == 4
    assert fact["count"] == 4
    assert [v["version"] for v in fact["items"]] == [4, 3, 2, 1]
    v2 = next(v for v in fact["items"] if v["version"] == 2)
    assert v2["change_reason"] == "止损从 -5% 收紧到 -3%"
    assert v2["created_by"] == "user:a"
    assert v2["template"]["stop_loss_pct"] == -3
    assert v2["effective_at"] is not None
    # 旧版模板仍是当时的，不被后来修改覆盖
    v1 = next(v for v in fact["items"] if v["version"] == 1)
    assert v1["template"]["stop_loss_pct"] == -5
    assert v1["change_reason"] is None
    v3 = next(v for v in fact["items"] if v["version"] == 3)
    assert v3["change_reason"] is None
    assert v3["name"] == "我的打板 2"
    v4 = next(v for v in fact["items"] if v["version"] == 4)
    assert v4["change_reason"] is None

    # 他人看不到私有打法的版本历史（按不存在处理）
    with pytest.raises(PlaybookNotFound):
        await ListPlaybookVersions(repo).execute("mine", viewer_user_id=OWNER_B)
    # 管理员可看
    admin_hist = await ListPlaybookVersions(repo).execute(
        "mine", viewer_user_id=OWNER_B, viewer_is_admin=True
    )
    assert admin_hist.fact["count"] == 4
    with pytest.raises(InvalidArgument):
        await ListPlaybookVersions(repo).execute("MINE!", viewer_user_id=OWNER_A)
    with pytest.raises(PlaybookNotFound):
        await ListPlaybookVersions(repo).execute("nope", viewer_user_id=OWNER_A)


async def test_update_playbook_rejects_bad_change_reason() -> None:
    repo = VersionedPlaybookRepo(
        [
            Playbook(
                key="mine",
                name="n",
                template=dict(TEMPLATE),
                source="user",
                user_id=OWNER_A,
                version=1,
            )
        ]
    )
    with pytest.raises(InvalidArgument) as exc:
        await UpdatePlaybook(repo).execute(
            "mine", template=dict(TEMPLATE), change_reason=123, actor_user_id=OWNER_A
        )
    assert exc.value.code == "strategy.playbook.invalid_change_reason"
    with pytest.raises(InvalidArgument) as exc2:
        await UpdatePlaybook(repo).execute(
            "mine", template=dict(TEMPLATE), change_reason="x" * 1001, actor_user_id=OWNER_A
        )
    assert exc2.value.code == "strategy.playbook.invalid_change_reason"


# ---------------------------------------------------------------- review 修复回归（item 634）


def _sell_order_and_trade(
    facts: FakeFacts, *, order_id: int = 102, at: datetime | None = None
) -> None:
    sell_at = at or (DECISION_AT + timedelta(hours=2))
    facts.orders[order_id] = {
        "id": order_id,
        "account_id": ACC_A,
        "agent_id": AGENT_A,
        "code": "600519",
        "side": "sell",
        "price": 11.0,
        "qty": 100,
        "filled_qty": 100,
        "filled_amount": 1100.0,
        "est_fee": 6.0,
        "status": "filled",
        "submitted_at": sell_at,
        "filled_at": sell_at + timedelta(seconds=30),
        "cancelled_at": None,
        "expired_at": None,
    }
    facts.trades[order_id] = [
        {
            "id": 2,
            "order_id": order_id,
            "code": "600519",
            "side": "sell",
            "price": 11.0,
            "qty": 100,
            "amount": 1100.0,
            "fee": 6.0,
            "traded_at": sell_at + timedelta(seconds=30),
        }
    ]


async def test_flat_position_actual_keeps_open_avg_cost_none_without_crashing() -> None:
    """已清仓（open_qty==0）时 open_avg_cost 为 None：create/detail/review/stats 都不崩。"""
    record, get, _, review, stats, facts, _, _ = _build()
    facts.bars_data["600519"] = _bars()
    await _seed_order(facts, order_id=101)
    _sell_order_and_trade(facts, order_id=102)
    # 同一账户流水：买入 100 后全部卖出 100 → 已清仓
    facts.acct_trades[(ACC_A, "600519")] = (
        list(facts.trades[101]) + list(facts.trades[102])
    )

    bought = await record.execute(
        VIEWER_AGENT_A,
        decision="buy",
        code="600519",
        reason="首板回封",
        setup="首板回封",
        order_id=101,
        decision_at=DECISION_AT,
    )
    buy_actual = bought.fact["actual"]
    assert buy_actual["status"] == "ok"
    assert buy_actual["open_qty"] == 0
    assert buy_actual["open_avg_cost"] is None
    assert buy_actual["realized_pnl"] == pytest.approx(
        11.0 * 100 - 6.0 - (10.06 * 100 + 5.05), abs=0.01
    )
    assert buy_actual["floating_pnl"] == 0.0
    buy_id = bought.fact["journal"]["id"]

    detail = await get.execute(buy_id, VIEWER_AGENT_A)
    assert detail.fact["actual"]["open_qty"] == 0
    assert detail.fact["actual"]["open_avg_cost"] is None

    reviewed = await review.execute(buy_id, VIEWER_AGENT_A, verdict="right", horizon_days=3)
    assert reviewed.fact["review"]["counterfactual"]["status"] == "ok"

    out = (await stats.execute(VIEWER_AGENT_A, by="setup", min_sample=1)).fact["stats"]
    assert out["total"] == 1
    group = out["groups"][0]
    assert group["decided"] == 1 and group["wins"] == 1
    assert group["fees_total"] == pytest.approx(5.05)


async def test_sell_only_trades_keep_open_avg_cost_none_and_mark_insufficient_history() -> None:
    """只有卖出流水时也不能 round(None)：open_qty==0、成本未知，显式 insufficient_history。"""
    record, get, _, review, stats, facts, _, _ = _build()
    facts.bars_data["600519"] = _bars()
    _sell_order_and_trade(facts, order_id=102)
    facts.acct_trades[(ACC_A, "600519")] = list(facts.trades[102])
    sell_at = DECISION_AT + timedelta(hours=2)

    sold = await record.execute(
        VIEWER_AGENT_A,
        decision="sell",
        code="600519",
        reason="止盈",
        setup="止盈",
        order_id=102,
        decision_at=sell_at,
    )
    actual = sold.fact["actual"]
    assert actual["status"] == "ok"
    assert actual["filled"] is True
    assert actual["open_qty"] == 0
    assert actual["open_avg_cost"] is None
    assert actual["realized_pnl"] == 0.0
    assert actual["floating_pnl"] == 0.0
    assert any("trade_history_insufficient" in item for item in actual["unknown"])
    sell_id = sold.fact["journal"]["id"]

    detail = await get.execute(sell_id, VIEWER_AGENT_A)
    assert detail.fact["actual"]["open_avg_cost"] is None

    reviewed = await review.execute(sell_id, VIEWER_AGENT_A, verdict="right", horizon_days=3)
    cf = reviewed.fact["review"]["counterfactual"]
    assert cf["status"] == "ok"
    assert cf["decision"] == "sell"
    # 卖出视角：若继续持有到窗口末的收益，avoided = 卖出躲掉的跌幅（正=卖对了）
    assert cf["avoided_pct"] == pytest.approx(-(cf["continue_hold_return_pct"]), abs=1e-6)

    out = (await stats.execute(VIEWER_AGENT_A, by="setup", min_sample=1)).fact["stats"]
    assert out["total"] == 1
    assert out["groups"][0]["fees_total"] == pytest.approx(6.0)


async def test_list_returns_reviewed_and_pending_totals_with_pagination() -> None:
    """reviewed_total/pending_total 与 total 同口径（不受 limit 分页影响），三类相加等于 total。"""
    record, _, list_, review, _, _, _, _ = _build()
    ids: list[int] = []
    for index in range(3):
        result = await record.execute(
            VIEWER_AGENT_A,
            decision="watch",
            code="000001",
            reason=f"观望 {index}",
            setup="观望",
            decision_at=DECISION_AT + timedelta(hours=index),
        )
        ids.append(result.fact["journal"]["id"])

    before = (await list_.execute(VIEWER_AGENT_A, limit=1)).fact
    assert before["total"] == 3
    assert before["reviewed_total"] == 0
    assert before["pending_total"] == 3
    assert before["count"] == 1

    await review.execute(ids[0], VIEWER_AGENT_A, verdict="right")
    page = (await list_.execute(VIEWER_AGENT_A, limit=1, offset=0)).fact
    assert page["count"] == 1
    assert page["total"] == 3
    assert page["reviewed_total"] == 1
    assert page["pending_total"] == 2
    assert page["reviewed_total"] + page["pending_total"] == page["total"]

    # 过滤条件与 total/count_reviewed 同口径
    filtered = (await list_.execute(VIEWER_AGENT_A, setup="观望", limit=1)).fact
    assert filtered["total"] == 3
    assert filtered["reviewed_total"] == 1
    assert filtered["pending_total"] == 2


async def test_journal_stats_uses_one_batched_brief_query() -> None:
    """统计归因只调一次批量 actual_briefs，不逐条重查订单/流水/行情/持仓。"""
    record, _, _, review, stats, facts, _, _ = _build()
    facts.bars_data["600519"] = _bars()
    await _seed_order(facts, order_id=101)
    recorded = await record.execute(
        VIEWER_AGENT_A,
        decision="buy",
        code="600519",
        reason="首板",
        setup="首板回封",
        playbook_key="daban",
        order_id=101,
        decision_at=DECISION_AT,
    )
    await review.execute(
        recorded.fact["journal"]["id"], VIEWER_AGENT_A, verdict="right", horizon_days=3
    )
    facts.calls.clear()

    out = (await stats.execute(VIEWER_AGENT_A, by="setup", min_sample=1)).fact["stats"]
    assert out["total"] == 1
    group = out["groups"][0]
    assert group["decided"] == 1 and group["wins"] == 1
    assert group["fees_total"] == pytest.approx(5.05)
    assert group["filled_amount_total"] == pytest.approx(1006.0)
    assert facts.calls == [("actual_briefs", 1)]


async def test_explicit_order_backfills_account_id_when_account_omitted() -> None:
    """显式 order_id、省略 account_id：按订单事实回填 journal.account_id（不依赖默认账户绑定）。"""
    record, get, _, _, _, facts, _, _ = _build()
    await _seed_order(facts)
    # 默认账户未绑定：旧实现只在 order_id is None 时才回填，account_id 会留空。
    facts.default_accounts[AGENT_A] = None
    created = await record.execute(
        VIEWER_AGENT_A,
        decision="buy",
        code="600519",
        reason="打板",
        order_id=101,
        decision_at=DECISION_AT,
    )
    journal = created.fact["journal"]
    assert str(journal["account_id"]) == str(ACC_A)
    assert journal["order_id"] == 101
    actual = created.fact["actual"]
    assert actual["status"] == "ok"
    assert actual["order_id"] == 101
    assert actual["filled_qty"] == 100
    assert actual["open_qty"] == 100
    assert actual["open_avg_cost"] == 10.1105
    fetched = await get.execute(journal["id"], VIEWER_AGENT_A)
    assert str(fetched.fact["journal"]["account_id"]) == str(ACC_A)
    assert fetched.fact["actual"]["status"] == "ok"

    # 订单仅凭账户归属（order.agent_id 为空）也照常回填账户并通过归属校验
    facts.orders[102] = dict(
        facts.orders[101],
        id=102,
        agent_id=None,
        account_id=ACC_A,
    )
    facts.trades[102] = [dict(t, order_id=102) for t in facts.trades[101]]
    created2 = await record.execute(
        VIEWER_AGENT_A,
        decision="buy",
        code="600519",
        reason="账户归属订单",
        order_id=102,
        decision_at=DECISION_AT,
    )
    assert str(created2.fact["journal"]["account_id"]) == str(ACC_A)
    assert created2.fact["actual"]["status"] == "ok"
