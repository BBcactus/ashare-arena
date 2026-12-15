"""全局请求体上限（ASGI 中间件，`docs/security.md` §六）。

为什么需要：FastAPI 在鉴权依赖之前就解析 body（multipart 会落 SpooledTemporaryFile），
而 nginx 的 `client_max_body_size` 只逐请求缓解、并发无上限，直连 8700 更是完全绕过。
这一层在**路由/解析之前**同时用四道闸门封顶，缺一不可：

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
4. **墙钟预算（最低速率）**：`max_body_seconds` 是下限，预算按
   `max(下限, 字节 / min_body_rate)` 计算（默认 64KiB/s → 10MiB 约 160s），慢网
   上传不会被 30s 误杀；slow-drip 到点 408 `request.body_timeout` 并断流。
   **只对带 body 的请求计时**：`Content-Length > 0` 或读到第一块 `more_body=True`
   的数据才启动；收到 `more_body=False` 立即解除。无 body 的 GET/SSE 与流式响应
   之后等 `http.disconnect` 的 `receive()` 绝不能计时——否则 30s 后
   `StreamingResponse.listen_for_disconnect` / `FileResponse` 拿到合成消息会进入
   同步忙循环，把事件循环永久卡死（复评 P0-1）。
   预算到点时向应用返回 `http.disconnect`（而不是合成的 `http.request`），
   `listen_for_disconnect` 因此退出、body 读取侧得到 `ClientDisconnect`（FastAPI
   转 400，本层改写为 408）；之后的 `receive()` 一律透传，不再返回已完成消息。

被拒时让内层 app 看到「body 已结束」；它随后可能回 400（解析被截断的 body），
本层在 send 处统一改写成本层的状态码与稳定错误码。内层已开始回流式响应时不再改写。

放在 CORS 内层、路由外层：413/408 也能带 CORS 头（浏览器读得到错误），且一定早于解析。
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any

from starlette.requests import ClientDisconnect, Request
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.shared.audit.context import client_ip
from app.shared.kernel.trace import get_trace_id, new_trace_id, normalize_trace_id

logger = logging.getLogger(__name__)

_PATH_MAX_CHARS = 200


def _incoming_trace_id(scope: Scope) -> str:
    """取 trace_id：上下文已有就用（TraceMiddleware 在更内层时不保证），否则读请求头。

    找不到或形状不合法就新生成一个；响应头与 warning 用同一个值，至少能互相对上。
    """
    current = get_trace_id()
    if current:
        return current
    for name, value in scope.get("headers", []):
        if name.lower() == b"x-trace-id":
            candidate = normalize_trace_id(value.decode("latin-1"))
            if candidate:
                return candidate
    return new_trace_id()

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
#: 超时必须回 `http.disconnect`：`StreamingResponse`/`FileResponse` 靠它退出
#: 「等断开」循环；回合成的 `http.request` 会让它们同步空转、饿死事件循环。
_DISCONNECT: Message = {"type": "http.disconnect"}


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
    """**合并全部** `Transfer-Encoding` 头后判断是否含 chunked。

    h11 会把多条同名 TE 拼起来判定（`Transfer-Encoding: identity` +
    `Transfer-Encoding: chunked` 按 chunked 解析），只读第一条会被绕过：
    匿名 GET 带两条头即可持续灌 1 字节帧，跳过后文所有闸门（对抗复评 P0-1）。
    逗号拆分、大小写不敏感；`gzip, chunked` 也算。
    """
    for name, value in scope.get("headers", []):
        if name.lower() != b"transfer-encoding":
            continue
        raw = value.decode("latin-1")
        if any(token.strip().lower() == "chunked" for token in raw.split(",")):
            return True
    return False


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
        trust_proxy_headers: bool = False,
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
        #: 日志里的 client 与审计 `client_ip` 同口径（信任代理时才读 XFF 最左段）。
        self.trust_proxy_headers = trust_proxy_headers

    def body_budget(self, expected: int | None) -> float:
        """读 body 的总预算：`max_body_seconds` 是下限，字节多时按最低速率放大。

        语义是「读 body 的累计时间」而不是空闲超时：吞吐长期低于 `min_body_rate`
        的连接会被 408。10MiB / 64KiB/s = 160s，远大于 30s 固定预算，慢网合法上传
        不会被误杀（复评 P2-1）。
        """
        if self.max_body_seconds <= 0:
            return 0.0
        if expected and self.min_body_rate > 0:
            return max(self.max_body_seconds, expected / self.min_body_rate)
        return self.max_body_seconds

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or self.max_body_bytes <= 0:
            await self.app(scope, receive, send)
            return

        declared = _declared_length(scope)
        trace_id = _incoming_trace_id(scope)
        if _is_chunked(scope):
            # 帧/墙钟只能在「下游读 body」时计数；不读 body 的路由绕得过，所以
            # 在协议层直接拒绝 chunked（浏览器/SDK/httpx(bytes) 都带 Content-Length）。
            self._log_rejection(scope, 411, BODY_CHUNKED_CODE, declared, 0, trace_id)
            await self._reject(
                send, 411, BODY_CHUNKED_CODE, self._chunked_message(), trace_id
            )
            return
        if declared is not None and declared > self.max_body_bytes:
            self._log_rejection(scope, 413, BODY_TOO_LARGE_CODE, declared, 0, trace_id)
            await self._reject(
                send, 413, BODY_TOO_LARGE_CODE, self._bytes_message(), trace_id
            )
            return
        # 只用于判断「是否启用墙钟」；实际剩余时间按实收字节动态计算。
        budget = self.body_budget(declared)

        received = 0
        frames = 0
        #: 声明了 body（Content-Length > 0）就计时：零字节 slowloris 必须被
        #: 408 封顶；但应用一旦开始响应（SSE/流式响应/长下载）立即解除——
        #: 伪造 Content-Length 的 GET/SSE 会先发响应头，不会被误断（复评 P2-new）。
        timing = declared is not None and declared > 0
        body_complete = False
        started_at: float | None = None
        rejected: tuple[int, str, str] | None = None
        response_started = False
        reject_sent = False
        disconnect_sent = False
        body_end_sent = False

        def mark_rejected(status: int, code: str, message: str) -> None:
            nonlocal rejected
            if rejected is None:
                rejected = (status, code, message)
                self._log_rejection(scope, status, code, declared, received, trace_id)

        async def guarded_send(message: Message) -> None:
            nonlocal response_started, reject_sent
            if rejected is not None:
                # 内层 app 已把「被截断的 body」当成结束并开始回自己的错误
                # （FastAPI 会把它转成 400 "error parsing the body"）；改写成拒绝码。
                if not response_started and not reject_sent:
                    reject_sent = True
                    status, code, text = rejected
                    await self._reject(send, status, code, text, trace_id)
                return
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        async def next_message() -> Message:
            nonlocal started_at
            if budget <= 0 or not timing or body_complete or response_started:
                # 无 body / body 已读完 / 应用已开始响应（SSE/长下载等 disconnect）：
                # 纯透传，不计时。
                return await receive()
            if started_at is None:
                started_at = time.monotonic()
            expected = max(declared or 0, received)
            allowance = self.body_budget(expected)
            remaining = started_at + allowance - time.monotonic()
            if remaining <= 0:
                if response_started:
                    return await receive()
                mark_rejected(
                    408, BODY_TIMEOUT_CODE, self._timeout_message(allowance)
                )
                return _DISCONNECT
            try:
                return await asyncio.wait_for(receive(), timeout=remaining)
            except TimeoutError:
                if response_started:
                    # 等待期间应用已开始响应（例如 False CL 的 SSE 正在等断开）：
                    # 响应一旦开始就解除墙钟，继续透传真实 receive。
                    return await receive()
                mark_rejected(
                    408, BODY_TIMEOUT_CODE, self._timeout_message(allowance)
                )
                return _DISCONNECT

        async def guarded_receive() -> Message:
            nonlocal received, frames, timing, body_complete, started_at
            nonlocal disconnect_sent, body_end_sent
            if rejected is not None:
                # 超时：给应用一次 `http.disconnect`（它可能靠这个退出），之后透传
                # 真实 receive；字节/帧超限：给一次「body 已结束」让内层收尾。
                if rejected[0] == 408:
                    if not disconnect_sent:
                        disconnect_sent = True
                        return _DISCONNECT
                    return await receive()
                if not body_end_sent:
                    body_end_sent = True
                    return _FINAL_EMPTY
                return await receive()
            message = await next_message()
            if message["type"] != "http.request" or rejected is not None:
                return message
            received += len(message.get("body", b""))
            frames += 1
            # body 未结束就保持计时（空块不推进预算但也不能借此关掉墙钟：
            # 零字节 slowloris 靠声明长度启动计时）；`more_body=False` 立即解除。
            # 应用已开始响应的流式场景由 next_message 的 response_started 放行。
            if message.get("more_body", False):
                timing = True
                if started_at is None:
                    started_at = time.monotonic()
            else:
                body_complete = True
                timing = False
            if received > self.max_body_bytes:
                mark_rejected(413, BODY_TOO_LARGE_CODE, self._bytes_message())
                return _FINAL_EMPTY
            if self.max_body_frames > 0 and frames > self.max_body_frames:
                mark_rejected(413, BODY_TOO_MANY_FRAMES_CODE, self._frames_message())
                return _FINAL_EMPTY
            return message

        try:
            await self.app(scope, guarded_receive, guarded_send)
        except ClientDisconnect:
            # 已拒绝时内层可能没兜住断开（非 FastAPI 路由）；据此安静收尾回 408。
            if rejected is None:
                raise
        if rejected is not None and not reject_sent and not response_started:
            status, code, text = rejected
            await self._reject(send, status, code, text, trace_id)

    def _bytes_message(self) -> str:
        return f"请求体超过 {self.max_body_bytes} 字节上限"

    def _frames_message(self) -> str:
        return f"请求体分片超过 {self.max_body_frames} 帧上限"

    def _timeout_message(self, budget: float) -> str:
        """写实际预算而不是配置下限：128KiB@64KiB/s 是 2s，10MiB 是 160s。"""
        return f"读取请求体超过 {budget:g} 秒预算"

    def _log_rejection(
        self,
        scope: Scope,
        status: int,
        code: str,
        declared: int | None,
        received: int,
        trace_id: str,
    ) -> None:
        """安全控制命中要可观测：path/declared/received/client/trace，绝不记 body。

        `path` 是客户端可控的原始路径（`%0a` 会被 uvicorn 解码成真换行）：用
        `json.dumps` 转义控制字符并截断，避免伪造日志行（CWE-117，复评 P3-1）。
        """
        path = str(scope.get("path", ""))[:_PATH_MAX_CHARS]
        logger.warning(
            "request_body.rejected status=%s code=%s path=%s client=%s "
            "declared=%s received=%s trace_id=%s",
            status,
            code,
            json.dumps(path, ensure_ascii=True),
            client_ip(Request(scope), trust_proxy_headers=self.trust_proxy_headers),
            declared,
            received,
            trace_id,
        )

    def _chunked_message(self) -> str:
        return "不接受 chunked 请求体：请带 Content-Length（411 Length Required）"

    async def _reject(
        self,
        send: Send,
        status: int,
        code: str,
        message: str,
        trace_id: str | None = None,
    ) -> None:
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
                    *(
                        [(b"x-trace-id", trace_id.encode("ascii"))]
                        if trace_id
                        else []
                    ),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body, "more_body": False})