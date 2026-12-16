"""uvicorn HTTP 协议扩展：读头/请求体总截止 + Settings 驱动的并发/keep-alive 上限（item 153）。

为什么需要这一层：
- uvicorn 0.55 的 `--limit-concurrency` / `--timeout-keep-alive` 只能从命令行/Config
  传入，且**没有**「读请求头超时」：h11/httptools 在请求头收齐前不会调用 ASGI 应用，
  应用层中间件看不到慢头 / 半开连接；`RequestBodyLimitMiddleware` 的墙钟只在应用
  开始读 body 后才计时。
- 本模块继承当前 uvicorn HTTP 协议实现（`uvicorn[standard]` 默认 httptools；未安装时
  回退 h11），用 uvicorn 原生机制补上四件事，并统一从 `Settings` 读取，让
  `run.py` 与 systemd 只需 `--http app.core.http_protocols:HeaderTimeoutProtocol`：
  1. `server_timeout_header_seconds`：从 TCP 连接建立（或 keep-alive 下一请求首字节）
     到完整请求头到达的**总**时间上限（slowloris 慢头 / 半开连接）。到点直接写
     408 `request.header_timeout` JSON 响应并关闭连接（协议层拒绝，不进入应用中间件，
     与 uvicorn 协议层 400 同口径）。
  2. `server_timeout_keep_alive_seconds`：响应完成后 keep-alive 空闲上限，复用
     uvicorn 的 `timeout_keep_alive` 定时器，只替换数值来源（Config 显式传入非默认
     值时以 Config 为准）。
  3. `server_limit_concurrency`：并发连接/任务上限，复用 uvicorn 的
     `limit_concurrency` 检查与 503 `Service Unavailable` 拒绝路径（`Config` 显式
     传入时以 Config 为准，便于测试/运维覆盖；Settings 至少为 2，uvicorn 把请求
     所在连接本身计入，**有效并发的请求数是 N−1**，半开连接也占名额直到读头超时）。
  4. **请求体总截止（与下游是否读 body 无关）**：头收齐时若声明了 body
     （`Content-Length > 0` 或 chunked）且尚未收完，按与请求体中间件同口径的预算
     `max(MAX_REQUEST_BODY_SECONDS, 声明长度 / 最低速率)` 武装计时（chunked 用下限）；
     请求体收齐即取消。到点时：响应尚未开始 → 写 408 `request.body_timeout` 并关连接；
     响应已在途 / 存在其它在途响应 → 只关连接（绝不把裸 408 写进在途响应流）。
     应用已回应完但请求体仍未收完（如不读 body 的 GET / 404 / 401 带慢滴 body）→
     响应完成即关闭连接：不允许该连接继续发下一请求，也不让它无限期占并发名额。
     正常读 body 的请求（含预算内慢上传）、无 body 的 GET/SSE/WebSocket 长连、
     body 读完后的 keep-alive 复用、合法 `Expect: 100-continue` 不受影响。

边界（不与既有 body 墙钟冲突，不误杀流式响应）：
- 读头计时器在**请求头收齐时立即取消**；响应在途期间到达的 pipelined 下一请求
  不武装、也绝不在响应流中间写裸 408（等响应完成后再按读头截止计时；h11 在 PAUSED
  缓冲的半截下一请求同样在响应完成后重新武装）。读头超时触发时若仍有在途
  请求/响应，只关连接不写响应。
- 响应阶段（SSE 聊天流/行情流、长下载、WebSocket）没有本层计时器：keep-alive 定时器
  只在响应**完成后**武装；WebSocket 升级时取消所有计时器并交棒给 WS 协议。
- 请求头总字节上限 `MAX_REQUEST_HEADER_BYTES`（16KiB，与 h11 默认一致）：httptools
  默认无上限，本层按原始字节记账，超限直接写 431 `request.headers_too_large`
  并关连接（同一连接上还有别的在途响应时只关连接、不写裸 431，见下「431 与
  在途响应」）；h11 的不完整事件由其 `DEFAULT_MAX_INCOMPLETE_EVENT_SIZE` 拒（uvicorn 回
  400），完整到达的超大请求头同样由本层的原始字节记账拒绝并回 431。
- **原始字节累计（P2-A / item 158 P2-1 / item 161）**：httptools 的 `on_url`
  会按片段回调，`on_header` 只在整行（含 CRLF）到达后才回调，且 llhttp 会剥掉
  header 值冒号后的前导 OWS——所以回调求和**不是**线上字节数。现在两套协议都按
  **原始字节**封顶：任一请求「请求行首字节 → header 结束空行」超过 16KiB 一律
  431（h11 不完整事件仍由其内置 16KiB 上限先回 400）。
  - httptools：`data_received` 把一次 read 切成段再喂解析器（普通段在 CRLF 处切，
    报文体按 `Content-Length`/chunked 帧边界切），`on_message_begin` 记下请求首
    字节的绝对偏移、`on_headers_complete` 时的段尾就是 header 段结束偏移，差值
    即线上字节数——前导 OWS、CRLF、空行全部计入，pipelined 上一条的头/体也不会
    算进下一条。`on_url/on_header` 的回调累计只留作二道防线。
  - h11：Request 事件从接收缓冲里恰好取走整段请求头，`next_event` 前后缓冲长度差
    即线上字节数；在 uvicorn 建 cycle / 起 ASGI 任务**之前**超限即 431 并关连接。
  - 回归（item 158 P2-1）：两条各 9KB Cookie 的合法请求一次 write、24 条
    pipelined 请求、上一条 body 尾 + 下一条头同 read 都不得误 431。

- **431 与在途响应（item 158 P2-2）**：拒绝超大请求头前若同一连接上还有**别的**在途
  请求/响应（pipelined 下一请求在上一响应未完成时被解析），绝不把裸 431 写进在途
  响应流（否则慢请求的 200 会被顶掉/截断）；与读头超时 `_fire_header_timeout` 同口径：
  置拒绝标记、只关连接。没有其它在途响应时才写 431 并关连接（h11 的「本请求自己的
  cycle」不算在途的别的请求）。
- **`Expect: 100-continue` 的 body 预算起点（P2-C）**：body 截止表示「客户端上传 body
  的总时长」。带 Expect 的客户端在收到 100 之前一个字节都不发；而预检可能正在做鉴权
  （慢 DB 时可达数十秒）。旧逻辑在头收齐时就武装预算，慢鉴权会先把「等待 100」的时间
  烧掉，鉴权一超预算就先回 408、100 从未发出。现在带 Expect 的请求改为在**首次
  `receive()`**（uvicorn 在此写 100 Continue）时武装预算，等 100 期间不计时；仍用
  `_body_pending` 兜底：body 已收齐不武装，响应先完成则由 `on_response_complete` 关连接。
"""
from __future__ import annotations

import asyncio
import http
import json
import logging
import math
from collections.abc import Callable
from typing import Any, cast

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

BODY_TIMEOUT_CODE = "request.body_timeout"
BODY_TIMEOUT_STATUS = 408
BODY_TIMEOUT_MESSAGE = "读取请求体超时（请求体未在预算内收齐）"

HEADERS_TOO_LARGE_CODE = "request.headers_too_large"
HEADERS_TOO_LARGE_STATUS = 431
HEADERS_TOO_LARGE_MESSAGE = "请求头超过大小上限"

#: 请求头总字节上限（httptools 默认无上限；h11 自己按 16KiB 拒）。
MAX_REQUEST_HEADER_BYTES = 16 * 1024

#: uvicorn Config.timeout_keep_alive 的默认值：Config 不记录是否显式传入，
#: 非默认值视为显式传入（显式传 5 与默认 5 不可区分，需要覆盖 Settings 时用非 5 值）。
_UVICORN_DEFAULT_TIMEOUT_KEEP_ALIVE = 5


def _error_response(status: int, code: str, message: str) -> bytes:
    payload = {
        "code": status,
        "message": message,
        "data": {
            "code": code,
            "message": message,
        },
    }
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    try:
        phrase = http.HTTPStatus(status).phrase
    except ValueError:  # pragma: no cover - 状态码固定 408/431
        phrase = ""
    return (
        f"HTTP/1.1 {status} {phrase}\r\n".encode("ascii")
        + b"content-type: application/json; charset=utf-8\r\n"
        + b"content-length: "
        + str(len(body)).encode("ascii")
        + b"\r\nconnection: close\r\n\r\n"
        + body
    )


_HEADER_TIMEOUT_RESPONSE = _error_response(
    HEADER_TIMEOUT_STATUS, HEADER_TIMEOUT_CODE, HEADER_TIMEOUT_MESSAGE
)
_BODY_TIMEOUT_RESPONSE = _error_response(
    BODY_TIMEOUT_STATUS, BODY_TIMEOUT_CODE, BODY_TIMEOUT_MESSAGE
)
_HEADERS_TOO_LARGE_RESPONSE = _error_response(
    HEADERS_TOO_LARGE_STATUS, HEADERS_TOO_LARGE_CODE, HEADERS_TOO_LARGE_MESSAGE
)


class _Deadline:
    """单次武装的截止定时器；已武装时再次 arm 不延长（总截止语义）。"""

    def __init__(self, protocol: Any) -> None:
        self._protocol = protocol
        self._handle: asyncio.TimerHandle | None = None

    @property
    def armed(self) -> bool:
        return self._handle is not None

    def arm(self, seconds: float, callback: Callable[[], None]) -> None:
        if self._handle is not None:
            return
        transport = self._protocol.transport
        if (
            transport is None
            or transport.is_closing()
            or seconds <= 0
            or not math.isfinite(seconds)
        ):
            return
        self._handle = self._protocol.loop.call_later(
            seconds, self._fire, callback
        )

    def _fire(self, callback: Callable[[], None]) -> None:
        self._handle = None
        callback()

    def cancel(self) -> None:
        handle = self._handle
        if handle is not None:
            handle.cancel()
            self._handle = None


def _declared_request_body(
    headers: list[tuple[bytes, bytes]] | None,
) -> tuple[bool, int | None]:
    """请求是否声明了 body：`(has_body, content_length)`（chunked 时长度为 None）。"""
    chunked = False
    length: int | None = None
    for name, value in headers or ():
        lowered = name.lower()
        if lowered == b"transfer-encoding":
            raw = value.decode("latin-1")
            if any(token.strip().lower() == "chunked" for token in raw.split(",")):
                chunked = True
        elif lowered == b"content-length":
            try:
                parsed = int(value.decode("latin-1").strip())
            except (ValueError, UnicodeDecodeError):
                continue
            if parsed >= 0:
                length = parsed if length is None else max(length, parsed)
    if chunked:
        return True, None
    if length is not None and length > 0:
        return True, length
    return False, None


def _body_budget_seconds(declared_length: int | None) -> float:
    """与 `RequestBodyLimitMiddleware.body_budget` 同口径的请求体总预算。"""
    floor = float(settings.max_request_body_seconds)
    if not floor > 0:
        return 0.0
    rate = float(settings.max_request_body_min_rate_bytes_per_second)
    if declared_length and declared_length > 0 and rate > 0:
        return max(floor, declared_length / rate)
    return floor


def _set_body_pending(cycle: Any, pending: bool) -> None:
    cast(Any, cycle)._arena_body_pending = pending


def _body_pending(cycle: Any) -> bool:
    return bool(getattr(cycle, "_arena_body_pending", False))


def _arm_body_deadline_on_receive(protocol: Any, cycle: Any, budget: float) -> None:
    """`Expect: 100-continue`：首次 `receive()`（uvicorn 此时才写 100）再武装 body 预算。

    带 Expect 的客户端在上传前等 100；等待期间可能正在做鉴权（慢 DB），这段不该计入
    「上传 body 的时长」。武装前仍检查 `_body_pending`：body 已收齐（客户端没等 100
    就发了）或响应已开始时不武装，避免对这个请求写下永不取消的截止。
    """
    original_receive = cycle.receive
    state = {"armed": False}

    async def receive() -> Any:
        if not state["armed"]:
            state["armed"] = True
            if _body_pending(cycle) and not getattr(cycle, "response_started", False):
                protocol._body_timeout_cycle = cycle
                protocol._body_deadline.arm(budget, protocol._on_body_timeout)
        return await original_receive()

    cast(Any, cycle).receive = receive


def _apply_server_limit_settings(protocol: Any) -> None:
    """每次建连时读当前 Settings：测试可 monkeypatch 字段，无需重编参数。"""
    if protocol.limit_concurrency is None:
        protocol.limit_concurrency = int(settings.server_limit_concurrency)
    if protocol.timeout_keep_alive == _UVICORN_DEFAULT_TIMEOUT_KEEP_ALIVE:
        protocol.timeout_keep_alive = float(settings.server_timeout_keep_alive_seconds)


def _close_connection(protocol: Any) -> None:
    protocol._arena_rejected = True
    header_deadline = getattr(protocol, "_header_deadline", None)
    if isinstance(header_deadline, _Deadline):
        header_deadline.cancel()
    body_deadline = getattr(protocol, "_body_deadline", None)
    if isinstance(body_deadline, _Deadline):
        body_deadline.cancel()
    protocol._body_timeout_cycle = None
    unset_keepalive = getattr(protocol, "_unset_keepalive_if_required", None)
    if callable(unset_keepalive):
        unset_keepalive()
    transport = protocol.transport
    if transport is not None and not transport.is_closing():
        transport.close()


def _write_and_close(protocol: Any, payload: bytes) -> None:
    transport = protocol.transport
    if transport is None or transport.is_closing():
        return
    try:
        transport.write(payload)
    finally:
        _close_connection(protocol)


def _fire_header_timeout(protocol: Any, active_cycles: list[Any]) -> None:
    transport = protocol.transport
    if transport is None or transport.is_closing():
        return
    logger.warning(
        "request_header.rejected status=%s code=%s client=%s",
        HEADER_TIMEOUT_STATUS,
        HEADER_TIMEOUT_CODE,
        protocol.client,
    )
    protocol._arena_rejected = True
    if active_cycles:
        # 有在途请求/响应：绝不把裸 408 写进在途响应中间，只关连接。
        _close_connection(protocol)
        return
    _write_and_close(protocol, _HEADER_TIMEOUT_RESPONSE)


def _fire_body_timeout(
    protocol: Any, active_cycles: list[Any], owner: Any
) -> None:
    transport = protocol.transport
    if transport is None or transport.is_closing():
        return
    logger.warning(
        "request_body.rejected status=%s code=%s client=%s",
        BODY_TIMEOUT_STATUS,
        BODY_TIMEOUT_CODE,
        protocol.client,
    )
    protocol._arena_rejected = True
    only_owner = owner is not None and active_cycles == [owner]
    if only_owner and not owner.response_started:
        _write_and_close(protocol, _BODY_TIMEOUT_RESPONSE)
        return
    _close_connection(protocol)


def _foreign_in_flight_cycles(protocol: Any, own_cycle: Any) -> list[Any]:
    """同一连接上除 `own_cycle`（本次超限请求自己的 cycle）外仍未完成的请求/响应。

    独立成函数是为了变异测试：把它强制为 `[]` 等价于「431 不看其它在途响应」。
    """
    return [c for c in protocol._active_cycles() if c is not own_cycle]


def _reject_large_headers(protocol: Any, *, own_cycle: Any = None) -> None:
    """请求头超限的协议层拒绝（431）。

    `own_cycle` 是「本请求自己的 cycle」（h11 在完整头到达后才有 cycle；httptools
    的 on_url/on_header/原始字节路径上本请求还没有 cycle，传 None）。

    P2-2：若连接上还有**别的**在途请求/响应（pipelined 下一请求在上一响应流中间
    被解析），裸 431 会插进在途响应、把慢请求的 200 顶掉。此时与读头超时
    `_fire_header_timeout` 同口径：置拒绝标记 + 只关连接，绝不写协议层响应
    （在途响应可能被截断，但不会收到一条张冠李戴的 431）。
    """
    if getattr(protocol, "_arena_rejected", False):
        return
    protocol._arena_rejected = True
    logger.warning(
        "request_header.rejected status=%s code=%s client=%s",
        HEADERS_TOO_LARGE_STATUS,
        HEADERS_TOO_LARGE_CODE,
        protocol.client,
    )
    if _foreign_in_flight_cycles(protocol, own_cycle):
        _close_connection(protocol)
        return
    _write_and_close(protocol, _HEADERS_TOO_LARGE_RESPONSE)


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
            _apply_server_limit_settings(self)
            self._header_timeout_seconds = float(
                settings.server_timeout_header_seconds
            )
            self._header_deadline = _Deadline(self)
            self._body_deadline = _Deadline(self)
            self._body_timeout_cycle: Any = None
            self._arena_cycles: list[Any] = []
            self._awaiting_headers = False
            self._request_header_bytes = 0
            # P2-A / item 161：请求头原始字节的上限按**绝对流偏移**记账。
            # `data_received` 把一次 read 切成段后再喂解析器：普通段在 CRLF 处切
            # （请求行/每个 header 各一段、头结束空行单独一段），报文体的段按
            # `Content-Length` 或 chunked 的 CRLF 帧边界切。于是「请求方法首字节
            # 到 header 结束空行」的线上字节数 = `_segment_end − _message_start`，
            # 与解析器回调口径无关，llhttp 剥掉的前导 OWS 也一并计入。
            self._message_start: int | None = None
            self._bytes_fed = 0
            self._segment_start = 0
            self._segment_end = 0
            self._body_remaining = 0
            self._arena_rejected = False
            self._upgraded = False

        def _active_cycles(self) -> list[Any]:
            return [c for c in self._arena_cycles if not c.response_complete]

        def _on_header_timeout(self) -> None:
            if self._upgraded:
                return
            _fire_header_timeout(self, self._active_cycles())

        def _on_body_timeout(self) -> None:
            if self._upgraded:
                return
            _fire_body_timeout(
                self, self._active_cycles(), self._body_timeout_cycle
            )

        def connection_made(  # type: ignore[override]
            self, transport: asyncio.Transport
        ) -> None:
            super().connection_made(transport)
            self._message_start = None
            self._bytes_fed = 0
            self._segment_start = 0
            self._segment_end = 0
            self._body_remaining = 0
            # 新连接：从建连起就限制「拿到完整请求头」的总时间（含半开/零字节连接）。
            self._header_deadline.arm(
                self._header_timeout_seconds, self._on_header_timeout
            )

        def connection_lost(self, exc: Exception | None) -> None:
            self._header_deadline.cancel()
            self._body_deadline.cancel()
            self._body_timeout_cycle = None
            self._message_start = None
            self._body_remaining = 0
            self._arena_cycles.clear()
            super().connection_lost(exc)

        def handle_websocket_upgrade(self) -> None:
            scope = getattr(self, "scope", None)
            if self._arena_rejected or not isinstance(scope, dict) or "method" not in scope:
                # 升级请求已因超限/超时被拒：本层在 on_headers_complete 里提前返回，
                # scope 缺 method/path，uvicorn 的升级重建会 `scope["method"]` KeyError
                # （item 158 P3，base 同样可复现）。431 已由拒绝路径写出，这里只关连接。
                _close_connection(self)
                return
            self._upgraded = True
            self._arena_rejected = True
            self._header_deadline.cancel()
            self._body_deadline.cancel()
            self._body_timeout_cycle = None
            super().handle_websocket_upgrade()

        def data_received(self, data: bytes) -> None:
            if self._arena_rejected or self._upgraded:
                return
            if not data:
                return
            self._feed_segmented(data)
            if self._arena_rejected or self._upgraded:
                return
            transport = self.transport
            if transport is None or transport.is_closing():
                return
            # header 段仍未收齐：从请求首字节到本 read 结束的原始字节（未完成行
            # 在解析器内部缓冲、回调一个字节都不给，但绝对偏移照样累计）。
            if (
                self._awaiting_headers
                and self._message_start is not None
                and self._bytes_fed - self._message_start > MAX_REQUEST_HEADER_BYTES
            ):
                _reject_large_headers(self)

        def _feed_segmented(self, data: bytes) -> None:
            """按报文结构切段喂解析器，让 header 段有**精确**的绝对起止偏移。

            段边界：
            - 普通段在 `CRLF` 处切（含 CRLF）：请求行一段、每个 header 行一段、
              头结束空行单独一段——`on_headers_complete` 只会在空行段喂完时触发，
              此时的段尾就是线上 header 段的结束位置；
            - 报文体按 `Content-Length` 一次跳过（不切 CRLF），体结束处正好切出
              下一报文的首字节（pipelined 时下一条请求的起点不会落在段中间）；
            - chunked 报文按 CRLF 切（chunk 帧都是行结构，报文尾必落在 CRLF 边界）。

            这样 `_message_start`（`on_message_begin` 时的段起点）到空行段尾的
            `_bytes_fed` 差值就是这一请求 header 段的原始字节数，llhttp 剥掉的
            前导 OWS 也计入。上一报文的尾/体不会混进下一报文。

            注意：解析器本身对任意切分都无状态差异（HTTP/1.x 字节流），切段只
            改变喂入节奏；`HttpParserError` / `HttpParserUpgrade` 仍由 uvicorn
            的 `data_received` 统一处理，命中后本循环在下一次检查时停止。
            """
            view = memoryview(data)
            cursor = 0
            total = len(data)
            while cursor < total:
                if self._arena_rejected or self._upgraded:
                    return
                transport = self.transport
                if transport is None or transport.is_closing():
                    return
                is_body_segment = self._body_remaining > 0
                if is_body_segment:
                    step = min(self._body_remaining, total - cursor)
                else:
                    boundary = data.find(b"\r\n", cursor)
                    step = (
                        boundary + 2 - cursor
                        if boundary >= 0
                        else total - cursor
                    )
                end = cursor + step
                self._segment_start = self._bytes_fed
                self._segment_end = self._bytes_fed + step
                # httptools 的 `feed_data` 接受任意 buffer 协议对象（`parser.pyx` 显式支持
                # memoryview，零拷贝）；uvicorn 的签名只写了 `bytes`。
                super().data_received(cast(bytes, view[cursor:end]))
                self._bytes_fed += step
                if is_body_segment:
                    # `_body_remaining` 可能在本次 feed 里被 on_message_complete
                    # 清零；这里按喂之前的余量扣减，不重复扣 header 段。
                    self._body_remaining = max(0, self._body_remaining - step)
                cursor = end

        def send_400_response(self, msg: str) -> None:
            if self._arena_rejected or self._upgraded:
                return
            super().send_400_response(msg)

        def on_message_begin(self) -> None:
            if self._arena_rejected or self._upgraded:
                return
            super().on_message_begin()
            self._request_header_bytes = 0
            # 段起点即请求行首字节（上一报文结束/空行都是段边界）。
            self._message_start = self._segment_start
            self._body_remaining = 0
            self._awaiting_headers = True
            # 只有没有在途请求/响应时才武装读头计时器；pipelined 下一请求在
            # 上一响应未完成期间不武装（否则会在其响应流中间写 408）。
            if self._active_cycles():
                return
            self._header_deadline.arm(
                self._header_timeout_seconds, self._on_header_timeout
            )

        def on_url(self, url: bytes) -> None:
            if self._arena_rejected or self._upgraded:
                return
            self._request_header_bytes += len(url)
            if self._request_header_bytes > MAX_REQUEST_HEADER_BYTES:
                _reject_large_headers(self)
                return
            super().on_url(url)

        def on_header(self, name: bytes, value: bytes) -> None:
            if self._arena_rejected or self._upgraded:
                return
            self._request_header_bytes += len(name) + len(value) + 4
            if self._request_header_bytes > MAX_REQUEST_HEADER_BYTES:
                _reject_large_headers(self)
                return
            super().on_header(name, value)

        def on_headers_complete(self) -> None:
            if self._arena_rejected or self._upgraded:
                return
            self._awaiting_headers = False
            self._header_deadline.cancel()
            start = self._message_start
            raw_header_bytes = (
                self._segment_end - start if start is not None else 0
            )
            # 回调累计（method + 14 补请求行/空行）只作二道防线；主判据是上面的
            # 绝对偏移（含 llhttp 回调剥掉的前导 OWS，item 161）。
            self._request_header_bytes += len(self.parser.get_method()) + 14
            if (
                raw_header_bytes > MAX_REQUEST_HEADER_BYTES
                or self._request_header_bytes > MAX_REQUEST_HEADER_BYTES
            ):
                _reject_large_headers(self)
                return
            is_upgrade = bool(
                self.parser.should_upgrade() and self._should_upgrade()
            )
            previous_cycle = self.cycle
            super().on_headers_complete()
            if is_upgrade:
                return
            cycle = self.cycle
            if cycle is None or cycle is previous_cycle:
                return
            self._arena_cycles.append(cycle)
            has_body, declared = _declared_request_body(self.headers)
            _set_body_pending(cycle, has_body)
            if has_body:
                if declared is not None and declared > 0:
                    # chunked（declared is None）没有定长：按 CRLF 段边界切即可，
                    # chunked 报文尾必落在 CRLF 段边界上。
                    self._body_remaining = declared
                budget = _body_budget_seconds(declared)
                if budget > 0:
                    if getattr(cycle, "waiting_for_100_continue", False):
                        # 客户端在等 100（可能正在鉴权）：首次 receive 发出 100 时再起算。
                        _arm_body_deadline_on_receive(self, cycle, budget)
                    else:
                        self._body_timeout_cycle = cycle
                        self._body_deadline.arm(budget, self._on_body_timeout)

        def on_body(self, body: bytes) -> None:
            if self._arena_rejected or self._upgraded:
                return
            super().on_body(body)

        def on_message_complete(self) -> None:
            if self._arena_rejected or self._upgraded:
                return
            super().on_message_complete()
            # 下一个字节起是新请求的 header 段（keep-alive；pipelined 同样）。
            self._message_start = None
            self._body_remaining = 0
            cycle = self.cycle
            if cycle is not None:
                _set_body_pending(cycle, False)
            self._body_deadline.cancel()
            self._body_timeout_cycle = None

        def on_response_complete(self) -> None:
            had_pipeline = bool(self.pipeline)
            completed_cycle = self.cycle
            super().on_response_complete()
            self._arena_cycles = [
                c for c in self._arena_cycles if not c.response_complete
            ]
            if (
                not had_pipeline
                and completed_cycle is not None
                and _body_pending(completed_cycle)
            ):
                # 响应已发完但请求体仍未收完：立即关连接，不允许复用或继续占名额。
                self._body_deadline.cancel()
                self._body_timeout_cycle = None
                _close_connection(self)
                return
            if self._upgraded:
                return
            if not self._active_cycles() and self._awaiting_headers:
                # 响应完成时已缓冲了半截下一请求（pipelined）：现在才武装读头计时。
                self._header_deadline.arm(
                    self._header_timeout_seconds, self._on_header_timeout
                )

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
        _apply_server_limit_settings(self)
        self._header_timeout_seconds = float(settings.server_timeout_header_seconds)
        self._header_deadline = _Deadline(self)
        self._body_deadline = _Deadline(self)
        self._body_timeout_cycle: Any = None
        self._awaiting_headers = False
        # item 161：h11 的 Request 事件从接收缓冲里**恰好**取走整段请求头，
        # 用 `next_event` 前后的缓冲长度差可得线上 header 段字节数（含 OWS）。
        # 缓冲内部结构不可见时退回原来的回调求和口径（二道防线）。
        self._exact_header_measure = True
        self._arena_rejected = False
        self._upgraded = False

    def _active_cycles(self) -> list[Any]:
        cycle = self.cycle
        if cycle is None or cycle.response_complete:
            return []
        return [cycle]

    def _request_header_bytes(self) -> int:
        """请求行 + 请求头的近似字节数（与 httptools 计数口径一致）。

        `+14` = 请求行两个 SP + `HTTP/1.x`（8）+ 行 CRLF（2）+ 头结束空行 CRLF（2）；
        `query_string` 前的 `?` 未计（与改造前的近似口径一致，`?` 至多 1 字节）。
        """
        scope = self.scope or {}
        total = (
            len(str(scope.get("method", "")).encode("ascii", "ignore"))
            + len(scope.get("raw_path", b"") or b"")
            + len(scope.get("query_string", b"") or b"")
            + 14
        )
        for name, value in self.headers or ():
            total += len(name) + len(value) + 4
        return total

    def _on_header_timeout(self) -> None:
        if self._upgraded:
            return
        _fire_header_timeout(self, self._active_cycles())

    def _on_body_timeout(self) -> None:
        if self._upgraded:
            return
        _fire_body_timeout(self, self._active_cycles(), self._body_timeout_cycle)

    def connection_made(  # type: ignore[override]
        self, transport: asyncio.Transport
    ) -> None:
        super().connection_made(transport)
        self._header_deadline.arm(
            self._header_timeout_seconds, self._on_header_timeout
        )

    def connection_lost(self, exc: Exception | None) -> None:
        self._header_deadline.cancel()
        self._body_deadline.cancel()
        self._body_timeout_cycle = None
        super().connection_lost(exc)

    def handle_websocket_upgrade(self, event: Any) -> None:
        self._upgraded = True
        self._arena_rejected = True
        self._header_deadline.cancel()
        self._body_deadline.cancel()
        self._body_timeout_cycle = None
        super().handle_websocket_upgrade(event)

    def handle_events(self) -> None:
        previous_scope = self.scope
        previous_cycle = self.cycle
        conn = self.conn
        restore_conn: Any = None
        if conn is not None and hasattr(conn, "_receive_buffer"):
            original_next_event = conn.next_event
            had_instance_override = "next_event" in getattr(conn, "__dict__", {})
            protocol = self

            def next_event() -> Any:
                before = len(conn._receive_buffer)
                event = original_next_event()
                after = len(conn._receive_buffer)
                if (
                    isinstance(event, h11.Request)
                    and before - after > MAX_REQUEST_HEADER_BYTES
                    and not protocol._arena_rejected
                    and not protocol._upgraded
                ):
                    # 超限请求在读 body / 建 cycle 前拒绝：431 已写出并关连接，
                    # 返回 PAUSED 让 uvicorn 停止解析、不创建 ASGI 任务。
                    _reject_large_headers(protocol)
                    return h11.PAUSED
                return event

            conn.next_event = next_event  # type: ignore[method-assign]
            restore_conn = conn
        else:  # pragma: no cover - h11 0.16 的接收缓冲一直在
            self._exact_header_measure = False
        try:
            super().handle_events()
        finally:
            if restore_conn is not None:
                if had_instance_override:
                    restore_conn.next_event = original_next_event
                else:
                    try:
                        del restore_conn.next_event
                    except AttributeError:  # pragma: no cover - 防御
                        pass
        self._after_handle_events(previous_scope, previous_cycle)

    def _after_handle_events(
        self, previous_scope: Any, previous_cycle: Any
    ) -> None:
        if self._upgraded or self._arena_rejected:
            return
        transport = self.transport
        if transport is None or transport.is_closing():
            return
        new_request = self.scope is not None and self.scope is not previous_scope
        if new_request:
            cycle = self.cycle
            if cycle is None or cycle is previous_cycle:
                # WebSocket 升级或未创建 cycle：取消本层所有截止计时。
                self._header_deadline.cancel()
                self._body_deadline.cancel()
                self._body_timeout_cycle = None
                self._awaiting_headers = False
                return
            if not self._exact_header_measure and (
                self._request_header_bytes() > MAX_REQUEST_HEADER_BYTES
            ):
                # 二道防线：拿不到 h11 接收缓冲时退回回调求和口径（会少计 OWS，
                # 只在私有属性缺失的 h11 版本上使用）。
                # h11 只在「事件不完整」时按 16KiB 拒；完整到达的超大请求头要在
                # 这里补封顶（与 httptools 统一 431），并让已调度的 ASGI 任务静默退出。
                cycle.disconnected = True
                self.cycle.message_event.set()
                # 本请求自己的 cycle 不算「在途的别的请求」：无其它在途响应时照常回 431。
                _reject_large_headers(self, own_cycle=cycle)
                self._awaiting_headers = False
                return
            self._header_deadline.cancel()
            self._awaiting_headers = False
            self._body_deadline.cancel()
            self._body_timeout_cycle = None
            pending = self.conn.their_state is h11.SEND_BODY
            _set_body_pending(cycle, pending)
            if pending:
                _, declared = _declared_request_body(self.headers)
                budget = _body_budget_seconds(declared)
                if budget > 0:
                    if getattr(cycle, "waiting_for_100_continue", False):
                        # Expect: 100-continue：等 100 期间（可能是鉴权）不计 body 预算。
                        _arm_body_deadline_on_receive(self, cycle, budget)
                    else:
                        self._body_timeout_cycle = cycle
                        self._body_deadline.arm(budget, self._on_body_timeout)
        else:
            cycle = self.cycle
            if (
                cycle is not None
                and not cycle.response_complete
                and _body_pending(cycle)
                and self.conn.their_state is not h11.SEND_BODY
            ):
                _set_body_pending(cycle, False)
                self._body_deadline.cancel()
                self._body_timeout_cycle = None
        if self._active_cycles():
            # 响应（或请求）在途时不武装读头计时；响应完成后由
            # on_response_complete 再补武装被 PAUSED 缓冲的半截下一请求。
            return
        trailing, _ = self.conn.trailing_data
        if trailing and self.conn.their_state in (h11.IDLE, h11.DONE):
            self._awaiting_headers = True
        if self._awaiting_headers:
            self._header_deadline.arm(
                self._header_timeout_seconds, self._on_header_timeout
            )

    def on_response_complete(self) -> None:
        cycle = self.cycle
        body_pending = cycle is not None and _body_pending(cycle)
        super().on_response_complete()
        if body_pending:
            self._body_deadline.cancel()
            self._body_timeout_cycle = None
            _close_connection(self)
            return
        if self._upgraded or self._arena_rejected:
            return
        if not self._active_cycles() and self._awaiting_headers:
            self._header_deadline.arm(
                self._header_timeout_seconds, self._on_header_timeout
            )


HeaderTimeoutProtocol: type[Any]
if _HAS_HTTPTOOLS:
    HeaderTimeoutProtocol = HeaderTimeoutHttpToolsProtocol
else:  # pragma: no cover - uv.lock 的 uvicorn[standard] 总是带 httptools
    HeaderTimeoutProtocol = HeaderTimeoutH11Protocol


__all__ = [
    "BODY_TIMEOUT_CODE",
    "BODY_TIMEOUT_STATUS",
    "HEADERS_TOO_LARGE_CODE",
    "HEADERS_TOO_LARGE_STATUS",
    "HEADER_TIMEOUT_CODE",
    "HEADER_TIMEOUT_STATUS",
    "MAX_REQUEST_HEADER_BYTES",
    "HeaderTimeoutH11Protocol",
    "HeaderTimeoutHttpToolsProtocol",
    "HeaderTimeoutProtocol",
]
