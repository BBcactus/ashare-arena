"""item 109（roadmap #29/#30）管理端账户写入口的比赛闸门。

管理端「归档 / 解档 / 改规则」三个入口过去不区分个人账户与比赛账户：
- 归档一个 ACTIVE 报名的比赛账户 → 账户清零、报名仍 ACTIVE → 榜单按 -100% 爆仓；
- 解档比赛账户 → 与「唯一比赛账户含已归档行」组合出 0 现金账户被误复用；
- 改比赛账户规则 → 绕开「账户规则是报名时快照」的不变量（P2-03 锁只管赛制参数入口）。

这三个闸门是纯路由层判定（不发钱、不碰库），用假 container + 假仓储直测端点函数即可，
与 `test_account_rules_write.py` 同一套基础设施。
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from app.shared.kernel.errors import Conflict, InvalidArgument
from app.trading.api import admin_account_routes
from app.trading.domain.account_rules import AccountRules
from app.trading.domain.mandate import MandateLimits
from tests.test_account_rules_write import _admin, _patch_container
from tests.test_capital_pool import FakeRepo, _account


async def test_admin_archive_rejects_contest_account(monkeypatch) -> None:
    repo = FakeRepo()
    account = _account(repo, source="contest", contest_id=7)
    _patch_container(monkeypatch, repo)

    with pytest.raises(Conflict) as excinfo:
        await admin_account_routes.admin_archive_account(
            SimpleNamespace(), account.id, _admin()
        )
    assert excinfo.value.code == "account.contest_locked"
    assert excinfo.value.detail["contest_id"] == "7"
    # 被拒之后账户没被归档（闸门在 ArchiveAccount 之前）
    assert repo.accounts[account.id].archived_at is None


async def test_admin_unarchive_rejects_contest_account(monkeypatch) -> None:
    repo = FakeRepo()
    account = _account(repo, source="contest", contest_id=7)
    account.archived_at = datetime(2026, 12, 1, tzinfo=UTC)
    _patch_container(monkeypatch, repo)

    with pytest.raises(Conflict) as excinfo:
        await admin_account_routes.admin_unarchive_account(
            SimpleNamespace(), account.id, _admin()
        )
    assert excinfo.value.code == "account.contest_locked"
    # 解档被拒：账户仍处于归档态
    assert repo.accounts[account.id].archived_at is not None


async def test_admin_update_rules_rejects_contest_account(monkeypatch) -> None:
    repo = FakeRepo()
    account = _account(repo, source="contest", contest_id=7)
    account.rules = AccountRules(
        mandate=MandateLimits(max_trades_per_day=5), forbidden=("ST",)
    )
    _patch_container(monkeypatch, repo)

    body = admin_account_routes.AdminAccountRulesBody(max_trades_per_day=12)
    with pytest.raises(InvalidArgument) as excinfo:
        await admin_account_routes.admin_update_account_rules(
            SimpleNamespace(), account.id, body, _admin()
        )
    assert excinfo.value.code == "account.contest_rules"
    # 被拒之后规则一点没变（不是静默无效）
    assert repo.accounts[account.id].rules.mandate.max_trades_per_day == 5
    assert repo.accounts[account.id].rules.forbidden == ("ST",)


async def test_admin_update_rules_still_allows_personal_account(monkeypatch) -> None:
    """回归护栏：闸门只拦比赛账户，个人账户照常改。"""
    repo = FakeRepo()
    account = _account(repo, source="personal")
    account.rules = AccountRules(mandate=MandateLimits(max_trades_per_day=5))
    _patch_container(monkeypatch, repo)

    body = admin_account_routes.AdminAccountRulesBody(max_trades_per_day=12)
    await admin_account_routes.admin_update_account_rules(
        SimpleNamespace(), account.id, body, _admin()
    )
    assert repo.accounts[account.id].rules.mandate.max_trades_per_day == 12


async def test_admin_gates_use_single_criterion_for_source_only_account(monkeypatch) -> None:
    """P2-4：`source='contest'` 而 `contest_id` 为空的行，四个写入口一律按比赛账户处理。

    过去改规则按 `source or contest_id` 拦、归档/解档按 `contest_id` 放行——
    同一 PR 里两套判据（对抗评审实测「改规则被拦、归档放行」）。
    """
    repo = FakeRepo()
    account = _account(repo, source="contest")  # contest_id 缺省 → None
    _patch_container(monkeypatch, repo)

    with pytest.raises(InvalidArgument) as rules:
        await admin_account_routes.admin_update_account_rules(
            SimpleNamespace(),
            account.id,
            admin_account_routes.AdminAccountRulesBody(max_trades_per_day=12),
            _admin(),
        )
    assert rules.value.code == "account.contest_rules"
    with pytest.raises(Conflict) as archive:
        await admin_account_routes.admin_archive_account(
            SimpleNamespace(), account.id, _admin()
        )
    assert archive.value.code == "account.contest_locked"
    account.archived_at = datetime(2026, 12, 1, tzinfo=UTC)
    with pytest.raises(Conflict) as unarchive:
        await admin_account_routes.admin_unarchive_account(
            SimpleNamespace(), account.id, _admin()
        )
    assert unarchive.value.code == "account.contest_locked"
    with pytest.raises(Conflict) as delete:
        await admin_account_routes.admin_delete_account(
            SimpleNamespace(), account.id, _admin()
        )
    assert delete.value.code == "account.contest_locked"


async def test_admin_delete_rejects_contest_account(monkeypatch) -> None:
    """P2-5：`DELETE /admin/accounts/{id}` 对比赛账户也要拒（owner 端早已拒）。"""
    repo = FakeRepo()
    account = _account(repo, source="contest", contest_id=7)
    _patch_container(monkeypatch, repo)

    with pytest.raises(Conflict) as excinfo:
        await admin_account_routes.admin_delete_account(
            SimpleNamespace(), account.id, _admin()
        )
    assert excinfo.value.code == "account.contest_locked"
    assert excinfo.value.detail["contest_id"] == "7"
    # 闸门在 DeleteAccount 之前：账户仍在
    assert account.id in repo.accounts


async def test_admin_delete_still_allows_personal_account(monkeypatch) -> None:
    """回归护栏：判据只把 `contest_id` 非空或 `source='contest'` 当比赛账户，个人账户不误伤。"""
    repo = FakeRepo()
    account = _account(repo, source="personal")
    assert admin_account_routes._is_contest_account(account) is False
    contest_account = _account(repo, source="contest", contest_id=7)
    assert admin_account_routes._is_contest_account(contest_account) is True
    source_only = _account(repo, source="contest")
    assert admin_account_routes._is_contest_account(source_only) is True
