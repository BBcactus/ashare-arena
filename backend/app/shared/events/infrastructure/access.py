"""会话授权的运行时查询（`docs/agent-listener.md` §6 权限分级的下单前置）。

listener 唤起 agent CLI 时把自己的会话号注入环境（`ARENA_SESSION`），CLI 经 MCP / REST
调用时带上 `X-Arena-Session` 头。风控前置据此回查 `run_record.access`：
- `held`（平台自动事件 / 风控告警触发的唤醒）→ 只能看+记+排，**不能开新仓**；
- `full`（owner 显式指令）→ 按 mandate 全权，仍受风控 7 项前置拦截。

**没有会话头不等于 full**：那是调用方自己的声明，不是身份。谁能按 `full` 走由凭证决定——
只有 owner（用户 JWT / 本地 dev）可以，agent 的 apikey 一律 `held`（见
`docs/api-reference.md`「会话权限头」与 `trading.api.routes._session_access`）。
"""
from __future__ import annotations

from app.shared.events.domain.models import AccessLevel
from app.shared.events.infrastructure.sql_store import SqlEventStore
from app.shared.infra.db import session_scope

#: agent CLI 侧注入的会话号请求头（listener → MCP → REST 透传）
SESSION_HEADER = "X-Arena-Session"


async def access_of_session(session_id: str) -> AccessLevel | None:
    """回查会话授权；会话不存在返回 None（不拦，交给风控常规检查）。"""
    if not session_id:
        return None
    async with session_scope() as session:
        run = await SqlEventStore(session).get_run_by_session(session_id)
    if run is None:
        return None
    try:
        return AccessLevel(run.access)
    except ValueError:
        return AccessLevel.HELD
