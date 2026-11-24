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
    def __init__(
        self,
        client: Any,
        *,
        batch_id: str,
        run_id: str = "",
        text_kind: str = "delta",
        native_ids: bool = False,
    ) -> None:
        self.client = client
        self.batch_id = batch_id
        self.run_id = run_id or batch_id
        #: 正文事件的 kind：CLI 传输沿用 `delta`（老前端一致），ACP 用 `text`
        self.text_kind = text_kind
        #: source_event_id 是否用 `{run}:{kind}:{id}` 形式（ACP 原生 id 需要跨 kind 唯一）
        self.native_ids = native_ids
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
        #: ACP 的思考增量：直传 delta（不再累计快照）
        self._thinking_delta_buffer: list[str] = []
        self._thinking_delta_chars = 0
        self._thinking_delta_last_flush = time.monotonic()
        #: 同一份 usage 快照重复上报时跳过（adapter 每次 update 都可能重发累计值）
        self._last_usage_key: tuple[Any, ...] = ()
        self.timing: dict[str, Any] = {}

    def use_cli_transport(self) -> None:
        """ACP 起不来、本轮降级回 CLI 时调用：后续正文恢复老形状。

        已发出去的 `{run}:text:1` 与之后的 `{run}:delta{n}` 在字符串上不同，不会撞
        `source_event_id` 唯一约束；序号不回退，避免和已经写库的事件重名。
        """
        self.text_kind = "delta"
        self.native_ids = False
        self._buffer.clear()
        self._chars = 0
        self._thinking_delta_buffer.clear()
        self._thinking_delta_chars = 0

    # -- 内部 -----------------------------------------------------------

    def _send_args(
        self, kind: str, payload: dict[str, Any], native_id: str = ""
    ) -> dict[str, Any]:
        self._seq += 1
        if native_id:
            source_id = f"{self.run_id}:{kind}:{native_id}"
        elif self.native_ids:
            source_id = f"{self.run_id}:{kind}:{self._seq}"
        else:
            source_id = f"{self.run_id}:{kind}{self._seq}"
        return {
            "kind": kind,
            "payload": payload,
            "source_event_id": source_id[:200],
        }

    async def _send(
        self, kind: str, payload: dict[str, Any], native_id: str = ""
    ) -> bool:
        event = self._send_args(kind, payload, native_id)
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
        self._thinking_delta_buffer.clear()
        self._thinking_delta_chars = 0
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

    async def thinking_delta(self, text: str) -> None:
        """ACP 的思考增量 → `thinking(mode=delta)`（与 CLI 的快照块区分）。"""
        if not text:
            return
        self._thinking_delta_buffer.append(text)
        self._thinking_delta_chars += len(text)
        now = time.monotonic()
        if (
            self._thinking_delta_chars >= THINKING_FLUSH_CHARS
            or now - self._thinking_delta_last_flush >= THINKING_MIN_INTERVAL_SECONDS
        ):
            await self.flush_thinking_delta()

    async def flush_thinking_delta(self) -> None:
        if not self._thinking_delta_buffer:
            return
        text = "".join(self._thinking_delta_buffer)
        self._thinking_delta_buffer.clear()
        self._thinking_delta_chars = 0
        self._thinking_delta_last_flush = time.monotonic()
        await self._send(
            "thinking", {"text": text[:MAX_THINKING_CHARS], "mode": "delta"}
        )

    async def tool_call(self, payload: dict[str, Any], native_id: str = "") -> None:
        """ACP 的一次工具调用（同 call_id 可能来多次：参数后到 / 状态推进）。"""
        if not payload or not payload.get("call_id"):
            return
        await self._send(
            "tool_call",
            payload,
            native_id=str(payload.get("call_id") or "") or native_id,
        )

    async def tool_result(self, payload: dict[str, Any], native_id: str = "") -> None:
        if not payload or not payload.get("call_id"):
            return
        await self._send(
            "tool_result",
            payload,
            native_id=native_id or f"{payload.get('call_id')}:result",
        )

    async def usage(self, payload: dict[str, Any], native_id: str = "") -> None:
        """token 用量快照：同一份数值不重复发（adapter 每次 update 都可能重发）。"""
        if not payload:
            return
        key = tuple(
            payload.get(field)
            for field in (
                "input_tokens",
                "output_tokens",
                "cache_read_tokens",
                "cache_write_tokens",
                "measured",
                "cost_usd",
            )
        )
        if key == self._last_usage_key:
            return
        self._last_usage_key = key
        await self._send("usage", payload, native_id=native_id)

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
        await self._send(self.text_kind, {"text": text})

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
        await self.flush_thinking_delta()
        payload = {"text": text[:MAX_TEXT_CHARS], **extra}
        if self.timing:
            payload["timing"] = self.timing
        await self._send("done", payload)

    async def error(self, message: str, **extra: Any) -> None:
        await self.flush()
        await self.flush_thinking()
        await self.flush_thinking_delta()
        payload = {"message": message[:1000], **extra}
        if self.timing:
            payload["timing"] = self.timing
        await self._send("error", payload)