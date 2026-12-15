"""agent 重名的对外口径与并发冲突信号。

名字只在**活着的 agent**之间唯一：DB 用部分唯一索引 `uq_agent_name_active`
（`deleted_at IS NULL`）约束，软删的行让出名字，同名可以重建。唯一范围是**全库**
（不限 owner）——两个用户不能各有一个同名 agent，前端 `@名字`、MCP server 名、
`memory_namespace` 默认值都只认名字。

串行重名由用例预检拦成 409；预检与 INSERT 之间仍有并发窗口，唯一索引是最后一道闸：
repository 捕获后抛 `DuplicateAgentNameError`，application 映射成**同一个** 409，
避免 500。常量放 domain，application 与 infrastructure 都可以引用（同
`domain/registration.py` 的理由，避免 infrastructure 反向 import application）。
"""
from __future__ import annotations

from app.shared.kernel.errors import Conflict

AGENT_NAME_TAKEN_CODE = "agent.name_taken"

#: DB 部分唯一索引名（迁移 `20261207_agent_deleted_at`）。用例预检不看它，
#: repository 判 `IntegrityError` 时必须逐字匹配——改名要同时改迁移与这里。
AGENT_NAME_INDEX = "uq_agent_name_active"


class DuplicateAgentNameError(Exception):
    """并发创建 / 改名撞到 `uq_agent_name_active`。

    repository 在抛出前已经回滚当前事务（连同同事务里刚创建的 principal），
    调用方只负责映射成与串行重名完全相同的 409。
    """


def agent_name_taken(name: str) -> Conflict:
    """重名的唯一 409 口径：创建与改名共用，别在两处各写一句文案。"""
    return Conflict(
        f"agent 名称「{name}」已被占用，请换一个名字",
        code=AGENT_NAME_TAKEN_CODE,
        detail={"name": name},
    )