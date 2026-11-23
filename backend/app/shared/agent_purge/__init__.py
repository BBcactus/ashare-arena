"""跨域清理 agent 留下的行（删除 agent 用）。

`agent` 是 identity 域的表，但一行 agent 会被十几个域按 `agent_id` 引用
（笔记、计划、撮合单、复盘、聊天、唤醒队列…）。删除时若让 identity 挨个 import
其它域的 ORM，域边界当场被焊死；而这些表唯一的共同点是"有一个 agent_id 列"。

所以清理收在 shared：只按表名 + 列名拼 SQL，不 import 任何域的模型，也不加 FK。
清单本身是**契约**而不是实现细节——新增按 agent 归属的表、又忘了登记，硬删就会
留下孤儿行，所以清单在这里集中维护并带分类（见 `domain`）。
"""

from app.shared.agent_purge.domain import (
    AGENT_KEYED_RUNTIME_TABLES,
    HISTORY_TABLES,
    OWNED_TABLES,
    PRINCIPAL_KEYED_TABLES,
    RUNTIME_TABLES,
    AgentExposure,
    AgentPurgePort,
    AgentPurgeReport,
)
from app.shared.agent_purge.sql_store import SqlAgentPurge

__all__ = [
    "AGENT_KEYED_RUNTIME_TABLES",
    "HISTORY_TABLES",
    "OWNED_TABLES",
    "PRINCIPAL_KEYED_TABLES",
    "RUNTIME_TABLES",
    "AgentExposure",
    "AgentPurgePort",
    "AgentPurgeReport",
    "SqlAgentPurge",
]
