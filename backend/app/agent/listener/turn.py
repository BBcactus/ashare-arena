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
#: 进度提示节流：同一句 2s 内只发一次，整轮最多 30 条（前端只显示最后一条）
PROGRESS_MIN_INTERVAL_SECONDS = 2.0
MAX_PROGRESS_EVENTS = 30
#: 思考块：发**累计全文快照**（前端整体替换），节流避免每帧 POST
THINKING_MIN_INTERVAL_SECONDS = 1.0
THINKING_FLUSH_CHARS = 600
MAX_THINKING_CHARS = 8000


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
        self._last_progress = ""
        self._last_progress_at = 0.0
        self._progress_count = 0
        #: 思考块累计全文 + 距上次发送的增量（CLI 只吐增量，这里攒成快照）
        self._thinking = ""
        self._thinking_pending = 0
        self._thinking_last_flush = 0.0
        self.timing: dict[str, Any] = {}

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
        self._thinking = ""
        self._thinking_pending = 0
        await self._send("reset", {"reason": "turn start"})

    async def thinking(self, text: str) -> None:
        """思考增量 → 累计快照（节流后整段发送，前端替换而非追加）。"""
        if not text or len(self._thinking) >= MAX_THINKING_CHARS:
            return
        self._thinking = (self._thinking + text)[:MAX_THINKING_CHARS]
        self._thinking_pending += len(text)
        now = time.monotonic()
        if (
            self._thinking_pending >= THINKING_FLUSH_CHARS
            or now - self._thinking_last_flush >= THINKING_MIN_INTERVAL_SECONDS
        ):
            await self.flush_thinking()

    async def flush_thinking(self) -> None:
        if self._thinking_pending <= 0 or not self._thinking:
            return
        self._thinking_pending = 0
        self._thinking_last_flush = time.monotonic()
        await self._send("block", {"block": {"type": "thinking", "text": self._thinking}})

    async def block(self, block: dict) -> None:
        """结构化消息块（trade / quote）：CLI 的 MCP 工具结果映射而来。"""
        if not block or not block.get("type"):
            return
        await self._send("block", {"block": block})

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
        """过程提示（工具调用/状态）。节流 + 去重，避免把事件流灌满。"""
        text = message.strip()[:500]
        now = time.monotonic()
        if not text or self._progress_count >= MAX_PROGRESS_EVENTS:
            return
        if text == self._last_progress and now - self._last_progress_at < PROGRESS_MIN_INTERVAL_SECONDS:
            return
        self._last_progress = text
        self._last_progress_at = now
        self._progress_count += 1
        await self._send("progress", {"message": text})

    async def done(self, text: str, **extra: Any) -> None:
        await self.flush()
        await self.flush_thinking()
        payload = {"text": text[:MAX_TEXT_CHARS], **extra}
        if self.timing:
            payload["timing"] = self.timing
        await self._send("done", payload)

    async def error(self, message: str, **extra: Any) -> None:
        await self.flush()
        await self.flush_thinking()
        payload = {"message": message[:1000], **extra}
        if self.timing:
            payload["timing"] = self.timing
        await self._send("error", payload)