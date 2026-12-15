"""真实 Postgres 上的删除链路（item 151：`apikey.agent_id` 不存在 → 500）。

为什么还要一份真库用例：`test_agent_delete.py` 的 sqlite 假表只能证明语句逻辑，
证明不了「真实表有这一列」——item 151 的 500 正是假表多给了 `apikey.agent_id`
才漏过去的。这里跑两件事：

1. **清单契约**：`shared.agent_purge` 声明的每张表、每个归属列，在
   `information_schema` 里都必须真的存在（反向也守：`apikey` 真的没有 `agent_id`）。
2. **端到端**：走真实 app（含 `DomainError → HTTP` 的异常处理器）的
   `DELETE /api/v1/my/agents/{id}`，逐表断言级联真的被清、重复删除不 500、
   有持仓/在途时被 409 拦下且一行都不写。

DB 不可用时整个文件 skip（与 `conftest.api_client` 同口径，见 `docs/standards/api-contract.md` §4）。
"""
from __future__ import annotations

import uuid
from collections import defaultdict
from collections.abc import AsyncIterator
from typing import Any, NamedTuple

import httpx
import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

from app.identity.api.deps import require_user
from app.identity.application.users import UserContext
from app.identity.domain.models import UserAccount as DomainUser
from app.shared.agent_purge.domain import (
    AGENT_KEYED_RUNTIME_TABLES,
    HISTORY_TABLES,
    OWNED_TABLES,
    PRINCIPAL_KEYED_TABLES,
    history_owner_columns,
)
from app.shared.infra.db import session_scope
from tests.identity_fixtures import user_uuid

LOOP_SCOPE = "session"
OWNER_ID = user_uuid(999151)
ACTOR = "test-agent-delete-db"


class TempAgent(NamedTuple):
    """一次用例造的临时数据：teardown 靠这几个 id 清干净。"""

    agent_id: int
    principal_id: int
    key_id: int
    playbook_id: int
    preset_playbook_id: int
    account_id: int | None
    note_id: int | None


def _user_ctx() -> UserContext:
    return UserContext(
        user=DomainUser(
            id=OWNER_ID,
            principal_id=OWNER_ID,
            username=ACTOR,
            display_name=ACTOR,
            status="active",
            last_login_at=None,
            created_at=None,  # type: ignore[arg-type]
        ),
        principal_id=OWNER_ID,
    )


class _EmptyMarket:
    """删除路由只读 `.market` 的存在；真走到收口时也只要 `quotes`，回空表不摸上游。

    本文件不跑 lifespan，`app.state.trading` 不会被装配；这里补最小 stub，
    避免删除用例依赖「别的模块先设置过」的执行顺序。
    """

    async def quotes(self, codes: list[str]) -> dict[str, Any]:
        return {}


class _TradingStub:
    market = _EmptyMarket()


@pytest_asyncio.fixture(loop_scope=LOOP_SCOPE)
async def delete_client() -> AsyncIterator[AsyncClient]:
    """真 app + 冒充业主的 `require_user`；不跑 lifespan（删除用例不依赖容器）。

    **必须是函数级**：`dependency_overrides` 挂在进程里唯一的 `app` 上，session 级
    会让「冒充业主 999151」泄漏到后面所有模块（item 153 的 `/my/*` 真库用例就撞上过，
    请求全部落到不存在的 999151）。用完即清。
    """
    from app.main import app

    try:
        async with session_scope() as session:
            await session.execute(text("select 1"))
    except Exception as exc:  # noqa: BLE001 - 任何连库失败都只表示「本机无库」
        pytest.skip(f"删除链路真库用例需要 backend/.env 的 DATABASE_URL：{exc}")

    # 删除路由要读 `request.app.state.trading.market`（生产由 lifespan 装配）。
    # 用完还原，不让 stub 泄漏给其它模块。
    had_trading = hasattr(app.state, "trading")
    previous_trading = getattr(app.state, "trading", None)
    app.state.trading = _TradingStub()

    app.dependency_overrides[require_user] = _user_ctx
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://test",
        ) as client:
            yield client
    finally:
        app.dependency_overrides.pop(require_user, None)
        if had_trading:
            app.state.trading = previous_trading
        else:
            del app.state.trading


async def _spawn(
    *, with_position: bool = False, with_note: bool = False, with_binding: bool = False
) -> TempAgent:
    """造一个临时 agent 及其运行时行；账户/持仓/笔记按用例需要加。"""
    tag = f"del151-{uuid.uuid4().hex[:10]}"
    async with session_scope() as session:
        principal_id = (
            (
                await session.execute(
                    text(
                        "INSERT INTO principal (kind, display_name) "
                        "VALUES ('agent', :tag) RETURNING id"
                    ),
                    {"tag": tag},
                )
            ).scalar_one()
        )
        agent_id = (
            (
                await session.execute(
                    text(
                        "INSERT INTO agent (principal_id, name, role, memory_namespace, "
                        "owner_user_id, status) "
                        "VALUES (:pid, :name, '稳健打板手', :ns, :owner, 'active') RETURNING id"
                    ),
                    {"pid": principal_id, "name": tag, "ns": f"agent.{tag}", "owner": OWNER_ID},
                )
            ).scalar_one()
        )
        key_id = int(
            (
                await session.execute(
                    text(
                        "INSERT INTO apikey (principal_id, key_hash, name) "
                        "VALUES (:pid, :hash, 'item151') RETURNING id"
                    ),
                    {"pid": principal_id, "hash": f"hash-{tag}"},
                )
            ).scalar_one()
        )
        await session.execute(
            text("INSERT INTO wake_policy (agent_id) VALUES (:aid)"), {"aid": agent_id}
        )
        # 该 agent 自己生成的私有打法（硬删时属于 OWNED，应被清）
        playbook_id = int(
            (
                await session.execute(
                    text(
                        "INSERT INTO playbook (key, name, template, source, agent_id, user_id) "
                        "VALUES (:key, '临时打法', '{}'::jsonb, 'agent', :aid, :uid) RETURNING id"
                    ),
                    {"key": f"pb-{tag}", "aid": agent_id, "uid": OWNER_ID},
                )
            ).scalar_one()
        )
        preset_playbook_id = int(
            (
                await session.execute(
                    text(
                        "INSERT INTO playbook (key, name, template, source, agent_id, user_id) "
                        "VALUES (:key, '临时预设', '{}'::jsonb, 'preset', NULL, :uid) "
                        "RETURNING id"
                    ),
                    {"key": f"preset-{tag}", "uid": OWNER_ID},
                )
            ).scalar_one()
        )
        await session.execute(
            text(
                "INSERT INTO agent_playbook_link (agent_id, playbook_id) "
                "VALUES (:aid, :pid)"
            ),
            {"aid": agent_id, "pid": playbook_id},
        )
        account_id: int | None = None
        if with_position:
            account_id = (
                (
                    await session.execute(
                        text(
                            "INSERT INTO capital_account (principal_id, name, source) "
                            "VALUES (:pid, :name, 'personal') RETURNING id"
                        ),
                        {"pid": principal_id, "name": tag},
                    )
                ).scalar_one()
            )
            await session.execute(
                text(
                    "INSERT INTO oms_position (account_id, code, qty_total, qty_available) "
                    "VALUES (:aid, '600000', 500, 500)"
                ),
                {"aid": account_id},
            )
            if with_binding:
                await session.execute(
                    text(
                        "INSERT INTO agent_account_binding (agent_id, account_id, owner_user_id) "
                        "VALUES (:aid, :acc, :uid)"
                    ),
                    {"aid": agent_id, "acc": account_id, "uid": OWNER_ID},
                )
        note_id: int | None = None
        if with_note:
            note_id = int(
                (
                    await session.execute(
                        text(
                            "INSERT INTO note (agent_id, subject, claim, evidence, confidence, as_of) "
                            "VALUES (:aid, '600000 一进二', '连板可期', '龙虎榜', 0.6, now()) "
                            "RETURNING id"
                        ),
                        {"aid": agent_id},
                    )
                ).scalar_one()
            )
    return TempAgent(
        agent_id=agent_id,
        principal_id=principal_id,
        key_id=key_id,
        playbook_id=playbook_id,
        preset_playbook_id=preset_playbook_id,
        account_id=account_id,
        note_id=note_id,
    )


async def _cleanup(temp: TempAgent) -> None:
    """软删路径留下的行也清掉；删已不存在的行是 no-op。顺序遵守 FK（持仓→账户）。

    账户侧要按生产 `user_purge` 的顺序先清引用行再删 `capital_account`：本机若有
    真服务在跑，它的 matcher 每 3 秒会给所有有持仓的账户补一行 `oms_roll`（T+1 幂等标记），
    漏删就会在删账户时吃 FK violation。
    """
    async with session_scope() as session:
        params = {"aid": temp.agent_id, "pid": temp.principal_id, "acc": temp.account_id}
        account_rows: tuple[str, ...] = ()
        if temp.account_id is not None:
            account_rows = (
                "DELETE FROM risk_breaker WHERE account_id = :acc",
                "DELETE FROM oms_order WHERE account_id = :acc",
                "DELETE FROM oms_roll WHERE account_id = :acc",
                "DELETE FROM oms_position WHERE account_id = :acc",
                "DELETE FROM capital_account WHERE id = :acc",
            )
        for sql in (
            "DELETE FROM agent_account_binding WHERE agent_id = :aid",
            *account_rows,
            "DELETE FROM note WHERE agent_id = :aid",
            "DELETE FROM wake_policy WHERE agent_id = :aid",
            "DELETE FROM pairing_code WHERE agent_id = :aid",
            "DELETE FROM bridge_channel WHERE agent_id = :aid",
            "DELETE FROM principal_session WHERE agent_id = :aid",
            "DELETE FROM agent_playbook_link WHERE agent_id = :aid",
            "DELETE FROM playbook WHERE agent_id = :aid OR id IN (:pb, :preset)",
            "DELETE FROM apikey WHERE principal_id = :pid",
            "DELETE FROM agent WHERE id = :aid",
            "DELETE FROM principal WHERE id = :pid",
        ):
            if sql is None:
                continue
            await session.execute(
                text(sql),
                {**params, "pb": temp.playbook_id, "preset": temp.preset_playbook_id},
            )


@pytest_asyncio.fixture(loop_scope=LOOP_SCOPE)
async def temp_agent() -> AsyncIterator[TempAgent]:
    temp = await _spawn()
    try:
        yield temp
    finally:
        await _cleanup(temp)


async def _count(sql: str, **params: Any) -> int:
    async with session_scope() as session:
        return int((await session.execute(text(sql), params)).scalar_one())


def _data(response: httpx.Response) -> dict[str, Any]:
    payload = response.json()
    assert isinstance(payload, dict), payload
    return payload


def _guard_no_server_error(response: httpx.Response) -> None:
    """500 就是本次修的 bug：把响应原文钉在断言里，回归时一眼看到。"""
    assert response.status_code != 500, response.text


# -- 1. 清单契约：声明的表与归属列在真实库里真的存在 --------------------------------


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_purge_declarations_match_real_schema(delete_client: AsyncClient):
    async with session_scope() as session:
        rows = (
            await session.execute(
                text(
                    "SELECT table_name, column_name FROM information_schema.columns "
                    "WHERE table_schema = current_schema()"
                )
            )
        ).all()
    columns: dict[str, set[str]] = defaultdict(set)
    for table_name, column_name in rows:
        columns[str(table_name)].add(str(column_name))

    for name in (*HISTORY_TABLES, *OWNED_TABLES, *AGENT_KEYED_RUNTIME_TABLES):
        assert name in columns, f"{name} 在清理清单里，但真实库里没有这张表"
        expected = (
            history_owner_columns(name) if name in HISTORY_TABLES else ("agent_id",)
        )
        for column in expected:
            assert column in columns[name], (
                f"{name} 在清理清单里按 {column} 清，但真实库没有这列"
                "（item 151 的 500 就是这个）"
            )
    for name in PRINCIPAL_KEYED_TABLES:
        assert name in columns, f"{name} 在清理清单里，但真实库里没有这张表"
        assert "principal_id" in columns[name], f"{name} 按 principal_id 清，但真实库没有这列"

    # 反向守卫：apikey 挂 principal，**没有** agent_id；哪天加了列这里会提醒去改清单
    assert "apikey" in PRINCIPAL_KEYED_TABLES
    assert "agent_id" not in columns["apikey"]
    assert not set(PRINCIPAL_KEYED_TABLES) & set(AGENT_KEYED_RUNTIME_TABLES)


# -- 2. 硬删：行清掉、名字可再用、重复删除不 500 ------------------------------------


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_hard_delete_clears_every_table_and_then_404(
    delete_client: AsyncClient, temp_agent: TempAgent
):
    agent_id, principal_id = temp_agent.agent_id, temp_agent.principal_id

    response = await delete_client.delete(f"/api/v1/my/agents/{agent_id}")
    _guard_no_server_error(response)
    assert response.status_code == 200, response.text
    assert _data(response)["data"]["mode"] == "hard"

    # 逐表断言：运行时行、私有打法、agent 行都没了
    assert await _count("SELECT count(*) FROM agent WHERE id = :aid", aid=agent_id) == 0
    assert (
        await _count("SELECT count(*) FROM apikey WHERE principal_id = :pid", pid=principal_id)
        == 0
    )
    assert await _count("SELECT count(*) FROM wake_policy WHERE agent_id = :aid", aid=agent_id) == 0
    assert (
        await _count("SELECT count(*) FROM agent_playbook_link WHERE agent_id = :aid", aid=agent_id)
        == 0
    )
    assert (
        await _count("SELECT count(*) FROM playbook WHERE agent_id = :aid", aid=agent_id) == 0
    )
    # 预设打法（agent_id IS NULL）不能跟着没了
    assert (
        await _count("SELECT count(*) FROM playbook WHERE id = :pid", pid=temp_agent.preset_playbook_id)
        == 1
    )
    # 审计留痕：删除本身要能追到
    assert (
        await _count(
            "SELECT count(*) FROM audit_log WHERE action = 'my.agent.delete' "
            "AND subject_id = :sid",
            sid=str(agent_id),
        )
        == 1
    )

    # 重复删除：幂等，404 而不是 500（行已无，_owned_agent 先拦）
    again = await delete_client.delete(f"/api/v1/my/agents/{agent_id}")
    _guard_no_server_error(again)
    assert again.status_code == 404, again.text


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_soft_delete_keeps_history_but_clears_runtime(delete_client: AsyncClient):
    temp = await _spawn(with_note=True)
    try:
        response = await delete_client.delete(f"/api/v1/my/agents/{temp.agent_id}")
        _guard_no_server_error(response)
        assert response.status_code == 200, response.text
        assert _data(response)["data"]["mode"] == "soft"

        assert (
            await _count("SELECT count(*) FROM agent WHERE id = :aid", aid=temp.agent_id) == 1
        )
        assert (
            await _count(
                "SELECT count(*) FROM agent WHERE id = :aid AND deleted_at IS NOT NULL",
                aid=temp.agent_id,
            )
            == 1
        )
        # 软删保留笔记，但凭据与唤醒策略照清（否则 listener 还在轮询一个已删的 agent）
        assert await _count("SELECT count(*) FROM note WHERE id = :nid", nid=temp.note_id) == 1
        assert (
            await _count("SELECT count(*) FROM apikey WHERE principal_id = :pid", pid=temp.principal_id)
            == 0
        )
        assert (
            await _count("SELECT count(*) FROM wake_policy WHERE agent_id = :aid", aid=temp.agent_id)
            == 0
        )

        # 重复删除：软删分支幂等返回 200/soft，不 500
        again = await delete_client.delete(f"/api/v1/my/agents/{temp.agent_id}")
        _guard_no_server_error(again)
        assert again.status_code == 200, again.text
        assert _data(again)["data"]["mode"] == "soft"
    finally:
        await _cleanup(temp)


# -- 3. 有持仓 / 在途委托：409 拒绝，且一行都不写 -----------------------------------


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
@pytest.mark.parametrize("with_binding", [True, False], ids=["bound", "principal_only"])
async def test_delete_blocked_by_position(delete_client: AsyncClient, with_binding: bool):
    """两种账户归属都必须拦：走绑定行的，与直接挂在 agent 自己 principal 下的。

    `principal_only` 这条是实测里差点漏掉的：账户没绑定时，只按
    `owner_agent_id` / 绑定算会看不见持仓，删除就悄悄放过了。
    """
    temp = await _spawn(with_position=True, with_binding=with_binding)
    try:
        response = await delete_client.delete(f"/api/v1/my/agents/{temp.agent_id}")
        _guard_no_server_error(response)
        assert response.status_code == 409, response.text
        payload = _data(response)
        assert payload["data"]["code"] == "agent.delete_blocked"
        assert payload["data"]["detail"]["position_count"] == 1
        assert payload["data"]["detail"]["open_order_count"] == 0

        # 拦截发生在任何写之前：agent 还活着、key 还没吊销、策略还在
        assert (
            await _count(
                "SELECT count(*) FROM agent WHERE id = :aid AND deleted_at IS NULL "
                "AND status = 'active'",
                aid=temp.agent_id,
            )
            == 1
        )
        assert (
            await _count(
                "SELECT count(*) FROM apikey WHERE principal_id = :pid AND status = 'active'",
                pid=temp.principal_id,
            )
            == 1
        )
        assert (
            await _count("SELECT count(*) FROM wake_policy WHERE agent_id = :aid", aid=temp.agent_id)
            == 1
        )

        # 平掉之后同一个 agent 就能删了：拦截只看当下在途
        async with session_scope() as session:
            await session.execute(
                text("DELETE FROM oms_position WHERE account_id = :acc"), {"acc": temp.account_id}
            )
        after = await delete_client.delete(f"/api/v1/my/agents/{temp.agent_id}")
        _guard_no_server_error(after)
        assert after.status_code == 200, after.text
        assert _data(after)["data"]["mode"] == "hard"
    finally:
        await _cleanup(temp)
