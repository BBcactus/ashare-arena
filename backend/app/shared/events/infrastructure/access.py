"""会话授权的运行时查询（`docs/agent-listener.md` §6 权限分级的下单前置）。

listener 唤起 agent CLI 时把自己的会话号注入环境（`ARENA_SESSION`），CLI 经 MCP / REST
调用时带上 `X-Arena-Session` 头。风控前置据此回查 `run_record.access`：
- `held`（平台自动事件 / 风控告警触发的唤醒）→ 只能看+记+排，**不能开新仓**；
- `full`（owner 显式指令）→ 按 mandate 全权，仍受风控 7 项前置拦截。

**没有会话头不等于 full**：那是调用方自己的声明，不是身份。谁能按 `full` 走由凭证决定——
只有 owner（用户 JWT / 本地 dev）可以，agent 的 apikey 一律 `held`（见
`docs/api-reference.md`「会话权限头」与 `trading.api.routes._session_access`）。

**会话必须钉到调用方 agent 且仍在进行中**（item 138）：会话号是 `wake:{id}`
（`shared.events.application.wake.session_of`）——**可枚举的整数**，不是密钥。所以
「查得到 run」不构成授权依据，还得满足两条，缺一条就当没带头：

1. `run.agent_id` 就是调用方 agent：否则 A agent 的 apikey 只要报出别人那条
   owner 指令唤醒的会话号（`wake:123` 挨个试），就能以 `full` 下单，每日自主额度
   形同虚设。`wake/done` 早就有同款归属校验（`wake.not_owned`），这里补齐交易侧。
2. `run.state == running`：run 收尾（`wake.done` / 心跳超时代关）后会话号仍然查得到，
   不判活性的话一个 agent 把历史上任何一条自己的 full run 记下来就能永久复用它。

越权一律**降级成 held，不 403**：宁可收紧也不打死正常调用（同 `_session_access` 的取向）。
"""
from __future__ import annotations

import logging
from uuid import UUID

from app.shared.events.domain.models import AccessLevel, RunState
from app.shared.events.infrastructure.sql_store import SqlEventStore
from app.shared.infra.db import session_scope

logger = logging.getLogger(__name__)

#: agent CLI 侧注入的会话号请求头（listener → MCP → REST 透传）
SESSION_HEADER = "X-Arena-Session"


async def batch_order_key_required(session_id: str, agent_id: UUID) -> bool:
    prefix, _, value = session_id.partition(":")
    if prefix != "wake" or not value.isascii() or not value.isdecimal() or len(value) > 18:
        return False
    async with session_scope() as session:
        wake = await SqlEventStore(session).get_wake(int(value))
        return bool(wake and wake.agent_id == agent_id and wake.item_receipts)


async def access_of_session(session_id: str, *, agent_id: UUID) -> AccessLevel | None:
    """回查会话授权；**不可用**（不存在 / 不属于这个 agent / run 已收尾）一律返回 None。

    调用方的约定：None = 这个会话头不作数，等价于没带头（由调用方按身份决定 full/held）。
    """
    if not session_id:
        return None
    async with session_scope() as session:
        run = await SqlEventStore(session).get_run_by_session(session_id)
    if run is None:
        return None
    if run.agent_id != agent_id:
        # 记一行：正常链路不会走到这里，出现即「有人拿别人的会话号来提权」，值得追。
        logger.warning(
            "会话不属于调用方 agent，按无会话头处理",
            extra={
                "session_id": session_id,
                "session_agent_id": run.agent_id,
                "caller_agent_id": agent_id,
            },
        )
        return None
    if run.state != RunState.RUNNING.value:
        return None
    try:
        return AccessLevel(run.access)
    except ValueError:
        return AccessLevel.HELD
