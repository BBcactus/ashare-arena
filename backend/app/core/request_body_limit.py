"""全局请求体上限（ASGI 中间件，`docs/security.md` §六）。

为什么需要：FastAPI 在鉴权依赖之前就解析 body（multipart 会落 SpooledTemporaryFile），
而 nginx 的 `client_max_body_size` 只逐请求缓解、并发无上限，直连 8700 更是完全绕过。
这一层在**路由/解析之前**同时用三道闸门封顶，缺一不可：

1. **字节省数**：`Content-Length` 已超限 → 一个字节不读直接 413；分块/谎报长度
   逐块累加，越过上限立即停止读取并在 send 处把内层的解析错误改写成 413。
2. **帧数封顶**：累计 `http.request` 帧数超过 `max_body_frames` 就 413。只有字节
   上限时，1 字节 chunked 持续帧（总字节永远很小）能让单条匿名连接把单核打满
   （实测 8s 烧 7.64 CPU 秒）——帧数闸门把每请求的解码成本封在 K 帧。
3. **墙钟预算**：从第一次读 body 起给 `max_body_seconds` 秒；到点（客户端挂住 /
   slow-drip）→ 408 并断流，不再无限等下一帧。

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

#: 默认帧数上限：正常客户端 16KB–1MiB 一块，10MiB 上传最多约 640 帧；1000 留余量。
DEFAULT_MAX_BODY_FRAMES = 1000
#: 默认墙钟预算（秒）：一次请求体读取最多占用的时长。
DEFAULT_MAX_BODY_SECONDS = 30.0

_FINAL_EMPTY: Message = {"type": "http.request", "body": b"", "more_body": False}


def _declared_length(scope: Scope) -> int | None:
    """`Content-Length`，缺失/非法/负数一律当没有（再按实收字节兜底）。"""
    for raw_name, raw_value in scope.get("headers", []):
        if raw_name.lower() != b"content-length":
            continue
        try:
            value = int(raw_value.decode("latin-1").strip())
        except (UnicodeDecodeError, ValueError):
            return None
        return value if value >= 0 else None
    return None


class RequestBodyLimitMiddleware:
    """请求体上限（字节 / 帧数 / 墙钟）。`max_body_bytes <= 0` 关闭整层。"""

    def __init__(
        self,
        app: ASGIApp,
        *,
        max_body_bytes: int,
        max_body_frames: int = DEFAULT_MAX_BODY_FRAMES,
        max_body_seconds: float = DEFAULT_MAX_BODY_SECONDS,
    ) -> None:
        self.app = app
        self.max_body_bytes = max_body_bytes
        self.max_body_frames = max_body_frames
        self.max_body_seconds = max_body_seconds

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or self.max_body_bytes <= 0:
            await self.app(scope, receive, send)
            return

        declared = _declared_length(scope)
        if declared is not None and declared > self.max_body_bytes:
            await self._reject(send, 413, BODY_TOO_LARGE_CODE, self._bytes_message())
            return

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
            if self.max_body_seconds <= 0:
                return await receive()
            if deadline is None:
                deadline = time.monotonic() + self.max_body_seconds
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
            if frames > self.max_body_frames:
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