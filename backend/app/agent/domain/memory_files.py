"""记忆文件的服务端快照模型（item 243 S4，`docs/agent-memory.md` §3）。

口径：**文件为准、服务端只存快照**。agent 的 workdir 里有一份可读写的
`AGENTS.md`、`SOUL.md`、`ROLE.md`、`MEMORY.md` 和 `memory/**/*.md`，服务端 `agent_memory_file` 存同一批文件的
最近一次快照（带 `version` 乐观锁）。冲突时两边都保留，谁也不自动覆盖。

路径规则是领域规则（不是 HTTP 校验）：
- 根目录允许 `AGENTS.md`、`SOUL.md`、`ROLE.md`、`MEMORY.md`；
- 其余必须在 `memory/` 下、以 `.md` 结尾；
- 不允许 `..` / 反斜杠 / 盘符 / 隐藏段 / 保留后缀 `.server.md`
  （`.server.md` 是冲突副本的本地文件名，不能被当成独立记忆上传）。
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

#: 单文件上限（字节）。超了拒绝并让 agent 拆分，不静默截断。
MAX_MEMORY_FILE_BYTES = 256 * 1024
#: 每个 agent 的记忆总量上限（字节）。够放几十份研报笔记，也防把 PG 当文件盘。
MAX_MEMORY_TOTAL_BYTES = 2 * 1024 * 1024
#: 路径上限（字符）：`memory/notes/<主题>.md` 足够用。
MAX_MEMORY_PATH_CHARS = 200

#: 唤醒时构建记忆索引的入口文件。
MEMORY_ROOT_PATH = "MEMORY.md"
WORKSPACE_SYNC_ROOT_PATHS = frozenset({"AGENTS.md", "SOUL.md", "ROLE.md", MEMORY_ROOT_PATH})
#: 其余记忆文件必须落的目录前缀。
MEMORY_DIR_PREFIX = "memory/"
#: 冲突时服务端版本另存到本地的后缀：`MEMORY.server.md` / `memory/notes/a.server.md`。
MEMORY_SERVER_SUFFIX = ".server.md"
#: 纪律与习惯的保留命名空间：只能由纪律用例（owner 确认 / 复盘提案）写，普通记忆写入、
#: 上传与删除同步都不得改写或撤销已确认项；读取/list 仍可见，避免黑盒。
RESERVED_MEMORY_DIR = "memory/disciplines/"
#: 归档备份命名空间（listener 2.0）：平台模板（`AGENTS.md` 等）被 agent/owner 改过、
#: 升级刷新前另存到这里的副本。它**是留档不是现行记忆**——普通记忆索引、图谱、
#: `memory_search` 与场景召回都默认排除；要回看用 Read 打开具体文件。
ARCHIVE_MEMORY_DIR = "memory/archive/"


def is_reserved_memory_path(path: str) -> bool:
    """是否落在保留的纪律命名空间（先按已归一化路径判断）。"""
    return path.startswith(RESERVED_MEMORY_DIR)


def is_archive_path(path: str) -> bool:
    """是否落在归档备份命名空间（先按已归一化路径判断）。

    归档副本（`memory/archive/**`）只作本机/服务端留档：不参与普通记忆索引、图谱、
    `memory_search(source="topic")` 与场景召回，否则「归档」会被当成现行结论读回来。
    """
    return path.startswith(ARCHIVE_MEMORY_DIR)


def ensure_memory_path_writable(path: str, *, allow_reserved: bool = False) -> None:
    """普通记忆写/删入口的命名空间守卫：保留目录只能走纪律用例。"""
    from app.shared.kernel.errors import InvalidArgument

    if is_reserved_memory_path(path) and not allow_reserved:
        raise InvalidArgument(
            f"`{RESERVED_MEMORY_DIR}` 是纪律与习惯的保留命名空间，普通记忆写入/删除/同步不能改写或撤销；"
            "复盘教训请用 discipline_propose，确认/撤销由有权限用户在纪律入口操作",
            code="memory.reserved_path",
            detail={"path": path, "reserved_prefix": RESERVED_MEMORY_DIR},
        )


@dataclass(frozen=True, slots=True)
class MemoryFile:
    """一份记忆文件的服务端快照。

    `version` 每次内容变化 +1；listener 上传时带 `base_version`，对不上就是 409。
    `size` / `sha256` 由服务端按收到的字节重算，不信任客户端上报。
    """

    agent_id: UUID
    path: str
    content: str
    sha256: str
    version: int
    size: int
    updated_at: datetime


def sha256_of(content: str) -> str:
    """正文的 sha256（按 UTF-8 字节算；列表/上传两边用同一口径）。"""
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def byte_size(content: str) -> int:
    """UTF-8 字节数——上限按字节算，中文一个字 3 字节。"""
    return len(content.encode("utf-8"))


def normalize_memory_path(path: str) -> str:
    """校验并归一化记忆文件路径；非法抛 `InvalidArgument`（api/用例层转 422）。

    只做「允许哪些路径」的判断，不做磁盘存在性检查。
    """
    from app.shared.kernel.errors import InvalidArgument

    raw = (path or "").strip()
    if not raw:
        raise InvalidArgument("path 必填", code="memory.invalid_path")
    if len(raw) > MAX_MEMORY_PATH_CHARS:
        raise InvalidArgument(
            f"path 超过 {MAX_MEMORY_PATH_CHARS} 字符", code="memory.invalid_path"
        )
    if "\\" in raw or "\x00" in raw or ":" in raw:
        raise InvalidArgument("path 只能用 / 分隔且不能带盘符", code="memory.invalid_path")
    if raw.startswith("/") or raw.endswith("/"):
        raise InvalidArgument("path 不能以 / 开头或结尾", code="memory.invalid_path")
    if raw not in WORKSPACE_SYNC_ROOT_PATHS and (
        not raw.startswith(MEMORY_DIR_PREFIX) or not raw.endswith(".md")
    ):
        raise InvalidArgument(
            "path 只允许 AGENTS.md、SOUL.md、ROLE.md、MEMORY.md 或 memory/ 下以 .md 结尾的文件",
            code="memory.invalid_path",
        )
    segments = raw.split("/")
    for segment in segments:
        if segment in ("", ".", ".."):
            raise InvalidArgument("path 不能含空段 / . / ..", code="memory.invalid_path")
        if segment.startswith("."):
            raise InvalidArgument("path 不能含隐藏段", code="memory.invalid_path")
    if raw.endswith(MEMORY_SERVER_SUFFIX):
        raise InvalidArgument(
            f"`{MEMORY_SERVER_SUFFIX}` 是冲突副本的保留后缀，不能作为记忆路径",
            code="memory.invalid_path",
        )
    return raw
