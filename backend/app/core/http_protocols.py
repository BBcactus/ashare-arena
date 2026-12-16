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
- **有界块扫描器（item 161 R4，替代 item 161 R3 的逐行状态机）**：回调求和
  **不是**线上字节数——llhttp 会剥掉 header 值冒号后的前导 OWS、`on_url` 按片段
  回调、`on_header` 只在整行到达后才回调。现在两套协议共用
  `_RequestHeadScanner`：一次 read 内部按 64KB 块喂给扫描器（大 body 立即消费、
  不在缓冲里累积），扫描器在喂解析器**之前**按线上字节独立记账：
  - 分帧单位是「请求行首字节 → `\r\n\r\n`」整块，跨 read 由持久缓冲自然衔接，
    **没有逐行 CR 状态机**；因此不存在「前导孤立 CR 永久停摆 → 缓冲无界增长 /
    16KiB 封顶失效」的死锁。找不到结束空行且已用满预算 → 431；结束符搜索用
    「已搜到哪」的增量游标 + 3 字节前缀重叠，逐字节 feed 的搜索量仍是 O(n)
    （P2：修复前每次从 `pos` 重扫整个窗口，16,383B 约 O(n²)）；
  - 报文体按原始头里的 `Content-Length` 精确跳过，`\r\n\r\n` 出现在 body 里不会
    被当作下一请求的 header 边界。**`Content-Length` 歧义值一律 fail-closed**
    （P1）：逗号列表（`80, 80`）、非数字、正负号、前导零、多个头值不全等 → 400
    `request.invalid_header_syntax` 并关连接，绝不再退化成「无 body」——h11 会把
    值相同的逗号列表归一化成单值，扫描器若按无 body 分帧，伪造 body 里的头就能
    让扫描器跳过一个伪造长度，吞掉紧随其后的真实请求头（16KiB 封顶被绕过）；
    重复头值全等 → 用该值（与 h11 一致）。其中**逗号列表与前导零是主动收紧**：
    h11/llhttp 对部分写法（如 `0004`）实际会接受，但标准客户端（httpx/curl/浏览器）
    都不发这类值，本层统一 fail-closed（P3-1）。**chunked 优先于 CL 校验（P3-3）**：
    带 `Transfer-Encoding: chunked` 时不做 CL 分帧，歧义 CL 也回 411 而非 400
    （RFC 9112 §6.1「Transfer-Encoding 覆盖 Content-Length」）。请求行前的空行
    （RFC 9112 §2.2）逐对剥离并计入上限，另有条数/字节上限（见 `MAX_LEADING_BLANK_LINES`）；
  - **语法与解析器对齐（P2）**：裸 CR/LF（未组成 CRLF）与折行续行（obs-fold）
    直接 400 `request.invalid_header_syntax`。h11 接受裸 LF 作行终止符、把折行
    并入上一头值，若扫描器按 CRLF + 宽松解析分帧，两者会分道扬镳（折行
    `Content-Length` 可让扫描器跳体、h11 认为无 body，从而把 >16KiB 的后续请求
    藏起来）。严格拒绝后两套协议看到同一份分帧；HTTP/1.1 客户端（httpx/curl/
    浏览器）本就只发 CRLF，不受影响。
  - 解析器看到的仍是原始字节（扫描器只读），所以 `on_body` 等回调不变。
  - 未完成头段的语法增量校验走 C 层（`find`/`count`），不逐字节跑 Python 循环
    （P3-2：64KB 无换行 junk 单次 feed 从 7.2ms 降到 ~9µs，约 850×；端到端
    200 连接 × 20KB junk 的 CPU 约 3.5×）——拒绝路径的 CPU 放大不再随 junk
    长度线性增长。
  回归（item 158 P2-1）：两条各 9KB Cookie 的合法请求一次 write、24 条
  pipelined 请求、上一条 body 尾 + 下一条头同 read 都不得误 431。
  **已接受行为**：同一条 read 里「合法 A + 超限/chunked 或语法非法 B」整段拒绝
  （客户端拿不到 A 的 200，只拿 431/411/400 + 关连接）——扫描在喂解析器之前
  完成，宁可整段拒绝也不放行 B；要保住 A 的 200 需要「喂到 A 为止」，属另一个改动。

- **431 与在途响应（item 158 P2-2）**：拒绝超大请求头前若同一连接上还有**别的**在途
  请求/响应（pipelined 下一请求在上一响应未完成时被解析），绝不把裸 431 写进在途
  响应流（否则慢请求的 200 会被顶掉/截断）；与读头超时 `_fire_header_timeout` 同口径：
  置拒绝标记、只关连接。没有其它在途响应时才写 431 并关连接（h11 的「本请求自己的
  cycle」不算在途的别的请求）。400 `request.invalid_header_syntax` 与 411 同口径。
- **升级不靠 header 猜测（item 161 R4 / P1-2）**：旧实现「任一 `Connection` 含
  upgrade + `Upgrade` 含 `websocket` 子串」即停止扫描，于是
  `Connection: upgrade` + `Connection: keep-alive` + `Upgrade: websocket` 或
  `Upgrade: websocket, h2c` 这类 lookalike 让扫描器对整条连接永久停扫（后续
  17KB/1MB 头 200）。现在 `_inspect_raw_head` **严格镜像** uvicorn
  `_get_upgrade`：同名头后者覆盖前者、最后一条 `Connection` 的逗号 token 含
  `upgrade`、最后一条 `Upgrade` 转小写后精确等于 `websocket`，且
  `ws_protocol_class` 存在；只有满足这些条件才暂停扫描。协议层在解析器**真正升级**
  （`handle_websocket_upgrade` → `_upgraded=True`）后 `stop()`；若扫描器判为升级而
  解析器没升级（理论上不应发生）则 fail-closed 关连接，绝不让停扫状态成为绕过路径。
  **h11 的 pipelined 升级例外（P3-1）**：上一响应在途时 h11 把升级请求缓在 PAUSED，
  解析器还没轮到它——此时不立即断连，等响应完成后再复查（真升级则继续，否则才
  fail-closed），否则慢请求尚未写出的 200 会被提前断连吃掉。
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
  的是「超限快速 431」）。前导孤立 CR 不再死等：CR 后不是 LF 就 400。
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

#: 请求头语法与解析器不一致（裸 CR/LF、折行续行）时协议层直接拒绝（item 161 R4）。
#: 为什么不用 431：这两类字节**未必**超限，但会让扫描器的分帧与 h11/llhttp 的分帧
#: 分道扬镳（h11 接受裸 LF、把折行并入上一头值），从而把后续请求藏进「body」或
#: 让其不被计数。RFC 9112 只要求 CRLF；严格拒绝可让两套协议看到同一份分帧。
INVALID_HEADER_SYNTAX_CODE = "request.invalid_header_syntax"
INVALID_HEADER_SYNTAX_STATUS = 400
INVALID_HEADER_SYNTAX_MESSAGE = "请求头语法非法（裸 CR/LF 或折行续行）"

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
_SCAN_INVALID = "invalid"
_SCAN_UPGRADE = "upgrade"

#: 单个 `Content-Length` 允许的数字位数（与 h11 的 `CONTENT_LENGTH_MAX_DIGITS` 对齐）。
_CONTENT_LENGTH_MAX_DIGITS = 20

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
_INVALID_HEADER_SYNTAX_RESPONSE = _error_response(
    INVALID_HEADER_SYNTAX_STATUS,
    INVALID_HEADER_SYNTAX_CODE,
    INVALID_HEADER_SYNTAX_MESSAGE,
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

    这是**防御性复查**，正常路径恒 False：真正的边界在 `_process` 里——
    `buf.find(\\r\\n\\r\\n, pos, pos + budget)` 的窗口使任何在窗口内闭合的头
    `raw_size <= budget`，而找不到结束空行且 `total - pos >= budget` 已在
    `_validate_head_prefix` 之后直接返回 `too_large`。保留这一行是让「原始字节」
    口径在代码里可读、可单点变异（P3-4 复评结论：不是活路径，但不删以免丢掉
    口径锚点）；变异测试把它换成回调累计口径 → 冒号后无空格的 14.9KB 合法头被误
    431（Codex P2-2 回归）。
    """
    del raw_head  # 线上字节已由扫描器记账，raw_head 仅供变异口径使用
    return wire_bytes > MAX_REQUEST_HEADER_BYTES


def _head_block_budget(blank_bytes: int) -> int:
    """当前请求头可用的线上字节预算：请求行首字节 → 结束空行（含前导空行）。

    前导空行也计入 16KiB（与旧口径一致），所以预算要扣掉已消费的前导空行字节。
    独立成函数是为了变异测试：把预算改小 → 16,383B 的合法头被误 431。
    """
    return MAX_REQUEST_HEADER_BYTES - blank_bytes


#: `_buf` 的硬上限：正常路径下 `_process` 只会留下未收齐的请求头（≤ budget），
#: 这里再加一层兜底，任何路径都不得让缓冲无界增长。
_HARD_BUFFER_CAP = MAX_REQUEST_HEADER_BYTES + 4

#: 一次 `feed` 内部按块处理输入，避免一条超大 read 整体进 `_buf`（body 可被立即消费）。
_FEED_CHUNK_BYTES = 64 * 1024


def _head_has_invalid_syntax(raw_head: bytes) -> bool:
    """header 段是否含扫描器无法与解析器对齐的语法（item 161 R4）。

    - 裸 CR / 裸 LF（未组成 CRLF）：h11 接受裸 LF 作行终止符，llhttp 的处理不同；
      扫描器只认 CRLF，两者分帧会不一致（后续请求可被藏进「body」或漏计）。
    - 折行续行（obs-fold，行首 SP/HT）：h11 把续行并入上一头值，扫描器会把它当成
      一条独立 header 解析（例如伪造 `Content-Length` 跳体）。RFC 9112 已废弃该写法。
    两种都直接拒绝（400 `request.invalid_header_syntax`），让两套协议看到同一份分帧。
    """
    lines = raw_head.split(b"\r\n")
    # split 已经把合法的 CRLF 分隔符拿掉；剩下的 CR/LF 就是裸字节。
    if any(b"\r" in line or b"\n" in line for line in lines):
        return True
    for line in lines[1:]:
        if line[:1] in (b" ", b"\t"):
            return True
    return False


class _RequestHeadScanner:
    """协议无关的有界块扫描器（httptools 与 h11 共用，item 161 R4）。

    `feed(data)` 在数据喂给解析器**之前**扫一遍，只做五件事：

    1. 头区域封顶：从「请求行首字节」到 `\\r\\n\\r\\n`（含）的线上字节数
       > `MAX_REQUEST_HEADER_BYTES` → `too_large`；找不到结束空行且已用满预算
       也 `too_large`。**分帧单位是「块」而不是逐行**，所以不存在逐行 CR 状态机、
       跨 read 回扫或孤立 CR 死锁；未识别的字节同样计入块长度。
    2. 语法一致：裸 CR/LF 与折行续行 → `invalid`（400），见 `_head_has_invalid_syntax`。
    3. 报文体跳过：按原始头里的 `Content-Length` 精确跳过，body 里的
       `\\r\\n\\r\\n` 不会被当成下一请求的 header 边界。**歧义值 fail-closed**
       （逗号列表/非数字/正负号/前导零/多值不等 → `invalid` 400），绝不退化成
       「无 body」——那会让 body 被当成下一请求头、吞掉真实请求头（P1）。
    4. chunked 早拒：`Transfer-Encoding: chunked` → `chunked`（协议层 411）。
       **chunked 优先于 CL 校验**：带 chunked 时不做 CL 分帧，歧义 CL 也回 411
       （RFC 9112 §6.1「Transfer-Encoding 覆盖 Content-Length」；见 `_inspect_raw_head`）。
    5. 前导空行限制：请求行前的 CRLF 逐对剥离并计入上限，条数/字节超限 → `too_large`。

    **升级不在这里靠 header 猜测**：只有头段严格镜像 uvicorn 的升级判定
    （最后一条 `Connection` 的 token 含 `upgrade`、最后一条 `Upgrade` 精确等于
    `websocket`、且 `ws_protocol_class` 存在）时返回 `upgrade` 并停止扫描；协议层
    在解析器**真正升级**（`_upgraded` 置位）后继续停扫，否则关连接 fail-closed。
    lookalike 升级（`Upgrade: websocket, h2c`、重复 `Connection` 但最后一条不是
    upgrade）不满足镜像，继续按普通请求计后续头大小。

    内存：`_buf` 只保留「未收齐的当前请求头」（≤ 16KiB），body 字节按块消费、
    不在缓冲里累积；`_HARD_BUFFER_CAP` 是最后兜底。
    """

    __slots__ = (
        "_allow_upgrade",
        "_blank_bytes",
        "_blank_lines",
        "_body_remaining",
        "_buf",
        "_in_body",
        "_leading",
        "_search_bytes",
        "_search_from",
        "_stopped",
        "_validated_bytes",
    )

    def __init__(self) -> None:
        self._buf = bytearray()
        self._allow_upgrade = False
        self.reset()

    def reset(self) -> None:
        self._buf.clear()
        self._leading = True
        self._blank_lines = 0
        self._blank_bytes = 0
        self._body_remaining = 0
        self._in_body = False
        self._stopped = False
        self._validated_bytes = 0
        # 结束符搜索的增量游标：`_buf[.._search_from)` 已确认没有 `\r\n\r\n`。
        # 下次只从 `_search_from - 3` 起搜（-3 覆盖跨 read 的 3 字节前缀重叠），
        # 避免逐字节 feed 时从 `pos` 重扫整个窗口（item 161 R5 P2，O(n²)）。
        self._search_from = 0
        # 仅内部记账：结束符 `find` 覆盖的字节总数（测试断言搜索量是线性的）。
        self._search_bytes = 0

    def set_allow_upgrade(self, allow: bool) -> None:
        """`uvicorn` 是否配置了 WebSocket 协议（`ws_protocol_class is not None`）。"""
        self._allow_upgrade = allow

    def stop(self) -> None:
        """解析器已真正升级：到此为止，后续字节（WS 帧）不再参与 HTTP 计数。"""
        self._stopped = True
        self._buf.clear()
        self._validated_bytes = 0
        self._search_from = 0

    def feed(self, data: bytes) -> str:
        """扫描一条 read；返回 `ok` / `too_large` / `chunked` / `invalid` / `upgrade`。"""
        if self._stopped:
            return _SCAN_OK
        offset = 0
        total = len(data)
        while offset < total:
            chunk = data[offset : offset + _FEED_CHUNK_BYTES]
            offset += len(chunk)
            self._buf += chunk
            outcome = self._process()
            if outcome != _SCAN_OK:
                self._buf.clear()
                self._search_from = 0
                if outcome == _SCAN_UPGRADE:
                    self._stopped = True
                return outcome
            if len(self._buf) > _HARD_BUFFER_CAP:  # pragma: no cover - 防御兜底
                self._buf.clear()
                self._search_from = 0
                return _SCAN_TOO_LARGE
        return _SCAN_OK

    def _reset_head_state(self) -> None:
        self._leading = True
        self._blank_lines = 0
        self._blank_bytes = 0
        self._validated_bytes = 0

    def _validate_head_prefix(self, pos: int, end: int) -> bool:
        """增量校验 `[pos, end)` 内未完成的头段是否只有合法 CRLF（裸 CR/LF 判非法）。

        全 C 层扫描（P3-2），不再逐字节 Python 循环：修复前 64KB 无换行 junk 的单次
        feed 要跑 64K 次 Python 字节比较（7.2ms）。
        - 无 CR/LF 的 junk：两次 `find`（memchr）即可判定，不进入任何 Python 循环；
        - 有分隔符：`count(\\n) - count(\\r\\n)` 是裸 LF 数，`count(\\r) - count(\\r\\n)`
          是裸 CR 数（末尾孤立 CR 可能是跨 read 的 `\\r\\n` 前半，允许并保留为未校验，
          下一条 read 从它开始重新判），三遍 C 扫描替代按分隔符迭代。
        调用方把 `end` 按预算窗口截断——窗口外字节反正会立即 431，不必花 CPU 扫。
        """
        buf = self._buf
        start = pos + self._validated_bytes
        if start >= end:
            return True
        if buf.find(b"\n", start, end) < 0 and buf.find(b"\r", start, end) < 0:
            self._validated_bytes = end - pos
            return True
        crlf = buf.count(b"\r\n", start, end)
        if buf.count(b"\n", start, end) != crlf:
            return False  # 裸 LF（请求行首字节即 LF 也在内）
        trailing_cr = 1 if buf[end - 1] == 0x0D else 0
        if buf.count(b"\r", start, end) - crlf > trailing_cr:
            return False  # 裸 CR（不含末尾半截）
        self._validated_bytes = end - 1 - pos if trailing_cr else end - pos
        return True

    def _terminator_search_bounds(
        self, pos: int, budget: int, total: int
    ) -> tuple[int, int]:
        """本次 `\\r\\n\\r\\n` 搜索的 `[start, end)`：只搜上次之后的新字节。

        `_search_from` 是「已确认没有结束符」的游标（相对 `_buf` 起点）；结束符最长
        4 字节，可能跨两条 read/两次 feed 落在边界上，所以从 `_search_from - 3` 起搜
        （3 字节前缀重叠）。`pos` 变化（跳过前导空行、跳过 body、消费完一个头）时
        `_search_from` 会被重置到 `pos`，`max` 兜住陈旧游标。独立成方法是为了变异
        测试：去掉增量（每次从 `pos` 重搜）→ 逐字节 feed 的搜索量退化为 O(n²)。
        """
        end = min(total, pos + budget)
        start = max(self._search_from - 3, pos)
        start = min(start, end)
        return start, end

    def _process(self) -> str:
        buf = self._buf
        pos = 0
        total = len(buf)
        while True:
            if self._in_body:
                step = min(self._body_remaining, total - pos)
                pos += step
                self._body_remaining -= step
                if self._body_remaining == 0:
                    self._in_body = False
                    self._reset_head_state()
                    # 下一条请求从 pos 起：结束符游标必须回到新头起点
                    # （body 之后也可能同 read 紧跟请求头）。
                    self._search_from = pos
                if pos >= total:
                    break
                continue
            if self._leading:
                while pos < total:
                    byte = buf[pos]
                    if byte == 0x0D:
                        if pos + 1 >= total:
                            break  # 孤立 CR：可能跨 read，等下一条 read 再判
                        if buf[pos + 1] != 0x0A:
                            return _SCAN_INVALID
                        pos += 2
                        self._blank_lines += 1
                        self._blank_bytes += 2
                        if (
                            self._blank_lines > MAX_LEADING_BLANK_LINES
                            or self._blank_bytes > MAX_LEADING_BLANK_BYTES
                        ):
                            return _SCAN_TOO_LARGE
                        continue
                    if byte == 0x0A:
                        return _SCAN_INVALID  # 裸 LF
                    self._leading = False
                    self._validated_bytes = 0
                    self._search_from = pos
                    break
                if self._leading:
                    break
                continue
            budget = _head_block_budget(self._blank_bytes)
            if budget <= 0:
                return _SCAN_TOO_LARGE
            # 只允许完整结束空行落在预算内（结束空行在 [pos, pos+budget) 内闭合）。
            search_start, search_end = self._terminator_search_bounds(
                pos, budget, total
            )
            index = buf.find(_HEAD_TERMINATOR, search_start, search_end)
            self._search_bytes += search_end - search_start
            if index < 0:
                self._search_from = search_end
                # 语法优先于超限（400 先于 431），但只校验预算窗口内的字节：
                # 窗口外无论如何都立即 too_large，逐字节扫描它们只是 CPU 放大。
                if not self._validate_head_prefix(pos, search_end):
                    return _SCAN_INVALID
                if total - pos >= budget:
                    return _SCAN_TOO_LARGE
                break
            raw_head = bytes(buf[pos:index])
            raw_size = self._blank_bytes + (index + 4 - pos)
            pos = index + 4
            self._reset_head_state()
            # 已消费的这个头之后可能还有结束符：`find` 只返回第一个，游标必须
            # 回到新头起点重搜，不能停在 window 末尾。
            self._search_from = pos
            if _head_has_invalid_syntax(raw_head):
                return _SCAN_INVALID
            if _header_wire_too_large(raw_head, raw_size):
                return _SCAN_TOO_LARGE
            inspected = _inspect_raw_head(raw_head)
            if inspected is None:
                # Content-Length 歧义（逗号列表/非数字/多值不等）：fail-closed 400，
                # 绝不让扫描器按「无 body」继续分帧（item 161 R5 P1）。
                return _SCAN_INVALID
            chunked, length, upgrade = inspected
            if chunked:
                return _SCAN_CHUNKED
            if upgrade and self._allow_upgrade:
                return _SCAN_UPGRADE
            if length > 0:
                self._in_body = True
                self._body_remaining = length
            # 无 body：下一条请求从紧随处开始（继续循环）。
        if pos:
            del buf[:pos]
            self._search_from = max(0, self._search_from - pos)
        return _SCAN_OK


def _parse_content_length(value: bytes) -> int | None:
    """单个 `Content-Length` 值 → 十进制数；无法**无歧义**解析时返回 `None`。

    RFC 9110 `Content-Length = 1*DIGIT`：只接受 ASCII 数字（两端 OWS 除外）。逗号列表
    （`80, 80`）、正负号、内部空白、非数字一律 `None`——这些值在 h11（0.16.0 会把
    「值相同的逗号列表」归一化成单值）与 llhttp 之间的处理不一致，扫描器若「解析失败
    就当没这个头」会把 body 长度退化成 0，分帧与 h11 分道扬镳（item 161 R5 P1）。
    前导零（`080`）同样拒绝：各解析器接受度不一，本层统一 fail-closed。
    """
    stripped = value.strip(b" \t")
    if not stripped:
        return None
    if not stripped.isdigit():  # bytes.isdigit 只认 ASCII 0-9，逗号/符号/空白都不算
        return None
    if len(stripped) > _CONTENT_LENGTH_MAX_DIGITS:
        return None  # 与 h11 的 `CONTENT_LENGTH_MAX_DIGITS` 一致；也避开 int 数字化上限
    if len(stripped) > 1 and stripped[0] == 0x30:
        return None  # 前导零
    return int(stripped)


def _content_length_from_values(values: Sequence[bytes]) -> int | None:
    """合并全部 `Content-Length` 头值 → body 长度；歧义时返回 `None`（fail-closed）。

    - 任一值无法解析 → `None`（绝不再「解析失败就当没有 body」）；
    - 多个头值不全等 → `None`（h11 0.16.0 对归一化后相等的重复头放行、不等的拒绝；
      本层与之一致）；
    - 没有该头 → 0；只有一条或重复但相等 → 该值。
    """
    lengths: set[int] = set()
    for value in values:
        parsed = _parse_content_length(value)
        if parsed is None:
            return None
        lengths.add(parsed)
    if len(lengths) > 1:
        return None
    return lengths.pop() if lengths else 0


def _inspect_raw_head(raw: bytes) -> tuple[bool, int, bool] | None:
    """从原始 header 段（不含结束空行）取 `(chunked, content_length, upgrade)`。

    只用于扫描器的分帧/早拒，不做完整校验；但 **`Content-Length` 的歧义值一律
    fail-closed**：返回 `None` 让调用方按 `invalid`（400 + 关连接）处理，绝不退化成
    「无 body」——那会让扫描器把 body 当下一请求、吞掉真实请求头（item 161 R5 P1）。
    请求行（首行）不参与。`upgrade` **严格镜像** uvicorn `_get_upgrade`：
    同名头后者覆盖前者（最后一条 `Connection` 的逗号 token 含 `upgrade`，最后一条
    `Upgrade` 的值转小写后精确等于 `websocket`）。旧实现用「任一 Connection 含
    upgrade + Upgrade 含 websocket 子串」，`Upgrade: websocket, h2c` 这类 lookalike
    会骗扫描器永久停扫（P1-2）。

    **chunked 优先于 CL 校验（P3-3 口径）**：`Transfer-Encoding: chunked` 存在时，
    即便 `Content-Length` 是歧义值也返回 `chunked=True`（不回 `None`）。理由：RFC 9112
    §6.1「Transfer-Encoding 覆盖 Content-Length」——带 chunked 的报文按 chunked 分帧，
    CL 被忽略；本项目对 chunked 统一 411（`_SCAN_CHUNKED`，不做 body 分帧），CL 歧义
    与否都不影响分帧。因此「歧义 CL + chunked」回 411 `request.chunked_not_allowed`，
    而不是 400 `request.invalid_header_syntax`（两者都拒绝、都关连接，411 是 chunked
    的统一口径）。

    头名用 `name.strip()` 识别：这比解析器**宽松**（`Content-Length : 80` 这类冒号前
    OWS 的非法行解析器会拒，扫描器仍认得），但能通过解析器的头名不含首尾空白
    （RFC 7230 `field-name = token`），此时 strip 是恒等变换，两者识别一致——所以
    扫描器不会因此**比解析器更严格**误拒合法请求，安全由解析器兜底（P3-2）。
    """
    chunked = False
    connection_upgrade = False
    upgrade_value: bytes | None = None
    content_lengths: list[bytes] = []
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
            content_lengths.append(value)
        elif lowered == b"connection":
            tokens = [token.strip().lower() for token in value.split(b",")]
            connection_upgrade = b"upgrade" in tokens
        elif lowered == b"upgrade":
            upgrade_value = value.strip().lower()
    length = _content_length_from_values(content_lengths)
    # chunked 优先：带 chunked 时不因 CL 歧义回 None（见 docstring）。chunked 时
    # length 不参与分帧（调用方直接 `_SCAN_CHUNKED`），保留真实值只为可读性。
    if length is None and not chunked:
        return None
    return chunked, (length or 0), connection_upgrade and upgrade_value == b"websocket"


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


def _reject_invalid_headers(protocol: Any, *, own_cycle: Any = None) -> None:
    """请求头语法与解析器不一致（裸 CR/LF、折行续行）的协议层拒绝（400）。

    与 431/411 同一「在途响应」口径：连接上还有别的在途请求/响应时只关连接，
    绝不把裸 400 写进在途响应流。早于解析器发生，所以 handler 一次都不执行。
    """
    if getattr(protocol, "_arena_rejected", False):
        return
    protocol._arena_rejected = True
    logger.warning(
        "request_header.rejected status=%s code=%s client=%s",
        INVALID_HEADER_SYNTAX_STATUS,
        INVALID_HEADER_SYNTAX_CODE,
        protocol.client,
    )
    if _foreign_in_flight_cycles(protocol, own_cycle):
        _close_connection(protocol)
        return
    _write_and_close(protocol, _INVALID_HEADER_SYNTAX_RESPONSE)


def _close_if_upgrade_not_realized(protocol: Any, action: str) -> None:
    """扫描器按严格镜像判为升级、解析器却没有升级时 fail-closed。

    理论上不应发生（镜像与 uvicorn `_should_upgrade` 同口径）；一旦发生，扫描器已
    `stop()`、后续请求不会再被计数——这里直接关连接，绝不让停扫状态成为绕过路径。

    唯一例外是 h11 的 pipelined 升级（P3-1）：上一响应未完成时 h11 把升级请求缓在
    PAUSED，解析器**还没轮到它**，`_upgraded` 自然尚未置位。此时立即关连接会把上一
    个慢请求尚未写出的 200 一起吃掉（base `e2cddcec` 与原生 uvicorn h11 都是先 200
    再 101）。所以有在途 cycle 时只登记 `_upgrade_pending`，等响应完成、解析器处理完
    缓冲后再由 `HeaderTimeoutH11Protocol.on_response_complete` 复查。httptools 解析器
    不等在途响应（同一 read 内就把升级请求解析完并置 `_upgraded`），没有这个例外。
    独立成函数是为了变异测试：改成 no-op 等价于旧「凭 header 猜测停扫」的实现。
    """
    if action != _SCAN_UPGRADE:
        return
    if getattr(protocol, "_upgraded", False):
        return
    if getattr(protocol, "_defer_upgrade_failure", False) and protocol._active_cycles():
        protocol._upgrade_pending = True
        return
    _close_connection(protocol)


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
            # item 161 R3/R4：有界块扫描器负责原始字节封顶 / chunked 早拒 / 报文体跳过 /
            # 语法一致；升级只在头段严格镜像 uvicorn 判定时暂停（见 `_inspect_raw_head`）。
            self._scanner = _RequestHeadScanner()
            self._scanner.set_allow_upgrade(self.ws_protocol_class is not None)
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
            self._scanner.stop()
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
            if action == _SCAN_INVALID:
                _reject_invalid_headers(self)
                return
            # 整条 read 一次喂解析器：解析器对任意切分无状态差异，逐 CRLF 切段只会
            # 放大 CPU（chunked/空行路径），精确边界由扫描器负责。
            super().data_received(data)
            _close_if_upgrade_not_realized(self, action)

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

    #: h11 在上一响应未完成时把 pipelined 升级请求缓在 PAUSED，解析器还没轮到它；
    #: 扫到升级却未升级时不能立即 fail-closed，等响应完成后再判（见
    #: `_close_if_upgrade_not_realized` 与 `on_response_complete`，P3-1）。
    _defer_upgrade_failure = True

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
        # item 161 R3/R4：与 httptools 共用同一个有界块扫描器。h11 也拿到整条 read，
        # 不再依赖 h11 私有的 `_receive_buffer` 长度差（h11 版本升级也不会悄悄失真）。
        self._scanner = _RequestHeadScanner()
        self._scanner.set_allow_upgrade(self.ws_protocol_class is not None)
        self._arena_rejected = False
        self._upgraded = False
        self._upgrade_pending = False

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
        self._upgrade_pending = False
        self._header_deadline.arm(
            self._header_timeout_seconds, self._on_header_timeout
        )

    def connection_lost(self, exc: Exception | None) -> None:
        self._header_deadline.cancel()
        self._body_deadline.cancel()
        self._body_timeout_cycle = None
        self._scanner.reset()
        self._upgrade_pending = False
        super().connection_lost(exc)

    def handle_websocket_upgrade(self, event: Any) -> None:
        self._upgraded = True
        self._arena_rejected = True
        self._upgrade_pending = False
        self._scanner.stop()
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
        if action == _SCAN_INVALID:
            _reject_invalid_headers(self)
            return
        super().data_received(data)
        _close_if_upgrade_not_realized(self, action)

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
        if self._upgrade_pending:
            # 升级请求此前被 PAUSED 缓冲（扫描器已判升级、解析器还没轮到）。上面的
            # super().on_response_complete() 已在两条消息都完成时 start_next_cycle()
            # 并重新 handle_events()：解析器若真升级，`_upgraded` 此时已置位；否则
            # 现在才 fail-closed（P3-1：不在同 read 立即断连，避免吃掉上一条的 200）。
            self._upgrade_pending = False
            _close_if_upgrade_not_realized(self, _SCAN_UPGRADE)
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
    "INVALID_HEADER_SYNTAX_CODE",
    "INVALID_HEADER_SYNTAX_STATUS",
    "MAX_LEADING_BLANK_BYTES",
    "MAX_LEADING_BLANK_LINES",
    "MAX_REQUEST_HEADER_BYTES",
    "HeaderTimeoutH11Protocol",
    "HeaderTimeoutHttpToolsProtocol",
    "HeaderTimeoutProtocol",
]
