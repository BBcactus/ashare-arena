"""uvicorn HTTP 协议扩展：读头超时 + Settings 驱动的并发/keep-alive 上限（item 153）。

为什么需要这一层：
- uvicorn 0.55 的 `--limit-concurrency` / `--timeout-keep-alive` 只能从命令行/Config
  传入，且**没有**「读请求头超时」：h11/httptools 在请求头收齐前不会调用 ASGI 应用，
  应用层中间件看不到慢头 / 半开连接；`RequestBodyLimitMiddleware` 的墙钟只在应用
  开始读 body 后才计时。
- 本模块继承当前 uvicorn HTTP 协议实现（`uvicorn[standard]` 默认 httptools；未安装时
  回退 h11），用 uvicorn 原生机制补上三件事，并统一从 `Settings` 读取，让
  `run.py` 与 systemd 只需 `--http app.core.http_protocols:HeaderTimeoutProtocol`：
  1. `server_timeout_header_seconds`：从 TCP 连接建立（或 keep-alive 下一请求首字节）
     到完整请求头到达的**总**时间上限（slowloris 慢头 / 半开连接）。到点直接写
     408 `request.header_timeout` JSON 响应并关闭连接（协议层拒绝，不进入应用中间件，
     与 uvicorn 协议层 400 同口径）。
  2. `server_timeout_keep_alive_seconds`：响应完成后 keep-alive 空闲上限，复用
     uvicorn 的 `timeout_keep_alive` 定时器，只替换数值来源。
  3. `server_limit_concurrency`：并发连接/任务上限，复用 uvicorn 的
     `limit_concurrency` 检查与 503 `Service Unavailable` 拒绝路径（`Config` 显式
     传入时以 Config 为准，便于测试/运维覆盖）。

边界（不与既有 body 墙钟冲突，不误杀流式响应）：
- 读头计时器在**请求头收齐时立即取消**，body 阶段由
  `RequestBodyLimitMiddleware` 的 `max(下限, 字节/最低速率)` 读 body 墙钟预算约束
  （读请求体的总时间，不是响应时长）；因此 headers 收齐后慢慢发 body 不会被本层
  当成读头超时。
- 响应阶段（SSE 聊天流/行情流、长下载、WebSocket）没有本层计时器：keep-alive 定时器
  只在响应**完成后**武装；WebSocket 升级时读头计时器已取消，交棒给 WS 协议。
"""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

import h11
from uvicorn.config import Config
from uvicorn.server import ServerState

from app.core.config import settings

try:  # uvicorn[standard] 自带 httptools（uv.lock 锁定）；精简安装回退 h11。
    from uvicorn.protocols.http.httptools_impl import HttpToolsProtocol

    _HAS_HTTPTOOLS = True
except ImportError:  # pragma: no cover - uv.lock 的 uvicorn[standard] 总是带 httptools
    HttpToolsProtocol = None  # type: ignore[assignment,misc]
    _HAS_HTTPTOOLS = False

from uvicorn.protocols.http.h11_impl import H11Protocol

logger = logging.getLogger(__name__)

HEADER_TIMEOUT_CODE = "request.header_timeout"
HEADER_TIMEOUT_STATUS = 408
HEADER_TIMEOUT_MESSAGE = "读取请求头超时（连接建立到请求头收齐超过上限）"


def _header_timeout_response() -> bytes:
    payload = {
        "code": HEADER_TIMEOUT_STATUS,
        "message": HEADER_TIMEOUT_MESSAGE,
        "data": {
            "code": HEADER_TIMEOUT_CODE,
            "message": HEADER_TIMEOUT_MESSAGE,
        },
    }
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    return (
        b"HTTP/1.1 408 Request Timeout\r\n"
        b"content-type: application/json; charset=utf-8\r\n"
        b"content-length: "
        + str(len(body)).encode("ascii")
        + b"\r\nconnection: close\r\n\r\n"
        + body
    )


_HEADER_TIMEOUT_RESPONSE = _header_timeout_response()


class _HeaderTimeoutController:
    """读头计时器（协议对象持有）：到点写 408 并关连接，不改写协议状态机。"""

    def __init__(self, protocol: Any, *, timeout_seconds: float) -> None:
        self._protocol = protocol
        self._timeout_seconds = timeout_seconds
        self._task: asyncio.TimerHandle | None = None

    @property
    def armed(self) -> bool:
        return self._task is not None

    def arm(self) -> None:
        transport = self._protocol.transport
        if (
            self._task is not None
            or transport is None
            or transport.is_closing()
            or self._timeout_seconds <= 0
        ):
            return
        self._task = self._protocol.loop.call_later(
            self._timeout_seconds, self._on_timeout
        )

    def cancel(self) -> None:
        task = self._task
        if task is not None:
            task.cancel()
            self._task = None

    def _on_timeout(self) -> None:
        self._task = None
        transport = self._protocol.transport
        if transport is None or transport.is_closing():
            return
        logger.warning(
            "request_header.rejected status=408 code=%s client=%s",
            HEADER_TIMEOUT_CODE,
            self._protocol.client,
        )
        try:
            transport.write(_HEADER_TIMEOUT_RESPONSE)
        finally:
            transport.close()


def _install_server_limit_settings(protocol: Any) -> _HeaderTimeoutController:
    """每次建连时读当前 Settings：测试可 monkeypatch 字段，无需重编参数。"""
    if protocol.limit_concurrency is None:
        protocol.limit_concurrency = int(settings.server_limit_concurrency)
    protocol.timeout_keep_alive = float(settings.server_timeout_keep_alive_seconds)
    return _HeaderTimeoutController(
        protocol, timeout_seconds=float(settings.server_timeout_header_seconds)
    )


if _HAS_HTTPTOOLS:

    class HeaderTimeoutHttpToolsProtocol(HttpToolsProtocol):
        """httptools 实现（uvicorn[standard] 默认）。"""

        def __init__(
            self,
            config: Config,
            server_state: ServerState,
            app_state: dict[str, Any],
            _loop: asyncio.AbstractEventLoop | None = None,
        ) -> None:
            super().__init__(config, server_state, app_state, _loop)
            self._header_timeout = _install_server_limit_settings(self)

        def connection_made(  # type: ignore[override]
            self, transport: asyncio.Transport
        ) -> None:
            super().connection_made(transport)
            # 新连接：从建连起就限制「拿到完整请求头」的总时间（含半开/零字节连接）。
            self._header_timeout.arm()

        def connection_lost(self, exc: Exception | None) -> None:
            self._header_timeout.cancel()
            super().connection_lost(exc)

        def on_message_begin(self) -> None:
            # 每个 HTTP 消息（含 keep-alive 下一请求）开始解析时触发；与 connection_made
            # 的计时器配合：首个请求不重置（保持建连→头收齐的总上限），后续请求重新武装。
            super().on_message_begin()
            self._header_timeout.arm()

        def on_headers_complete(self) -> None:
            # 请求头收齐（含 WebSocket 升级前）立即取消读头计时器。
            super().on_headers_complete()
            self._header_timeout.cancel()

else:  # pragma: no cover - uv.lock 的 uvicorn[standard] 总是带 httptools
    HeaderTimeoutHttpToolsProtocol = None  # type: ignore[assignment,misc]


class HeaderTimeoutH11Protocol(H11Protocol):
    """h11 回退实现（未安装 httptools 时使用；同一套行为，独立可测）。"""

    def __init__(
        self,
        config: Config,
        server_state: ServerState,
        app_state: dict[str, Any],
        _loop: asyncio.AbstractEventLoop | None = None,
    ) -> None:
        super().__init__(config, server_state, app_state, _loop)
        self._header_timeout = _install_server_limit_settings(self)

    def connection_made(  # type: ignore[override]
        self, transport: asyncio.Transport
    ) -> None:
        super().connection_made(transport)
        self._header_timeout.arm()

    def connection_lost(self, exc: Exception | None) -> None:
        self._header_timeout.cancel()
        super().connection_lost(exc)

    def data_received(self, data: bytes) -> None:
        # their_state 为 IDLE 时是请求头阶段；首连接已在 connection_made 武装，
        # keep-alive 下一请求 / 部分头由这里武装，Request 事件（scope 更新）收齐后取消。
        if self._header_timeout.armed is False and self.conn.their_state is h11.IDLE:
            self._header_timeout.arm()
        previous_scope = self.scope
        super().data_received(data)
        if self.scope is not previous_scope and self.scope is not None:
            self._header_timeout.cancel()


HeaderTimeoutProtocol: type[Any]
if _HAS_HTTPTOOLS:
    HeaderTimeoutProtocol = HeaderTimeoutHttpToolsProtocol
else:  # pragma: no cover - uv.lock 的 uvicorn[standard] 总是带 httptools
    HeaderTimeoutProtocol = HeaderTimeoutH11Protocol


__all__ = [
    "HEADER_TIMEOUT_CODE",
    "HEADER_TIMEOUT_STATUS",
    "HeaderTimeoutH11Protocol",
    "HeaderTimeoutHttpToolsProtocol",
    "HeaderTimeoutProtocol",
]
