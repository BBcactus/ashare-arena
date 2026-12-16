"""记忆文件快照用例（item 243 S4，`docs/agent-memory.md` §3）。

口径：**本地文件为准，服务端只存快照**。agent 用 Read/Write/Grep 直接改 workdir
里的协作约定、长期职责与记忆文件最顺手，也天然带上下文；服务端只做跨机器 /
跨 workdir 的同步与审计，不另造一套「服务端记忆编辑」语义（desk / note / plan
仍是结构化记忆，职责不变）。

四个用例：
- `ListMemoryFiles`：listener 唤醒时拉清单（带 `version`）决定要不要下发；
- `ReadMemoryFile`：Owner 按路径预览单份快照，入口先验证归属；
- `WriteMemoryFile`：轮末按 `base_version` 上传，对不上就 409——调用方把服务端版本
  另存成 `*.server.md`，本地版本保留，两边都不自动覆盖；
- `DeleteMemoryFile`：本地删了/归档走了，把服务端快照行删掉，下次唤醒不再补回来
  （`docs/agent-memory.md` §3/§8）。
"""
from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

from app.agent.domain.memory_files import (
    MAX_MEMORY_FILE_BYTES,
    MAX_MEMORY_TOTAL_BYTES,
    MemoryFile,
    byte_size,
    ensure_memory_path_writable,
    normalize_memory_path,
    sha256_of,
)
from app.agent.domain.ports import AgentRepositoryPort
from app.shared.kernel.errors import Conflict, InvalidArgument, NotFound
from app.shared.kernel.time import to_beijing_iso

_KB = 1024


def memory_file_dict(file: MemoryFile) -> dict:
    """对外形状（GET 下发 / 409 detail 共用）：正文 + 版本 + 指纹。"""
    return {
        "path": file.path,
        "content": file.content,
        "sha256": file.sha256,
        "version": file.version,
        "size": file.size,
        "updated_at": to_beijing_iso(file.updated_at),
    }


@dataclass(slots=True)
class ListMemoryFiles:
    repo: AgentRepositoryPort

    async def execute(self, agent_id: UUID) -> dict:
        files = await self.repo.list_memory_files(agent_id)
        return {
            "items": [memory_file_dict(file) for file in files],
            "count": len(files),
            "total_size": sum(file.size for file in files),
        }


@dataclass(slots=True)
class ReadMemoryFile:
    """读取指定文件的完整快照；Owner 归属由调用入口先校验。"""

    repo: AgentRepositoryPort

    async def execute(self, agent_id: UUID, path: str) -> dict:
        path = normalize_memory_path(path)
        file = await self.repo.get_memory_file(agent_id, path)
        if file is None:
            raise NotFound("尚无该文件的服务端快照", code="memory.not_found")
        return memory_file_dict(file)


@dataclass(slots=True)
class WriteMemoryFile:
    repo: AgentRepositoryPort

    async def execute(
        self,
        *,
        agent_id: UUID,
        path: str,
        content: str,
        base_version: int = 0,
        allow_reserved: bool = False,
    ) -> dict:
        path = normalize_memory_path(path)
        ensure_memory_path_writable(path, allow_reserved=allow_reserved)
        size = byte_size(content)
        if size > MAX_MEMORY_FILE_BYTES:
            raise InvalidArgument(
                f"{path} 有 {size / _KB:.0f}KB，超过单文件上限 "
                f"{MAX_MEMORY_FILE_BYTES // _KB}KB；请拆成 memory/ 下多个文件",
                code="memory.too_large",
            )
        used = await self.repo.memory_files_size(agent_id, exclude_path=path)
        if used + size > MAX_MEMORY_TOTAL_BYTES:
            raise InvalidArgument(
                f"记忆总量将达 {(used + size) / _KB:.0f}KB，超过上限 "
                f"{MAX_MEMORY_TOTAL_BYTES // _KB}KB；请删减或合并后重试",
                code="memory.too_large",
            )
        sha256 = sha256_of(content)
        current, status = await self.repo.write_memory_file(
            agent_id=agent_id,
            path=path,
            content=content,
            sha256=sha256,
            size=size,
            base_version=max(0, int(base_version)),
        )
        if status == "conflict":
            raise Conflict(
                f"记忆文件 {path} 的版本对不上，本地版本未覆盖服务端",
                code="memory.conflict",
                detail={
                    "path": path,
                    "base_version": max(0, int(base_version)),
                    "current": memory_file_dict(current) if current is not None else None,
                },
            )
        if status != "unchanged":
            await self.repo.commit()
        written = current if current is not None else None
        if written is None:  # 不可达：非 conflict 分支一定带回服务端当前行
            raise Conflict(f"记忆文件 {path} 写入失败", code="memory.conflict")
        return {
            "path": written.path,
            "version": written.version,
            "sha256": written.sha256,
            "size": written.size,
            "updated_at": to_beijing_iso(written.updated_at),
            "created": status == "created",
            "changed": status != "unchanged",
        }


@dataclass(slots=True)
class DeleteMemoryFile:
    """删掉一份服务端快照（幂等）。

    本地文件是事实：agent 把 `memory/x.md` 移进 `memory/archive/` 或直接删掉后，
    listener 会把「以前同步过、现在本地没有」的路径推过来；服务端行不删，下次唤醒
    的 `sync_from_server` 就会把原文补回本地，形成「每天重复归档」的死循环。
    不存在的行返回 `deleted=false`（仍然算成功，调用方不要重试）。
    """

    repo: AgentRepositoryPort

    async def execute(
        self, *, agent_id: UUID, path: str, allow_reserved: bool = False
    ) -> dict:
        path = normalize_memory_path(path)
        ensure_memory_path_writable(path, allow_reserved=allow_reserved)
        deleted = await self.repo.delete_memory_file(agent_id, path)
        if deleted:
            await self.repo.commit()
        return {"path": path, "deleted": deleted}
