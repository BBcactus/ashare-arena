"""item 378：比赛账户赛期内强绑定——用户通道不能解，系统动作照常。

判据只有 `trading.application.contest_gate.ensure_contest_binding_unlockable` 一处，
这里测它在 `UnbindAccount` 链上的效果：用户（`by_system=False`）在 applying /
running / settling 被拒（`account.contest_locked`），赛后放行；`by_system=True`
（赛后归档 / 管理员 / agent 删除）任何时候都不做相位判断。真库对照在
`tests/test_contest_binding_lock_db.py`。
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from uuid import UUID, uuid4

import pytest

from app.shared.kernel.errors import Conflict
from app.trading.application.binding import UnbindAccount
from app.trading.application.contest_gate import (
    CODE_CONTEST_BINDING_LOCKED,
    CONTEST_BINDING_LOCK_MESSAGE,
    contest_binding_lock,
)
from app.trading.domain.models import Account, AccountBinding
from app.trading.domain.ports import ContestTradeGate

AGENT_ID = uuid4()
PERSONAL_ID = uuid4()
CONTEST_ID = uuid4()
TODAY = date(2026, 12, 3)


class FakeRepo:
    """只实现 `UnbindAccount` + 闸门用到的读/写。"""

    def __init__(self) -> None:
        self.accounts: dict[UUID, Account] = {}
        self.bindings: dict[UUID, AccountBinding] = {}
        self.gates: dict[int, ContestTradeGate | None] = {}
        self.commits = 0

    def add_account(self, account: Account) -> None:
        self.accounts[account.id] = account

    def bind(self, account_id: UUID, *, is_default: bool = False) -> None:
        self.bindings[account_id] = AccountBinding(
            id=len(self.bindings) + 1,
            agent_id=AGENT_ID,
            account_id=account_id,
            is_default=is_default,
        )

    async def get_account(self, account_id: UUID, *, for_update: bool = False):
        return self.accounts.get(account_id)

    async def get_binding(self, agent_id: UUID, account_id: UUID, *, active_only: bool = True):
        binding = self.bindings.get(account_id)
        if binding is None or binding.agent_id != agent_id:
            return None
        if active_only and binding.revoked_at is not None:
            return None
        return binding

    async def save_binding(self, binding: AccountBinding) -> None:
        self.bindings[binding.account_id] = binding

    async def list_bindings_by_agent(self, agent_id: UUID, *, active_only: bool = True):
        return [
            b
            for b in self.bindings.values()
            if b.agent_id == agent_id and (b.revoked_at is None or not active_only)
        ]

    async def contest_trade_gate(self, contest_id: int):
        return self.gates.get(contest_id)

    async def commit(self) -> None:
        self.commits += 1


def _contest_account(*, contest_id: int = 1) -> Account:
    return Account(
        id=CONTEST_ID,
        principal_id=uuid4(),
        initial_capital=Decimal("0.00"),
        cash=Decimal("0.00"),
        withdrawable_cash=Decimal("0.00"),
        source="contest",
        contest_id=contest_id,
        owner_agent_id=AGENT_ID,
    )


def _personal_account() -> Account:
    return Account(
        id=PERSONAL_ID,
        principal_id=uuid4(),
        initial_capital=Decimal("1000.00"),
        cash=Decimal("1000.00"),
        withdrawable_cash=Decimal("1000.00"),
    )


def _repo(*, status: str = "running", start=date(2026, 12, 1), end=date(2026, 12, 8)):
    repo = FakeRepo()
    repo.add_account(_personal_account())
    repo.add_account(_contest_account())
    repo.bind(PERSONAL_ID, is_default=True)
    repo.bind(CONTEST_ID)
    repo.gates[1] = ContestTradeGate(
        contest_id=1,
        name="周赛",
        status=status,
        start_date=start,
        end_date=end,
        settled_at=None,
    )
    return repo


#: 赛期内（含未开赛的报名期与结束未结算的 settling）都要锁：
#: - applying：账户已建、钱已划入，换绑等于换人跑这段本金；
#: - running：正赛；
#: - settling：已过赛期但还没结算，榜单与奖金仍按这个账户算，结完才自动归档解绑。
LOCKED_CASES = {
    "applying": {"status": "applying", "start": date(2026, 12, 5), "end": date(2026, 12, 12)},
    "running": {"status": "running", "start": date(2026, 12, 1), "end": date(2026, 12, 8)},
    "settling": {"status": "running", "start": date(2026, 11, 25), "end": date(2026, 12, 2)},
}


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", sorted(LOCKED_CASES))
async def test_user_unbind_contest_account_rejected_in_phase(phase):
    repo = _repo(**LOCKED_CASES[phase])
    with pytest.raises(Conflict) as exc:
        await UnbindAccount(repo).execute(agent_id=AGENT_ID, account_id=CONTEST_ID, today=TODAY)
    assert exc.value.code == CODE_CONTEST_BINDING_LOCKED
    assert CONTEST_BINDING_LOCK_MESSAGE in str(exc.value)
    detail = exc.value.detail
    assert detail["contest_id"] == 1
    assert detail["contest"] == "周赛"
    assert detail["contest_phase"] == phase
    assert detail["binding_locked"] is True
    # 被拒时绑定没被撤销、也没提交
    assert repo.bindings[CONTEST_ID].revoked_at is None
    assert repo.commits == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["finished", "cancelled", "archived"])
async def test_user_unbind_allowed_after_contest(status):
    repo = _repo(status=status)
    revoked, _ = await UnbindAccount(repo).execute(
        agent_id=AGENT_ID, account_id=CONTEST_ID, today=date(2026, 12, 20)
    )
    assert revoked.revoked_at is not None
    assert repo.bindings[CONTEST_ID].revoked_at is not None


@pytest.mark.asyncio
async def test_settling_is_not_released_by_date_alone():
    """过了 end_date 但还没结算仍是 settling：榜单/奖金还按这个账户算，不能提前换人。

    解除靠结算归档（`release_contest_account` → `by_system=True`），不是靠日期自然到期。
    """
    repo = _repo(status="running", start=date(2026, 11, 25), end=date(2026, 12, 2))
    with pytest.raises(Conflict):
        await UnbindAccount(repo).execute(
            agent_id=AGENT_ID, account_id=CONTEST_ID, today=date(2026, 12, 9)
        )
    # 结算后（status=finished）同一条路放行
    repo.gates[1] = ContestTradeGate(
        contest_id=1,
        name="周赛",
        status="finished",
        start_date=date(2026, 11, 25),
        end_date=date(2026, 12, 2),
        settled_at=None,
    )
    await UnbindAccount(repo).execute(
        agent_id=AGENT_ID, account_id=CONTEST_ID, today=date(2026, 12, 9)
    )
    assert repo.bindings[CONTEST_ID].revoked_at is not None


@pytest.mark.asyncio
async def test_system_unbind_ignores_phase():
    """赛后归档 / 管理员处置 / agent 删除走 `by_system=True`，赛期内也照常解绑。"""
    repo = _repo(status="running")
    revoked, _ = await UnbindAccount(repo).execute(
        agent_id=AGENT_ID, account_id=CONTEST_ID, by_system=True, today=TODAY
    )
    assert revoked.revoked_at is not None
    assert repo.commits == 1


@pytest.mark.asyncio
async def test_personal_account_never_locked():
    repo = _repo(status="running")
    revoked, _ = await UnbindAccount(repo).execute(
        agent_id=AGENT_ID, account_id=PERSONAL_ID, today=TODAY
    )
    assert revoked.revoked_at is not None


@pytest.mark.asyncio
async def test_missing_contest_row_fails_closed():
    """比赛行读不到就按锁定处理：数据不一致时宁可拒，也不放出一条不可回滚的解绑。"""
    repo = _repo(status="running")
    repo.gates[1] = None
    with pytest.raises(Conflict) as exc:
        await UnbindAccount(repo).execute(agent_id=AGENT_ID, account_id=CONTEST_ID, today=TODAY)
    assert exc.value.code == CODE_CONTEST_BINDING_LOCKED


def test_contest_binding_lock_projection_shape():
    """控制台判据：`locked` 为真时前端禁用解绑按钮并给出原因。"""
    gate = ContestTradeGate(
        contest_id=7,
        name="月赛",
        status="running",
        start_date=date(2026, 12, 1),
        end_date=date(2026, 12, 31),
        settled_at=None,
    )
    payload = contest_binding_lock(gate, today=TODAY, contest_id=7)
    assert payload["contest_id"] == 7
    assert payload["contest"] == "月赛"
    assert payload["contest_phase"] == "running"
    assert payload["binding_locked"] is True
    assert payload["binding_lock_reason"] == CONTEST_BINDING_LOCK_MESSAGE
    # 账户主键归 `_account_payload`：投影再带一份 str 副本会在 /my/accounts 排序时
    # 与 UUID 混型（item 385），这里钉住「锁投影不含账户身份」。
    assert "account_id" not in payload

    after = contest_binding_lock(
        ContestTradeGate(
            contest_id=7,
            name="月赛",
            status="finished",
            start_date=date(2026, 12, 1),
            end_date=date(2026, 12, 31),
            settled_at=None,
        ),
        today=date(2027, 1, 5),
        contest_id=7,
    )
    assert after["binding_locked"] is False
    assert after["binding_lock_reason"] is None
