"""item 378 真库：比赛账户强绑定 / 自动命名 / 报名自动订阅 / agent 删除收口。

为什么必须真库：
- 强绑定的判据是 `SqlTradingRepository.contest_trade_gate`（跨域 `table("contest")` 投影）。
  投影列名或状态值漂移时，假仓储永远发现不了——账户会被 fail-closed 当成「比赛行不存在」，
  或者更糟：读错相位把赛期判成已结束，放出一条不可回滚的解绑。
- 自动命名的期次序号读的是 `capital_account` 真行数（`count_contest_accounts`，含已归档），
  假仓储证明不了「同一场比赛第二次建户真的不撞名」。
- 报名自动订阅写的是 `wake_policy.subscribe_on` 真行；订阅锁读的是 `contest_entry` + `contest`
  的 join 结果，两条都是 SQL。
- agent 删除收口要真的把账户归档、绑定撤销、报名置 withdrawn（`release_contest_account`
  的整条链路：撤在途委托 → 持仓折算 → 归档 → 退绑定 → 本金回池）。

临时行全部用 uuid/固定前缀标记，用完按外键顺序删干净；不碰种子数据。
"""
from __future__ import annotations

import uuid
from datetime import date, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import text

from app.competition.application.agent_exit import ReleaseContestAccountsOnAgentExit
from app.competition.application.contests import JoinContest
from app.competition.domain.account_name import contest_account_name
from app.competition.domain.models import (
    DURATION_DAYS,
    Contest,
    ContestEntry,
    ContestStatus,
    Duration,
    EntryStatus,
)
from app.competition.domain.subscription import CONTEST_SUBSCRIPTION_EVENTS
from app.competition.infrastructure.adapters import SqlAgentDirectory, TradingAccountAdapter
from app.competition.infrastructure.sql_repository import SqlContestRepository
from app.competition.infrastructure.subscription_lock import live_contest_subscription_locks
from app.core.config import settings
from app.shared.infra.db import session_scope
from app.shared.kernel.errors import Conflict
from app.trading.application.binding import UnbindAccount
from app.trading.infrastructure.sql_repository import SqlTradingRepository
from tests.test_contest_entry_fee_pool import (
    FEE,
    INITIAL,
    POOL,
    _drop,
    _seed_agent,
)

pytestmark = pytest.mark.asyncio(loop_scope="session")


def _trading(market: object | None = None) -> TradingAccountAdapter:
    """报名/收口链路不摸行情源（没有持仓时折算不需要报价）。"""
    return TradingAccountAdapter(settings, market)  # type: ignore[arg-type]


async def _create_contest(
    *, name: str = "周赛", started: bool = True, status: ContestStatus | None = None
) -> tuple[int, date, date]:
    start = date.today() - timedelta(days=1) if started else date.today() + timedelta(days=7)
    end = start + timedelta(days=DURATION_DAYS[Duration.SPRINT_30])
    contest = Contest(
        id=None,
        name=name,
        start_date=start,
        end_date=end,
        duration=Duration.SPRINT_30,
        status=status or ContestStatus.RUNNING,
        entry_fee=FEE,
        initial_capital=INITIAL,
    )
    async with session_scope() as session:
        created = await SqlContestRepository(session).create_contest(contest)
    assert created.id is not None
    return created.id, start, end


async def _join(contest_id: int, agent_id: uuid.UUID) -> dict:
    async with session_scope() as session:
        return await JoinContest(
            SqlContestRepository(session), SqlAgentDirectory(), _trading()
        ).execute(contest_id=contest_id, agent_id=agent_id)


async def _contest_accounts(contest_id: int) -> list[tuple[uuid.UUID, str, object]]:
    """(id, name, archived_at)，按建户顺序。"""
    async with session_scope() as session:
        rows = (
            await session.execute(
                text(
                    "SELECT id, name, archived_at FROM capital_account "
                    "WHERE contest_id = :cid ORDER BY created_at, id"
                ),
                {"cid": contest_id},
            )
        ).all()
    return [(row[0], row[1], row[2]) for row in rows]


async def _personal_account(principal_id: uuid.UUID) -> uuid.UUID:
    """给 owner 塞一个个人账户：`/my/accounts` 要同时列出个人户与比赛户才复现混型排序。"""
    async with session_scope() as session:
        account_id = (
            await session.execute(
                text(
                    "INSERT INTO capital_account (principal_id, name) "
                    "VALUES (:pid, '个人账户') RETURNING id"
                ),
                {"pid": principal_id},
            )
        ).scalar_one()
        await session.commit()
    return account_id


async def _entry(contest_id: int) -> tuple[str, uuid.UUID | None]:
    async with session_scope() as session:
        row = (
            await session.execute(
                text("SELECT status, account_id FROM contest_entry WHERE contest_id = :cid"),
                {"cid": contest_id},
            )
        ).one()
    return row[0], row[1]


async def _active_bindings(account_id: uuid.UUID) -> int:
    async with session_scope() as session:
        return (
            await session.execute(
                text(
                    "SELECT count(*) FROM agent_account_binding "
                    "WHERE account_id = :aid AND revoked_at IS NULL"
                ),
                {"aid": account_id},
            )
        ).scalar_one()


async def _subscribed_types(agent_id: uuid.UUID) -> list[str]:
    async with session_scope() as session:
        row = (
            await session.execute(
                text('SELECT "on" FROM wake_policy WHERE agent_id = :aid'),
                {"aid": agent_id},
            )
        ).scalar_one()
    return list(row or [])


async def test_join_names_contest_account_and_repeat_join_keeps_single_account() -> None:
    seeded = await _seed_agent(pool_available=POOL)
    contest_id, start, end = await _create_contest(name="周赛")
    try:
        await _join(contest_id, seeded.agent_id)
        accounts = await _contest_accounts(contest_id)
        assert len(accounts) == 1
        assert accounts[0][1] == contest_account_name("周赛", start, end)
        assert accounts[0][1] == f"周赛·{start:%Y%m%d}-{end:%Y%m%d}"
        assert accounts[0][2] is None

        # 重复报名：幂等拒绝，不造第二个比赛账户（本金池里的钱也不该再动一分）
        with pytest.raises(Conflict) as caught:
            await _join(contest_id, seeded.agent_id)
        assert caught.value.code == "contest.entry_exists"
        assert len(await _contest_accounts(contest_id)) == 1
    finally:
        await _drop([contest_id], seeded)


async def test_one_contest_account_per_agent_is_enforced_by_database() -> None:
    """「同 agent 同场比赛只有一个比赛账户」有两层：`ensure_account` 命中即复用 +
    `uq_capital_account_contest_agent`（`contest_id`,`owner_agent_id`）唯一索引。

    这里钉住真库这一层：报名建户后真的只有 1 行，重复报名连账户数都不变
    （退赛后重报也建不出第二个户——期次后缀只是索引放宽后的兜底，见
    `tests/test_contest_account_name.py`）。
    """
    seeded = await _seed_agent(pool_available=POOL)
    contest_id, _, _ = await _create_contest(name="月赛")
    try:
        await _join(contest_id, seeded.agent_id)
        async with session_scope() as session:
            repo = SqlTradingRepository(session)
            assert await repo.count_contest_accounts(contest_id, seeded.agent_id) == 1
            # 同一 (contest_id, agent_id) 再建户：命中已有行 → 复用，不新增
            existing = await repo.get_contest_account(contest_id, seeded.agent_id)
        assert existing is not None
        reused = await _trading().ensure_account(
            seeded.agent_principal_id,
            Decimal("0.00"),
            agent_id=seeded.agent_id,
            contest_id=contest_id,
            name="月赛（重报名，名称不影响复用）",
        )
        assert reused == existing.id
        assert len(await _contest_accounts(contest_id)) == 1
    finally:
        await _drop([contest_id], seeded)


async def test_unbind_rejected_in_phase_then_system_unbind_passes() -> None:
    """赛期内用户解绑 → `account.contest_locked`；系统动作（by_system）照常。"""
    seeded = await _seed_agent(pool_available=POOL)
    contest_id, _, _ = await _create_contest(name="月赛")
    try:
        await _join(contest_id, seeded.agent_id)
        _, account_id = await _entry(contest_id)
        assert account_id is not None

        async with session_scope() as session:
            with pytest.raises(Conflict) as caught:
                await UnbindAccount(SqlTradingRepository(session)).execute(
                    agent_id=seeded.agent_id, account_id=account_id
                )
        assert caught.value.code == "account.contest_locked"
        assert caught.value.detail["contest_id"] == contest_id
        assert caught.value.detail["contest_phase"] == "running"
        assert isinstance(caught.value.detail["account_id"], str)
        assert await _active_bindings(account_id) == 1

        async with session_scope() as session:
            revoked, _ = await UnbindAccount(SqlTradingRepository(session)).execute(
                agent_id=seeded.agent_id, account_id=account_id, by_system=True
            )
        assert revoked.revoked_at is not None
        assert await _active_bindings(account_id) == 0
    finally:
        await _drop([contest_id], seeded)


async def test_join_subscribes_contest_events_and_lock_follows_phase() -> None:
    """报名即自动订阅比赛事件；赛期内这些类型被锁，赛事结束后自动解锁（订阅保留）。"""
    seeded = await _seed_agent(pool_available=POOL)
    contest_id, _, _ = await _create_contest(name="季度赛")
    try:
        await _join(contest_id, seeded.agent_id)
        subscribed = await _subscribed_types(seeded.agent_id)
        assert set(CONTEST_SUBSCRIPTION_EVENTS) <= set(subscribed)
        # 排行榜/状态推进不订阅：`contest.status_changed` 会跨赛事误唤醒
        assert "contest.status_changed" not in subscribed

        async with session_scope() as session:
            locks = await live_contest_subscription_locks(session, seeded.agent_id)
        assert [lock.contest_id for lock in locks] == [contest_id]
        assert set(locks[0].event_types) == set(CONTEST_SUBSCRIPTION_EVENTS)
        detail = locks[0].to_detail()
        assert detail["contest_id"] == contest_id
        assert detail["contest"] == "季度赛"
        assert detail["contest_phase"] == "running"

        # 赛事结算后（status 推到 finished）：订阅行保留但不再上锁，用户可自行取消
        async with session_scope() as session:
            await session.execute(
                text("UPDATE contest SET status = 'finished', settled_at = now() WHERE id = :cid"),
                {"cid": contest_id},
            )
            await session.commit()
        async with session_scope() as session:
            assert await live_contest_subscription_locks(session, seeded.agent_id) == []
        assert set(CONTEST_SUBSCRIPTION_EVENTS) <= set(
            await _subscribed_types(seeded.agent_id)
        )
    finally:
        await _drop([contest_id], seeded)


async def test_agent_exit_releases_contest_account() -> None:
    """agent 退场（删除/退赛）：账户归档、绑定撤销、报名置 withdrawn，不留孤儿账户。"""
    seeded = await _seed_agent(pool_available=POOL)
    contest_id, _, _ = await _create_contest(name="年度赛")
    try:
        await _join(contest_id, seeded.agent_id)
        _, account_id = await _entry(contest_id)
        assert account_id is not None

        async with session_scope() as session:
            result = await ReleaseContestAccountsOnAgentExit(
                SqlContestRepository(session), _trading()
            ).execute(agent_id=seeded.agent_id)

        assert result["count"] == 1
        assert result["items"][0]["contest_id"] == contest_id
        assert result["items"][0]["status"] == EntryStatus.WITHDRAWN.value
        status, _ = await _entry(contest_id)
        assert status == EntryStatus.WITHDRAWN.value
        accounts = await _contest_accounts(contest_id)
        assert accounts[0][2] is not None
        assert await _active_bindings(account_id) == 0
        # 本金回池：报名费已进奖金池不退，初始资金全额回来
        async with session_scope() as session:
            available = (
                await session.execute(
                    text(
                        "SELECT available_capital FROM user_capital "
                        "WHERE principal_id = :pid"
                    ),
                    {"pid": seeded.owner_principal_id},
                )
            ).scalar_one()
        assert available == POOL - FEE

        # 再调一次是空操作（没有活着的报名了）
        async with session_scope() as session:
            again = await ReleaseContestAccountsOnAgentExit(
                SqlContestRepository(session), _trading()
            ).execute(agent_id=seeded.agent_id)
        assert again["count"] == 0
    finally:
        await _drop([contest_id], seeded)


async def test_pending_entry_cancelled_on_agent_exit() -> None:
    """还没审批的报名：没建户、没扣费，退场时直接置 cancelled。"""
    seeded = await _seed_agent(pool_available=POOL)
    start = date.today() + timedelta(days=1)
    contest = Contest(
        id=None,
        name="审批制赛",
        start_date=start,
        end_date=start + timedelta(days=DURATION_DAYS[Duration.SPRINT_30]),
        duration=Duration.SPRINT_30,
        status=ContestStatus.PUBLISHED,
        entry_fee=FEE,
        initial_capital=INITIAL,
    )
    async with session_scope() as session:
        repo = SqlContestRepository(session)
        created = await repo.create_contest(contest)
        assert created.id is not None
        await repo.create_entry(
            ContestEntry(
                id=None,
                contest_id=created.id,
                agent_id=seeded.agent_id,
                status=EntryStatus.PENDING_APPROVAL,
            )
        )
    contest_id = created.id
    try:
        async with session_scope() as session:
            result = await ReleaseContestAccountsOnAgentExit(
                SqlContestRepository(session), _trading()
            ).execute(agent_id=seeded.agent_id)
        assert result["count"] == 1
        assert result["items"][0]["status"] == EntryStatus.CANCELLED.value
        assert await _contest_accounts(contest_id) == []
    finally:
        await _drop([contest_id], seeded)


async def test_rest_unbind_rejected_then_allowed_after_contest(api_client) -> None:
    """真 app + 真库：走 HTTP 和解绑入口，而不是直接调用例。

    用例层测不出「路由有没有把 by_system 传错」「错误码有没有被 api 层包成别的形状」，
    这两条恰恰是最容易悄悄坏的地方。赛期内 409 `account.contest_locked`，赛事结束后
    同一条 DELETE 必须放行（lock 只到结算），否则用户永远解绑不了。
    """
    from httpx import AsyncClient

    from app.shared.kernel.jwt import encode_token

    seeded = await _seed_agent(pool_available=POOL)
    contest_id, _, _ = await _create_contest(name="周赛HTTP")
    try:
        await _join(contest_id, seeded.agent_id)
        _, account_id = await _entry(contest_id)
        assert account_id is not None
        token, _ = encode_token(
            subject=seeded.owner_principal_id,
            claims={"uid": str(seeded.owner_user_id), "name": "item378"},
            secret=settings.user_jwt_secret,
            ttl_hours=1,
        )
        headers = {"Authorization": f"Bearer {token}"}
        client: AsyncClient = api_client
        url = f"/api/v1/my/agents/{seeded.agent_id}/accounts/{account_id}"

        response = await client.delete(url, headers=headers)
        assert response.status_code == 409, response.text
        data = response.json()["data"]
        assert data["code"] == "account.contest_locked"
        assert data["message"] == "比赛账户在赛期内与参赛 agent 强绑定，不可解绑"
        assert data["detail"]["contest_id"] == contest_id
        assert data["detail"]["contest_phase"] == "running"
        assert data["detail"]["binding_locked"] is True
        assert await _active_bindings(account_id) == 1

        # 账户列表要给出前端判断依据
        listed = await client.get(f"/api/v1/my/agents/{seeded.agent_id}/accounts", headers=headers)
        assert listed.status_code == 200, listed.text
        rows = listed.json()["data"]["items"]
        row = next(item for item in rows if item["account_id"] == str(account_id))
        assert row["is_contest"] is True
        assert row["contest_id"] == contest_id
        assert row["binding_locked"] is True
        assert row["binding_lock_reason"]

        # 赛后（settling → 结算完成）锁解除，同一条 DELETE 放行
        async with session_scope() as session:
            await session.execute(
                text("UPDATE contest SET status = 'finished', settled_at = now() WHERE id = :cid"),
                {"cid": contest_id},
            )
            await session.commit()
        after = await client.delete(url, headers=headers)
        assert after.status_code == 200, after.text
        assert await _active_bindings(account_id) == 0
    finally:
        await _drop([contest_id], seeded)


async def test_rest_subscription_lock_follows_contest_phase(api_client) -> None:
    """真 app + 真库：报名后比赛事件不可退订，赛后同一条 PUT 放行。

    用例层只能证明 `_require_locked` 的逻辑；路由有没有把锁传进去、`where` 被改窄时
    会不会漏判，只有走 HTTP 才看得见。
    """
    from httpx import AsyncClient

    from app.shared.kernel.jwt import encode_token

    seeded = await _seed_agent(pool_available=POOL)
    contest_id, _, _ = await _create_contest(name="订阅赛")
    try:
        await _join(contest_id, seeded.agent_id)
        token, _ = encode_token(
            subject=seeded.owner_principal_id,
            claims={"uid": str(seeded.owner_user_id), "name": "item378-sub"},
            secret=settings.user_jwt_secret,
            ttl_hours=1,
        )
        headers = {"Authorization": f"Bearer {token}"}
        client: AsyncClient = api_client
        base = f"/api/v1/my/agents/{seeded.agent_id}/subscription"

        current = await client.get(base, headers=headers)
        assert current.status_code == 200, current.text
        fact = current.json()["data"]
        # 一条类型一项（前端按类型禁用开关），不是一个赛事一项
        locks = fact["locked_event_types"]
        assert {lock["contest_id"] for lock in locks} == {contest_id}
        assert {lock["event_type"] for lock in locks} == set(CONTEST_SUBSCRIPTION_EVENTS)
        assert {lock["code"] for lock in locks} == {"subscription.contest_locked"}
        on = list(fact["on"])
        assert "contest.finished" in on
        # 整条替换必须先满足「必订事件」（`REQUIRED_SUBSCRIPTIONS`），否则 422 抢在锁判定之前
        on_full = ["agent.config_changed", *on]

        body = {"on": [t for t in on_full if t != "contest.finished"], "where": {}, "priority": 2}
        rejected = await client.put(base, json=body, headers=headers)
        assert rejected.status_code == 409, rejected.text
        data = rejected.json()["data"]
        assert data["code"] == "subscription.contest_locked"
        assert data["message"] == "比赛期间不可取消比赛事件订阅"
        assert data["detail"]["contest_id"] == contest_id
        assert data["detail"]["event_type"] == "contest.finished"

        same = await client.put(
            base, json={"on": on_full, "where": {}, "priority": 2}, headers=headers
        )
        assert same.status_code == 200, same.text

        async with session_scope() as session:
            await session.execute(
                text("UPDATE contest SET status = 'finished', settled_at = now() WHERE id = :cid"),
                {"cid": contest_id},
            )
            await session.commit()
        after = await client.get(base, headers=headers)
        assert after.json()["data"]["locked_event_types"] == []
        dropped = await client.put(
            base,
            json={"on": [t for t in on_full if t != "contest.finished"], "where": {}, "priority": 2},
            headers=headers,
        )
        assert dropped.status_code == 200, dropped.text
        assert "contest.finished" not in dropped.json()["data"]["on"]
    finally:
        await _drop([contest_id], seeded)


async def test_my_accounts_lists_personal_and_contest_accounts(api_client) -> None:
    """item 385 真库回归：`/my/accounts` 同时有个人户与比赛户时不能 500。

    根因形态：比赛账户的锁投影曾把 `account_id` 以 `str` 副本并进 payload，
    覆盖掉 `_account_payload` 里的 UUID 主键；列表 `sort(key=(archived, account_id))`
    拿 str 和 UUID 比大小 → `TypeError: '<' not supported ...`。只有真库里
    「两种账户并存」才走到比较，假仓储/单账户数据都发现不了。
    """
    from httpx import AsyncClient

    from app.shared.kernel.jwt import encode_token

    seeded = await _seed_agent(pool_available=POOL)
    contest_id, _, _ = await _create_contest(name="周赛列表")
    try:
        personal_id = await _personal_account(seeded.owner_principal_id)
        await _join(contest_id, seeded.agent_id)
        _, contest_account_id = await _entry(contest_id)
        assert contest_account_id is not None
        token, _ = encode_token(
            subject=seeded.owner_principal_id,
            claims={"uid": str(seeded.owner_user_id), "name": "item385"},
            secret=settings.user_jwt_secret,
            ttl_hours=1,
        )
        client: AsyncClient = api_client
        response = await client.get(
            "/api/v1/my/accounts", headers={"Authorization": f"Bearer {token}"}
        )
        assert response.status_code == 200, response.text
        items = response.json()["data"]["items"]
        assert {item["account_id"] for item in items} == {
            str(personal_id),
            str(contest_account_id),
        }
        # 前端本金页依赖的字段：通用字段每行都有，比赛锁字段只在比赛户上（个人户没有锁）
        for item in items:
            for key in (
                "account_id",
                "archived",
                "playbook_key",
                "playbook_source",
                "contest_id",
            ):
                assert key in item, key
        contest_row = next(
            item for item in items if item["account_id"] == str(contest_account_id)
        )
        assert contest_row["contest_id"] == contest_id
        assert contest_row["contest_phase"] == "running"
        assert contest_row["binding_locked"] is True
    finally:
        await _drop([contest_id], seeded)
