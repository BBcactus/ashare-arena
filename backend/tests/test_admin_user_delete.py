"""删号用例：拦账务、确认用户名、清库范围与真实 schema 对齐。

三条口径：
1. 有成交 / 持仓 / 资金流水 / 比赛报名 → 409，只能停用；
2. 确认用户名必须与库里一致，防手滑点错行；
3. `user_purge.py` 里硬编码的表名必须都真实存在（漏表或改表名要在这里红）。
"""

from __future__ import annotations

import re
from dataclasses import replace

import pytest

from app.identity.application.admin_users import DeleteUser, UserFootprint
from app.identity.domain.models import UserAccount
from app.shared.kernel.errors import Conflict, InvalidArgument, NotFound

USER = UserAccount(
    id=7,
    principal_id=11,
    username="awu",
    display_name="阿武",
    status="active",
)


class FakeRepo:
    def __init__(self, user: UserAccount | None = USER) -> None:
        self.user = user
        self.commits = 0

    async def get_user_by_id(self, user_id: int) -> UserAccount | None:
        if self.user is None or self.user.id != user_id:
            return None
        return self.user

    async def commit(self) -> None:
        self.commits += 1


class FakePurge:
    def __init__(self, footprint: UserFootprint | None = None) -> None:
        self.footprint_value = footprint or UserFootprint(agents=1, accounts=1)
        self.purged: list[tuple[int, int]] = []

    async def footprint(self, user_id: int, principal_id: int) -> UserFootprint:
        return self.footprint_value

    async def purge(self, user_id: int, principal_id: int) -> None:
        self.purged.append((user_id, principal_id))


async def test_delete_purges_user_without_history():
    repo, purge = FakeRepo(), FakePurge()

    user = await DeleteUser(repo, purge).execute(USER.id, confirm_username="awu")

    assert user.id == USER.id
    assert purge.purged == [(USER.id, USER.principal_id)]
    assert repo.commits == 1


@pytest.mark.parametrize(
    ("footprint", "blocker"),
    [
        (UserFootprint(trades=2), "2 笔成交"),
        (UserFootprint(positions=1), "1 个持仓"),
        (UserFootprint(ledger=3), "3 条资金流水"),
        (UserFootprint(entries=1), "1 条比赛报名"),
    ],
)
async def test_delete_refuses_accounts_with_history(footprint, blocker):
    repo, purge = FakeRepo(), FakePurge(footprint)

    with pytest.raises(Conflict) as exc:
        await DeleteUser(repo, purge).execute(USER.id, confirm_username="awu")

    assert exc.value.code == "user.has_history"
    assert exc.value.detail["blockers"] == [blocker]
    assert purge.purged == []
    assert repo.commits == 0


async def test_delete_requires_exact_username():
    repo, purge = FakeRepo(), FakePurge()

    with pytest.raises(InvalidArgument) as exc:
        await DeleteUser(repo, purge).execute(USER.id, confirm_username="dem o")

    assert exc.value.code == "user.confirm_mismatch"
    assert purge.purged == []


async def test_delete_unknown_user_is_404():
    with pytest.raises(NotFound) as exc:
        await DeleteUser(FakeRepo(None), FakePurge()).execute(99, confirm_username="x")

    assert exc.value.code == "user.not_found"


def test_purge_sql_only_touches_existing_tables():
    """裸 SQL 里的表名必须都在 ORM metadata 里（漏表/改表名在这里红）。"""
    from app.agent.infrastructure import models as _agent_models  # noqa: F401
    from app.competition.infrastructure import models as _contest_models  # noqa: F401
    from app.identity.infrastructure import models as _identity_models  # noqa: F401
    from app.identity.infrastructure.user_purge import _FOOTPRINT_SQL, _PURGE_SQL
    from app.notification.infrastructure import models as _notification_models  # noqa: F401
    from app.shared.events.infrastructure import models as _events_models  # noqa: F401
    from app.shared.infra.db import Base
    from app.trading.infrastructure import models as _trading_models  # noqa: F401

    known = set(Base.metadata.tables)
    statements = (_FOOTPRINT_SQL, *_PURGE_SQL)
    referenced = {
        table
        for statement in statements
        for table in re.findall(r"(?:from|into|update)\s+([a-z_]+)", statement.lower())
    }

    assert referenced, "SQL 里一个表名都没解析出来，正则或写法变了"
    assert referenced - known == set()


def test_purge_deletes_account_children_before_account():
    """capital_account 有 RESTRICT/NO ACTION 外键，子表必须先删，否则删号直接 500。"""
    from app.identity.infrastructure.user_purge import _PURGE_SQL

    sql = "\n".join(_PURGE_SQL).lower()
    account_delete = sql.index("delete from capital_account")
    for child in (
        "oms_roll",
        "oms_order",
        "agent_account_binding",
        "account_equity_daily",
        "capital_transfer",
    ):
        assert sql.index(f"delete from {child}") < account_delete, f"{child} 必须在账户之前删"


def test_purge_clears_channel_targets_before_rooms_and_agents():
    """`channel_binding` / `channel_link_code` 按 target_id 引用 agent/room（文本列）：
    目标子查询要在对应主体删除前算，否则删号后目标集合为空会漏清。"""
    from app.identity.infrastructure.user_purge import _PURGE_SQL

    sql = "\n".join(_PURGE_SQL).lower()
    for table in ("channel_binding", "channel_link_code"):
        position = sql.index(f"delete from {table}")
        assert position < sql.index("delete from chat_room where")
        assert position < sql.index("delete from agent where owner_user_id = :uid")
    assert "delete from channel_identity where user_id = :uid" in sql
    assert "delete from notification where recipient_user_id = :uid" in sql


def test_purge_deletes_user_capital_before_principal():
    """user_capital 没有外键，删 principal 前必须显式清掉，否则留下孤儿资金行。

    2026-12-04 数据健康看板 fail：5 行 user_capital 的 principal_id 在 principal
    表已不存在（同一条管理端删号路径跑出来的），根因就是这里漏了一句 delete。
    """
    from app.identity.infrastructure.user_purge import _PURGE_SQL

    sql = "\n".join(_PURGE_SQL).lower()
    assert "delete from user_capital" in sql
    # 注意 principal_session 也以 "delete from principal" 开头，按带空格的整词匹配
    principal_delete = sql.find("delete from principal ")
    assert principal_delete != -1
    assert sql.index("delete from user_capital") < principal_delete


def test_footprint_deletable_needs_every_ledger_table_clean():
    clean = UserFootprint(agents=3, accounts=2, orders=4)
    assert clean.deletable and clean.blockers() == []
    assert not replace(clean, ledger=1).deletable
    assert not replace(clean, entries=1).deletable


def test_purge_covers_agent_principals_not_just_owner():
    """账户可挂在 agent 自己的 principal 上（比赛账户），只按用户 principal 查/删会留孤儿。"""
    from app.identity.infrastructure.user_purge import _FOOTPRINT_SQL, _PRINCIPALS, _PURGE_SQL

    assert "owner_user_id = :uid" in _PRINCIPALS
    statements = (_FOOTPRINT_SQL, *_PURGE_SQL)
    # 任何「某个 principal」的判定都必须走 union 集合，不能再有裸的 principal_id = :pid
    assert [s for s in statements if "principal_id = :pid" in s] == []
