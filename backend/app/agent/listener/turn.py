"""把 CLI 输出映射成 turn 事件（reset/delta/progress/done/error）写回平台。

一轮对话 = 一个 batch。listener 不再自己拼消息（不调 start_message/chunk/finish），
只负责按 order 编号把增量写库；`done` 由服务端物化成一条 agent 气泡，
所以断了也能从事件流完整回放（`docs/agent-bridge.md`）。

幂等：`source_event_id` 由 run_id + 序号组成——同一次唤醒重发不会写两遍，
换一次唤醒（run_id 不同）则从 `reset` 重新开始，不残留上次的增量。
"""

from __future__ import annotations

import logging
import time
from typing import Any

logger = logging.getLogger(__name__)

#: 攒够这么久 / 这么多字才发一次 delta（逐行 POST 会把链路打爆）
FLUSH_INTERVAL_SECONDS = 0.4
FLUSH_CHARS = 400
MAX_TEXT_CHARS = 4000


class TurnWriter:
    def __init__(self, client: Any, *, batch_id: str, run_id: str = "") -> None:
        self.client = client
        self.batch_id = batch_id
        self.run_id = run_id or batch_id
        self._seq = 0
        self._buffer: list[str] = []
        self._chars = 0
        self._last_flush = time.monotonic()
        self._failed = 0

    # -- 内部 -----------------------------------------------------------

    def _send_args(self, kind: str, payload: dict[str, Any]) -> dict[str, Any]:
        self._seq += 1
        return {
            "kind": kind,
            "payload": payload,
            "source_event_id": f"{self.run_id}:{kind}{self._seq}",
        }

    async def _send(self, kind: str, payload: dict[str, Any]) -> bool:
        event = self._send_args(kind, payload)
        try:
            await self.client.turn_events(self.batch_id, [event])
            return True
        except Exception:  # noqa: BLE001 - 事件流写失败不该打断 CLI 执行
            self._failed += 1
            logger.warning(
                "turn 事件写入失败（kind=%s batch=%s，累计 %d 次）",
                kind,
                self.batch_id,
                self._failed,
            )
            return False

    # -- 对外 -----------------------------------------------------------

    async def start(self) -> None:
        """标记本轮开始：重跑（认领回收后）时清掉上次残留的增量。"""
        await self._send("reset", {"reason": "turn start"})

    async def delta(self, text: str) -> None:
        if not text:
            return
        self._buffer.append(text)
        self._chars += len(text)
        if (
            self._chars >= FLUSH_CHARS
            or time.monotonic() - self._last_flush >= FLUSH_INTERVAL_SECONDS
        ):
            await self.flush()

    async def flush(self) -> None:
        if not self._buffer:
            return
        text = "".join(self._buffer)
        self._buffer.clear()
        self._chars = 0
        self._last_flush = time.monotonic()
        await self._send("delta", {"text": text})

    async def progress(self, message: str) -> None:
        await self._send("progress", {"message": message[:500]})

    async def done(self, text: str, **extra: Any) -> None:
        await self.flush()
        await self._send("done", {"text": text[:MAX_TEXT_CHARS], **extra})

    async def error(self, message: str, **extra: Any) -> None:
        await self.flush()
        await self._send("error", {"message": message[:1000], **extra})