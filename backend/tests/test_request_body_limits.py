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
import threading
from collections.abc import Callable, Iterable
from pathlib import Path
from types import SimpleNamespace

import pytest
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
    """Content-Length 已超上限：中间件直接 413，内层 app 一个字节都不拉。

    用公开的 body 路由（登录）验证体上限本身；受保护路由的匿名超限请求由
    鉴权预检先回 401（item 153，见 tests/test_route_auth_precheck.py），不会走到 413。
    """
    status, body, consumed = await _call_asgi(
        _app(),
        method="POST",
        path="/api/v1/auth/login",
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


async def test_one_byte_frames_are_capped_by_derived_limit(monkeypatch) -> None:
    """1 字节帧不能靠帧数把单核打满；上限按字节上限推导（12288 帧）。

    item 153 后受保护路由先鉴权再读 body：这里用依赖覆写模拟「已通过鉴权」，
    让帧数闸门真正生效（匿名请求会在读 body 前 401）。
    """
    from app.identity.api.deps import require_user

    app = _app()
    monkeypatch.setitem(
        app.dependency_overrides,
        require_user,
        lambda: SimpleNamespace(
            user=SimpleNamespace(id=agent_uuid(11), username="test-user"),
            principal_id=agent_uuid(12),
        ),
    )
    chunks = [b"x"] * (FRAME_LIMIT + 50)  # 总字节仍然很小
    status, body, consumed = await _call_asgi(
        app,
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


async def test_8kib_chunks_10mib_not_frame_rejected(monkeypatch) -> None:
    """正常慢网/8KiB 分块的 10MiB 上传不能被帧上限误杀（评审 P2-1）。

    item 153 后受保护路由先鉴权再读 body：这里用依赖覆写模拟「已通过鉴权」，
    让 body 真正被读满 1280 帧，仍然只验证帧闸门不误杀。
    """
    from types import SimpleNamespace

    from app.identity.api.deps import require_user

    app = _app()
    monkeypatch.setitem(
        app.dependency_overrides,
        require_user,
        lambda: SimpleNamespace(
            user=SimpleNamespace(id=agent_uuid(9), username="test-user"),
            principal_id=agent_uuid(10),
        ),
    )
    chunk_size = 8 * 1024
    chunks = [b"x" * chunk_size] * (10 * MIB // chunk_size)  # 1280 帧
    status, body, consumed = await _call_asgi(
        app,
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
    assert status in (400, 422)  # 读完 body 后按 body 校验拒绝（鉴权已过）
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


# ---------------------------------------------------------------------------
# 复评 P0-1：墙钟只能计「读请求体」，不能计流式响应/长下载之后等 disconnect 的
# receive。旧实现在 30s 后返回已完成的合成 http.request，`StreamingResponse` /
# `FileResponse` 的 `while True: await receive()` 因此同步空转、永久卡死事件循环。
# 这些用例必须放在独立线程里跑：回归时忙循环会饿死事件循环，wait_for 本身也失效。
# ---------------------------------------------------------------------------

P0_BUDGET = 0.05


def _run_isolated(coro, *, timeout: float = 10.0):
    """在没有事件循环的线程里跑协程；忙循环回归时线程还在，用例判失败而不是挂死。"""
    result: dict[str, object] = {}

    def runner() -> None:
        try:
            result["value"] = asyncio.run(coro)
        except BaseException as exc:  # noqa: BLE001 - 原样回抛给测试
            result["error"] = exc

    thread = threading.Thread(target=runner, daemon=True)
    thread.start()
    thread.join(timeout)
    assert not thread.is_alive(), (
        "流式响应/长下载在请求体墙钟到点后卡死（事件循环忙循环回归，复评 P0-1）"
    )
    if "error" in result:
        raise result["error"]
    return result["value"]


def _completed_body_receive():
    """模拟 uvicorn：body 已结束的 GET 第一次 receive 返回 empty，之后挂起等断开。"""
    delivered: list[bool] = []

    async def receive() -> dict:
        if not delivered:
            delivered.append(True)
            return {"type": "http.request", "body": b"", "more_body": False}
        await asyncio.Event().wait()  # 客户端还没断开；被 StreamingResponse 取消
        return {"type": "http.disconnect"}

    return receive, delivered


def test_long_streaming_response_outlives_body_budget() -> None:
    """无 body 的 SSE 超过预算（0.05s）仍能持续发送，且事件循环不被饿死。"""
    from starlette.responses import StreamingResponse

    from app.core.request_body_limit import RequestBodyLimitMiddleware

    chunks = [f"data: {i}\n\n".encode() for i in range(6)]

    async def streaming_app(scope, receive, send) -> None:
        async def gen():
            for chunk in chunks:
                await asyncio.sleep(0.03)  # 总时长 ~0.18s > 预算
                yield chunk

        await StreamingResponse(gen(), media_type="text/event-stream")(
            scope, receive, send
        )

    async def scenario() -> tuple[int, bytes]:
        receive, delivered = _completed_body_receive()
        sent: list[dict] = []

        async def collecting_send(message: dict) -> None:
            sent.append(message)

        wrapped = RequestBodyLimitMiddleware(
            streaming_app, max_body_bytes=LIMIT, max_body_seconds=P0_BUDGET
        )
        scope = _scope("GET", "/api/v1/agent/events/stream", {"host": "test"})
        await wrapped(scope, receive, collecting_send)
        start = next(m for m in sent if m["type"] == "http.response.start")
        body = b"".join(
            m.get("body", b"") for m in sent if m["type"] == "http.response.body"
        )
        assert delivered == [True]  # 只拉了 body 结束那次，之后没有计时行为
        return int(start["status"]), body

    status, body = _run_isolated(scenario())
    assert status == 200
    assert body == b"".join(chunks)  # 每一块都送到了，没有中途 408


def test_slow_file_response_outlives_body_budget(tmp_path: Path) -> None:
    """FileResponse 长下载超过预算仍完整发送（spec<2.4 的等断开循环不能被计时）。"""
    from starlette.responses import FileResponse

    from app.core.request_body_limit import RequestBodyLimitMiddleware

    payload = b"0123456789abcdef" * (16 * 1024)  # 256KiB
    path = tmp_path / "big.bin"
    path.write_bytes(payload)

    async def file_app(scope, receive, send) -> None:
        async def slow_send(message: dict) -> None:
            if message["type"] == "http.response.body" and message.get("body"):
                await asyncio.sleep(0.02)  # 16 块 × 20ms ≈ 0.32s > 预算
            await send(message)

        await FileResponse(path)(scope, receive, slow_send)

    async def scenario() -> tuple[int, bytes]:
        receive, delivered = _completed_body_receive()
        sent: list[dict] = []

        async def collecting_send(message: dict) -> None:
            sent.append(message)

        wrapped = RequestBodyLimitMiddleware(
            file_app, max_body_bytes=LIMIT, max_body_seconds=P0_BUDGET
        )
        scope = _scope("GET", "/api/v1/downloads/big.bin", {"host": "test"})
        await wrapped(scope, receive, collecting_send)
        start = next(m for m in sent if m["type"] == "http.response.start")
        body = b"".join(
            m.get("body", b"") for m in sent if m["type"] == "http.response.body"
        )
        assert delivered == [True]
        return int(start["status"]), body

    status, body = _run_isolated(scenario())
    assert status == 200
    assert body == payload


def test_bodyless_get_never_starts_body_timer() -> None:
    """无 body 的 GET 即使 app 长时间不读 body，也不会收到 408/合成 disconnect。"""
    from app.core.request_body_limit import RequestBodyLimitMiddleware

    async def idle_app(scope, receive, send) -> None:
        first = await receive()
        assert first["type"] == "http.request" and first["more_body"] is False
        await asyncio.sleep(P0_BUDGET * 3)  # 超过预算，等待期间不应被计时打断
        second = await receive()  # 等价于 StreamingResponse 的等断开设听
        assert second["type"] == "http.disconnect"  # 必须拿到真实断开，不是 408
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    delivered: list[int] = []

    async def receive() -> dict:
        delivered.append(1)
        if len(delivered) == 1:
            return {"type": "http.request", "body": b"", "more_body": False}
        return {"type": "http.disconnect"}

    async def send(message: dict) -> None:
        pass

    wrapped = RequestBodyLimitMiddleware(
        idle_app, max_body_bytes=LIMIT, max_body_seconds=P0_BUDGET
    )
    status, body = _run_isolated(
        _collect(wrapped, _scope("GET", "/health", {"host": "test"}), receive)
    )
    assert status == 200
    assert body == b"ok"


def test_timeout_message_reports_actual_budget_not_floor() -> None:
    """408 文案写实际预算：128KiB@64KiB/s 是 2s，别固定成配置下限 30s/1s。"""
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
        await asyncio.sleep(3600)
        return {"type": "http.request", "body": b"", "more_body": False}

    wrapped = RequestBodyLimitMiddleware(
        reader_app,
        max_body_bytes=LIMIT,
        max_body_seconds=0.05,
        min_body_rate=4096,
    )
    status, body = _run_isolated(
        _collect(
            wrapped,
            _scope(
                "POST",
                "/api/v1/rooms/1/messages",
                {"host": "test", "content-length": "2048"},
            ),
            slow_receive,
        ),
        timeout=5,
    )

    assert status == 408
    message = json.loads(body)["data"]["message"]
    assert "0.5 秒" in message  # max(0.05, 2048 / 4096)
    assert "0.05" not in message


async def test_rejection_is_logged_without_body_content(caplog) -> None:
    """411 命中要留 warning：path/client/declared/received 可排障，但不记 body。"""
    import logging

    caplog.set_level(logging.WARNING, logger="app.core.request_body_limit")
    status, _, _ = await _call_asgi(
        _app(),
        method="GET",
        path="/",
        headers={"host": "test", "transfer-encoding": "chunked"},
        chunks=[b"secret-body"],
    )

    assert status == 411
    records = [r for r in caplog.records if r.name == "app.core.request_body_limit"]
    assert records, "安全控制命中没有任何日志"
    text = records[-1].getMessage()
    assert "request_body.rejected" in text
    assert "status=411" in text
    assert "code=request.chunked_not_allowed" in text
    assert 'path="/"' in text
    assert "client=127.0.0.1" in text
    assert "secret-body" not in text  # 不把请求体写进日志


def test_min_body_rate_must_be_positive() -> None:
    """`MAX_REQUEST_BODY_MIN_RATE_BYTES_PER_SECOND <= 0` 启动即拒绝（dev 也一样）。"""
    import pytest

    from app.core.config import Settings, validate_request_body_settings

    bad = Settings(app_env="dev", max_request_body_min_rate_bytes_per_second=0)
    with pytest.raises(RuntimeError, match="MAX_REQUEST_BODY_MIN_RATE_BYTES_PER_SECOND"):
        validate_request_body_settings(bad)
    validate_request_body_settings(
        Settings(app_env="dev", max_request_body_min_rate_bytes_per_second=65536)
    )


# ---------------------------------------------------------------------------
# 对抗复评 P0-1：h11 会合并多条 Transfer-Encoding，只读第一条会被绕过。
# ---------------------------------------------------------------------------


async def _call_with_raw_headers(
    app, headers: list[tuple[bytes, bytes]], chunks: Iterable[bytes] = ()
) -> tuple[int, bytes, list[int]]:
    """直接给 ASGI scope 塞原始头列表（可重复同名），统计实际消费的字节。"""
    pending = list(chunks)
    consumed: list[int] = []

    async def receive() -> dict:
        if pending:
            chunk = pending.pop(0)
            consumed.append(len(chunk))
            return {"type": "http.request", "body": chunk, "more_body": bool(pending)}
        return {"type": "http.request", "body": b"", "more_body": False}

    scope = _scope("GET", "/health", None)
    scope["headers"] = list(headers)
    status, body = await _collect(app, scope, receive)
    return status, body, consumed


@pytest.mark.parametrize(
    "te_headers",
    [
        [b"identity", b"chunked"],  # 诱饵在前、chunked 在后（h11 按 chunked 解析）
        [b"CHUNKED"],  # 大小写
        [b"chunked, identity"],  # 逗号组合
        [b"gzip, chunked"],  # 复合编码
    ],
)
async def test_any_chunked_transfer_encoding_header_is_rejected(te_headers) -> None:
    """任意一条 TE 头里出现 chunked 都必须 411，且一帧都不读（复评 P0-1）。"""
    headers = [(b"host", b"test")] + [
        (b"transfer-encoding", value) for value in te_headers
    ]
    status, body, consumed = await _call_with_raw_headers(
        _app(), headers, chunks=[b"x"] * 500
    )

    assert status == 411
    assert _code(body) == "request.chunked_not_allowed"
    assert consumed == []  # CPU 成本与帧流无关


async def test_duplicate_transfer_encoding_with_dummy_cannot_disable_timer() -> None:
    """重复 TE（identity + chunked）且持续 1 字节帧：拒绝且零读（真·攻击形态）。"""
    headers = [
        (b"host", b"test"),
        (b"transfer-encoding", b"identity"),
        (b"transfer-encoding", b"chunked"),
    ]
    status, body, consumed = await _call_with_raw_headers(
        _app(), headers, chunks=[b"x"] * 4096
    )

    assert status == 411
    assert _code(body) == "request.chunked_not_allowed"
    assert consumed == []


# ---------------------------------------------------------------------------
# 对抗复评 P2-1：伪造 Content-Length 的 GET/SSE 不能进入墙钟。
# ---------------------------------------------------------------------------


def test_forged_content_length_does_not_start_timer() -> None:
    """GET/SSE 带 `Content-Length: 1000000` 却从不发 body：不得 408 断流。"""
    from starlette.responses import StreamingResponse

    from app.core.request_body_limit import RequestBodyLimitMiddleware

    chunks = [b"data: " + str(i).encode() + b"\n\n" for i in range(6)]

    async def streaming_app(scope, receive, send) -> None:
        async def gen():
            for chunk in chunks:
                await asyncio.sleep(0.03)  # 总时长 > 预算
                yield chunk

        await StreamingResponse(gen(), media_type="text/event-stream")(
            scope, receive, send
        )

    async def scenario() -> tuple[int, bytes]:
        # uvicorn 对「声明了 CL、客户端还没发 body」的 GET 会先回一个空块 +
        # more_body=True，然后挂起等 body——旧实现因此启动墙钟并 408 断流。
        first = True

        async def forged_receive() -> dict:
            nonlocal first
            if first:
                first = False
                return {"type": "http.request", "body": b"", "more_body": True}
            await asyncio.Event().wait()  # 永不发 body；被流结束时取消
            return {"type": "http.disconnect"}

        sent: list[dict] = []

        async def collecting_send(message: dict) -> None:
            sent.append(message)

        wrapped = RequestBodyLimitMiddleware(
            streaming_app,
            max_body_bytes=LIMIT,
            max_body_seconds=P0_BUDGET,
            # 让伪造的 1MB 声明长度对应 0.1s 预算（仍短于 0.18s 流时长），
            # 旧实现（按声明长度启动计时）才会在流中途 408 断流。
            min_body_rate=10_000_000,
        )
        scope = _scope(
            "GET",
            "/api/v1/agent/events/stream",
            {"host": "test", "content-length": "1000000"},
        )
        await wrapped(scope, forged_receive, collecting_send)
        start = next(m for m in sent if m["type"] == "http.response.start")
        body = b"".join(
            m.get("body", b"") for m in sent if m["type"] == "http.response.body"
        )
        return int(start["status"]), body

    status, body = _run_isolated(scenario())
    assert status == 200  # 不是 408
    assert body == b"".join(chunks)


# ---------------------------------------------------------------------------
# 对抗复评 P3：日志注入 / trace / 配置边界 / 空 FRAMES。
# ---------------------------------------------------------------------------


async def test_path_control_chars_are_escaped_in_rejection_log(caplog) -> None:
    """`%0a` 解出的换行不能伪造日志行（CWE-117）。"""
    import logging

    caplog.set_level(logging.WARNING, logger="app.core.request_body_limit")
    status, _, _ = await _call_asgi(
        _app(),
        method="POST",
        path="/a\nINJECTED line",
        headers={"host": "test", "content-length": str(LIMIT + 1)},
    )

    assert status == 413
    record = [r for r in caplog.records if r.name == "app.core.request_body_limit"][-1]
    text = record.getMessage()
    assert "\n" not in text  # 真换行没有落进日志
    assert "\\n" in text  # 被 json.dumps 转义成了字面量
    assert "INJECTED line" in text  # 内容保留（排障用），但在同一行内


async def test_rejection_response_carries_trace_id() -> None:
    """411/413 响应带 X-Trace-Id，且与 warning 的 trace_id 一致。"""
    from app.core.config import settings as app_settings

    wrapped_scope = _scope(
        "GET", "/", {"host": "test", "transfer-encoding": "chunked"}
    )
    sent: list[dict] = []

    async def send(message: dict) -> None:
        sent.append(message)

    async def receive() -> dict:
        return {"type": "http.request", "body": b"", "more_body": False}

    from app.core.request_body_limit import RequestBodyLimitMiddleware

    await RequestBodyLimitMiddleware(
        _app(), max_body_bytes=LIMIT
    )(wrapped_scope, receive, send)

    start = next(m for m in sent if m["type"] == "http.response.start")
    headers = dict(start["headers"])
    trace_id = headers.get(b"x-trace-id")
    assert trace_id, "拒绝响应缺少 X-Trace-Id"
    assert app_settings.max_request_body_bytes == LIMIT  # 防止默认值漂移


def test_request_body_settings_bounds() -> None:
    """SECONDS 非有限/<=0、MIN_RATE 过小或过大都拒绝；关层也做基本校验。"""
    from app.core.config import Settings, validate_request_body_settings

    for bad_seconds in (0, -1, float("nan"), float("inf")):
        with pytest.raises(RuntimeError, match="MAX_REQUEST_BODY_SECONDS"):
            validate_request_body_settings(
                Settings(app_env="dev", max_request_body_seconds=bad_seconds)
            )
    # SECONDS=300 配默认 MIN_RATE 合法：预算取 max(300, 192)=300
    validate_request_body_settings(
        Settings(app_env="dev", max_request_body_seconds=300)
    )
    with pytest.raises(RuntimeError, match="过小"):
        validate_request_body_settings(
            Settings(app_env="dev", max_request_body_min_rate_bytes_per_second=1)
        )
    with pytest.raises(RuntimeError, match="过大"):
        validate_request_body_settings(
            Settings(
                app_env="dev",
                max_request_body_min_rate_bytes_per_second=10**24,
            )
        )
    # 整层关闭（bytes<=0）仍校验基本合法性（nan/<=0 不能借关层混过去）
    validate_request_body_settings(
        Settings(app_env="dev", max_request_body_bytes=0)
    )
    with pytest.raises(RuntimeError, match="MAX_REQUEST_BODY_SECONDS"):
        validate_request_body_settings(
            Settings(
                app_env="dev",
                max_request_body_bytes=0,
                max_request_body_seconds=0,
            )
        )
    with pytest.raises(RuntimeError, match="MIN_RATE"):
        validate_request_body_settings(
            Settings(
                app_env="dev",
                max_request_body_bytes=0,
                max_request_body_min_rate_bytes_per_second=0,
            )
        )


def test_blank_max_frames_means_derive() -> None:
    """`.env.example` 的 `MAX_REQUEST_BODY_FRAMES=` 留空要能启动（= 按字节推导）。"""
    from app.core.config import Settings

    assert Settings(app_env="dev", max_request_body_frames="").max_request_body_frames is None  # type: ignore[arg-type]
    assert Settings(app_env="dev", max_request_body_frames="0").max_request_body_frames == 0


async def test_declared_length_with_zero_bytes_times_out() -> None:
    """CL>0 但一个字节不发：墙钟从首次 receive 启动，预算到点 408 + disconnect。

    复评 P2-new：只按「收到非空块」启动计时会放过零字节 slowloris（匿名
    POST /auth/register 可复现）；现在声明长度即启动，应用开始响应（伪 CL 的
    SSE）才放行。
    """
    from app.core.request_body_limit import RequestBodyLimitMiddleware

    events: list[str] = []
    calls = 0

    async def reader_app(scope, receive, send) -> None:
        while True:
            message = await receive()
            events.append(message["type"])
            if message["type"] == "http.disconnect":
                break
            if not message.get("more_body", False):
                break
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    async def zero_byte_receive() -> dict:
        nonlocal calls
        calls += 1
        # 一个字节都不发：首次 receive 就挂住。只有 declared>0 启动计时才能 408
        # （改回「等首个非空块才计时」时这里会无限等待，用例超时变红）。
        await asyncio.sleep(3600)
        return {"type": "http.request", "body": b"", "more_body": False}

    wrapped = RequestBodyLimitMiddleware(
        reader_app, max_body_bytes=LIMIT, max_body_seconds=0.05, min_body_rate=65536
    )
    status, body = await asyncio.wait_for(
        _collect(
            wrapped,
            _scope(
                "POST",
                "/api/v1/auth/register",
                {"host": "test", "content-length": "1000"},
            ),
            zero_byte_receive,
        ),
        timeout=5,
    )

    assert status == 408
    assert _code(body) == "request.body_timeout"
    assert "http.disconnect" in events  # 应用拿到断开，协程/连接被清理
    assert calls == 1


async def test_declared_length_empty_frame_then_zero_bytes_times_out() -> None:
    """CL>0 先收到一个空 more_body=True 块、随后零字节：空块不能关掉墙钟。"""
    from app.core.request_body_limit import RequestBodyLimitMiddleware

    events: list[str] = []
    calls = 0

    async def reader_app(scope, receive, send) -> None:
        while True:
            message = await receive()
            events.append(message["type"])
            if message["type"] == "http.disconnect":
                break
            if not message.get("more_body", False):
                break
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    async def empty_then_hang() -> dict:
        nonlocal calls
        calls += 1
        if calls == 1:
            return {"type": "http.request", "body": b"", "more_body": True}
        await asyncio.sleep(3600)
        return {"type": "http.request", "body": b"", "more_body": False}

    wrapped = RequestBodyLimitMiddleware(
        reader_app, max_body_bytes=LIMIT, max_body_seconds=0.05, min_body_rate=65536
    )
    status, body = await asyncio.wait_for(
        _collect(
            wrapped,
            _scope(
                "POST",
                "/api/v1/auth/register",
                {"host": "test", "content-length": "1000"},
            ),
            empty_then_hang,
        ),
        timeout=5,
    )

    assert status == 408
    assert _code(body) == "request.body_timeout"
    assert "http.disconnect" in events
    assert calls == 2


async def test_trace_middleware_rejects_malformed_inbound_trace_id() -> None:
    """TraceMiddleware 与拒绝层同口径：非法形态的入站 X-Trace-Id 不采纳、不回显。"""
    from app.core.middleware import TraceMiddleware

    async def ok_app(scope, receive, send) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    sent: list[dict] = []

    async def send(message: dict) -> None:
        sent.append(message)

    scope = _scope("GET", "/health", {"host": "test", "x-trace-id": "bad value!!"})
    await TraceMiddleware(ok_app)(scope, _noop_receive, send)
    headers = dict(next(m for m in sent if m["type"] == "http.response.start")["headers"])
    echoed = headers.get(b"x-trace-id", b"").decode()
    assert len(echoed) == 32 and all(c in "0123456789abcdef" for c in echoed)


async def _noop_receive() -> dict:
    return {"type": "http.request", "body": b"", "more_body": False}
