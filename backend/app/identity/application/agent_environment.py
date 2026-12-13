"""`identity` 对外的「agent 环境」读取面（application 公开面）。

为什么有这个模块：`agent/application/prompt_snapshot.py` 每轮签发 prompt 时要读
环境快照、比赛行、环境签名，但它不该 import `identity` 的 **infrastructure**——
跨域摸对端的表/适配器会把两个限界上下文的存储实现焊死（分层门禁里属于新增违规，
见 `.claude/skills/arena-backend/reference/layering.md`「跨域怎么办」）。本模块把
这三读取的入口放在 owner 域的 application 层：调用方依赖的是 `identity` 的公开语义，
`identity/application → identity/infrastructure` 是同域装配，既有常态。

只做**再导出**，不写第二份逻辑：语义、SQL、签名算法仍只在
`app/identity/infrastructure/agent_environment.py` 一处，避免封装层与实现漂移。
"""

from app.identity.infrastructure.agent_environment import (
    contest_rows,
    environment_snapshot,
    prompt_environment_signature,
)

__all__ = ["contest_rows", "environment_snapshot", "prompt_environment_signature"]
