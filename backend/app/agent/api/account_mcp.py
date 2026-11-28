"""账户所有者的 MCP 工具。读写均转发用户 REST 接口，由其校验账户归属、规则并写审计。"""
from __future__ import annotations

from typing import Annotated, Any

from pydantic import Field

from app.agent.api.mcp_server import ArenaError, CheckedMCPServer, _gap, _request
from app.trading.api.binding_routes import MyAccountRulesBody

server = CheckedMCPServer(
    name="ashare-account",
    title="股票账户配置",
    instructions="先用 account_rules_get 查账户编号和现行规则。修改时指定账户，只提交用户要改的字段。"
    "板块空数组禁止全部买入，打法空数组取消打法白名单。保存后以返回的 fact.rules 为准。",
)


@server.tool(description="查询我的股票账户及交易规则。省略 account_id 列出账户及各自 rules，指定则返回该户详情。")
async def account_rules_get(
    account_id: Annotated[int | None, Field(ge=1)] = None,
) -> dict[str, Any]:
    path = "/api/v1/my/accounts"
    try:
        return await _request("GET", path if account_id is None else f"{path}/{account_id}")
    except ArenaError as exc:
        return _gap(exc)


@server.tool(description="局部修改指定股票账户的买入规则。changes 只传要改的字段。"
             "单票、总仓、日亏均为比例（0.2 表示 20%）。allowed_boards 可选 main/gem/star/bse，"
             "空数组禁止所有板块买入。allowed_playbooks 使用打法 key，空数组表示不限。返回保存后的 fact.rules。")
async def account_rules_update(
    account_id: Annotated[int, Field(ge=1)],
    changes: MyAccountRulesBody,
) -> dict[str, Any]:
    try:
        return await _request(
            "PATCH", f"/api/v1/my/accounts/{account_id}/rules",
            json=changes.model_dump(exclude_none=True, mode="json"),
        )
    except ArenaError as exc:
        return _gap(exc)
