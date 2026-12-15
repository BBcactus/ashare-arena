"""全局请求体上限（ASGI 中间件，`docs/security.md` §六）。

为什么需要：FastAPI 在鉴权依赖之前就解析 body（multipart 会落 SpooledTemporaryFile），
而 nginx 的 `client_max_body_size` 只逐请求缓解、并发无上限，直连 8700 更是完全绕过。
这一层在**路由/解析之前**同时用三道闸门封顶，缺一不可：

1. **拒绝 chunked 传输**：`Transfer-Encoding: chunked` 直接 411 `request.chunked_not_allowed`，
   要求客户端带 `Content-Length`。这是成本闸门前置：帧数/墙钟只能在「下游读 body」
   时计数，而 `GET /`、鉴权先行端点根本不读 body——1 字节 chunked 持续帧能让单条匿名
   连接把单核打满（实测 8s 烧 7.8 CPU 秒），只有在协议层直接拒绝才与下游行为无关。
   浏览器 / SDK / httpx(bytes) 都会带 Content-Length；需要流式上传的客户端要改用
   Content-Length（本服务没有流式上传端点，SSE 是响应流、不受影响）。
2. **字节省数**：`Content-Length` 已超限 → 一个字节不读直接 413；close-delimited body
   逐块累加，越过上限立即停止读取并在 send 处把内层的解析错误改写成 413。
3. **帧数封顶**：累计 `http.request` 帧数超过派生上限（默认 `max(4096, 字节上限 // 1024)`
   = 12288）就 413 `request.body_too_many_frames`，只拦病理级小帧；8KiB 分块的 10MiB
   上传是 1280 帧，不会被误杀。
4. **墙钟预算（最低速率）**：`max_body_seconds` 是下限，声明了 `Content-Length` 时按
   `max(下限, 声明字节 / min_body_rate)` 计算（默认 64KiB/s → 10MiB 约 160s），慢网
   上传不会被 30s 误杀；slow-drip 到点 408 `request.body_timeout` 并断流。

被拒时让内层 app 看到「body 已结束」；它随后可能回 400（解析被截断的 body），
本层在 send 处统一改写成本层的状态码与稳定错误码。内层已开始回流式响应时不再改写。

放在 CORS 内层、路由外层：413/408 也能带 CORS 头（浏览器读得到错误），且一定早于解析。
"""
from __future__ import annotations

import asyncio
import json
import time
from typing import Any

from starlette.types import ASGIApp, Message, Receive, Scope, Send

#: 稳定错误码（前端按 `data.code` 判断）。
BODY_TOO_LARGE_CODE = "request.body_too_large"
BODY_TOO_MANY_FRAMES_CODE = "request.body_too_many_frames"
BODY_TIMEOUT_CODE = "request.body_timeout"
BODY_CHUNKED_CODE = "request.chunked_not_allowed"

#: 帧数下限：帧上限默认 `max(MIN_BODY_FRAMES, 字节上限 // 1024)`，
#: 至少给正常客户端留 4096 帧。
MIN_BODY_FRAMES = 4096
#: 墙钟预算下限（秒）：未声明长度或极短请求的最小预算。
DEFAULT_MAX_BODY_SECONDS = 30.0
#: 最低读取速率（字节/秒）：声明长度时预算 = max(下限, 长度 / 速率)。
DEFAULT_MIN_BODY_RATE = 64 * 1024

_FINAL_EMPTY: Message = {"type": "http.request", "body": b"", "more_body": False}


def _header(scope: Scope, name: bytes) -> str | None:
    for raw_name, raw_value in scope.get("headers", []):
        if raw_name.lower() == name:
            return raw_value.decode("latin-1").strip()
    return None


def _declared_length(scope: Scope) -> int | None:
    """`Content-Length`，缺失/非法/负数一律当没有（再按实收字节兜底）。"""
    raw = _header(scope, b"content-length")
    if raw is None:
        return None
    try:
        value = int(raw)
    except ValueError:
        return None
    return value if value >= 0 else None


def _is_chunked(scope: Scope) -> bool:
    """`Transfer-Encoding` 里含 chunked（可能是 `gzip, chunked` 组合）。"""
    raw = _header(scope, b"transfer-encoding")
    if not raw:
        return False
    return any(token.strip().lower() == "chunked" for token in raw.split(","))


class RequestBodyLimitMiddleware:
    """请求体上限（chunked 直拒 / 字节 / 帧数 / 墙钟）。`max_body_bytes <= 0` 关闭整层。"""

    def __init__(
        self,
        app: ASGIApp,
        *,
        max_body_bytes: int,
        max_body_frames: int | None = None,
        max_body_seconds: float = DEFAULT_MAX_BODY_SECONDS,
        min_body_rate: int = DEFAULT_MIN_BODY_RATE,
    ) -> None:
        self.app = app
        self.max_body_bytes = max_body_bytes
        # None = 按字节上限推导（只拦病理级小帧）；<=0 = 关闭帧闸门
        self.max_body_frames = (
            max(MIN_BODY_FRAMES, max_body_bytes // 1024)
            if max_body_frames is None
            else max_body_frames
        )
        self.max_body_seconds = max_body_seconds
        self.min_body_rate = min_body_rate

    def body_budget(self, declared: int | None) -> float:
        """读 body 的墙钟预算：`max_body_seconds` 是下限，声明长度时按最低速率放大。"""
        if self.max_body_seconds <= 0:
            return 0.0
        if declared and self.min_body_rate > 0:
            return max(self.max_body_seconds, declared / self.min_body_rate)
        return self.max_body_seconds

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or self.max_body_bytes <= 0:
            await self.app(scope, receive, send)
            return

        if _is_chunked(scope):
            # 帧/墙钟只能在「下游读 body」时计数；不读 body 的路由绕得过，所以
            # 在协议层直接拒绝 chunked（浏览器/SDK/httpx(bytes) 都带 Content-Length）。
            await self._reject(send, 411, BODY_CHUNKED_CODE, self._chunked_message())
            return

        declared = _declared_length(scope)
        if declared is not None and declared > self.max_body_bytes:
            await self._reject(send, 413, BODY_TOO_LARGE_CODE, self._bytes_message())
            return
        budget = self.body_budget(declared)

        received = 0
        frames = 0
        deadline: float | None = None
        rejected: tuple[int, str, str] | None = None
        response_started = False
        reject_sent = False

        def mark_rejected(status: int, code: str, message: str) -> None:
            nonlocal rejected
            if rejected is None:
                rejected = (status, code, message)

        async def guarded_send(message: Message) -> None:
            nonlocal response_started, reject_sent
            if rejected is not None:
                # 内层 app 已把「被截断的 body」当成结束并开始回自己的错误
                # （FastAPI 会把它转成 400 "error parsing the body"）；改写成拒绝码。
                if not response_started and not reject_sent:
                    reject_sent = True
                    status, code, text = rejected
                    await self._reject(send, status, code, text)
                return
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        async def next_message() -> Message:
            nonlocal deadline
            if budget <= 0:
                return await receive()
            if deadline is None:
                deadline = time.monotonic() + budget
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                mark_rejected(408, BODY_TIMEOUT_CODE, self._timeout_message())
                return _FINAL_EMPTY
            try:
                return await asyncio.wait_for(receive(), timeout=remaining)
            except TimeoutError:
                mark_rejected(408, BODY_TIMEOUT_CODE, self._timeout_message())
                return _FINAL_EMPTY

        async def guarded_receive() -> Message:
            nonlocal received, frames
            if rejected is not None:
                return _FINAL_EMPTY
            message = await next_message()
            if message["type"] != "http.request" or rejected is not None:
                return message
            received += len(message.get("body", b""))
            frames += 1
            if received > self.max_body_bytes:
                mark_rejected(413, BODY_TOO_LARGE_CODE, self._bytes_message())
                return _FINAL_EMPTY
            if self.max_body_frames > 0 and frames > self.max_body_frames:
                mark_rejected(413, BODY_TOO_MANY_FRAMES_CODE, self._frames_message())
                return _FINAL_EMPTY
            return message

        await self.app(scope, guarded_receive, guarded_send)
        if rejected is not None and not reject_sent and not response_started:
            status, code, text = rejected
            await self._reject(send, status, code, text)

    def _bytes_message(self) -> str:
        return f"请求体超过 {self.max_body_bytes} 字节上限"

    def _frames_message(self) -> str:
        return f"请求体分片超过 {self.max_body_frames} 帧上限"

    def _timeout_message(self) -> str:
        return f"读取请求体超过 {self.max_body_seconds:g} 秒预算"

    def _chunked_message(self) -> str:
        return "不接受 chunked 请求体：请带 Content-Length（411 Length Required）"

    async def _reject(self, send: Send, status: int, code: str, message: str) -> None:
        payload: dict[str, Any] = {
            "code": status,
            "message": message,
            "data": {"code": code, "message": message},
        }
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        await send(
            {
                "type": "http.response.start",
                "status": status,
                "headers": [
                    (b"content-type", b"application/json; charset=utf-8"),
                    (b"content-length", str(len(body)).encode("latin-1")),
                    # 客户端可能还在发 body；别让 keep-alive 把残余字节当成下一个请求。
                    (b"connection", b"close"),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body, "more_body": False})