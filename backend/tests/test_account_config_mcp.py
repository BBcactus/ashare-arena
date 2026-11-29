"""账户 MCP 从 JSON-RPC 请求到用户 REST 路由，使用隔离的账户和登录身份。"""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from app.agent.api import account_mcp, mcp_http, mcp_server
from app.identity.api.deps import require_user
from app.shared.kernel.envelope import api_error
from app.shared.kernel.errors import DomainError, Unauthorized
from app.trading.api import binding_routes
from tests.identity_fixtures import principal_uuid, user_uuid
from tests.test_account_rules_write import _Container
from tests.test_capital_pool import FakeRepo, _account


def test_owner_config_transport_and_account_boundaries(monkeypatch):
    owner = SimpleNamespace(principal_id=principal_uuid(1), user=SimpleNamespace(id=user_uuid(7)))
    repo = FakeRepo()
    repo.session = None
    mine = _account(repo, principal_id=principal_uuid(1))
    other = _account(repo, principal_id=principal_uuid(2))
    contest = _account(repo, principal_id=principal_uuid(1), source="contest")
    audit = AsyncMock()

    async def authenticate(token):
        if token != "test.owner.jwt":
            raise Unauthorized("登录凭证无效")
        return owner

    app = FastAPI(lifespan=mcp_http.lifespan)
    app.add_middleware(mcp_http.McpPathMiddleware)
    app.mount("/mcp/account", mcp_http.account_app)
    app.mount("/mcp", mcp_http.app)
    rest = FastAPI()
    rest.include_router(binding_routes.router)
    rest.state.trading = _Container(repo)
    rest.dependency_overrides[require_user] = lambda: owner

    @rest.exception_handler(DomainError)
    async def domain_error(request, exc):
        return JSONResponse(api_error(exc), status_code=exc.http_status)

    monkeypatch.setattr(binding_routes, "_my_principals", AsyncMock(return_value={principal_uuid(1)}))
    monkeypatch.setattr(binding_routes, "audit_record", audit)
    repo.list_positions = AsyncMock(return_value=[])
    repo.count_account_activity = AsyncMock(return_value={"total": 0})
    repo.list_accounts_by_principal = AsyncMock(return_value=[mine, contest])
    monkeypatch.setattr(binding_routes, "_quote_map", AsyncMock(return_value=({}, [])))
    rest.state.trading.market = None
    monkeypatch.setattr(mcp_http, "user_from_token", authenticate)
    client_class = httpx.AsyncClient

    def rest_client(**kwargs):
        return client_class(transport=httpx.ASGITransport(app=rest), **kwargs)

    monkeypatch.setattr(mcp_server.httpx, "AsyncClient", rest_client)
    with TestClient(app, base_url="http://127.0.0.1:8700") as client:
        def rpc(method, params, token="test.owner.jwt"):
            return client.post(
                "/mcp/account",
                headers={"Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream"},
                json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
                follow_redirects=False,
            )

        def update(account_id, changes):
            args = {"account_id": str(account_id), "changes": changes}
            return rpc("tools/call", {"name": "account_rules_update", "arguments": args}).json()["result"]

        def read(args):
            return rpc("tools/call", {"name": "account_rules_get", "arguments": args}).json()["result"]["structuredContent"]

        assert rpc("tools/list", {}, token="zt_agent").status_code == 401
        assert rpc("tools/list", {}, token="invalid.owner.jwt").status_code == 401
        inventory = rpc("tools/list", {}).json()["result"]["tools"]
        assert {item["name"] for item in inventory} == {"account_rules_get", "account_rules_update"}
        assert {item["account_id"] for item in read({})["fact"]["items"]} == {str(mine.id), str(contest.id)}
        result = update(mine.id, {"allowed_boards": [], "max_trades_per_day": 0})
        assert result["structuredContent"]["fact"]["rules"]["allowed_boards"] == []
        assert mine.rules.mandate.max_trades_per_day == 0
        assert read({"account_id": str(mine.id)})["fact"]["rules"] == result["structuredContent"]["fact"]["rules"]
        assert audit.await_count == 1
        for account_id, code in [(other.id, "account.not_found"), (contest.id, "account.contest_rules")]:
            denied = update(account_id, {"allowed_boards": ["star"]})
            assert code in denied["structuredContent"]["gap"]
        assert update(mine.id, {"allowed_board": ["star"]})["isError"]
        assert audit.await_count == 1
        assert account_mcp.server is not mcp_server.server
