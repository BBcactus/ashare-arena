"""agent 产出的正文落盘（>256KB 的部分）。

为什么落盘而不进 PG：单行正文几 MB 会把列表查询、备份和 pg 缓存都拖慢。口径与附件
（`app/agent/application/attachments.py`）一致——**只认自己生成的形状**，越界路径一律当
不存在；盘上路径是 `{output_dir}/{agent_id}/{output_id}/content.md`，表里只存相对
`output_dir` 的 `{agent_id}/{output_id}/content.md`。

盘上文件**不是** workdir：agent 的 workdir 会在 `_retire` 时整目录删掉，产出要留档。
"""
from __future__ import annotations

import os
import re
import tempfile
from pathlib import Path
from uuid import UUID

from app.core.config import settings
from app.shared.kernel.uuid_values import UUID_TEXT_PATTERN

_CONTENT_NAME = "content.md"
_REL_PATH_RE = re.compile(rf"^({UUID_TEXT_PATTERN})/(\d{{1,19}})/content\.md$")


class OutputFileStore:
    """`OutputContentStorePort` 的本地盘实现（换对象存储时只换这个类）。"""

    def __init__(self, root: str | Path | None = None) -> None:
        self.root = Path(root if root is not None else settings.output_dir).resolve()

    def put(self, *, agent_id: UUID, output_id: int, content: str) -> str:
        target = self.root / str(agent_id) / str(int(output_id)) / _CONTENT_NAME
        target.parent.mkdir(parents=True, exist_ok=True)
        # 先写临时文件再 os.replace：进程被杀也不会留下半个正文。
        fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=".tmp-", suffix=".md")
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
                handle.write(content)
            os.replace(tmp, target)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
        return f"{agent_id}/{int(output_id)}/{_CONTENT_NAME}"

    def path(self, rel_path: str) -> Path | None:
        """相对路径 → 盘上路径；形状不对或越界返回 None（当不存在）。"""
        match = _REL_PATH_RE.fullmatch(rel_path or "")
        if match is None:
            return None
        return self.root / match.group(1) / match.group(2) / _CONTENT_NAME

    def read(self, rel_path: str) -> str:
        path = self.path(rel_path)
        if path is None or not path.is_file():
            return ""
        return path.read_text(encoding="utf-8")

    def delete(self, rel_path: str | None) -> None:
        path = self.path(rel_path) if rel_path else None
        if path is None:
            return
        path.unlink(missing_ok=True)
        # 顺手收掉空目录；非空（异常残留）就留着，不删别人的东西。
        for parent in (path.parent, path.parent.parent):
            try:
                parent.rmdir()
            except OSError:
                break
