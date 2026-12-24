"""本机只读状态摘要：给服务端/用户端/Admin「看得到本机发生了什么」，不上传正文、不执行。

对应 `docs/design/agent-proactive-memory.md` §2.6 / §3.5 的可见性缺口（item 621）：

- **未解记忆冲突**：`.arena-meta.json` 里记着、且 `*.server.md` 副本还在的路径。没有这条，
  409 冲突只活在本地磁盘和 listener 日志里，用户端/Admin 的记忆页只看到服务端快照。
- **本机自建工具**：`<agent_dir>/tools/` 下的文件名/大小/修改时间（只列文件，跳过隐藏文件与
  `__pycache__`；不读内容、不执行）。`tools/` 故意不在记忆文件同步白名单里（`docs/agent-memory.md`
  §6/§8），服务端以前完全不知道本机有什么自建工具。

这个模块只做磁盘枚举 + 截断；畸形/读盘失败按空处理，**不影响心跳**（观测数据不能打断在线）。
"""

from __future__ import annotations

import os
from datetime import UTC, datetime
from pathlib import Path

from app.agent.listener.memory_files import pending_conflicts, server_copy_path
from app.shared.kernel.time import to_beijing_iso

#: 与服务端 `identity.application.presence.LOCAL_STATE_MAX_TOOLS` 对齐，超出的只保留前 N 条。
MAX_LOCAL_TOOLS = 50
#: 本机 `tools/` 根目录（相对 agent 工作目录）。
LOCAL_TOOLS_DIR = "tools"


def _tool_entry(relative: str, stat: os.stat_result) -> dict[str, object]:
    moment = datetime.fromtimestamp(stat.st_mtime, tz=UTC)
    return {
        "name": relative[:120],
        "size": int(stat.st_size),
        "updated_at": to_beijing_iso(moment),
    }


def _scan_local_tools(agent_dir: Path, *, limit: int = MAX_LOCAL_TOOLS) -> list[dict[str, object]]:
    """只列 `<agent_dir>/tools/` 下的文件（相对路径/大小/修改时间），按名字排序取前 N 条。"""
    root = agent_dir / LOCAL_TOOLS_DIR
    if not root.is_dir():
        return []
    found: list[dict[str, object]] = []
    try:
        for current, dirnames, filenames in os.walk(root):
            # 跳过缓存与隐藏目录；不跟随符号链接（followlinks=False 默认）
            dirnames[:] = sorted(
                name for name in dirnames if name != "__pycache__" and not name.startswith(".")
            )
            for name in sorted(filenames):
                if name.startswith("."):
                    continue
                full = Path(current) / name
                try:
                    stat = full.stat()
                except OSError:
                    continue
                if not full.is_file():
                    continue
                found.append(_tool_entry(full.relative_to(root).as_posix(), stat))
                if len(found) >= limit:
                    return sorted(found, key=lambda item: str(item["name"]))[:limit]
    except OSError:
        return sorted(found, key=lambda item: str(item["name"]))[:limit]
    return sorted(found, key=lambda item: str(item["name"]))[:limit]


def collect_local_state(agent_dir: Path) -> dict[str, object]:
    """收集心跳要带的本机只读摘要。

    `memory_conflicts` 只报「副本还在」的未解冲突（与索引顶部提示、下一轮上传重试同一口径）；
    已合并删掉 `.server.md` 后这项自动清空，服务端下一拍心跳就清掉提示。
    """
    conflicts = [
        path
        for path in pending_conflicts(agent_dir)
        if (agent_dir / server_copy_path(path)).is_file()
    ]
    return {
        "memory_conflicts": conflicts,
        "local_tools": _scan_local_tools(agent_dir),
    }
