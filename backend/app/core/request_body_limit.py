"""全局请求体上限（ASGI 中间件，`docs/security.md` §六）。

为什么需要：FastAPI 在鉴权依赖之前就解析 body（multipart 会落 SpooledTemporaryFile），
而 nginx 的 `client_max_body_size` 只逐请求缓解、并发无上限，直连 8700 更是完全绕过。
这一层在**路由/解析之前**按实际收到的字节数封顶：

- 有 `Content-Length` 且已超限：一个字节都不读，直接 413（`Connection: close`）；
- 分块传输 / 客户端谎报偏小的 `Content-Length`：逐块累加，越过上限立即停止读取，
  并让内层 app 看到「body 已结束」；它随后可能回 400（解析被截断的 body），
  本层在 send 处改写成 413；
- 内层已经开始回流式响应时不再改写，只停止读取。

放在 CORS 内层、路由外层：413 也能带 CORS 头（浏览器读得到错误），且一定早于解析。
"""
from __future__ import annotations

import json
from typing import Any

from starlette.types import ASGIApp, Message, Receive, Scope, Send

#: 稳定错误码（前端按 `data.code` 判断）。HTTP 状态 413。
BODY_TOO_LARGE_CODE = "request.body_too_large"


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
    """请求体总量上限：`max_body_bytes <= 0` 关闭（本地调试/压测用）。"""

    def __init__(self, app: ASGIApp, *, max_body_bytes: int) -> None:
        self.app = app
        self.max_body_bytes = max_body_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or self.max_body_bytes <= 0:
            await self.app(scope, receive, send)
            return

        declared = _declared_length(scope)
        if declared is not None and declared > self.max_body_bytes:
            await self._reject(send)
            return

        received = 0
        overflow = False
        response_started = False
        overflow_sent = False

        async def guarded_send(message: Message) -> None:
            nonlocal response_started, overflow_sent
            if overflow:
                # 内层 app 已把「被截断的 body」当成结束并开始回自己的错误
                # （FastAPI 会把它转成 400 "error parsing the body"）；改写成 413。
                if not response_started and not overflow_sent:
                    overflow_sent = True
                    await self._reject(send)
                return
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        async def guarded_receive() -> Message:
            nonlocal received, overflow
            if overflow:
                # 不再向客户端要字节；让内层 app 认为 body 已结束。
                return {"type": "http.request", "body": b"", "more_body": False}
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > self.max_body_bytes:
                    overflow = True
                    return {"type": "http.request", "body": b"", "more_body": False}
            return message

        await self.app(scope, guarded_receive, guarded_send)
        if overflow and not overflow_sent and not response_started:
            await self._reject(send)

    async def _reject(self, send: Send) -> None:
        message = f"请求体超过 {self.max_body_bytes} 字节上限"
        payload: dict[str, Any] = {
            "code": 413,
            "message": message,
            "data": {"code": BODY_TOO_LARGE_CODE, "message": message},
        }
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        await send(
            {
                "type": "http.response.start",
                "status": 413,
                "headers": [
                    (b"content-type", b"application/json; charset=utf-8"),
                    (b"content-length", str(len(body)).encode("latin-1")),
                    # 客户端可能还在发 body；别让 keep-alive 把残余字节当成下一个请求。
                    (b"connection", b"close"),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body, "more_body": False})