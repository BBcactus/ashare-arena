"""匿名可触发的 multipart 解析放大：请求体上限、鉴权先于解析、重复 file part。

背景（安全整改）：
- FastAPI 在解析鉴权依赖**之前**就解析 multipart body：正常请求顺序是「先 parse 后 dep」，
  畸形 multipart 直接 400 且鉴权依赖没执行——匿名即可让服务器为每个请求解析并落临时盘。
- 重复 `file` part 会被完整 spool，而 FastAPI 只绑定最后一个；12MB 前导 part 会被完整解析。
- 应用层没有请求体总量上限；绕过 nginx 直连 8700 时完全无上限。

这里用裸 ASGI 调用（不走 httpx），因为要统计「内层 app 实际拉取了多少字节 / 几次
`receive`」——这正是「不解析 body」「不 spool 第二个 part」的证据。

三条红线：
a. 超过全局体上限：不读 body 直接 413（含 chunked 无 Content-Length 的按实收字节计数）。
b. 匿名 multipart：401，且 multipart 解析器一次都没被调用。
c. 同一请求多个 file part：明确错误码，第二个 part 的正文不被消费，附件目录零残留。
"""
from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Iterable
from types import SimpleNamespace

from starlette.formparsers import MultiPartParser

from app.agent.api import routes as agent_routes
from app.agent.application.attachments import AttachmentStore
from app.identity.api.deps import require_agent
from tests.identity_fixtures import agent_uuid

#: 与 `Settings.max_request_body_bytes` 默认值一致：10MiB 附件 + multipart 余量。
LIMIT = 12 * 1024 * 1024
MIB = 1024 * 1024


async def _call_asgi(
    app,
    *,
    method: str,
    path: str,
    headers: dict[str, str] | None = None,
    chunks: Iterable[bytes] = (),
) -> tuple[int, bytes, list[int]]:
    """直接按 ASGI 协议打 app；返回 (status, body, 每次 receive 的实际字节数)。"""
    pending = list(chunks)
    consumed: list[int] = []

    async def receive() -> dict:
        if pending:
            chunk = pending.pop(0)
            consumed.append(len(chunk))
            return {"type": "http.request", "body": chunk, "more_body": bool(pending)}
        return {"type": "http.request", "body": b"", "more_body": False}

    status, body = await _collect(app, _scope(method, path, headers), receive)
    return status, body, consumed


def _scope(method: str, path: str, headers: dict[str, str] | None = None) -> dict:
    return {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": [
            (key.lower().encode(), value.encode()) for key, value in (headers or {}).items()
        ],
        "client": ("127.0.0.1", 50000),
        "server": ("test", 80),
        "state": {},
    }


async def _collect(
    app, scope: dict, receive: Callable[[], object]
) -> tuple[int, bytes]:
    sent: list[dict] = []

    async def send(message: dict) -> None:
        sent.append(message)

    await app(scope, receive, send)
    start = next(m for m in sent if m["type"] == "http.response.start")
    body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return int(start["status"]), body


def _app():
    from app.main import app

    return app


def _code(body: bytes) -> str | None:
    try:
        return json.loads(body)["data"]["code"]
    except (ValueError, KeyError, TypeError):
        return None


def _count_parser_calls(monkeypatch) -> list[int]:
    calls: list[int] = []
    original = MultiPartParser.parse

    async def counting(self):
        calls.append(1)
        return await original(self)

    monkeypatch.setattr(MultiPartParser, "parse", counting)
    return calls


async def test_oversize_content_length_is_413_without_reading_body() -> None:
    """Content-Length 已超上限：中间件直接 413，内层 app 一个字节都不拉。"""
    status, body, consumed = await _call_asgi(
        _app(),
        method="POST",
        path="/api/v1/rooms/1/messages",
        headers={
            "host": "test",
            "content-type": "application/json",
            "content-length": str(LIMIT + 1),
        },
        chunks=[b'{"content": "x"}'],
    )

    assert status == 413
    assert consumed == []  # 没读 body → 不存在解析/spool
    assert _code(body) == "request.body_too_large"


async def test_chunked_request_rejected_without_reading_body() -> None:
    """chunked 传输直接 411：不读 body 的路由（GET /）也不能被 1 字节帧打满单核。

    评审 P1：帧/墙钟闸门原先只在读 body 时生效，`GET /` 这类路由完全不计数，
    8s 可烧 7.8 CPU 秒。修复后中间件凭 `Transfer-Encoding: chunked` 头直接拒绝，
    连路由都不进、一个帧都不读。
    """
    chunks = [b"x"] * 50  # 代表客户端持续发 1 字节帧；实际一个都不该被消费
    status, body, consumed = await _call_asgi(
        _app(),
        method="GET",
        path="/",
        headers={"host": "test", "transfer-encoding": "chunked"},
        chunks=chunks,
    )

    assert status == 411
    assert _code(body) == "request.chunked_not_allowed"
    assert consumed == []  # 没读 body → CPU 成本有界


async def test_streaming_body_over_byte_limit_stops_reads() -> None:
    """无长度帧（close-delimited）时仍按实收字节封顶：越限后不再拉。"""
    from app.core.request_body_limit import RequestBodyLimitMiddleware

    consumed: list[int] = []
    pending = [b"x" * MIB for _ in range(20)]  # 20MiB > 12MiB

    async def receive() -> dict:
        if pending:
            chunk = pending.pop(0)
            consumed.append(len(chunk))
            return {"type": "http.request", "body": chunk, "more_body": bool(pending)}
        return {"type": "http.request", "body": b"", "more_body": False}

    async def reader_app(scope, receive, send) -> None:
        while True:
            message = await receive()
            if message["type"] != "http.request" or not message.get("more_body", False):
                break
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    wrapped = RequestBodyLimitMiddleware(reader_app, max_body_bytes=LIMIT)
    status, body = await _collect(
        wrapped, _scope("POST", "/api/v1/rooms/1/messages", {"host": "test"}), receive
    )

    assert status == 413
    assert _code(body) == "request.body_too_large"
    assert sum(consumed) <= LIMIT + MIB  # 越过上限的那一块之后不再继续拉
    assert len(consumed) < 20


async def test_anonymous_multipart_gets_401_before_any_parse(monkeypatch) -> None:
    """匿名上传：先鉴权（401），multipart 解析器一次都没跑。"""
    parser_calls = _count_parser_calls(monkeypatch)

    status, body, consumed = await _call_asgi(
        _app(),
        method="POST",
        path="/api/v1/rooms/1/attachments",
        headers={"host": "test", "content-type": "multipart/form-data"},
        chunks=[b"--x\r\n"],
    )

    assert status == 401
    assert _code(body) == "auth.missing_token"
    assert parser_calls == []
    assert consumed == []


async def test_duplicate_file_parts_rejected_before_spooling_second(
    monkeypatch, tmp_path
) -> None:
    """同一请求两个 file part：明确 400，第二个 part 的正文不被拉取、零落盘残留。"""
    app = _app()
    monkeypatch.setitem(
        app.dependency_overrides,
        require_agent,
        lambda: SimpleNamespace(agent=SimpleNamespace(id=agent_uuid(7))),
    )
    monkeypatch.setattr(
        agent_routes, "AttachmentStore", lambda: AttachmentStore(root=tmp_path)
    )

    boundary = "TESTBOUNDARY"
    first_head = (
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="file"; filename="a.png"\r\n'
        "Content-Type: image/png\r\n\r\n"
    ).encode()
    second_head = (
        f"\r\n--{boundary}\r\n"
        'Content-Disposition: form-data; name="file"; filename="b.png"\r\n'
        "Content-Type: image/png\r\n\r\n"
    ).encode()
    second_body = b"\x89PNG" + b"y" * (3 * MIB)
    chunks = (
        [first_head + b"small-first", second_head]
        + [second_body[i : i + 65536] for i in range(0, len(second_body), 65536)]
        + [f"\r\n--{boundary}--\r\n".encode()]
    )
    total = sum(len(chunk) for chunk in chunks)

    status, body, consumed = await _call_asgi(
        app,
        method="POST",
        path="/api/v1/chat/attachments",
        headers={
            "host": "test",
            "content-type": f"multipart/form-data; boundary={boundary}",
        },
        chunks=chunks,
    )

    assert status == 400
    assert _code(body) == "attachment.multiple_files"
    assert sum(consumed) < total  # 第二个 part 的大正文没被完整消费
    assert list(tmp_path.rglob("*")) == []  # 没落盘


async def test_single_file_part_still_uploads(monkeypatch, tmp_path) -> None:
    """合法单文件上传不受影响（防止安全整改把正常路径一起关掉）。"""
    app = _app()
    monkeypatch.setitem(
        app.dependency_overrides,
        require_agent,
        lambda: SimpleNamespace(agent=SimpleNamespace(id=agent_uuid(7))),
    )
    monkeypatch.setattr(
        agent_routes, "AttachmentStore", lambda: AttachmentStore(root=tmp_path)
    )

    boundary = "TESTBOUNDARY2"
    chunks = [
        (
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="file"; filename="ok.png"\r\n'
            "Content-Type: image/png\r\n\r\n"
        ).encode()
        + b"\x89PNG-ok",
        f"\r\n--{boundary}--\r\n".encode(),
    ]

    status, body, _ = await _call_asgi(
        app,
        method="POST",
        path="/api/v1/chat/attachments",
        headers={
            "host": "test",
            "content-type": f"multipart/form-data; boundary={boundary}",
        },
        chunks=chunks,
    )

    assert status == 200
    item = json.loads(body)["data"]["fact"]
    assert item["name"] == "ok.png"
    assert item["size_bytes"] == 7
    assert AttachmentStore(root=tmp_path).exists(item["storage_key"])

#: 帧上限默认由字节上限推导：max(4096, 12MiB // 1024) = 12288。
FRAME_LIMIT = max(4096, LIMIT // 1024)


async def test_one_byte_frames_are_capped_by_derived_limit() -> None:
    """1 字节帧不能靠帧数把单核打满；上限按字节上限推导（12288 帧）。"""
    chunks = [b"x"] * (FRAME_LIMIT + 50)  # 总字节仍然很小
    status, body, consumed = await _call_asgi(
        _app(),
        method="POST",
        path="/api/v1/rooms/1/messages",
        headers={
            "host": "test",
            "content-type": "application/json",
            # 帧数闸门而不是字节闸门：声明长度很小，实际每帧 1 字节
            "content-length": str(len(chunks)),
        },
        chunks=chunks,
    )

    assert status == 413
    assert _code(body) == "request.body_too_many_frames"
    assert len(consumed) == FRAME_LIMIT + 1  # 到派生上限立即断
    assert sum(consumed) <= FRAME_LIMIT + 1  # 咬的是帧数闸门


async def test_8kib_chunks_10mib_not_frame_rejected() -> None:
    """正常慢网/8KiB 分块的 10MiB 上传不能被帧上限误杀（评审 P2-1）。"""
    chunk_size = 8 * 1024
    chunks = [b"x" * chunk_size] * (10 * MIB // chunk_size)  # 1280 帧
    status, body, consumed = await _call_asgi(
        _app(),
        method="POST",
        path="/api/v1/rooms/1/messages",
        headers={
            "host": "test",
            "content-type": "application/json",
            "content-length": str(10 * MIB),
        },
        chunks=chunks,
    )

    assert len(consumed) == len(chunks)  # 没在中途被帧闸门打断
    assert status in (400, 401, 422)  # 读完 body 后按业务/鉴权拒绝
    assert _code(body) != "request.body_too_many_frames"


async def test_budget_scales_with_declared_length() -> None:
    """墙钟预算是「最低速率」：声明 10MiB 给 ~160s，慢网也不会被 30s 误杀。"""
    from app.core.request_body_limit import RequestBodyLimitMiddleware

    receives: list[int] = []

    async def reader_app(scope, receive, send) -> None:
        while True:
            message = await receive()
            if message["type"] != "http.request" or not message.get("more_body", False):
                break
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    async def slow_receive() -> dict:
        receives.append(1)
        if len(receives) == 1:
            await asyncio.sleep(0.2)  # 比 floor 0.05s 慢，但远低于 64KiB/s 的下限速率预算
            return {"type": "http.request", "body": b"x", "more_body": True}
        return {"type": "http.request", "body": b"", "more_body": False}

    wrapped = RequestBodyLimitMiddleware(
        reader_app,
        max_body_bytes=LIMIT,
        max_body_frames=FRAME_LIMIT,
        max_body_seconds=0.05,
        min_body_rate=64 * 1024,
    )
    status, _ = await asyncio.wait_for(
        _collect(
            wrapped,
            _scope(
                "POST",
                "/api/v1/rooms/1/messages",
                {"host": "test", "content-length": str(10 * MIB)},
            ),
            slow_receive,
        ),
        timeout=5,
    )

    assert status == 200  # 预算 = max(0.05, 10MiB / 64KiB) ≈ 160s
    assert len(receives) == 2


async def test_slow_drip_body_hits_wall_clock_budget() -> None:
    """读 body 的墙钟预算：1 字节后客户端挂住，预算到点 408 断流（不无限等）。"""
    from app.core.request_body_limit import RequestBodyLimitMiddleware

    receives: list[int] = []

    async def reader_app(scope, receive, send) -> None:
        while True:
            message = await receive()
            if message["type"] != "http.request" or not message.get("more_body", False):
                break
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    async def slow_receive() -> dict:
        receives.append(1)
        if len(receives) == 1:
            return {"type": "http.request", "body": b"x", "more_body": True}
        await asyncio.sleep(3600)  # 挂住：等不到下一帧
        return {"type": "http.request", "body": b"", "more_body": False}

    wrapped = RequestBodyLimitMiddleware(
        reader_app,
        max_body_bytes=LIMIT,
        max_body_frames=FRAME_LIMIT,
        max_body_seconds=0.05,
    )
    status, body = await asyncio.wait_for(
        _collect(
            wrapped,
            _scope("POST", "/api/v1/rooms/1/messages", {"host": "test"}),
            slow_receive,
        ),
        timeout=5,
    )

    assert status == 408
    assert _code(body) == "request.body_timeout"
    assert len(receives) <= 2  # 第一次拿到 1 字节，第二次等预算到点被取消
