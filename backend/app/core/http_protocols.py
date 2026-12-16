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
     （`Content-Length > 0`）且尚未收完，按与请求体中间件同口径的预算
     `max(MAX_REQUEST_BODY_SECONDS, 声明长度 / 最低速率)` 武装计时（chunked 已在
     头收齐时协议层 411，不需要 body 预算）；请求体收齐即取消。到点时：响应尚未
     开始 → 写 408 `request.body_timeout` 并关连接；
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
- 请求头总字节上限 `MAX_REQUEST_HEADER_BYTES`（16KiB，与 h11 默认一致）：
  httptools 默认无上限，h11 只在「事件不完整」时按内置 16KiB 拒；两套协议都由
  本层的原始字节扫描器统一封顶，超限直接写 431 `request.headers_too_large`
  并关连接（同一连接上还有别的在途响应时只关连接、不写裸 431，见下「431 与
  在途响应」）。
- **原始字节扫描器（item 161 R3，替代 item 158 的回调累计/切段）**：回调求和
  **不是**线上字节数——llhttp 会剥掉 header 值冒号后的前导 OWS、`on_url` 按片段
  回调、`on_header` 只在整行到达后才回调。现在两套协议共用
  `_RequestHeadScanner`：一次 read **整块**喂给解析器（解析器对任意切分无状态
  差异，整块喂不会逐 CRLF 放大 CPU），扫描器在喂之前按线上字节独立记账：
  - header 区域以「请求行首字节 → 结束空行」为界，**跨 read 的 CRLF 也能识别**
    （保留 3 字节重叠回扫），因此「上一请求尾 + 下一条 pipelined 请求」同 read
    不会把上一条的头/体算进下一条；前导 OWS、CRLF、空行全部计入 ≥16KiB 即 431；
  - 报文体按原始头里的 `Content-Length`（取最大）整段跳过，`\r\n\r\n` 出现在
    body 里不会被当作下一请求的 header 边界；请求行前的空行（RFC 9112 §2.2）
    逐对剥离并计入上限，另有条数上限（见 `MAX_LEADING_BLANK_LINES`）；
  - 解析器看到的仍是原始字节（扫描器只读），所以 `on_body` 等回调不变。
  回归（item 158 P2-1）：两条各 9KB Cookie 的合法请求一次 write、24 条
  pipelined 请求、上一条 body 尾 + 下一条头同 read 都不得误 431。

- **431 与在途响应（item 158 P2-2）**：拒绝超大请求头前若同一连接上还有**别的**在途
  请求/响应（pipelined 下一请求在上一响应未完成时被解析），绝不把裸 431 写进在途
  响应流（否则慢请求的 200 会被顶掉/截断）；与读头超时 `_fire_header_timeout` 同口径：
  置拒绝标记、只关连接。没有其它在途响应时才写 431 并关连接（h11 的「本请求自己的
  cycle」不算在途的别的请求）。
- **chunked 协议层早拒（item 161 R3）**：请求头收齐即发现 `Transfer-Encoding:
  chunked` 就回 411 `request.chunked_not_allowed` 并关连接，不再逐帧读/解析 chunk
  体（应用层 `RequestBodyLimitMiddleware` 本就一律 411）。这样逐帧喂解析器的 CPU
  放大（249KB 单 burst 40.8ms、2.3MB 1039ms）从根上消失；带 `Expect:
  100-continue` 时因为没进应用、没走 `receive()`，不会先发 100。
- **请求行前空行上限**：RFC 9112 §2.2 允许忽略请求行前的空行。扫描器逐对剥离
  并计入原始头字节上限，同时限制条数（`MAX_LEADING_BLANK_LINES = 8`）与字节
  （`MAX_LEADING_BLANK_BYTES = 1024`），超出即 431；不限制的话，数 MB 的 CRLF
  可以把连接拖到读头超时（实测 2MB 空行烧满一核 5s）。httptools（llhttp）容忍
  前导空行；h11 自身把前导空行当非法请求行回 400，本层不改变该行为（两端一致
  的是「超限快速 431」）。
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
from collections.abc import Callable, Sequence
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

#: chunked 请求体在协议层直接拒绝（与 `RequestBodyLimitMiddleware` 同一稳定错误码，
#: 应用层对所有路由本就 411；协议层早拒消除逐帧解析的 CPU 放大）。
CHUNKED_NOT_ALLOWED_CODE = "request.chunked_not_allowed"
CHUNKED_NOT_ALLOWED_STATUS = 411
CHUNKED_NOT_ALLOWED_MESSAGE = (
    "不接受 chunked 请求体：请带 Content-Length（411 Length Required）"
)

#: 请求头总字节上限（httptools 默认无上限；h11 自己按 16KiB 拒）。
MAX_REQUEST_HEADER_BYTES = 16 * 1024

#: 请求行之前允许的前导空行（RFC 9112 §2.2：SHOULD ignore at least one empty line）。
#: 8 行 / 1KiB 已远超正常客户端（浏览器与 SDK 都是 0 行），超出即 431。
MAX_LEADING_BLANK_LINES = 8
MAX_LEADING_BLANK_BYTES = 1024

_SCAN_OK = "ok"
_SCAN_TOO_LARGE = "too_large"
_SCAN_CHUNKED = "chunked"

_HEAD_TERMINATOR = b"\r\n\r\n"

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
_CHUNKED_NOT_ALLOWED_RESPONSE = _error_response(
    CHUNKED_NOT_ALLOWED_STATUS, CHUNKED_NOT_ALLOWED_CODE, CHUNKED_NOT_ALLOWED_MESSAGE
)


def _headers_have_chunked(
    headers: Sequence[tuple[bytes, bytes]] | None,
) -> bool:
    """任一 `Transfer-Encoding` 头（逗号拆分、大小写不敏感）含 `chunked`。

    合并**全部**同名头：`Transfer-Encoding: identity` + `Transfer-Encoding: chunked`
    这种重复头伪装也按 chunked 处理（解析器会按 chunked 读）。
    """
    for name, value in headers or ():
        if name.lower() != b"transfer-encoding":
            continue
        raw = value.decode("latin-1")
        if any(token.strip().lower() == "chunked" for token in raw.split(",")):
            return True
    return False


def _declared_content_length(
    headers: Sequence[tuple[bytes, bytes]] | None,
) -> int | None:
    """`Content-Length`（多个取最大；非法/负数忽略）。"""
    length: int | None = None
    for name, value in headers or ():
        if name.lower() != b"content-length":
            continue
        try:
            parsed = int(value.decode("latin-1").strip())
        except (ValueError, UnicodeDecodeError):
            continue
        if parsed >= 0:
            length = parsed if length is None else max(length, parsed)
    return length


def _header_wire_too_large(raw_head: bytes, wire_bytes: int) -> bool:
    """请求头是否超封顶：**线上原始字节**是唯一判据（item 161 R3）。

    独立成函数是为了变异测试：把它改回 item 158 的回调累计口径
    （`len(name)+len(value)+4`，假设 `": "` 且已剥 OWS）→ 冒号后无空格的合法
    头会每行多计 1B、14,922B 被误 431（Codex P2-2 复现）。
    """
    del raw_head  # 线上字节已由扫描器记账，raw_head 仅供变异口径使用
    return wire_bytes > MAX_REQUEST_HEADER_BYTES


def _terminator_search_start(scan_from: int, region_start: int) -> int:
    """`\\r\\n\\r\\n` 回扫起点：保留 3 字节重叠，跨 read 的空行也能识别。

    独立成函数是为了变异测试：去掉重叠（`max(scan_from, region_start)`）等价于
    旧切段口径漏看「上一条 read 末尾的 `\\r` + 下一条 read 的首字节 `\\n`」，
    P2-A 的 16,382/3/4B 合法头会被下一条 pipelined 请求的请求行顶成 431。
    """
    return max(scan_from - 3, region_start)


class _RequestHeadScanner:
    """协议无关的请求头原始字节扫描器（httptools 与 h11 共用）。

    `feed(data)` 在数据喂给解析器**之前**扫一遍，只做四件事：

    1. 头区域封顶：从「请求行首字节」到「header 结束空行」的线上字节数
       > `MAX_REQUEST_HEADER_BYTES` → `too_large`（含前导 OWS/CRLF/空行）。
       保留 3 字节重叠回扫，`\r\n\r\n` 跨 read 也能识别；
    2. 报文体跳过：按原始头里的 `Content-Length`（取最大）整段跳过，body 里的
       `\r\n\r\n` 不会被当成下一条请求的 header 边界；定长 body 的跳过与
       `Content-Length` 对齐（无长度 = 无 body）；
    3. chunked 早拒：`Transfer-Encoding: chunked` → `chunked`（协议层回 411，
       不再逐帧读 body）；
    4. 前导空行限制：请求行前的 CRLF 逐对剥离并计入上限，条数/字节超限
       → `too_large`（不限制时数 MB 空行能把连接拖到读头超时）。

    扫描器只读字节、不改写待喂数据；解析器看到的仍是原始流。解析器对畸形流
    （bare LF、非法 header 等）自己回 400，扫描器的宽松识别不会把这些放行。

    实现备注：`_buf` 是「已收到但尚未扫描完」的字节，`_process` 用**游标**推进
    （一条 read 里成千上万条 pipelined 请求也不会反复 memmove），一次 `feed`
    只在结尾压缩一次。`_region_start` 是当前请求行首字节在 `_buf` 中的下标，
    `None` 表示还没越过前导空行。
    """

    __slots__ = (
        "_blank_bytes",
        "_blank_lines",
        "_body_remaining",
        "_buf",
        "_in_body",
        "_region_start",
        "_scan_from",
        "_stopped",
    )

    def __init__(self) -> None:
        self._buf = bytearray()
        self.reset()

    def reset(self) -> None:
        self._buf.clear()
        self._region_start: int | None = None
        self._scan_from = 0
        self._blank_lines = 0
        self._blank_bytes = 0
        self._body_remaining = 0
        self._in_body = False
        self._stopped = False

    def feed(self, data: bytes) -> str:
        """扫描一条 read；返回 `ok` / `too_large` / `chunked`（升级后恒 `ok`）。"""
        if self._stopped:
            return _SCAN_OK
        self._buf += data
        outcome = self._process()
        if outcome != _SCAN_OK or self._stopped:
            self._buf.clear()
        return outcome

    def _process(self) -> str:
        buf = self._buf
        pos = 0
        while True:
            if self._in_body:
                if pos >= len(buf):
                    # 本 read 没有更多字节：等下一次 feed（余量保留在 `_body_remaining`）。
                    break
                step = min(self._body_remaining, len(buf) - pos)
                pos += step
                self._body_remaining -= step
                if self._body_remaining == 0:
                    self._in_body = False
                    self._region_start = None
                    self._scan_from = 0
                    self._blank_lines = 0
                    self._blank_bytes = 0
                continue
            outcome, pos = self._scan_head(pos)
            if outcome == _SCAN_TOO_LARGE or outcome == _SCAN_CHUNKED:
                return outcome
            if outcome == "upgrade":
                self._stopped = True
                return _SCAN_OK
            if outcome == "complete":
                continue
            # "incomplete"：本 read 到此为止，未扫描的字节留在 `_buf`。
            break
        shift = pos
        if shift:
            del buf[:shift]
            if self._region_start is not None:
                self._region_start -= shift
            self._scan_from = max(0, self._scan_from - shift)
        return _SCAN_OK

    def _scan_head(self, pos: int) -> tuple[str, int]:
        """从 `pos` 扫描一个 header 区域；返回 `(结果, 已消费到的下标)`。"""
        buf = self._buf
        total = len(buf)
        if self._region_start is None:
            while True:
                if pos + 1 < total and buf[pos] == 0x0D and buf[pos + 1] == 0x0A:
                    pos += 2
                    self._blank_lines += 1
                    self._blank_bytes += 2
                    if (
                        self._blank_lines > MAX_LEADING_BLANK_LINES
                        or self._blank_bytes > MAX_LEADING_BLANK_BYTES
                    ):
                        return _SCAN_TOO_LARGE, pos
                    continue
                if pos >= total:
                    return "incomplete", pos
                if buf[pos] == 0x0D:
                    # 孤立 CR：可能是跨 read 的 `\r\n` 前半，等下一条 read。
                    return "incomplete", pos
                self._region_start = pos
                self._scan_from = pos
                break
        start = _terminator_search_start(self._scan_from, pos)
        index = buf.find(_HEAD_TERMINATOR, start)
        if index < 0:
            self._scan_from = total
            if (
                self._blank_bytes + (total - pos)
                > MAX_REQUEST_HEADER_BYTES
            ):
                return _SCAN_TOO_LARGE, pos
            return "incomplete", pos
        raw_head = bytes(buf[pos:index])
        raw_size = self._blank_bytes + (index + 4 - pos)
        if _header_wire_too_large(raw_head, raw_size):
            return _SCAN_TOO_LARGE, pos
        chunked, length, upgrade = _inspect_raw_head(raw_head)
        new_pos = index + 4
        self._region_start = None
        self._scan_from = 0
        self._blank_lines = 0
        self._blank_bytes = 0
        if chunked:
            return _SCAN_CHUNKED, new_pos
        if upgrade:
            self._stopped = True
            return "upgrade", new_pos
        self._body_remaining = length
        self._in_body = length > 0
        return "complete", new_pos


def _inspect_raw_head(raw: bytes) -> tuple[bool, int, bool]:
    """从原始 header 段（不含结束空行）取 `(chunked, content_length, upgrade)`。

    只用于扫描器的分帧/早拒，不做完整校验：非法行/非法长度忽略，交给解析器 400。
    请求行（首行）不参与；`upgrade` 需要 `Upgrade` 与 `Connection: upgrade` 同时
    出现（与 uvicorn `_should_upgrade` 同口径），避免误把普通请求当升级而停止扫描。
    """
    chunked = False
    length = 0
    upgrade_token = False
    connection_upgrade = False
    lines = raw.split(b"\r\n")
    for line in lines[1:]:
        name, separator, value = line.partition(b":")
        if not separator:
            continue
        lowered = name.strip().lower()
        if lowered == b"transfer-encoding":
            if any(
                token.strip().lower() == b"chunked" for token in value.split(b",")
            ):
                chunked = True
        elif lowered == b"content-length":
            try:
                parsed = int(value.strip())
            except ValueError:
                continue
            length = max(length, parsed)
        elif lowered == b"connection":
            if any(
                token.strip().lower() == b"upgrade" for token in value.split(b",")
            ):
                connection_upgrade = True
        elif lowered == b"upgrade" and b"websocket" in value.strip().lower():
            upgrade_token = True
    return chunked, length, upgrade_token and connection_upgrade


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
    headers: Sequence[tuple[bytes, bytes]] | None,
) -> tuple[bool, int | None]:
    """请求是否声明了 body：`(has_body, content_length)`（chunked 时长度为 None）。"""
    if _headers_have_chunked(headers):
        return True, None
    length = _declared_content_length(headers)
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


def _reject_chunked(protocol: Any, *, own_cycle: Any = None) -> None:
    """`Transfer-Encoding: chunked` 的协议层早拒（411，item 161 R3）。

    与 431 同一「在途响应」口径：连接上还有别的在途请求/响应时只关连接，不把裸
    411 写进在途响应流。早拒发生在解析器看到请求之前，所以 uvicorn 不会建 cycle、
    也不会因为 `Expect: 100-continue` 先发 100。
    """
    if getattr(protocol, "_arena_rejected", False):
        return
    protocol._arena_rejected = True
    logger.warning(
        "request_body.rejected status=%s code=%s client=%s",
        CHUNKED_NOT_ALLOWED_STATUS,
        CHUNKED_NOT_ALLOWED_CODE,
        protocol.client,
    )
    if _foreign_in_flight_cycles(protocol, own_cycle):
        _close_connection(protocol)
        return
    _write_and_close(protocol, _CHUNKED_NOT_ALLOWED_RESPONSE)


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
            # item 161 R3：原始字节封顶 / chunked 早拒 / 报文体跳过统一交给
            # 协议无关的 `_RequestHeadScanner`（解析器收到的是整条 read，不再切段）。
            self._scanner = _RequestHeadScanner()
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
            self._scanner.reset()
            # 新连接：从建连起就限制「拿到完整请求头」的总时间（含半开/零字节连接）。
            self._header_deadline.arm(
                self._header_timeout_seconds, self._on_header_timeout
            )

        def connection_lost(self, exc: Exception | None) -> None:
            self._header_deadline.cancel()
            self._body_deadline.cancel()
            self._body_timeout_cycle = None
            self._scanner.reset()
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
            action = self._scanner.feed(data)
            if action == _SCAN_TOO_LARGE:
                _reject_large_headers(self)
                return
            if action == _SCAN_CHUNKED:
                _reject_chunked(self)
                return
            # 整条 read 一次喂解析器：解析器对任意切分无状态差异，逐 CRLF 切段只会
            # 放大 CPU（chunked/空行路径），精确边界由扫描器负责。
            super().data_received(data)

        def send_400_response(self, msg: str) -> None:
            if self._arena_rejected or self._upgraded:
                return
            super().send_400_response(msg)

        def on_message_begin(self) -> None:
            if self._arena_rejected or self._upgraded:
                return
            super().on_message_begin()
            self._awaiting_headers = True
            # 只有没有在途请求/响应时才武装读头计时器；pipelined 下一请求在
            # 上一响应未完成期间不武装（否则会在其响应流中间写 408）。
            if self._active_cycles():
                return
            self._header_deadline.arm(
                self._header_timeout_seconds, self._on_header_timeout
            )

        def on_headers_complete(self) -> None:
            if self._arena_rejected or self._upgraded:
                return
            self._awaiting_headers = False
            self._header_deadline.cancel()
            # 二道防线：扫描器没识别出的畸形头（如 bare LF）也在这里早拒 chunked，
            # 这时还没建 cycle，不会先发 100。
            if _headers_have_chunked(self.headers):
                _reject_chunked(self)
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
        # item 161 R3：与 httptools 共用同一个原始字节扫描器。h11 也拿到整条 read，
        # 不再依赖 h11 私有的 `_receive_buffer` 长度差（h11 版本升级也不会悄悄失真）。
        self._scanner = _RequestHeadScanner()
        self._arena_rejected = False
        self._upgraded = False

    def _active_cycles(self) -> list[Any]:
        cycle = self.cycle
        if cycle is None or cycle.response_complete:
            return []
        return [cycle]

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
        self._scanner.reset()
        self._header_deadline.arm(
            self._header_timeout_seconds, self._on_header_timeout
        )

    def connection_lost(self, exc: Exception | None) -> None:
        self._header_deadline.cancel()
        self._body_deadline.cancel()
        self._body_timeout_cycle = None
        self._scanner.reset()
        super().connection_lost(exc)

    def handle_websocket_upgrade(self, event: Any) -> None:
        self._upgraded = True
        self._arena_rejected = True
        self._header_deadline.cancel()
        self._body_deadline.cancel()
        self._body_timeout_cycle = None
        super().handle_websocket_upgrade(event)

    def data_received(self, data: bytes) -> None:
        if self._arena_rejected or self._upgraded:
            return
        if not data:
            return
        action = self._scanner.feed(data)
        if action == _SCAN_TOO_LARGE:
            _reject_large_headers(self)
            return
        if action == _SCAN_CHUNKED:
            _reject_chunked(self)
            return
        super().data_received(data)

    def handle_events(self) -> None:
        previous_scope = self.scope
        previous_cycle = self.cycle
        conn = self.conn
        original_next_event = conn.next_event
        had_instance_override = "next_event" in getattr(conn, "__dict__", {})
        protocol = self

        def next_event() -> Any:
            event = original_next_event()
            if (
                isinstance(event, h11.Request)
                and not protocol._arena_rejected
                and not protocol._upgraded
                and _headers_have_chunked(event.headers)
            ):
                # 二道防线（扫描器没识别出的畸形头才会走到这里）：建 cycle / 起
                # ASGI 任务之前回 411 并关连接，返回 PAUSED 让 uvicorn 停止解析。
                _reject_chunked(protocol)
                return h11.PAUSED
            return event

        conn.next_event = next_event  # type: ignore[method-assign]
        try:
            super().handle_events()
        finally:
            if had_instance_override:
                conn.next_event = original_next_event  # type: ignore[method-assign]
            else:
                try:
                    del conn.next_event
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
    "CHUNKED_NOT_ALLOWED_CODE",
    "CHUNKED_NOT_ALLOWED_STATUS",
    "HEADERS_TOO_LARGE_CODE",
    "HEADERS_TOO_LARGE_STATUS",
    "HEADER_TIMEOUT_CODE",
    "HEADER_TIMEOUT_STATUS",
    "MAX_LEADING_BLANK_BYTES",
    "MAX_LEADING_BLANK_LINES",
    "MAX_REQUEST_HEADER_BYTES",
    "HeaderTimeoutH11Protocol",
    "HeaderTimeoutHttpToolsProtocol",
    "HeaderTimeoutProtocol",
]
