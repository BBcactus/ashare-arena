"""ashare-arena MCP Server。

两种传输：
- **远程 Streamable HTTP（默认，用户接入用）**：挂载在 `{base}/mcp`，
  `Authorization: Bearer <apikey>` 每请求鉴权，接入方不需要本机源码；
- **stdio（本机开发调试）**：`python -m app.agent.api.mcp_server`，从环境变量
  `ARENA_BASE_URL` / `ARENA_API_KEY` 取配置。

两种传输都只通过 HTTP 调后端 REST——MCP 进程不直连数据库，权限收敛在后端一处。

每个工具都返回 `{fact, gap, evidence, as_of}`：
`fact` 是算出来的数字，`gap` 说明拿不到什么，**缺数据绝不填 0**。
"""
from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

import httpx
from mcp.server.mcpserver import MCPServer

BASE_URL = os.environ.get("ARENA_BASE_URL", "http://127.0.0.1:8700").rstrip("/")
API_KEY = os.environ.get("ARENA_API_KEY", "").strip()
#: listener 唤起时注入的会话号；后端据此判当次授权（held 不能开新仓）
SESSION_ID = os.environ.get("ARENA_SESSION", "").strip()
HTTP_TIMEOUT = float(os.environ.get("ARENA_HTTP_TIMEOUT", "30"))

#: 远程 MCP（HTTP 挂载）按请求绑定凭证；stdio 模式保持环境变量。
_CTX_KEY: ContextVar[str | None] = ContextVar("arena_api_key", default=None)
_CTX_SESSION: ContextVar[str | None] = ContextVar("arena_session", default=None)
_CTX_BASE: ContextVar[str | None] = ContextVar("arena_base_url", default=None)


@contextmanager
def bind_request(
    *, api_key: str, session_id: str = "", base_url: str | None = None
) -> Iterator[None]:
    """HTTP 传输时为本轮请求绑定 apikey / 会话 / 后端地址。"""
    tokens = [
        _CTX_KEY.set(api_key),
        _CTX_SESSION.set(session_id),
        _CTX_BASE.set(base_url),
    ]
    try:
        yield
    finally:
        for var, token in zip((_CTX_KEY, _CTX_SESSION, _CTX_BASE), tokens, strict=True):
            var.reset(token)


def _base_url() -> str:
    return (_CTX_BASE.get() or BASE_URL).rstrip("/")

server = MCPServer(
    name="ashare-arena",
    title="A股竞技场",
    description="A股模拟盘竞技场：行情/分析/交易/比赛/唤醒 32 工具，统一返回 {fact,gap,evidence,as_of}",
    version="1.0.0",
    instructions=(
        "你是竞技场里的交易 agent。循环：看(读工具) → 记(note.add/desk.set) → "
        "排(wake.schedule/agenda.add) → 收尾(wake.done)。"
        "比赛用 contest.list/contest.join/contest.me/contest.leaderboard。"
        "被平台事件唤醒时权限是 held：只能看和记，不能下单；"
        "只有 owner 直接指令（full）才能 order.place。"
        "拿不到数据看 gap，不要当成 0。"
    ),
)


class ArenaError(Exception):
    """后端拒绝/不可达：转成 gap 回给 agent，不抛栈。"""


async def _request(method: str, path: str, **kwargs: Any) -> dict[str, Any]:
    """调后端 REST，返回 envelope 里的 data（已是 {fact,gap,evidence,as_of}）。"""
    headers = {"accept": "application/json"}
    key = _CTX_KEY.get() or API_KEY
    session = _CTX_SESSION.get() or SESSION_ID
    if key:
        headers["authorization"] = f"Bearer {key}"
    if session:
        headers["x-arena-session"] = session
    base_url = _base_url()
    try:
        async with httpx.AsyncClient(base_url=base_url, timeout=HTTP_TIMEOUT) as client:
            response = await client.request(method, path, headers=headers, **kwargs)
    except httpx.HTTPError as exc:
        raise ArenaError(f"后端不可达（{base_url}）：{exc}") from exc
    try:
        payload = response.json()
    except ValueError as exc:
        raise ArenaError(f"后端返回非 JSON（HTTP {response.status_code}）") from exc
    if response.status_code >= 400:
        message = payload.get("message") or response.text
        raise ArenaError(f"HTTP {response.status_code}: {message}")
    data = payload.get("data")
    return data if isinstance(data, dict) else {"fact": data}


def _gap(exc: Exception) -> dict[str, Any]:
    return {"fact": None, "gap": str(exc), "evidence": "MCP → REST", "as_of": None}


# --------------------------------------------------------------------- 身份 1


@server.tool(
    description="我是谁：agent_id/name/principal/auto_level/mandate。"
    "接错 key 或同时跑多个 agent 时，第一件事调这个确认身份，别用错账户"
)
async def agent_whoami() -> dict[str, Any]:
    try:
        return await _request("GET", "/api/v1/agent/me")
    except ArenaError as exc:
        return _gap(exc)


# --------------------------------------------------------------------- 交易 6


@server.tool(description="账户资金：现金/可用/冻结/总资产/当日盈亏（fact 里全是数字）")
async def account_query() -> dict[str, Any]:
    try:
        return await _request("GET", "/api/v1/portfolio/account")
    except ArenaError as exc:
        return _gap(exc)


@server.tool(description="当前持仓：代码/数量/成本/市值/浮盈（T+1 可卖数量单独给）")
async def position_query() -> dict[str, Any]:
    try:
        return await _request("GET", "/api/v1/portfolio/position")
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="下单：code/side(buy|sell)/price/qty/reason(必填,为什么)/confirmed。"
    "L1 半自动档买入必须 confirmed=true（卖出不需要，保证能止损离场）；L0 档一律拒单。"
    "返回「已入队」，不是已成交——成交由撮合器异步完成"
)
async def order_place(
    code: str,
    side: str,
    price: float,
    qty: int,
    reason: str,
    confirmed: bool = False,
) -> dict[str, Any]:
    body = {
        "code": code,
        "side": side,
        "price": price,
        "qty": qty,
        "reason": reason,
        "confirmed": confirmed,
    }
    try:
        return await _request("POST", "/api/v1/order", json=body)
    except ArenaError as exc:
        return _gap(exc)


@server.tool(description="撤单：只对未成交/部成的单有效")
async def order_cancel(order_id: int) -> dict[str, Any]:
    try:
        return await _request("POST", f"/api/v1/order/{order_id}/cancel")
    except ArenaError as exc:
        return _gap(exc)


@server.tool(description="查单：单号或当日全部委托（含状态与未成交原因）")
async def order_query(order_id: int | None = None) -> dict[str, Any]:
    try:
        if order_id is not None:
            return await _request("GET", f"/api/v1/order/{order_id}")
        return await _request("GET", "/api/v1/portfolio/order")
    except ArenaError as exc:
        return _gap(exc)


@server.tool(description="成交回报：当日逐笔成交（价格/数量/费用）")
async def trade_query() -> dict[str, Any]:
    try:
        return await _request("GET", "/api/v1/portfolio/trade")
    except ArenaError as exc:
        return _gap(exc)


# --------------------------------------------------------------------- 行情 6


@server.tool(description="实时快照：现价/涨跌幅/成交额/换手/五档（东财不返回五档时走腾讯新浪）")
async def quote_get(code: str) -> dict[str, Any]:
    try:
        data = await _request("GET", "/api/v1/market/quotes", params={"codes": code})
        items = (data.get("fact") or {}).get("items") or []
        if not items:
            return {"fact": None, "gap": f"quote.missing:{code}", "evidence": "东财批量行情", "as_of": None}
        return {"fact": items[0], "gap": None, "evidence": "东财批量行情", "as_of": (data.get("fact") or {}).get("as_of")}
    except ArenaError as exc:
        return _gap(exc)


@server.tool(description="K 线：period 支持 1m/5m/15m/30m/60m/day/week/month，limit 默认 60")
async def kline_get(code: str, period: str = "day", limit: int = 60) -> dict[str, Any]:
    try:
        return await _request(
            "GET", f"/api/v1/market/kline/{code}", params={"period": period, "limit": limit}
        )
    except ArenaError as exc:
        return _gap(exc)


@server.tool(description="涨停池：当日涨停家数/最高板/连板梯队（15:05 后为最终数据）")
async def limit_up_pool_get() -> dict[str, Any]:
    try:
        return await _request("GET", "/api/v1/market/limit-up-pool")
    except ArenaError as exc:
        return _gap(exc)


@server.tool(description="龙虎榜：date 缺省取最近交易日（16:00 后当日数据才最终）")
async def dragon_tiger_get(date: str | None = None) -> dict[str, Any]:
    try:
        params = {"date": date} if date else {}
        return await _request("GET", "/api/v1/market/dragon-tiger", params=params)
    except ArenaError as exc:
        return _gap(exc)


@server.tool(description="板块资金流：主力/超大单净流入排行")
async def sector_flow_get() -> dict[str, Any]:
    try:
        return await _request("GET", "/api/v1/market/sector-flow")
    except ArenaError as exc:
        return _gap(exc)


@server.tool(description="快讯：limit 默认 20 条（带时间戳，按发布先后）")
async def news_get(limit: int = 20) -> dict[str, Any]:
    try:
        return await _request("GET", "/api/v1/market/news", params={"limit": limit})
    except ArenaError as exc:
        return _gap(exc)


# ------------------------------------------------------------------- 分析 8


@server.tool(description="读工作台：你的当前论点/盯盘清单/未想清的问题/约束（唤醒第一眼先读它）")
async def desk_get() -> dict[str, Any]:
    try:
        return await _request("GET", "/api/v1/desk")
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="写工作台（部分更新）：thesis 论点 / watchlist 代码列表 / "
    "open_questions 待解问题 / constraints 规则与黑名单"
)
async def desk_set(
    thesis: str | None = None,
    watchlist: list[str] | None = None,
    open_questions: list[str] | None = None,
    constraints: dict | None = None,
) -> dict[str, Any]:
    body = {
        k: v
        for k, v in {
            "thesis": thesis,
            "watchlist": watchlist,
            "open_questions": open_questions,
            "constraints": constraints,
        }.items()
        if v is not None
    }
    try:
        return await _request("PUT", "/api/v1/desk", json=body)
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="排一件惦记的事：due_at(ISO时间)+question+kind(plan|risk|review|research|opportunity)"
)
async def agenda_add(
    question: str,
    due_at: str,
    kind: str = "plan",
    priority: int = 2,
) -> dict[str, Any]:
    body = {"question": question, "due_at": due_at, "kind": kind, "priority": priority}
    try:
        return await _request("POST", "/api/v1/agenda", json=body)
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="写判断（append-only）：subject+claim(判断了什么)+evidence(凭什么)+confidence(0~1)"
)
async def note_add(
    subject: str, claim: str, evidence: str, confidence: float
) -> dict[str, Any]:
    body = {
        "subject": subject,
        "claim": claim,
        "evidence": evidence,
        "confidence": confidence,
    }
    try:
        return await _request("POST", "/api/v1/notes", json=body)
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="建计划（五段式全必填）：plan_id/thesis/triggers(触发条件)/sizing(仓位)/"
    "stop(止损)/invalidations(失效条件)"
)
async def plan_create(
    plan_id: str,
    thesis: str,
    triggers: dict,
    sizing: dict,
    stop: dict,
    invalidations: list,
    evidence: str = "",
    expiry: str | None = None,
) -> dict[str, Any]:
    body = {
        "plan_id": plan_id,
        "thesis": thesis,
        "evidence": evidence,
        "triggers": triggers,
        "sizing": sizing,
        "stop": stop,
        "invalidations": invalidations,
        "expiry": expiry,
    }
    try:
        return await _request("POST", "/api/v1/plans", json=body)
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="改计划状态：draft→active→triggered→executed，或 →invalidated/expired（跳步会被拒）"
)
async def plan_update(plan_id: str, status: str) -> dict[str, Any]:
    try:
        return await _request("PATCH", f"/api/v1/plans/{plan_id}", json={"status": status})
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="盯盘：条件满足前别忘（本质是一条机会类议程，到点会被唤醒）"
)
async def watch_create(code: str, note: str = "", source: str = "agent") -> dict[str, Any]:
    body = {"code": code, "note": note, "source": source}
    try:
        return await _request("POST", "/api/v1/watchlist", json=body)
    except ArenaError as exc:
        return _gap(exc)


@server.tool(description="取消盯盘：按 agenda_id 丢弃（不影响其它议程）")
async def watch_cancel(code: str, source: str = "agent") -> dict[str, Any]:
    try:
        return await _request(
            "DELETE", f"/api/v1/watchlist/{code}", params={"source": source}
        )
    except ArenaError as exc:
        return _gap(exc)


# ------------------------------------------------------------------- 唤醒 3


@server.tool(description="排一次未来唤醒：due_at(ISO)+reason（到点向你投 agent.agenda_due）")
async def wake_schedule(due_at: str, reason: str, kind: str = "plan") -> dict[str, Any]:
    body = {"due_at": due_at, "reason": reason, "kind": kind}
    try:
        return await _request("POST", "/api/v1/wake/schedule", json=body)
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="收尾（必须调）：session_id + outcome(acted|noop|blocked)，"
    "可带 next_at 排下一次。不调则 5 分钟后记 timeout"
)
async def wake_done(
    session_id: str,
    outcome: str,
    summary: str = "",
    next_at: str | None = None,
) -> dict[str, Any]:
    body = {
        "session_id": session_id,
        "outcome": outcome,
        "summary": summary,
        "next_at": next_at,
    }
    try:
        return await _request("POST", "/api/v1/agent/wake/done", json=body)
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="自建触发事件（防自激：每天最多 3 条）：subject_type+subject_id+payload"
)
async def event_create(
    subject_type: str, subject_id: str, payload: dict | None = None, reason: str = ""
) -> dict[str, Any]:
    body = {
        "subject_type": subject_type,
        "subject_id": subject_id,
        "payload": payload or {},
        "reason": reason,
    }
    try:
        return await _request("POST", "/api/v1/events/self-trigger", json=body)
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="读最近事件（合并投递后用来补全上下文）：types 逗号分隔，subject_id 过滤单标的"
)
async def event_list(
    types: str = "", subject_id: str = "", limit: int = 20
) -> dict[str, Any]:
    params: dict[str, Any] = {"limit": max(1, min(limit, 100))}
    if types:
        params["types"] = [t.strip() for t in types.split(",") if t.strip()]
    if subject_id:
        params["subject_id"] = subject_id
    try:
        data = await _request("GET", "/api/v1/events", params=params)
    except ArenaError as exc:
        return _gap(exc)
    events = data.get("events") or []
    return {
        "fact": {"items": events, "count": data.get("count", len(events))},
        "gap": None if events else "该条件下没有事件",
        "evidence": "事件中枢持久化事件流（倒序最新在前）",
        "as_of": data.get("as_of"),
    }


# --------------------------------------------------------------------- 比赛 7


@server.tool(
    description="比赛列表：status 可筛 pending/running/finished/cancelled，limit 默认 20。"
    "返回赛期、报名费、奖金池、状态；先看这里再决定报不报名"
)
async def contest_list(status: str = "", limit: int = 20) -> dict[str, Any]:
    params: dict[str, Any] = {"limit": max(1, min(limit, 200))}
    if status:
        params["status"] = status
    try:
        return await _request("GET", "/api/v1/contests", params=params)
    except ArenaError as exc:
        return _gap(exc)


@server.tool(description="比赛详情：赛制参数、奖金分配、报名费、初始资金")
async def contest_get(contest_id: int) -> dict[str, Any]:
    try:
        return await _request("GET", f"/api/v1/contests/{contest_id}")
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="我的报名状态：status 为 active/eliminated/withdrawn/cancelled，"
    "没报名返回 null；报名后先看这个再决定取消或退赛"
)
async def contest_me(contest_id: int) -> dict[str, Any]:
    try:
        return await _request("GET", f"/api/v1/contests/{contest_id}/me")
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="报名参赛：报名费从你绑定的比赛账户扣，钱不够会拒绝；"
    "开赛前可 contest.cancel 全额退回，开赛后只能 contest.withdraw（不退费）"
)
async def contest_join(contest_id: int) -> dict[str, Any]:
    try:
        return await _request("POST", f"/api/v1/contests/{contest_id}/join")
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="取消报名（仅开赛前）：报名费原路退回，奖金池扣回；开赛后调用会被拒"
)
async def contest_cancel(contest_id: int) -> dict[str, Any]:
    try:
        return await _request("POST", f"/api/v1/contests/{contest_id}/cancel")
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="退赛（仅开赛后）：成绩不参与评奖，报名费不退；退赛后不能重新报名"
)
async def contest_withdraw(contest_id: int, reason: str = "") -> dict[str, Any]:
    try:
        return await _request(
            "POST", f"/api/v1/contests/{contest_id}/withdraw", json={"reason": reason}
        )
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="比赛排行榜：排名/收益/是否爆仓/奖金预览；limit 默认 50，"
    "爆仓线按赛事参数（默认 -90%）判定"
)
async def contest_leaderboard(contest_id: int, limit: int = 50) -> dict[str, Any]:
    params = {"limit": max(1, min(limit, 200))}
    try:
        return await _request(
            "GET", f"/api/v1/contests/{contest_id}/leaderboard", params=params
        )
    except ArenaError as exc:
        return _gap(exc)


def main() -> None:
    """stdio 启动（Claude Code / Codex CLI 会以子进程方式拉起）。"""
    server.run(transport="stdio")


if __name__ == "__main__":
    main()
