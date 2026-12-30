"""把角色模板里的 `seed_files` 一次性种进 agent 工作区快照。

口径（`docs/design/autonomous-agent-growth.md` §4.3 / §5.1）：

- **只在 agent 创建/首次绑定角色时调用**；角色后续更新、模板版本升级都不再回灌，
  更不能覆盖 agent 已经改过的工作区文件；
- **只补缺失**：路径不存在时写入 version=1；已存在（version>=1）时 `base_version=0`
  必然返回 `conflict`，原文件一字不动；
- 路径走 `normalize_memory_path` 校验，不接受保留命名空间（纪律）与会话摘要路径；
- 不在用例里 commit，和建 agent 共用同一事务（失败一起回滚；由调用方提交）。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from uuid import UUID

from app.agent.domain.memory_files import (
    MAX_MEMORY_FILE_BYTES,
    MAX_MEMORY_TOTAL_BYTES,
    byte_size,
    ensure_memory_path_writable,
    normalize_memory_path,
    sha256_of,
)
from app.agent.domain.ports import AgentRepositoryPort
from app.agent.domain.session_digest import is_session_path
from app.shared.kernel.errors import InvalidArgument


@dataclass(slots=True)
class RoleSeedResult:
    """一次角色种子写入的结果（created / 已存在跳过 / 非法跳过）。"""

    created: list[str] = field(default_factory=list)
    skipped_existing: list[str] = field(default_factory=list)
    rejected: dict[str, str] = field(default_factory=dict)


async def seed_workspace_from_role(
    repo: AgentRepositoryPort,
    *,
    agent_id: UUID,
    seed_files: Mapping[str, str],
) -> RoleSeedResult:
    """把角色 seed_files 写进该 agent 的记忆快照，只创建缺失文件，绝不覆盖已有文件。"""
    result = RoleSeedResult()
    if not seed_files:
        return result
    used = await repo.memory_files_size(agent_id)
    for raw_path, content in seed_files.items():
        if not isinstance(raw_path, str) or not isinstance(content, str):
            result.rejected[str(raw_path)] = "路径和正文必须是字符串"
            continue
        try:
            path = normalize_memory_path(raw_path)
            ensure_memory_path_writable(path)
        except InvalidArgument as exc:
            result.rejected[str(raw_path)] = exc.message
            continue
        if is_session_path(path):
            result.rejected[raw_path] = "会话摘要由服务端生成，不能作为角色种子"
            continue
        size = byte_size(content)
        if size > MAX_MEMORY_FILE_BYTES:
            result.rejected[path] = f"超过单文件上限 {MAX_MEMORY_FILE_BYTES} 字节"
            continue
        if used + size > MAX_MEMORY_TOTAL_BYTES:
            result.rejected[path] = f"将超过记忆总量上限 {MAX_MEMORY_TOTAL_BYTES} 字节"
            continue
        _current, status = await repo.write_memory_file(
            agent_id=agent_id,
            path=path,
            content=content,
            sha256=sha256_of(content),
            size=size,
            base_version=0,
        )
        if status == "created":
            result.created.append(path)
            used += size
        elif status in ("conflict", "unchanged"):
            # conflict = 该 agent 已有这份文件（version>=1，base 0 对不上），不覆盖。
            result.skipped_existing.append(path)
        else:
            result.rejected[path] = f"写入状态异常：{status}"
    return result


@dataclass(slots=True)
class RoleWorkspaceSeeder:
    """identity 创建 agent 时用的端口适配器（只依赖 agent 仓储端口）。"""

    repo: AgentRepositoryPort

    async def seed_workspace(
        self, *, agent_id: UUID, seed_files: Mapping[str, str]
    ) -> RoleSeedResult:
        return await seed_workspace_from_role(
            self.repo, agent_id=agent_id, seed_files=seed_files
        )
