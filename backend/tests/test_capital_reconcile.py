"""本金池对账：一次性脚本的规划/落库，以及自检探针的判定。

不连数据库：脚本把读写的面收在 `PoolStore` 协议里，这里注入内存 fake；
探针的 SQL 用假 session 返回同样的行结构。
"""

from __future__ import annotations

from decimal import Decimal

from app.trading.infrastructure.selfcheck.capital_pool import (
    CapitalPoolSelfCheck,
    evaluate_capital_pool,
)
from scripts.reconcile_capital_pool import (
    RECONCILE_DEDUPE_PREFIX,
    STATUS_BACKFILL,
    STATUS_INSUFFICIENT,
    STATUS_MISMATCH,
    STATUS_MISSING_POOL,
    STATUS_OK,
    STATUS_OVER,
    AccountSnapshot,
    PoolSnapshot,
    TransferSnapshot,
    plan_reconciliation,
    run_reconciliation,
)

D = Decimal


def _account(account_id: int, principal_id: int, initial: str, *, archived: bool = False):
    return AccountSnapshot(
        id=account_id,
        principal_id=principal_id,
        initial_capital=D(initial),
        cash=D(initial),
        archived=archived,
    )


class FakeStore:
    """实现 `PoolStore` 的内存版本；dedupe 与写入都留痕供断言。"""

    def __init__(
        self,
        *,
        accounts,
        pools,
        transfers=(),
        owner_map=None,
    ) -> None:
        self.accounts = list(accounts)
        self.pools = {pool.principal_id: pool for pool in pools}
        self.transfers = list(transfers)
        self.owner_map = dict(owner_map or {})
        self.dedupe: dict[str, int] = {}
        self.commit_count = 0
        self._seq = 0

    async def load_accounts(self):
        return list(self.accounts)

    async def load_pools(self):
        return list(self.pools.values())

    async def load_transfers(self):
        return list(self.transfers)

    async def load_owner_map(self):
        return dict(self.owner_map)

    async def get_pool_for_update(self, principal_id):
        return self.pools.get(principal_id)

    async def save_pool(self, pool):
        self.pools[pool.principal_id] = pool

    async def get_transfer_by_dedupe(self, dedupe_key):
        return self.transfers[self.dedupe[dedupe_key]] if dedupe_key in self.dedupe else None

    async def add_transfer(
        self,
        *,
        principal_id,
        account_id,
        amount,
        pool_balance_after,
        account_balance_after,
        note,
        operator,
        dedupe_key,
    ):
        self._seq += 1
        self.transfers.append(
            TransferSnapshot(
                account_id=account_id,
                principal_id=principal_id,
                kind="allocate",
                amount=amount,
            )
        )
        self.dedupe[dedupe_key] = len(self.transfers) - 1
        self.commit_count += 1


def _real_shape_store() -> FakeStore:
    """真库形状：user 3 名下 4 个账户（agent 4/5 归 awu，agent 2 无归属）。"""
    return FakeStore(
        accounts=[
            _account(8, 2, "100000.00"),  # agent awu，无 owner
            _account(9, 3, "200000.00"),  # 用户本人
            _account(17, 4, "100000.00"),  # awu-alpha（owner=3）
            _account(26, 5, "100000.00"),  # awu-beta（owner=3），唯一扣过池的
        ],
        pools=[
            PoolSnapshot(
                principal_id=3,
                display_name="awu",
                total_capital=D("1000000.00"),
                available_capital=D("900000.00"),
            )
        ],
        transfers=[
            TransferSnapshot(
                account_id=26,
                principal_id=3,
                kind="allocate",
                amount=D("100000.00"),
            )
        ],
        owner_map={2: None, 3: 3, 4: 3, 5: 3},
    )


async def test_real_shape_reports_300k_backfill_without_writing() -> None:
    store = _real_shape_store()
    before_transfers = len(store.transfers)

    plan, result = await run_reconciliation(store, apply=False)

    [principal] = plan.principals
    assert principal.principal_id == 3
    assert principal.status == STATUS_BACKFILL
    assert principal.expected_used == D("400000.00")
    assert principal.actual_used == D("100000.00")
    assert principal.diff == D("300000.00")
    gaps = {gap.account_id: gap.gap for gap in principal.account_gaps}
    assert gaps == {9: D("200000.00"), 17: D("100000.00"), 26: D("0.00")}
    # 无归属账户只报告，不建池
    assert [item.account.id for item in plan.unattributed] == [8]
    # dry-run 一行不写
    assert store.pools[3].available_capital == D("900000.00")
    assert len(store.transfers) == before_transfers
    assert result.applied == ()


async def test_apply_deducts_pool_and_is_idempotent() -> None:
    store = _real_shape_store()

    _, result = await run_reconciliation(store, apply=True)

    assert store.pools[3].available_capital == D("600000.00")
    assert [(item.account_id, item.amount) for item in result.applied] == [
        (9, D("200000.00")),
        (17, D("100000.00")),
    ]
    assert store.transfers[-2].kind == "allocate"
    assert RECONCILE_DEDUPE_PREFIX + "9" in store.dedupe
    assert RECONCILE_DEDUPE_PREFIX + "17" in store.dedupe
    # 回填流水的 pool_balance_after 按账户顺序递推
    assert result.applied[0].pool_balance_after == D("700000.00")
    assert result.applied[1].pool_balance_after == D("600000.00")

    # 连跑第二次：差额 0，不再写库
    plan, second = await run_reconciliation(store, apply=True)
    assert [p.status for p in plan.principals] == [STATUS_OK]
    assert second.applied == ()
    assert store.pools[3].available_capital == D("600000.00")
    assert len([t for t in store.transfers if t.account_id in (9, 17)]) == 2


async def test_pool_over_deducted_is_reported_only() -> None:
    store = FakeStore(
        accounts=[_account(9, 3, "100000.00")],
        pools=[
            PoolSnapshot(
                principal_id=3,
                display_name="awu",
                total_capital=D("400000.00"),
                available_capital=D("100000.00"),  # 已扣 30 万，但账户只有 10 万
            )
        ],
        owner_map={3: 3},
    )

    plan, result = await run_reconciliation(store, apply=True)

    [principal] = plan.principals
    assert principal.status == STATUS_OVER
    assert principal.diff == D("-200000.00")
    assert result.applied == ()
    assert store.pools[3].available_capital == D("100000.00")
    assert store.transfers == []


async def test_principal_with_accounts_but_no_pool_is_not_created() -> None:
    store = FakeStore(
        accounts=[_account(9, 3, "100000.00")],
        pools=[],
        owner_map={3: 3},
    )

    plan, result = await run_reconciliation(store, apply=True)

    [principal] = plan.principals
    assert principal.status == STATUS_MISSING_POOL
    assert principal.diff == D("100000.00")
    assert result.applied == ()
    assert store.pools == {}  # 不给 principal 建池
    assert store.transfers == []


async def test_insufficient_pool_is_skipped() -> None:
    store = FakeStore(
        accounts=[
            _account(9, 3, "100000.00"),
            _account(26, 5, "800000.00"),
        ],
        pools=[
            PoolSnapshot(
                principal_id=3,
                display_name="awu",
                total_capital=D("850000.00"),
                available_capital=D("50000.00"),  # 已扣 80 万，只剩 5 万
            )
        ],
        transfers=[
            TransferSnapshot(
                account_id=26,
                principal_id=3,
                kind="allocate",
                amount=D("800000.00"),
            )
        ],
        owner_map={3: 3, 5: 3},
    )

    plan, result = await run_reconciliation(store, apply=True)

    [principal] = plan.principals
    assert principal.status == STATUS_INSUFFICIENT
    assert principal.diff == D("100000.00")
    assert result.applied == ()
    assert store.pools[3].available_capital == D("50000.00")


async def test_gap_sum_disagreeing_with_pool_diff_is_blocked() -> None:
    # 账户合计 40 万、账户净入金 30 万（缺口 10 万），池只显示扣了 20 万（diff 20 万）
    store = FakeStore(
        accounts=[
            _account(9, 3, "100000.00"),
            _account(26, 5, "300000.00"),
        ],
        pools=[
            PoolSnapshot(
                principal_id=3,
                display_name="awu",
                total_capital=D("1000000.00"),
                available_capital=D("800000.00"),
            )
        ],
        transfers=[
            TransferSnapshot(
                account_id=26,
                principal_id=3,
                kind="allocate",
                amount=D("300000.00"),
            )
        ],
        owner_map={3: 3, 5: 3},
    )

    plan, result = await run_reconciliation(store, apply=True)

    [principal] = plan.principals
    assert principal.status == STATUS_MISMATCH
    assert principal.diff == D("200000.00")
    assert result.applied == ()
    assert store.pools[3].available_capital == D("800000.00")


async def test_withdraw_and_refund_reduce_net_transferred() -> None:
    store = FakeStore(
        accounts=[_account(9, 3, "50000.00")],
        pools=[
            PoolSnapshot(
                principal_id=3,
                display_name="awu",
                total_capital=D("1000000.00"),
                available_capital=D("950000.00"),
            )
        ],
        transfers=[
            TransferSnapshot(
                account_id=9, principal_id=3, kind="allocate", amount=D("80000.00")
            ),
            TransferSnapshot(
                account_id=9, principal_id=3, kind="withdraw", amount=D("30000.00")
            ),
        ],
        owner_map={3: 3},
    )

    plan, _ = await run_reconciliation(store, apply=False)

    [principal] = plan.principals
    assert principal.status == STATUS_OK
    assert principal.account_gaps[0].transferred_net == D("50000.00")
    assert principal.account_gaps[0].gap == D("0.00")


def test_archived_accounts_are_excluded_and_reported() -> None:
    plan = plan_reconciliation(
        accounts=[
            _account(9, 3, "200000.00"),
            _account(30, 3, "50000.00", archived=True),
        ],
        pools=[
            PoolSnapshot(
                principal_id=3,
                display_name="awu",
                total_capital=D("1000000.00"),
                available_capital=D("800000.00"),
            )
        ],
        transfers=[
            TransferSnapshot(
                account_id=9, principal_id=3, kind="allocate", amount=D("200000.00")
            )
        ],
        owner_map={3: 3},
    )

    [principal] = plan.principals
    assert principal.expected_used == D("200000.00")
    assert principal.status == STATUS_OK
    assert [account.id for account in plan.archived_skipped] == [30]


# ---------------------------------------------------------------- 自检探针


def test_evaluate_capital_pool_ok_when_consistent() -> None:
    status, detail, metrics = evaluate_capital_pool([(3, D("400000.00"), D("400000.00"))])
    assert status == "ok"
    assert "一致" in detail
    assert metrics["principals_checked"] == 1


def test_evaluate_capital_pool_warns_with_diff_in_detail() -> None:
    status, detail, metrics = evaluate_capital_pool([(3, D("400000.00"), D("100000.00"))])
    assert status == "warn"
    assert "principal 3" in detail
    assert "300000.00" in detail
    assert metrics["mismatches"][0]["diff"] == "300000.00"


def test_evaluate_capital_pool_reports_missing_pool() -> None:
    status, detail, _ = evaluate_capital_pool([(3, D("100000.00"), None)])
    assert status == "warn"
    assert "无池记录" in detail


def test_evaluate_capital_pool_ignores_unattributed_accounts() -> None:
    status, _, metrics = evaluate_capital_pool([(None, D("100000.00"), None)])
    assert status == "ok"
    assert metrics["unattributed_principals"] == 1


class _FakeResult:
    def __init__(self, rows) -> None:
        self._rows = rows

    def all(self):
        return self._rows


class _FakeSession:
    def __init__(self, rows) -> None:
        self._rows = rows

    async def execute(self, _sql):
        return _FakeResult(self._rows)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args) -> None:
        return None


async def test_probe_returns_warn_payload_on_mismatch() -> None:
    probe = CapitalPoolSelfCheck(
        session_factory=lambda: _FakeSession([(3, D("400000.00"), D("100000.00"))])
    )
    result = await probe.run()
    assert result.name == "capital_pool"
    assert result.status == "warn"
    assert "300000.00" in result.detail
    assert result.metrics["mismatches"][0]["principal_id"] == 3


async def test_probe_returns_ok_when_consistent() -> None:
    probe = CapitalPoolSelfCheck(
        session_factory=lambda: _FakeSession([(3, D("400000.00"), D("400000.00"))])
    )
    result = await probe.run()
    assert result.status == "ok"


async def test_probe_returns_fail_when_query_breaks() -> None:
    class BrokenSession:
        async def __aenter__(self):
            raise RuntimeError("数据库炸了")

        async def __aexit__(self, *args) -> None:
            return None

    probe = CapitalPoolSelfCheck(session_factory=BrokenSession)
    result = await probe.run()
    assert result.status == "fail"
    assert "RuntimeError" in result.detail
