"""原始响应落盘（raw 镜像）——可重放 / 审计的唯一来源。

规则（docs/data-source-port.md §五.10）：
- **先落盘、再解析入库**；raw 不覆盖，每次抓取都追加。
- 目录：`{root}/{source}/{YYYY-MM-DD}.jsonl`，一行一次抓取。
- 给定「2026-11-12 10:30」能从 raw 重建当时 agent 看到的全部数据。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import anyio

from app.shared.kernel.time import now_utc


class RawStore:
    def __init__(self, root: str | Path, *, enabled: bool = True) -> None:
        self.root = Path(root)
        self.enabled = enabled

    async def save(
        self,
        source: str,
        endpoint: str,
        *,
        request: dict[str, Any] | None = None,
        payload: Any,
        status: int | None = None,
    ) -> Path | None:
        """追加一行 JSONL；目录按 source 分，文件按 UTC 自然日分。"""
        if not self.enabled:
            return None
        now = now_utc()
        target_dir = self.root / source
        target = target_dir / f"{now:%Y-%m-%d}.jsonl"
        record = {
            "ts": now.isoformat(),
            "source": source,
            "endpoint": endpoint,
            "status": status,
            "request": request or {},
            "payload": payload,
        }
        line = json.dumps(record, ensure_ascii=False, default=str)
        await anyio.to_thread.run_sync(self._append, target_dir, target, line)
        return target

    @staticmethod
    def _append(target_dir: Path, target: Path, line: str) -> None:
        target_dir.mkdir(parents=True, exist_ok=True)
        with target.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
