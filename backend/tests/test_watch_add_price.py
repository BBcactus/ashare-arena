"""watch_item 创建时快照三列（add_price / add_change_pct / add_quote_at）。

三个字段都是**创建时刻**的行情快照，写入后不再变化；「加入后涨跌幅」由前端用现价
与 `add_price` 现算，后端不存（见 `docs/data-model.md` watch_item）。

覆盖：
1. `AddWatch` 有行情 → 三字段落库并回显（Decimal 走字符串，时间走北京时间 ISO）；
2. 没有行情端口 / 端口取不到该代码 / **行情价 <= 0** → 三字段 None，但 watch 照建
   （不拿 0 冒充快照）；
3. 行情源抛 `DataUnavailable` → 同上，失败不影响建 watch；
4. 路由链路（真库 + 真 app）：`POST /api/v1/watchlist` 与 `GET /api/v1/watchlist`
   都带这三个字段；端口从 `app.state.marketdata.quote_port` 注入。

迁移链单头由 `tests/test_migrations.py` 统一校验，这里不重复。
"""
from __future__ import annotations

import uuid
from typing import Any
from uuid import UUID

import pytest
from httpx import AsyncClient
from sqlalchemy import text

from app.agent.application.watchlist import AddWatch
from app.shared.infra.db import session_scope
from app.shared.kernel.errors import DataUnavailable
from app.shared.kernel.time import to_beijing_iso
from tests.identity_fixtures import agent_uuid
from tests.test_chat_watchlist import FakeAgentRepo
from tests.test_watch_evaluator import NOW, FakeQuotes, _quote

LOOP_SCOPE = "session"
pytestmark = pytest.mark.asyncio(loop_scope=LOOP_SCOPE)


@pytest.fixture
def repo() -> FakeAgentRepo:
    return FakeAgentRepo()


# ---------------------------------------------------------------- AddWatch 快照


async def test_add_watch_snapshots_quote(repo: FakeAgentRepo) -> None:
    quotes = FakeQuotes({"600000": _quote(price="10.50", change_pct="0.0512")})

    fact = await AddWatch(repo, quotes).execute(agent_id=agent_uuid(1), code="600000", now=NOW)

    assert fact["add_price"] == "10.5000"
    assert fact["add_change_pct"] == "0.051200"  # ratio 原样，前端自己乘 100
    assert fact["add_quote_at"] == to_beijing_iso(NOW)
    # 落库的是同一份快照，不是回显时现取的
    assert repo.watch[0].add_price == _quote(price="10.50").price
    assert quotes.calls == [["600000"]]


async def test_add_watch_without_quote_source_keeps_snapshot_null(
    repo: FakeAgentRepo,
) -> None:
    fact = await AddWatch(repo).execute(agent_id=agent_uuid(1), code="600000", now=NOW)

    assert fact["add_price"] is None
    assert fact["add_change_pct"] is None
    assert fact["add_quote_at"] is None
    assert repo.watch[0].code == "600000"


async def test_add_watch_with_quote_miss_keeps_snapshot_null(repo: FakeAgentRepo) -> None:
    """行情端口在，但这只票没报价（停牌 / 代码写错）——建 watch 成功、三字段 None。"""
    quotes = FakeQuotes({"000001": _quote(code="000001")})

    fact = await AddWatch(repo, quotes).execute(agent_id=agent_uuid(1), code="600000", now=NOW)

    assert fact["add_price"] is None
    assert fact["add_quote_at"] is None


async def test_add_watch_zero_price_is_not_a_snapshot(repo: FakeAgentRepo) -> None:
    """零价（`stock/get` 偶发返回 price=0）不是有效行情：三列全 NULL，不写 0。

    写 0 会让前端的派生收益拿到 0 分母，还在库里留下一条非法快照。口径与
    `domain/watch.py::evaluate_watch` 一致（`price <= 0` = 缺数据）。
    """
    quotes = FakeQuotes(
        {"600000": _quote(price="0", limit_up=None, limit_down=None, change_pct="0")}
    )

    fact = await AddWatch(repo, quotes).execute(agent_id=agent_uuid(1), code="600000", now=NOW)

    assert fact["add_price"] is None
    assert fact["add_change_pct"] is None
    assert fact["add_quote_at"] is None
    assert repo.watch[0].add_price is None
    assert repo.watch[0].add_change_pct is None
    assert repo.watch[0].add_quote_at is None


async def test_add_watch_survives_quote_source_failure(repo: FakeAgentRepo) -> None:
    quotes = FakeQuotes(error=DataUnavailable("行情源不可用"))

    fact = await AddWatch(repo, quotes).execute(agent_id=agent_uuid(1), code="600000", now=NOW)

    assert fact["add_price"] is None
    assert fact["add_change_pct"] is None
    assert fact["add_quote_at"] is None
    assert len(repo.watch) == 1


# ---------------------------------------------------------------- 路由链路（真库）

_CODE = "600000"


async def _temp_agent() -> tuple[int, dict[str, str]]:
    """造一个临时 agent + apikey（不碰种子数据），返回 (agent_id, headers)。"""
    from app.identity.application.agents import IssueApiKey
    from app.identity.infrastructure.sql_repository import SqlIdentityRepository

    tag = f"watchprice-{uuid.uuid4().hex[:10]}"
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
                        "INSERT INTO agent (principal_id, name, role, memory_namespace, status) "
                        "VALUES (:pid, :name, '稳健打板手', :ns, 'active') RETURNING id"
                    ),
                    {"pid": principal_id, "name": tag, "ns": f"agent.{tag}"},
                )
            ).scalar_one()
        )
        plain, _key = await IssueApiKey(SqlIdentityRepository(session)).execute(
            agent_id=agent_id, name=f"watchprice-{tag}", ttl_days=1
        )
        await session.commit()
    return agent_id, {"Authorization": f"Bearer {plain}"}


async def _drop_temp_agent(agent_id: UUID) -> None:
    async with session_scope() as session:
        await session.execute(
            text("DELETE FROM watch_item WHERE agent_id = :aid"), {"aid": agent_id}
        )
        principal_id = (
            await session.execute(
                text("SELECT principal_id FROM agent WHERE id = :aid"), {"aid": agent_id}
            )
        ).scalar_one_or_none()
        await session.execute(text("DELETE FROM agent WHERE id = :aid"), {"aid": agent_id})
        if principal_id is not None:
            await session.execute(
                text("DELETE FROM apikey WHERE principal_id = :pid"), {"pid": principal_id}
            )
            await session.execute(
                text("DELETE FROM principal WHERE id = :pid"), {"pid": principal_id}
            )
        await session.commit()


async def test_watchlist_api_returns_add_snapshot(
    api_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """POST/GET 都带三字段；端口确实取自 `app.state.marketdata.quote_port`。"""
    from app.agent.api import routes as agent_routes
    from app.main import app as arena_app

    quote = _quote(code=_CODE, price="10.50", change_pct="0.0512")
    expected_port = arena_app.state.marketdata.quote_port

    def _fake_adapter(port: Any) -> FakeQuotes:
        assert port is expected_port, "行情端口必须来自 app.state.marketdata"
        return FakeQuotes({_CODE: quote})

    monkeypatch.setattr(agent_routes, "MarketWatchQuoteAdapter", _fake_adapter)

    agent_id, headers = await _temp_agent()
    try:
        created = await api_client.post(
            "/api/v1/watchlist", json={"code": _CODE, "note": "快照"}, headers=headers
        )
        assert created.status_code == 200, created.text
        fact = created.json()["data"]["fact"]
        assert fact["add_price"] == "10.5000"
        assert fact["add_change_pct"] == "0.051200"
        assert fact["add_quote_at"] == to_beijing_iso(NOW)

        listed = await api_client.get("/api/v1/watchlist", headers=headers)
        assert listed.status_code == 200, listed.text
        items = listed.json()["data"]["fact"]["items"]
        assert len(items) == 1
        assert items[0]["add_price"] == "10.5000"
        assert items[0]["add_quote_at"] == to_beijing_iso(NOW)
    finally:
        await _drop_temp_agent(agent_id)
