"""连接 / 读头 / keep-alive / 并发上限（item 153）：配置校验 + 真实 uvicorn 裸 socket。

验证范围：
1. `Settings` 新字段合法范围（`validate_server_limit_settings`）：非法值在 lifespan 启动
   阶段直接 `RuntimeError`（dev 同样拒绝，不静默回落默认）。
2. 真实 uvicorn + 自定义 `--http` 协议（httptools 与 h11 两套实现都测）：
   - 慢头（含逐字节 drip、只发一半、半开零字节连接）→ 408
     `request.header_timeout` 并关闭连接；读头是**总时长**上限，不会被零星字节重置；
   - keep-alive：同一连接第二个请求正常；下一个请求慢头同样 408；空闲超过
     `server_timeout_keep_alive_seconds` 后连接关闭，新连接可恢复；
   - 并发超过 `server_limit_concurrency` → uvicorn 原生 503，释放后可恢复；
   - 读头超时收齐即取消：慢发 body（超过读头超时）仍能成功；读 body 超时由
     `RequestBodyLimitMiddleware` 的 408 `request.body_timeout` 负责（两者不互相抢）；
   - SSE 流式响应时长超过读头/空闲超时不被误杀；WebSocket 升级后长时间静默不被 408 误杀。
3. 真实 uvicorn 跑整个 `app`：`/health` 200；匿名大 body（只发头、不发 body）立刻
   401 `auth.missing_token` 且连接关闭——证明鉴权先于 body 读取/缓冲。
4. 部署配置静态契约：`run.py` / systemd `--http`、nginx 连接与超时指令、`.env.example`
   新配置项都在位（防止改了代码忘改部署层）。
"""

from __future__ import annotations

import asyncio
import json
import logging
import socket
import sys
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import uvicorn
from fastapi import FastAPI, Request, WebSocket
from fastapi.responses import StreamingResponse
from uvicorn.server import ServerState

from app.core.config import (
    MAX_SERVER_HEADER_TIMEOUT_SECONDS,
    MAX_SERVER_KEEP_ALIVE_SECONDS,
    MAX_SERVER_LIMIT_CONCURRENCY,
    MIN_SERVER_TIMEOUT_SECONDS,
    Settings,
    settings,
    validate_server_limit_settings,
)
from app.core.http_protocols import (
    BODY_TIMEOUT_STATUS,
    CHUNKED_NOT_ALLOWED_CODE,
    CHUNKED_NOT_ALLOWED_STATUS,
    HEADER_TIMEOUT_CODE,
    HEADER_TIMEOUT_STATUS,
    HEADERS_TOO_LARGE_CODE,
    HEADERS_TOO_LARGE_STATUS,
    INVALID_HEADER_SYNTAX_CODE,
    INVALID_HEADER_SYNTAX_STATUS,
    MAX_REQUEST_HEADER_BYTES,
    HeaderTimeoutH11Protocol,
    HeaderTimeoutProtocol,
    _body_budget_seconds,
)
from app.core.request_body_limit import (
    BODY_TIMEOUT_CODE,
    RequestBodyLimitMiddleware,
)

try:
    from app.core.http_protocols import HeaderTimeoutHttpToolsProtocol
except ImportError:  # pragma: no cover
    HeaderTimeoutHttpToolsProtocol = None  # type: ignore[assignment,misc]

PROTOCOLS = [
    pytest.param(HeaderTimeoutProtocol, id="default"),
    pytest.param(HeaderTimeoutH11Protocol, id="h11"),
]

REPO_ROOT = Path(__file__).resolve().parents[2]


# ---------------------------------------------------------------- 配置校验


def _limit_settings(**overrides: Any) -> SimpleNamespace:
    values: dict[str, Any] = {
        "server_limit_concurrency": 256,
        "server_timeout_header_seconds": 10.0,
        "server_timeout_keep_alive_seconds": 5.0,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def test_server_limit_settings_accept_defaults_and_boundaries() -> None:
    validate_server_limit_settings(Settings(_env_file=None))
    validate_server_limit_settings(
        _limit_settings(
            server_limit_concurrency=2,
            server_timeout_header_seconds=MIN_SERVER_TIMEOUT_SECONDS,
            server_timeout_keep_alive_seconds=MIN_SERVER_TIMEOUT_SECONDS,
        )
    )
    validate_server_limit_settings(
        _limit_settings(
            server_limit_concurrency=MAX_SERVER_LIMIT_CONCURRENCY,
            server_timeout_header_seconds=MAX_SERVER_HEADER_TIMEOUT_SECONDS,
            server_timeout_keep_alive_seconds=MAX_SERVER_KEEP_ALIVE_SECONDS,
        )
    )


@pytest.mark.parametrize(
    ("field", "value", "expected"),
    [
        ("server_limit_concurrency", 0, "SERVER_LIMIT_CONCURRENCY"),
        ("server_limit_concurrency", 1, "SERVER_LIMIT_CONCURRENCY"),
        ("server_limit_concurrency", -1, "SERVER_LIMIT_CONCURRENCY"),
        ("server_limit_concurrency", MAX_SERVER_LIMIT_CONCURRENCY + 1, "SERVER_LIMIT_CONCURRENCY"),
        ("server_limit_concurrency", True, "SERVER_LIMIT_CONCURRENCY"),
        ("server_limit_concurrency", "256", "SERVER_LIMIT_CONCURRENCY"),
        ("server_timeout_header_seconds", 0, "SERVER_TIMEOUT_HEADER_SECONDS"),
        ("server_timeout_header_seconds", 0.5, "SERVER_TIMEOUT_HEADER_SECONDS"),
        ("server_timeout_header_seconds", True, "SERVER_TIMEOUT_HEADER_SECONDS"),
        (
            "server_timeout_header_seconds",
            MAX_SERVER_HEADER_TIMEOUT_SECONDS + 0.1,
            "SERVER_TIMEOUT_HEADER_SECONDS",
        ),
        ("server_timeout_header_seconds", float("nan"), "SERVER_TIMEOUT_HEADER_SECONDS"),
        ("server_timeout_header_seconds", float("inf"), "SERVER_TIMEOUT_HEADER_SECONDS"),
        ("server_timeout_keep_alive_seconds", 0, "SERVER_TIMEOUT_KEEP_ALIVE_SECONDS"),
        ("server_timeout_keep_alive_seconds", 0.99, "SERVER_TIMEOUT_KEEP_ALIVE_SECONDS"),
        (
            "server_timeout_keep_alive_seconds",
            MAX_SERVER_KEEP_ALIVE_SECONDS + 0.1,
            "SERVER_TIMEOUT_KEEP_ALIVE_SECONDS",
        ),
        ("server_timeout_keep_alive_seconds", float("nan"), "SERVER_TIMEOUT_KEEP_ALIVE_SECONDS"),
        ("server_timeout_keep_alive_seconds", float("-inf"), "SERVER_TIMEOUT_KEEP_ALIVE_SECONDS"),
    ],
)
def test_server_limit_settings_reject_invalid_values(
    field: str, value: Any, expected: str
) -> None:
    with pytest.raises(RuntimeError, match=expected):
        validate_server_limit_settings(_limit_settings(**{field: value}))


def test_server_limit_env_values_flow_into_settings_and_validation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SERVER_LIMIT_CONCURRENCY", "128")
    monkeypatch.setenv("SERVER_TIMEOUT_HEADER_SECONDS", "12.5")
    monkeypatch.setenv("SERVER_TIMEOUT_KEEP_ALIVE_SECONDS", "7")
    parsed = Settings(_env_file=None)
    assert parsed.server_limit_concurrency == 128
    assert parsed.server_timeout_header_seconds == 12.5
    assert parsed.server_timeout_keep_alive_seconds == 7.0
    validate_server_limit_settings(parsed)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("server_limit_concurrency", 0),
        ("server_limit_concurrency", 1),
        ("server_limit_concurrency", 2_000_000),
        ("server_timeout_header_seconds", 0.0),
        ("server_timeout_header_seconds", float("nan")),
        ("server_timeout_keep_alive_seconds", 0.0),
        ("server_timeout_keep_alive_seconds", 1_000.0),
    ],
)
async def test_invalid_server_limit_aborts_lifespan_startup(
    monkeypatch: pytest.MonkeyPatch, field: str, value: Any
) -> None:
    """配置非法值在 lifespan 最前面就拒绝启动（早于调度器/DB 等副作用）。"""
    from app.main import app as real_app
    from app.main import lifespan

    monkeypatch.setattr(settings, field, value)
    with pytest.raises(RuntimeError, match="SERVER_"):
        async with lifespan(real_app):
            pass  # pragma: no cover - 必须在进入前抛错


# ---------------------------------------------------------------- 真实 uvicorn 工具


def _make_test_app() -> FastAPI:
    app = FastAPI()
    state = SimpleNamespace(
        slow_started=asyncio.Event(),
        slow_release=asyncio.Event(),
        slow_count=0,
        slow_target=2,
    )
    app.state.test = state

    @app.get("/ok")
    async def ok() -> dict[str, bool]:
        return {"ok": True}

    @app.get("/slow")
    async def slow() -> dict[str, bool]:
        state.slow_count += 1
        if state.slow_count >= state.slow_target:
            state.slow_started.set()
        await state.slow_release.wait()
        return {"slow": True}

    @app.get("/slowjson")
    async def slowjson() -> dict[str, bool]:
        await asyncio.sleep(0.8)
        return {"slow": True}

    @app.post("/echo")
    async def echo(request: Request) -> dict[str, int]:
        body = await request.body()
        return {"len": len(body)}

    @app.get("/sse")
    async def sse() -> StreamingResponse:
        async def events() -> AsyncIterator[bytes]:
            yield b"data: first\n\n"
            await asyncio.sleep(0.8)
            yield b"data: second\n\n"

        return StreamingResponse(events(), media_type="text/event-stream")

    @app.websocket("/ws")
    async def ws(websocket: WebSocket) -> None:
        await websocket.accept()
        await asyncio.sleep(0.8)
        data = await websocket.receive_text()
        await websocket.send_text(f"pong:{data}")
        await websocket.close()

    return app


@asynccontextmanager
async def _run_uvicorn(
    asgi_app: Any,
    *,
    protocol: Any = HeaderTimeoutProtocol,
    **config_kwargs: Any,
) -> AsyncIterator[tuple[uvicorn.Server, int]]:
    """在测试事件循环里起一个真实 uvicorn，返回 (server, port)。"""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    sock.listen(128)
    sock.setblocking(False)
    port = int(sock.getsockname()[1])
    kwargs: dict[str, Any] = {
        "http": protocol,
        "lifespan": "off",
        "access_log": False,
        "log_level": "error",
    }
    kwargs.update(config_kwargs)
    config = uvicorn.Config(asgi_app, **kwargs)
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve(sockets=[sock]))
    try:
        deadline = time.monotonic() + 5.0
        while not server.started:
            if task.done():
                task.result()
            if time.monotonic() > deadline:
                raise RuntimeError("uvicorn 未在 5s 内启动")
            await asyncio.sleep(0.01)
        yield server, port
    finally:
        server.should_exit = True
        try:
            await asyncio.wait_for(task, timeout=5.0)
        except TimeoutError:  # pragma: no cover - 兜底
            server.force_exit = True
            await asyncio.wait_for(task, timeout=2.0)
        finally:
            sock.close()


async def _read_response(
    reader: asyncio.StreamReader, *, timeout: float = 5.0
) -> tuple[int, dict[str, str], bytes]:
    """读一条 HTTP/1.1 响应（支持 Content-Length / chunked / close-delimited）。"""

    async def readline() -> bytes:
        return await asyncio.wait_for(reader.readline(), timeout)

    status_line = await readline()
    if not status_line:
        raise EOFError("连接在响应前关闭")
    status = int(status_line.split()[1])
    headers: dict[str, str] = {}
    while True:
        line = await readline()
        if line in (b"\r\n", b"\n", b""):
            break
        name, _, value = line.decode("latin-1").partition(":")
        headers[name.strip().lower()] = value.strip()
    if headers.get("transfer-encoding", "").lower() == "chunked":
        chunks: list[bytes] = []
        while True:
            size_line = await readline()
            size = int(size_line.strip().split(b";")[0], 16)
            if size == 0:
                while True:
                    trailer = await readline()
                    if trailer in (b"\r\n", b"\n", b""):
                        break
                break
            chunks.append(await asyncio.wait_for(reader.readexactly(size), timeout))
            await readline()
        return status, headers, b"".join(chunks)
    length = headers.get("content-length")
    if length is not None:
        body = await asyncio.wait_for(reader.readexactly(int(length)), timeout)
        return status, headers, body
    body = await asyncio.wait_for(reader.read(), timeout)
    return status, headers, body


async def _connect(
    port: int,
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    return await asyncio.open_connection("127.0.0.1", port)


async def _request(
    port: int,
    raw: bytes | str,
    *,
    timeout: float = 5.0,
) -> tuple[int, dict[str, str], bytes]:
    reader, writer = await _connect(port)
    try:
        writer.write(raw.encode("latin-1") if isinstance(raw, str) else raw)
        await writer.drain()
        return await _read_response(reader, timeout=timeout)
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except (ConnectionResetError, BrokenPipeError):  # pragma: no cover
            pass


def _code(body: bytes) -> str | None:
    try:
        return json.loads(body)["data"]["code"]
    except (ValueError, KeyError, TypeError):
        return None


async def _assert_eof(reader: asyncio.StreamReader, *, timeout: float = 3.0) -> None:
    data = await asyncio.wait_for(reader.read(1), timeout)
    assert data == b"", f"连接应已关闭，却读到 {data!r}"


# ---------------------------------------------------------------- 协议层：读头超时


@pytest.mark.parametrize("protocol", PROTOCOLS)
async def test_normal_request_ok(protocol: Any) -> None:
    async with _run_uvicorn(_make_test_app(), protocol=protocol) as (_server, port):
        status, headers, body = await _request(
            port, "GET /ok HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n"
        )
        assert status == 200
        assert json.loads(body) == {"ok": True}
        assert headers.get("server") == "uvicorn"


@pytest.mark.parametrize("protocol", PROTOCOLS)
async def test_slow_partial_header_gets_408_and_connection_closed(
    monkeypatch: pytest.MonkeyPatch, protocol: Any
) -> None:
    monkeypatch.setattr(settings, "server_timeout_header_seconds", 0.3)
    async with _run_uvicorn(_make_test_app(), protocol=protocol) as (_server, port):
        reader, writer = await _connect(port)
        try:
            started = time.monotonic()
            writer.write(b"GET /ok HTTP/1.1\r\nHost: localhost\r\n")
            await writer.drain()
            status, headers, body = await _read_response(reader, timeout=3.0)
            elapsed = time.monotonic() - started
            assert status == HEADER_TIMEOUT_STATUS == 408
            assert _code(body) == HEADER_TIMEOUT_CODE
            assert headers.get("content-type", "").startswith("application/json")
            assert headers.get("connection", "").lower() == "close"
            assert elapsed >= 0.25, elapsed
            await _assert_eof(reader)
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except (ConnectionResetError, BrokenPipeError):  # pragma: no cover
                pass


@pytest.mark.parametrize("protocol", PROTOCOLS)
async def test_half_open_connection_gets_408_without_sending_anything(
    monkeypatch: pytest.MonkeyPatch, protocol: Any
) -> None:
    monkeypatch.setattr(settings, "server_timeout_header_seconds", 0.3)
    async with _run_uvicorn(_make_test_app(), protocol=protocol) as (_server, port):
        reader, writer = await _connect(port)
        try:
            started = time.monotonic()
            status, _headers, body = await _read_response(reader, timeout=3.0)
            elapsed = time.monotonic() - started
            assert status == 408
            assert _code(body) == HEADER_TIMEOUT_CODE
            assert elapsed >= 0.25, elapsed
            await _assert_eof(reader)
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except (ConnectionResetError, BrokenPipeError):  # pragma: no cover
                pass


@pytest.mark.parametrize("protocol", PROTOCOLS)
async def test_dripping_incomplete_headers_capped_by_total_deadline(
    monkeypatch: pytest.MonkeyPatch, protocol: Any
) -> None:
    """慢头总时长上限：零星送字节不重置计时器（slowloris 用低频字符拖住连接）。"""
    monkeypatch.setattr(settings, "server_timeout_header_seconds", 0.3)
    async with _run_uvicorn(_make_test_app(), protocol=protocol) as (_server, port):
        reader, writer = await _connect(port)
        dripping = True

        async def drip() -> None:
            for byte in b"GET /ok HTTP/1.1\r\nHost: localhost\r\n":
                if not dripping:
                    return
                try:
                    writer.write(bytes([byte]))
                    await writer.drain()
                except (ConnectionError, RuntimeError):
                    return
                await asyncio.sleep(0.4)

        drip_task = asyncio.create_task(drip())
        try:
            started = time.monotonic()
            status, _headers, body = await _read_response(reader, timeout=3.0)
            elapsed = time.monotonic() - started
            assert status == 408
            assert _code(body) == HEADER_TIMEOUT_CODE
            # 若每次收到字节就重置计时，drip 持续 ~2s，响应会晚于此；总时长上限应 ~0.3s 到
            assert elapsed < 1.5, elapsed
        finally:
            dripping = False
            drip_task.cancel()
            try:
                await drip_task
            except (asyncio.CancelledError, ConnectionError, RuntimeError):
                pass
            writer.close()
            try:
                await writer.wait_closed()
            except (ConnectionResetError, BrokenPipeError):  # pragma: no cover
                pass


@pytest.mark.parametrize("protocol", PROTOCOLS)
async def test_keep_alive_second_request_works_then_idle_closes_then_recovers(
    monkeypatch: pytest.MonkeyPatch, protocol: Any
) -> None:
    monkeypatch.setattr(settings, "server_timeout_header_seconds", 0.5)
    monkeypatch.setattr(settings, "server_timeout_keep_alive_seconds", 0.4)
    async with _run_uvicorn(_make_test_app(), protocol=protocol) as (_server, port):
        reader, writer = await _connect(port)
        try:
            writer.write(b"GET /ok HTTP/1.1\r\nHost: localhost\r\nConnection: keep-alive\r\n\r\n")
            await writer.drain()
            status, headers, body = await _read_response(reader, timeout=3.0)
            assert status == 200
            assert headers.get("connection", "").lower() != "close"
            assert json.loads(body) == {"ok": True}

            # 同一连接第二个请求（复用连接，读头计时器需为下一请求重新武装）
            writer.write(b"GET /ok HTTP/1.1\r\nHost: localhost\r\nConnection: keep-alive\r\n\r\n")
            await writer.drain()
            status, _headers, body = await _read_response(reader, timeout=3.0)
            assert status == 200
            assert json.loads(body) == {"ok": True}

            # 响应完成后空闲超过 keep-alive 上限 → 服务端关闭连接
            started = time.monotonic()
            await _assert_eof(reader, timeout=3.0)
            elapsed = time.monotonic() - started
            assert elapsed >= 0.2, elapsed
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except (ConnectionResetError, BrokenPipeError):  # pragma: no cover
                pass

        # 新连接恢复
        status, _headers, body = await _request(
            port, "GET /ok HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n"
        )
        assert status == 200
        assert json.loads(body) == {"ok": True}


@pytest.mark.parametrize("protocol", PROTOCOLS)
async def test_keep_alive_second_request_slow_headers_also_timeout(
    monkeypatch: pytest.MonkeyPatch, protocol: Any
) -> None:
    monkeypatch.setattr(settings, "server_timeout_header_seconds", 0.3)
    monkeypatch.setattr(settings, "server_timeout_keep_alive_seconds", 3.0)
    async with _run_uvicorn(_make_test_app(), protocol=protocol) as (_server, port):
        reader, writer = await _connect(port)
        try:
            writer.write(b"GET /ok HTTP/1.1\r\nHost: localhost\r\nConnection: keep-alive\r\n\r\n")
            await writer.drain()
            status, _headers, _body = await _read_response(reader, timeout=3.0)
            assert status == 200

            writer.write(b"POST /echo HTTP/1.1\r\nHost: localhost\r\n")
            await writer.drain()
            status, _headers, body = await _read_response(reader, timeout=3.0)
            assert status == 408
            assert _code(body) == HEADER_TIMEOUT_CODE
            await _assert_eof(reader)
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except (ConnectionResetError, BrokenPipeError):  # pragma: no cover
                pass


# ---------------------------------------------------------------- 协议层：不误杀 / 与 body 墙钟配合


@pytest.mark.parametrize("protocol", PROTOCOLS)
async def test_slow_body_after_headers_not_killed_by_header_timeout(
    monkeypatch: pytest.MonkeyPatch, protocol: Any
) -> None:
    """请求头收齐后读头计时器立即取消：慢慢发 body（>读头超时）仍成功。"""
    monkeypatch.setattr(settings, "server_timeout_header_seconds", 0.3)
    app = RequestBodyLimitMiddleware(
        _make_test_app(),
        max_body_bytes=1024 * 1024,
        max_body_seconds=5.0,
        min_body_rate=65536,
    )
    async with _run_uvicorn(app, protocol=protocol) as (_server, port):
        reader, writer = await _connect(port)
        try:
            writer.write(
                b"POST /echo HTTP/1.1\r\nHost: localhost\r\n"
                b"Content-Type: application/json\r\nContent-Length: 5\r\n"
                b"Connection: close\r\n\r\n"
            )
            await writer.drain()
            # 超过读头超时（0.3s）后才发 body：若读头计时器未取消会被 408 误杀
            await asyncio.sleep(0.7)
            writer.write(b"hello")
            await writer.drain()
            status, _headers, body = await _read_response(reader, timeout=5.0)
            assert status == 200, (status, body[:200])
            assert json.loads(body) == {"len": 5}
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except (ConnectionResetError, BrokenPipeError):  # pragma: no cover
                pass


@pytest.mark.parametrize("protocol", PROTOCOLS)
async def test_body_wall_clock_408_is_body_timeout_not_header_timeout(
    monkeypatch: pytest.MonkeyPatch, protocol: Any
) -> None:
    """读头收齐后由 RequestBodyLimitMiddleware 管 body 墙钟：慢滴 body 得 408 body_timeout。"""
    # 读头超时比 body 预算更短：若两者混用会先撞 header_timeout，这里必须仍是 body_timeout
    monkeypatch.setattr(settings, "server_timeout_header_seconds", 0.25)
    app = RequestBodyLimitMiddleware(
        _make_test_app(),
        max_body_bytes=1024 * 1024,
        max_body_seconds=0.6,
        min_body_rate=65536,
    )
    async with _run_uvicorn(app, protocol=protocol) as (_server, port):
        reader, writer = await _connect(port)
        try:
            writer.write(
                b"POST /echo HTTP/1.1\r\nHost: localhost\r\n"
                b"Content-Type: application/json\r\nContent-Length: 10\r\n"
                b"Connection: close\r\n\r\n"
            )
            await writer.drain()
            # 声明 10 字节但一个字节都不发：等 body 墙钟（0.6s）而不是读头超时（0.25s）
            status, _headers, body = await _read_response(reader, timeout=4.0)
            assert status == 408
            assert _code(body) == BODY_TIMEOUT_CODE
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except (ConnectionResetError, BrokenPipeError):  # pragma: no cover
                pass


@pytest.mark.parametrize("protocol", PROTOCOLS)
@pytest.mark.parametrize(("limit", "capacity"), [(2, 1), (3, 2)])
async def test_concurrency_limit_returns_503_then_recovers(
    monkeypatch: pytest.MonkeyPatch, protocol: Any, limit: int, capacity: int
) -> None:
    """有效并发 = SERVER_LIMIT_CONCURRENCY−1（uvicorn 把请求所在连接计入）。

    limit=2 时同时只能服务 1 条请求、limit=3 时 2 条；再多一个并发请求 → 503，
    慢请求释放后新请求恢复 200。N=1 由 `validate_server_limit_settings` 拒绝启动。
    """
    monkeypatch.setattr(settings, "server_limit_concurrency", limit)
    app = _make_test_app()
    app.state.test.slow_target = capacity
    async with _run_uvicorn(app, protocol=protocol) as (_server, port):
        readers: list[asyncio.StreamReader] = []
        writers: list[asyncio.StreamWriter] = []
        try:
            slow_request = (
                b"GET /slow HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n"
            )
            for _ in range(capacity):
                reader, writer = await _connect(port)
                readers.append(reader)
                writers.append(writer)
                writer.write(slow_request)
                await writer.drain()
            await asyncio.wait_for(app.state.test.slow_started.wait(), timeout=3.0)

            status, _headers, body = await _request(
                port,
                "GET /ok HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n",
                timeout=3.0,
            )
            assert status == 503, (status, body[:200])

            app.state.test.slow_release.set()
            for reader in readers:
                status, _headers, body = await _read_response(reader, timeout=3.0)
                assert status == 200
                assert json.loads(body) == {"slow": True}
        finally:
            for writer in writers:
                writer.close()
                try:
                    await writer.wait_closed()
                except (ConnectionResetError, BrokenPipeError):  # pragma: no cover
                    pass

        deadline = time.monotonic() + 3.0
        while True:
            status, _headers, body = await _request(
                port,
                "GET /ok HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n",
                timeout=3.0,
            )
            if status == 200:
                assert json.loads(body) == {"ok": True}
                break
            if time.monotonic() > deadline:  # pragma: no cover
                raise AssertionError(f"并发释放后仍未恢复：status={status}")
            await asyncio.sleep(0.05)


@pytest.mark.parametrize("protocol", PROTOCOLS)
async def test_sse_stream_longer_than_header_and_keepalive_timeouts_completes(
    monkeypatch: pytest.MonkeyPatch, protocol: Any
) -> None:
    """流式响应（SSE）总时长超过读头/空闲超时不被误杀：超时只约束请求读取阶段。"""
    monkeypatch.setattr(settings, "server_timeout_header_seconds", 0.3)
    monkeypatch.setattr(settings, "server_timeout_keep_alive_seconds", 0.3)
    monkeypatch.setattr(settings, "max_request_body_seconds", 0.3)
    async with _run_uvicorn(_make_test_app(), protocol=protocol) as (_server, port):
        started = time.monotonic()
        status, headers, body = await _request(
            port,
            "GET /sse HTTP/1.1\r\nHost: localhost\r\nAccept: text/event-stream\r\n"
            "Connection: close\r\n\r\n",
            timeout=5.0,
        )
        elapsed = time.monotonic() - started
        assert status == 200, (status, body[:200])
        assert headers.get("content-type", "").startswith("text/event-stream")
        assert b"data: first" in body and b"data: second" in body
        assert elapsed >= 0.7, elapsed


@pytest.mark.parametrize("protocol", PROTOCOLS)
async def test_websocket_survives_header_timeout_after_upgrade(
    monkeypatch: pytest.MonkeyPatch, protocol: Any
) -> None:
    """WebSocket 读头收齐即取消计时器：升级后静默 > 读头超时仍可正常收发。"""
    websockets = pytest.importorskip("websockets")
    monkeypatch.setattr(settings, "server_timeout_header_seconds", 0.3)
    monkeypatch.setattr(settings, "server_timeout_keep_alive_seconds", 0.3)
    monkeypatch.setattr(settings, "max_request_body_seconds", 0.3)
    async with (
        _run_uvicorn(_make_test_app(), protocol=protocol) as (_server, port),
        websockets.connect(f"ws://127.0.0.1:{port}/ws", open_timeout=3) as ws,
    ):
        await asyncio.sleep(0.7)  # > 读头/空闲超时：若计时器未取消会写入 408 并断连
        await ws.send("hi")
        reply = await asyncio.wait_for(ws.recv(), timeout=3.0)
        assert reply == "pong:hi"


# ---------------------------------------------------------------- 整个 app 真实 uvicorn


async def test_full_app_health_and_anonymous_large_body_401_before_reading(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """真实 uvicorn 跑整个 app：/health 正常；匿名大 body 只发头不发体即 401 并断连。

    若鉴权仍晚于 body 解析，服务端会卡在等 12MiB body（客户端根本没发），
    不可能在几百毫秒内返回 401。这里直接证明「鉴权先于 body 读取/缓冲」。
    """
    from app.main import app as real_app

    monkeypatch.setattr(settings, "dev_anonymous_fallback", False)
    monkeypatch.setattr(settings, "zt_owner_key", "")
    monkeypatch.setattr(settings, "server_timeout_header_seconds", 5.0)

    async with _run_uvicorn(real_app) as (_server, port):
        status, _headers, body = await _request(
            port, "GET /health HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n"
        )
        assert status == 200, (status, body[:200])
        assert json.loads(body)["ok"] is True

        reader, writer = await _connect(port)
        try:
            started = time.monotonic()
            writer.write(
                b"POST /api/v1/my/agents HTTP/1.1\r\nHost: localhost\r\n"
                b"Content-Type: application/json\r\n"
                b"Content-Length: 12582912\r\n"
                b"X-Trace-Id: t153-real-uvicorn\r\n\r\n"
            )
            await writer.drain()
            status, headers, body = await _read_response(reader, timeout=3.0)
            elapsed = time.monotonic() - started
            assert status == 401, (status, body[:200])
            assert _code(body) == "auth.missing_token"
            assert headers.get("connection", "").lower() == "close"
            assert headers.get("x-trace-id") == "t153-real-uvicorn"
            assert headers.get("x-content-type-options") == "nosniff"
            assert elapsed < 2.5, f"服务端等待了声明 body 而非先鉴权拒绝：{elapsed:.2f}s"
            await _assert_eof(reader)
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except (ConnectionResetError, BrokenPipeError):  # pragma: no cover
                pass


# ---------------------------------------------------------------- 部署配置契约


def test_runner_systemd_env_and_nginx_declare_protocol_and_limits() -> None:
    """run.py / systemd / nginx / .env.example 与协议类和 Settings 字段保持一致。"""
    import run as dev_runner

    args = dev_runner.uvicorn_args(Settings(_env_file=None))
    assert "--http" in args
    assert args[args.index("--http") + 1] == "app.core.http_protocols:HeaderTimeoutProtocol"

    systemd = (REPO_ROOT / "deploy/systemd/ashare-arena.service").read_text(encoding="utf-8")
    assert "--http app.core.http_protocols:HeaderTimeoutProtocol" in systemd

    nginx = (REPO_ROOT / "deploy/nginx.conf").read_text(encoding="utf-8")
    for directive in (
        "limit_conn_zone",
        "limit_conn arena_conn_per_ip",
        "limit_conn_status 503",
        "client_header_timeout 10s",
        "client_body_timeout 30s",
        "send_timeout 60s",
        "keepalive_timeout 30s",
    ):
        assert directive in nginx, directive

    env_example = (REPO_ROOT / "backend/.env.example").read_text(encoding="utf-8")
    for name in (
        "SERVER_LIMIT_CONCURRENCY",
        "SERVER_TIMEOUT_HEADER_SECONDS",
        "SERVER_TIMEOUT_KEEP_ALIVE_SECONDS",
    ):
        assert name in env_example, name


def test_h11_and_http_tools_protocols_both_implement_header_timeout() -> None:
    """两级协议实现都覆盖：httptools 是默认，h11 是精简安装回退。"""
    assert issubclass(HeaderTimeoutH11Protocol, uvicorn.protocols.http.h11_impl.H11Protocol)
    if HeaderTimeoutHttpToolsProtocol is not None:
        assert issubclass(
            HeaderTimeoutHttpToolsProtocol,
            uvicorn.protocols.http.httptools_impl.HttpToolsProtocol,
        )
    if sys.modules.get("httptools") is not None:
        assert HeaderTimeoutProtocol is HeaderTimeoutHttpToolsProtocol


# ---------------------------------------------------------------- P2-1 / P3-3：流水线半截下一请求


async def _wait_for_connections(
    server: uvicorn.Server, count: int, *, timeout: float = 2.0
) -> None:
    deadline = time.monotonic() + timeout
    while len(server.server_state.connections) < count:
        if time.monotonic() > deadline:  # pragma: no cover
            raise AssertionError(
                f"等待连接数达到 {count} 失败（当前 {len(server.server_state.connections)}）"
            )
        await asyncio.sleep(0.01)


@pytest.mark.parametrize("protocol", PROTOCOLS)
@pytest.mark.parametrize("first_path", ["/sse", "/slowjson"])
async def test_pipelined_partial_next_request_does_not_corrupt_first_response(
    monkeypatch: pytest.MonkeyPatch, protocol: Any, first_path: str
) -> None:
    """P2-1 + P3-3：首个响应在途时到达的半截下一请求。

    读头超时不能被提前武装到在途响应上（否则 httptools 会把裸 408 写进 SSE
    chunked body 中间 / 截断慢 JSON）；首个响应完整结束后才为半截下一请求武装
    读头计时（h11 在 PAUSED 缓冲的字节也要算），到点在 30s keepalive 之前 408。
    """
    monkeypatch.setattr(settings, "server_timeout_header_seconds", 0.3)
    monkeypatch.setattr(settings, "server_timeout_keep_alive_seconds", 30.0)
    monkeypatch.setattr(settings, "max_request_body_seconds", 30.0)
    async with _run_uvicorn(_make_test_app(), protocol=protocol) as (_server, port):
        reader, writer = await _connect(port)
        try:
            started = time.monotonic()
            writer.write(
                f"GET {first_path} HTTP/1.1\r\nHost: localhost\r\n"
                "Connection: keep-alive\r\n\r\nGET /ok HT".encode()
            )
            await writer.drain()
            status, headers, body = await _read_response(reader, timeout=4.0)
            assert status == 200, (status, body[:200])
            if first_path == "/sse":
                assert headers.get("content-type", "").startswith("text/event-stream")
                assert b"data: first" in body and b"data: second" in body
                assert b"408" not in body
            else:
                assert json.loads(body) == {"slow": True}

            # 首个响应完成后才对半截下一请求计时：keepalive=30s 下仍应在 ~1.1s 收到 408
            status2, headers2, body2 = await _read_response(reader, timeout=3.0)
            assert status2 == HEADER_TIMEOUT_STATUS == 408
            assert _code(body2) == HEADER_TIMEOUT_CODE
            assert headers2.get("connection", "").lower() == "close"
            elapsed = time.monotonic() - started
            assert elapsed < 3.5, elapsed
            await _assert_eof(reader)
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except (ConnectionResetError, BrokenPipeError):  # pragma: no cover
                pass


@pytest.mark.parametrize("protocol", PROTOCOLS)
async def test_protocol_config_explicit_values_take_precedence_over_settings(
    monkeypatch: pytest.MonkeyPatch, protocol: Any
) -> None:
    """`Config(...)` 显式传入的值（limit_concurrency / 非默认 timeout_keep_alive）
    优先于 Settings；未显式传入时才读 Settings（与文档口径一致）。"""
    monkeypatch.setattr(settings, "server_limit_concurrency", 2)
    monkeypatch.setattr(settings, "server_timeout_keep_alive_seconds", 0.4)
    app = _make_test_app()
    loop = asyncio.get_running_loop()

    def build(**kwargs: Any) -> Any:
        config = uvicorn.Config(
            app, http=protocol, lifespan="off", log_level="error", **kwargs
        )
        return protocol(config, ServerState(), {}, loop)

    from_defaults = build()
    assert from_defaults.limit_concurrency == 2
    assert from_defaults.timeout_keep_alive == 0.4

    from_explicit = build(limit_concurrency=5, timeout_keep_alive=9)
    assert from_explicit.limit_concurrency == 5
    assert from_explicit.timeout_keep_alive == 9


@pytest.mark.parametrize("protocol", PROTOCOLS)
async def test_half_open_connection_holds_slot_until_header_timeout(
    monkeypatch: pytest.MonkeyPatch, protocol: Any
) -> None:
    """半开连接占一个并发名额，到读头超时才释放；N=2 时有效容量 N−1=1。"""
    monkeypatch.setattr(settings, "server_limit_concurrency", 2)
    monkeypatch.setattr(settings, "server_timeout_header_seconds", 0.3)
    monkeypatch.setattr(settings, "server_timeout_keep_alive_seconds", 30.0)
    monkeypatch.setattr(settings, "max_request_body_seconds", 30.0)
    async with _run_uvicorn(_make_test_app(), protocol=protocol) as (server, port):
        reader, writer = await _connect(port)
        try:
            await _wait_for_connections(server, 1)
            status, _headers, _body = await _request(
                port,
                "GET /ok HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n",
                timeout=3.0,
            )
            assert status == 503

            status2, _headers2, body2 = await _read_response(reader, timeout=3.0)
            assert status2 == HEADER_TIMEOUT_STATUS == 408
            assert _code(body2) == HEADER_TIMEOUT_CODE
            await _assert_eof(reader)
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except (ConnectionResetError, BrokenPipeError):  # pragma: no cover
                pass

        deadline = time.monotonic() + 2.0
        while server.server_state.connections:
            if time.monotonic() > deadline:  # pragma: no cover
                break
            await asyncio.sleep(0.02)
        status3, _headers3, body3 = await _request(
            port,
            "GET /ok HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n",
            timeout=3.0,
        )
        assert status3 == 200, (status3, body3[:200])
        assert json.loads(body3) == {"ok": True}


# ---------------------------------------------------------------- P2-2：请求体总截止


def test_protocol_body_budget_matches_middleware_formula(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "max_request_body_seconds", 30.0)
    monkeypatch.setattr(settings, "max_request_body_min_rate_bytes_per_second", 65536)
    middleware = RequestBodyLimitMiddleware(
        _make_test_app(),
        max_body_bytes=12 * 1024 * 1024,
        max_body_seconds=settings.max_request_body_seconds,
        min_body_rate=settings.max_request_body_min_rate_bytes_per_second,
    )
    for declared in (None, 0, 10, 640 * 1024, 10 * 1024 * 1024):
        assert _body_budget_seconds(declared) == middleware.body_budget(declared)
    assert _body_budget_seconds(10 * 1024 * 1024) == 160.0
    assert _body_budget_seconds(None) == 30.0


@pytest.mark.parametrize("protocol", PROTOCOLS)
@pytest.mark.parametrize("declaration", ["content-length"])
async def test_protocol_body_deadline_writes_408_when_response_not_started(
    monkeypatch: pytest.MonkeyPatch, protocol: Any, declaration: str
) -> None:
    """响应未开始时 body 到点写 408 `request.body_timeout` 并关连接（慢滴不重置）。"""
    monkeypatch.setattr(settings, "max_request_body_seconds", 0.4)
    monkeypatch.setattr(settings, "max_request_body_min_rate_bytes_per_second", 65536)
    monkeypatch.setattr(settings, "server_timeout_header_seconds", 5.0)
    monkeypatch.setattr(settings, "server_timeout_keep_alive_seconds", 30.0)
    async with _run_uvicorn(_make_test_app(), protocol=protocol) as (_server, port):
        reader, writer = await _connect(port)
        drip_task: asyncio.Task[None] | None = None
        try:
            assert declaration == "content-length"
            writer.write(
                b"POST /echo HTTP/1.1\r\nHost: localhost\r\n"
                b"Content-Type: application/json\r\nContent-Length: 10\r\n\r\n"
            )
            await writer.drain()

            async def drip() -> None:
                for _ in range(20):
                    await asyncio.sleep(0.15)
                    try:
                        writer.write(b"x")
                        await writer.drain()
                    except (ConnectionError, RuntimeError):
                        return

            drip_task = asyncio.create_task(drip())

            started = time.monotonic()
            status, headers, body = await _read_response(reader, timeout=3.0)
            elapsed = time.monotonic() - started
            assert status == BODY_TIMEOUT_STATUS == 408
            assert _code(body) == BODY_TIMEOUT_CODE
            assert headers.get("connection", "").lower() == "close"
            assert 0.3 <= elapsed < 2.0, elapsed
            await _assert_eof(reader)
        finally:
            if drip_task is not None:
                drip_task.cancel()
                try:
                    await drip_task
                except (asyncio.CancelledError, ConnectionError, RuntimeError):
                    pass
            writer.close()
            try:
                await writer.wait_closed()
            except (ConnectionResetError, BrokenPipeError):  # pragma: no cover
                pass


@pytest.mark.parametrize("protocol", PROTOCOLS)
async def test_response_complete_with_pending_body_closes_and_frees_concurrency_slot(
    monkeypatch: pytest.MonkeyPatch, protocol: Any
) -> None:
    """响应完成但请求体没收完 → 立即关连接（不钉死、不复用），并发名额随之释放。"""
    monkeypatch.setattr(settings, "server_limit_concurrency", 2)
    monkeypatch.setattr(settings, "server_timeout_header_seconds", 5.0)
    monkeypatch.setattr(settings, "server_timeout_keep_alive_seconds", 30.0)
    monkeypatch.setattr(settings, "max_request_body_seconds", 30.0)
    async with _run_uvicorn(_make_test_app(), protocol=protocol) as (_server, port):
        reader, writer = await _connect(port)
        try:
            writer.write(
                b"GET /ok HTTP/1.1\r\nHost: localhost\r\nContent-Length: 1000\r\n\r\n"
            )
            await writer.drain()
            status, _headers, body = await _read_response(reader, timeout=3.0)
            assert status == 200
            assert json.loads(body) == {"ok": True}
            await _assert_eof(reader, timeout=1.0)
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except (ConnectionResetError, BrokenPipeError):  # pragma: no cover
                pass

        status2, _headers2, body2 = await _request(
            port,
            "GET /ok HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n",
            timeout=3.0,
        )
        assert status2 == 200, (status2, body2[:200])
        assert json.loads(body2) == {"ok": True}


@pytest.mark.parametrize("protocol", PROTOCOLS)
async def test_body_deadline_during_streaming_response_closes_without_injecting_408(
    monkeypatch: pytest.MonkeyPatch, protocol: Any
) -> None:
    """响应在途时 body 到点：只关连接，绝不把裸 408 写进流式响应中间。"""
    monkeypatch.setattr(settings, "max_request_body_seconds", 0.25)
    monkeypatch.setattr(settings, "server_timeout_header_seconds", 5.0)
    monkeypatch.setattr(settings, "server_timeout_keep_alive_seconds", 30.0)
    async with _run_uvicorn(_make_test_app(), protocol=protocol) as (_server, port):
        reader, writer = await _connect(port)
        try:
            started = time.monotonic()
            writer.write(
                b"GET /sse HTTP/1.1\r\nHost: localhost\r\nContent-Length: 10\r\n\r\n"
            )
            await writer.drain()
            raw = b""
            while True:
                chunk = await asyncio.wait_for(reader.read(4096), timeout=2.0)
                if not chunk:
                    break
                raw += chunk
            elapsed = time.monotonic() - started
            assert raw.startswith(b"HTTP/1.1 200 ")
            assert b"HTTP/1.1 408" not in raw
            assert b"data: first" in raw
            assert b"data: second" not in raw
            assert elapsed < 0.7, elapsed
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except (ConnectionResetError, BrokenPipeError):  # pragma: no cover
                pass


@pytest.mark.parametrize("protocol", PROTOCOLS)
async def test_slow_upload_within_budget_and_keepalive_reuse_after_body_complete(
    monkeypatch: pytest.MonkeyPatch, protocol: Any
) -> None:
    """预算内慢上传照常成功（最低速率放大下限）；body 收齐即取消截止，连接可复用。"""
    monkeypatch.setattr(settings, "max_request_body_seconds", 0.4)
    monkeypatch.setattr(settings, "max_request_body_min_rate_bytes_per_second", 65536)
    monkeypatch.setattr(settings, "server_timeout_header_seconds", 5.0)
    monkeypatch.setattr(settings, "server_timeout_keep_alive_seconds", 30.0)
    size = 64 * 1024  # 64KiB / 64KiB/s = 1s 预算，> 下限 0.4s
    chunk_size = 8 * 1024
    async with _run_uvicorn(_make_test_app(), protocol=protocol) as (_server, port):
        reader, writer = await _connect(port)
        try:
            writer.write(
                b"POST /echo HTTP/1.1\r\nHost: localhost\r\n"
                b"Content-Type: application/octet-stream\r\n"
                + f"Content-Length: {size}\r\n\r\n".encode()
            )
            await writer.drain()
            for _ in range(size // chunk_size):
                await asyncio.sleep(0.09)  # 8 块共 ~0.72s：> 下限 0.4s 且 < 预算 1s
                writer.write(b"x" * chunk_size)
                await writer.drain()
            status, _headers, body = await _read_response(reader, timeout=3.0)
            assert status == 200, (status, body[:200])
            assert json.loads(body) == {"len": size}

            # 等待跨过 1s 预算：body 计时已在收齐时取消，keep-alive 连接仍可复用
            await asyncio.sleep(0.5)
            writer.write(
                b"GET /ok HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n"
            )
            await writer.drain()
            status2, _headers2, body2 = await _read_response(reader, timeout=3.0)
            assert status2 == 200
            assert json.loads(body2) == {"ok": True}
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except (ConnectionResetError, BrokenPipeError):  # pragma: no cover
                pass


@pytest.mark.parametrize("protocol", PROTOCOLS)
async def test_expect_100_continue_normal_flow_ok(
    monkeypatch: pytest.MonkeyPatch, protocol: Any
) -> None:
    """合法 `Expect: 100-continue`：先回 100 Continue，客户端再发 body → 200。"""
    monkeypatch.setattr(settings, "max_request_body_seconds", 1.0)
    monkeypatch.setattr(settings, "server_timeout_header_seconds", 5.0)
    monkeypatch.setattr(settings, "server_timeout_keep_alive_seconds", 5.0)
    async with _run_uvicorn(_make_test_app(), protocol=protocol) as (_server, port):
        reader, writer = await _connect(port)
        try:
            writer.write(
                b"POST /echo HTTP/1.1\r\nHost: localhost\r\n"
                b"Content-Length: 5\r\nExpect: 100-continue\r\n"
                b"Connection: close\r\n\r\n"
            )
            await writer.drain()
            line = await asyncio.wait_for(reader.readline(), timeout=3.0)
            assert line.startswith(b"HTTP/1.1 100"), line
            blank = await asyncio.wait_for(reader.readline(), timeout=3.0)
            assert blank in (b"\r\n", b"\n"), blank
            writer.write(b"hello")
            await writer.drain()
            status, _headers, body = await _read_response(reader, timeout=3.0)
            assert status == 200, (status, body[:200])
            assert json.loads(body) == {"len": 5}
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except (ConnectionResetError, BrokenPipeError):  # pragma: no cover
                pass


@pytest.mark.parametrize("protocol", PROTOCOLS)
async def test_real_app_stalled_body_connection_closed_and_slot_freed(
    monkeypatch: pytest.MonkeyPatch, protocol: Any
) -> None:
    """对抗复评脚本场景：真实 app + concurrency=2，GET /health 带未发完 body。

    旧行为：连接被慢滴钉死 3s+ 且占住唯一名额（第二条连接 503）。现在响应完成
    即关连接，名额立刻释放，第二条连接 200。
    """
    from app.main import app as real_app

    monkeypatch.setattr(settings, "dev_anonymous_fallback", False)
    monkeypatch.setattr(settings, "zt_owner_key", "")
    monkeypatch.setattr(settings, "server_limit_concurrency", 2)
    monkeypatch.setattr(settings, "server_timeout_header_seconds", 5.0)
    monkeypatch.setattr(settings, "server_timeout_keep_alive_seconds", 30.0)
    monkeypatch.setattr(settings, "max_request_body_seconds", 30.0)
    async with _run_uvicorn(real_app, protocol=protocol) as (_server, port):
        reader, writer = await _connect(port)
        try:
            writer.write(
                b"GET /health HTTP/1.1\r\nHost: localhost\r\nContent-Length: 1000\r\n\r\n"
            )
            await writer.drain()
            status, _headers, body = await _read_response(reader, timeout=3.0)
            assert status == 200, (status, body[:200])
            assert json.loads(body)["ok"] is True
            await _assert_eof(reader, timeout=1.5)
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except (ConnectionResetError, BrokenPipeError):  # pragma: no cover
                pass

        status2, _headers2, body2 = await _request(
            port,
            "GET /health HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n",
            timeout=3.0,
        )
        assert status2 == 200, (status2, body2[:200])
        assert json.loads(body2)["ok"] is True


# ---------------------------------------------------------------- 请求头大小上限


@pytest.mark.parametrize("protocol", PROTOCOLS)
async def test_request_header_size_cap(
    monkeypatch: pytest.MonkeyPatch, protocol: Any
) -> None:
    """请求头 16KiB 封顶：httptools 本层统一 431；h11 不完整事件 400 / 完整大头 431。"""
    monkeypatch.setattr(settings, "server_timeout_header_seconds", 5.0)
    monkeypatch.setattr(settings, "max_request_body_seconds", 30.0)
    async with _run_uvicorn(_make_test_app(), protocol=protocol) as (_server, port):
        status, _headers, body = await _request(
            port,
            b"GET /ok HTTP/1.1\r\nHost: localhost\r\nX-Trace: "
            + b"a" * 4096
            + b"\r\nConnection: close\r\n\r\n",
            timeout=3.0,
        )
        assert status == 200, (status, body[:200])
        assert json.loads(body) == {"ok": True}

        huge = (
            b"GET /ok HTTP/1.1\r\nHost: localhost\r\nX-Big: "
            + b"a" * (MAX_REQUEST_HEADER_BYTES + 1024)
            + b"\r\n\r\n"
        )
        reader, writer = await _connect(port)
        try:
            writer.write(huge)
            await writer.drain()
            status2, headers2, body2 = await _read_response(reader, timeout=3.0)
            if protocol is HeaderTimeoutH11Protocol:
                # h11 对「不完整事件」按内置 16KiB 先报 400（uvicorn 默认处理）；
                # 完整到达的大头由本层统一 431。两路都必须拒绝并关连接。
                assert status2 in (400, HEADERS_TOO_LARGE_STATUS)
            else:
                assert status2 == HEADERS_TOO_LARGE_STATUS == 431
                assert _code(body2) == HEADERS_TOO_LARGE_CODE
                assert headers2.get("connection", "").lower() == "close"
            await _assert_eof(reader)
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except (ConnectionResetError, BrokenPipeError):  # pragma: no cover
                pass


# ---------------------------------------------------------------- P2-A：请求头原始字节（item 158）

#: 未完成 header 行（无 CRLF）：httptools 的 on_header 直到整行到达才回调，旧逻辑
#: 在解析器内部静默缓冲；h11 由内置 16KiB 不完整事件上限先拒。
_INCOMPLETE_HEADER = (
    b"GET /ok HTTP/1.1\r\nHost: localhost\r\nX-Big: "
    + b"a" * (MAX_REQUEST_HEADER_BYTES + 1024)
)


@pytest.mark.parametrize("protocol", PROTOCOLS)
async def test_incomplete_header_line_is_capped_before_parsing(
    monkeypatch: pytest.MonkeyPatch, protocol: Any
) -> None:
    """未完成的长 header 行（没有 CRLF）也受 16KiB 封顶（P2-A）。

    修复前 httptools 一个字节都不计：解析器静默缓冲到读头超时；h11 早按不完整事件
    回 400。修复后 httptools 在本次 read 收完即回 431 并关连接。
    """
    monkeypatch.setattr(settings, "server_timeout_header_seconds", 5.0)
    async with _run_uvicorn(_make_test_app(), protocol=protocol) as (_server, port):
        reader, writer = await _connect(port)
        try:
            writer.write(_INCOMPLETE_HEADER)
            await writer.drain()
            status, headers, body = await _read_response(reader, timeout=2.0)
            assert status in (HEADERS_TOO_LARGE_STATUS, 400), (status, body[:200])
            if protocol is not HeaderTimeoutH11Protocol:
                assert status == HEADERS_TOO_LARGE_STATUS == 431
                assert _code(body) == HEADERS_TOO_LARGE_CODE
            assert headers.get("connection", "").lower() == "close"
            await _assert_eof(reader)
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except (ConnectionResetError, BrokenPipeError):  # pragma: no cover
                pass


def _disable_head_scanner(monkeypatch: pytest.MonkeyPatch) -> Any:
    """变异开关：让原始字节扫描器恒 `ok`（等价于 item 158 的「只看回调/无原始封顶」）。"""
    from app.core import http_protocols

    monkeypatch.setattr(
        http_protocols._RequestHeadScanner,
        "feed",
        lambda self, data: http_protocols._SCAN_OK,
    )
    return http_protocols


async def test_mutation_raw_header_accounting_off_buffers_incomplete_line(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """变异：关掉原始字节扫描器 → 未完成 header 行不再被拒（解析器静默缓冲到读头超时）。"""
    _disable_head_scanner(monkeypatch)
    monkeypatch.setattr(settings, "server_timeout_header_seconds", 5.0)
    async with _run_uvicorn(_make_test_app()) as (_server, port):
        reader, writer = await _connect(port)
        try:
            writer.write(_INCOMPLETE_HEADER)
            await writer.drain()
            with pytest.raises(TimeoutError):
                await _read_response(reader, timeout=1.0)
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except (ConnectionResetError, BrokenPipeError):  # pragma: no cover
                pass


@pytest.mark.parametrize("protocol", PROTOCOLS)
@pytest.mark.parametrize(
    "head",
    [
        pytest.param(b"A" * 20000 + b" /ok HTTP/1.1\r\nHost: localhost\r\n\r\n", id="long-method"),
        pytest.param(b"GET /" + b"a" * 20000 + b" HTTP/1.1\r\nHost: localhost\r\n\r\n", id="long-url"),
        pytest.param(
            b"GET /ok HTTP/1.1\r\nHost: localhost\r\nX-Big: " + b"a" * 20000 + b"\r\n\r\n",
            id="long-header",
        ),
    ],
)
async def test_oversized_request_line_rejected(
    monkeypatch: pytest.MonkeyPatch, protocol: Any, head: bytes
) -> None:
    """超长方法 / URL / header 一律在读 body 前拒绝并关连接（httptools 与 h11 一致）。

    httptools 的 llhttp 对未知方法直接 400（超长方法根本到不了 ASGI）；原始字节
    扫描器对超长请求行/URL/header 统一回 431。两者都必须关闭连接。
    """
    monkeypatch.setattr(settings, "server_timeout_header_seconds", 5.0)
    async with _run_uvicorn(_make_test_app(), protocol=protocol) as (_server, port):
        status, headers, body = await _request(port, head, timeout=3.0)
        assert status in (400, HEADERS_TOO_LARGE_STATUS), (status, body[:200])
        assert headers.get("connection", "").lower() == "close"


@pytest.mark.parametrize("protocol", PROTOCOLS)
async def test_headers_near_cap_pass_and_over_cap_rejected(
    monkeypatch: pytest.MonkeyPatch, protocol: Any
) -> None:
    """16KiB 边界：接近上限的正常大 header 不误杀，超过才拒（P2-A 不制造假阳性）。"""
    monkeypatch.setattr(settings, "server_timeout_header_seconds", 5.0)
    async with _run_uvicorn(_make_test_app(), protocol=protocol) as (_server, port):
        ok_value = b"a" * (MAX_REQUEST_HEADER_BYTES - 200)
        status, _headers, body = await _request(
            port,
            b"GET /ok HTTP/1.1\r\nHost: localhost\r\nCookie: big=" + ok_value + b"\r\n\r\n",
            timeout=3.0,
        )
        assert status == 200, (status, body[:200])
        assert json.loads(body) == {"ok": True}

        over_value = b"a" * (MAX_REQUEST_HEADER_BYTES + 100)
        status2, _headers2, body2 = await _request(
            port,
            b"GET /ok HTTP/1.1\r\nHost: localhost\r\nCookie: big=" + over_value + b"\r\n\r\n",
            timeout=3.0,
        )
        assert status2 in (400, HEADERS_TOO_LARGE_STATUS), (status2, body2[:200])


# ---------------------------------------------------------------- 原始头字节精确封顶（item 161）

#: 16KiB 是「请求行首字节 → header 结束空行」的线上字节数。llhttp/h11 都会剥掉
#: header 值冒号后的前导 OWS，旧口径（回调求和）看不见这段字节，从而导致
#: 「一次 read 内完成的大白空格头」绕过上限（Codex item 161 R1）。


def _ows_head(spaces: int, *, version: bytes = b"HTTP/1.1", method: bytes = b"GET") -> bytes:
    """一条 header 值里有 `spaces` 个前导空格的请求（行本身以 CRLF 结束）。"""
    return (
        method
        + b" /ok "
        + version
        + b"\r\nHost: localhost\r\nX-Big: "
        + b" " * spaces
        + b"a\r\n\r\n"
    )


def _raw_head_bytes(spaces: int) -> int:
    return len(_ows_head(spaces))


@pytest.mark.parametrize("protocol", PROTOCOLS)
async def test_leading_ows_header_over_cap_rejected_in_one_read(
    monkeypatch: pytest.MonkeyPatch, protocol: Any
) -> None:
    """单次 read 内完成的「前导空白大头」按**原始字节**拒绝（R1-a）。"""
    monkeypatch.setattr(settings, "server_timeout_header_seconds", 5.0)
    spaces = MAX_REQUEST_HEADER_BYTES + 2048
    head = _ows_head(spaces)
    assert _raw_head_bytes(spaces) > MAX_REQUEST_HEADER_BYTES
    async with _run_uvicorn(_make_test_app(), protocol=protocol) as (_server, port):
        reader, writer = await _connect(port)
        try:
            writer.write(head)
            await writer.drain()
            status, headers, body = await _read_response(reader, timeout=3.0)
            assert status == HEADERS_TOO_LARGE_STATUS == 431, (status, body[:200])
            assert headers.get("connection", "").lower() == "close"
            await _assert_eof(reader)
        finally:
            await _close_writer(writer)


@pytest.mark.parametrize("protocol", PROTOCOLS)
async def test_leading_ows_header_over_cap_rejected_across_reads(
    monkeypatch: pytest.MonkeyPatch, protocol: Any
) -> None:
    """header 行跨 read 送达、最后一段才收齐：累计原始字节仍超限（R1-b）。"""
    monkeypatch.setattr(settings, "server_timeout_header_seconds", 5.0)
    spaces = MAX_REQUEST_HEADER_BYTES + 2048
    first = b"GET /ok HTTP/1.1\r\nHost: localhost\r\nX-Big: " + b" " * 8192
    second = b" " * (spaces - 8192) + b"a\r\n\r\n"
    assert len(first) + len(second) > MAX_REQUEST_HEADER_BYTES
    async with _run_uvicorn(_make_test_app(), protocol=protocol) as (_server, port):
        reader, writer = await _connect(port)
        try:
            writer.write(first)
            await writer.drain()
            await asyncio.sleep(0.05)
            writer.write(second)
            await writer.drain()
            status, headers, body = await _read_response(reader, timeout=3.0)
            assert status == HEADERS_TOO_LARGE_STATUS == 431, (status, body[:200])
            assert headers.get("connection", "").lower() == "close"
            await _assert_eof(reader)
        finally:
            await _close_writer(writer)


@pytest.mark.parametrize("protocol", PROTOCOLS)
@pytest.mark.parametrize("version", [b"HTTP/1.1", b"HTTP/1.0"])
async def test_leading_ows_header_near_cap_still_passes(
    monkeypatch: pytest.MonkeyPatch, protocol: Any, version: bytes
) -> None:
    """原始字节压在 16KiB 以内的前导空白头不得误杀（HTTP/1.1 与 1.0）。"""
    monkeypatch.setattr(settings, "server_timeout_header_seconds", 5.0)
    spaces = MAX_REQUEST_HEADER_BYTES - 100
    head = _ows_head(spaces, version=version)
    assert _raw_head_bytes(spaces) < MAX_REQUEST_HEADER_BYTES
    async with _run_uvicorn(_make_test_app(), protocol=protocol) as (_server, port):
        status, _headers, body = await _request(port, head, timeout=3.0)
        assert status == 200, (status, body[:200])
        assert json.loads(body) == {"ok": True}


@pytest.mark.parametrize("protocol", PROTOCOLS)
async def test_pipelined_next_request_ows_header_rejected_after_response(
    monkeypatch: pytest.MonkeyPatch, protocol: Any
) -> None:
    """上一请求响应已完成后，同连接下一请求的前导空白大头仍 431（R1-c）。"""
    monkeypatch.setattr(settings, "server_timeout_header_seconds", 5.0)
    async with _run_uvicorn(_make_test_app(), protocol=protocol) as (_server, port):
        reader, writer = await _connect(port)
        try:
            writer.write(b"GET /ok HTTP/1.1\r\nHost: localhost\r\n\r\n")
            await writer.drain()
            status1, _headers1, body1 = await _read_response(reader, timeout=3.0)
            assert status1 == 200, (status1, body1[:200])

            writer.write(_ows_head(MAX_REQUEST_HEADER_BYTES + 4096))
            await writer.drain()
            status2, headers2, body2 = await _read_response(reader, timeout=3.0)
            assert status2 == HEADERS_TOO_LARGE_STATUS == 431, (status2, body2[:200])
            assert headers2.get("connection", "").lower() == "close"
            await _assert_eof(reader)
        finally:
            await _close_writer(writer)


@pytest.mark.parametrize("protocol", PROTOCOLS)
async def test_same_read_pipelined_ows_header_cannot_bypass(
    monkeypatch: pytest.MonkeyPatch, protocol: Any
) -> None:
    """同一条 write 里「合法请求 A + 前导空白大头 B」：整条 read 被拒，B 绝不放行。

    扫描器在喂解析器**之前**扫完整条 read：A、B 同 read 时 A 也不会先被处理
    （两端一致），客户端拿到 431 + 连接关闭，绝拿不到 B 的成功响应。
    """
    monkeypatch.setattr(settings, "server_timeout_header_seconds", 5.0)
    first = b"GET /ok HTTP/1.1\r\nHost: localhost\r\n\r\n"
    second = _ows_head(MAX_REQUEST_HEADER_BYTES + 4096)
    async with _run_uvicorn(_make_test_app(), protocol=protocol) as (_server, port):
        reader, writer = await _connect(port)
        try:
            writer.write(first + second)
            await writer.drain()
            raw, eof = await _read_raw_until_eof(reader, timeout=3.0)
            assert eof, raw[:200]
            assert b"HTTP/1.1 200" not in raw, raw[:200]
            assert b"HTTP/1.1 431" in raw, raw[:200]
        finally:
            await _close_writer(writer)


@pytest.mark.parametrize("protocol", PROTOCOLS)
async def test_body_tail_and_ows_header_same_read_cannot_bypass(
    monkeypatch: pytest.MonkeyPatch, protocol: Any
) -> None:
    """上一条 body 尾 + 下一条前导空白大头同 read：大头仍被拒（R1-d）。

    扫描器按 `Content-Length` 跳过 body，body 里的字节不会被当成下一头的边界；
    同 read 的超大头也没有机会被放行。
    """
    monkeypatch.setattr(settings, "server_timeout_header_seconds", 5.0)
    body = b"XXXX"
    first = (
        b"POST /echo HTTP/1.1\r\nHost: localhost\r\nContent-Length: 4\r\n\r\n" + body
    )
    second = _ows_head(MAX_REQUEST_HEADER_BYTES + 4096)
    async with _run_uvicorn(_make_test_app(), protocol=protocol) as (_server, port):
        reader, writer = await _connect(port)
        try:
            writer.write(first + second)
            await writer.drain()
            raw, eof = await _read_raw_until_eof(reader, timeout=3.0)
            assert eof, raw[:200]
            assert b"HTTP/1.1 200" not in raw, raw[:200]
            assert b"HTTP/1.1 431" in raw, raw[:200]
        finally:
            await _close_writer(writer)


@pytest.mark.parametrize("protocol", PROTOCOLS)
async def test_chunked_ows_header_over_cap_rejected_before_411(
    monkeypatch: pytest.MonkeyPatch, protocol: Any
) -> None:
    """chunked 请求的头段同样先按原始字节封顶（431，早于 body 层的 411）。"""
    monkeypatch.setattr(settings, "server_timeout_header_seconds", 5.0)
    head = (
        b"POST /echo HTTP/1.1\r\nHost: localhost\r\nTransfer-Encoding: chunked\r\n"
        b"X-Big: " + b" " * (MAX_REQUEST_HEADER_BYTES + 1024) + b"a\r\n\r\n"
        b"0\r\n\r\n"
    )
    async with _run_uvicorn(_make_test_app(), protocol=protocol) as (_server, port):
        reader, writer = await _connect(port)
        try:
            writer.write(head)
            await writer.drain()
            status, headers, body = await _read_response(reader, timeout=3.0)
            assert status == HEADERS_TOO_LARGE_STATUS == 431, (status, body[:200])
            assert headers.get("connection", "").lower() == "close"
        finally:
            await _close_writer(writer)


async def test_mutation_offsets_off_lets_single_read_ows_header_through(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """变异：关掉原始字节扫描器 → 单 read 的前导空白大头 200（旧口径绕过 16KiB）。"""
    _disable_head_scanner(monkeypatch)
    monkeypatch.setattr(settings, "server_timeout_header_seconds", 5.0)
    async with _run_uvicorn(_make_test_app()) as (_server, port):
        status, _headers, body = await _request(
            port, _ows_head(MAX_REQUEST_HEADER_BYTES + 2048), timeout=3.0
        )
        assert status == 200, (status, body[:200])


async def test_mutation_h11_scanner_off_lets_ows_header_through(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """变异：h11 也关掉扫描器 → 前导空白大头 200（证明 h11 的封顶同样靠扫描器）。"""
    _disable_head_scanner(monkeypatch)
    monkeypatch.setattr(settings, "server_timeout_header_seconds", 5.0)
    async with _run_uvicorn(
        _make_test_app(), protocol=HeaderTimeoutH11Protocol
    ) as (_server, port):
        status, _headers, body = await _request(
            port, _ows_head(MAX_REQUEST_HEADER_BYTES + 2048), timeout=3.0
        )
        assert status == 200, (status, body[:200])


def _exact_wire_head(wire_bytes: int, *, path: bytes = b"/ok") -> bytes:
    """构造线上字节数**恰好** `wire_bytes` 的 GET 请求头（不含 body）。"""
    skeleton = b"GET " + path + b" HTTP/1.1\r\nHost: x\r\nX: \r\n\r\n"
    filler = wire_bytes - len(skeleton)
    assert filler >= 0
    return (
        b"GET "
        + path
        + b" HTTP/1.1\r\nHost: x\r\nX: "
        + b"a" * filler
        + b"\r\n\r\n"
    )


def _exact_wire_head_with_body(wire_bytes: int) -> bytes:
    """同上，但请求带 `Content-Length: 4`（body 尾与下一请求同 read 用）。"""
    skeleton = (
        b"POST /echo HTTP/1.1\r\nHost: x\r\nContent-Length: 4\r\nX: \r\n\r\n"
    )
    filler = wire_bytes - len(skeleton)
    assert filler >= 0
    return (
        b"POST /echo HTTP/1.1\r\nHost: x\r\nContent-Length: 4\r\nX: "
        + b"a" * filler
        + b"\r\n\r\n"
    )


async def _split_head_pipeline(port: int, wire_bytes: int) -> tuple[int, int | None]:
    """A 的结束空行 `\r` 与 `\n` 分两条 read；`\n` 与 pipelined B 一起到达。

    返回 `(A 的状态码, B 的状态码或 None)`；正常路径两者都是 200，被拒时 B 可能读不到。
    """
    first = _exact_wire_head(wire_bytes)
    second = b"GET /ok HTTP/1.1\r\nHost: x\r\n\r\n"
    reader, writer = await _connect(port)
    try:
        writer.write(first[:-1])
        await writer.drain()
        await asyncio.sleep(0.05)
        writer.write(b"\n" + second)
        await writer.drain()
        status_a, _headers_a, _body_a = await _read_response(reader, timeout=3.0)
        try:
            status_b, _headers_b, _body_b = await _read_response(reader, timeout=3.0)
        except EOFError:
            status_b = None
        return status_a, status_b
    finally:
        await _close_writer(writer)


def _dense_headers(count: int, *, with_space: bool) -> bytes:
    template = b"X-%d: v\r\n" if with_space else b"X-%d:v\r\n"
    return b"".join(template % index for index in range(1, count + 1))


def _dense_head(count: int, *, with_space: bool) -> bytes:
    return (
        b"GET /ok HTTP/1.1\r\nHost: x\r\n"
        + _dense_headers(count, with_space=with_space)
        + b"\r\n"
    )


# ---------------------------------------------------------------- P2-A：结束空行跨 read（item 161 R3）


@pytest.mark.parametrize("protocol", PROTOCOLS)
@pytest.mark.parametrize("wire_bytes", [16_382, 16_383, 16_384])
async def test_header_blank_line_split_across_reads_with_pipeline(
    monkeypatch: pytest.MonkeyPatch, protocol: Any, wire_bytes: int
) -> None:
    """P2-A：A 的结束空行 `\r` 落在第一条 read、`\n` 与 pipelined B 同 read → A 仍 200。

    修复前 httptools 的切段把 B 的请求行算进 A 的头段（差一个 read 的 CRLF），
    16,382/3/4B 的合法 A 被误 431；不 pipelined 或无 B 时反而 200。
    """
    monkeypatch.setattr(settings, "server_timeout_header_seconds", 5.0)
    async with _run_uvicorn(_make_test_app(), protocol=protocol) as (_server, port):
        assert await _split_head_pipeline(port, wire_bytes) == (200, 200)


@pytest.mark.parametrize("protocol", PROTOCOLS)
@pytest.mark.parametrize("wire_bytes", [16_382, 16_384])
async def test_header_blank_line_split_across_reads_with_body_and_pipeline(
    monkeypatch: pytest.MonkeyPatch, protocol: Any, wire_bytes: int
) -> None:
    """带 body 的同款复现：空行 CR 跨 read、body 尾 + 下一请求头在后一条 read。"""
    monkeypatch.setattr(settings, "server_timeout_header_seconds", 5.0)
    first = _exact_wire_head_with_body(wire_bytes)
    second = b"GET /ok HTTP/1.1\r\nHost: x\r\n\r\n"
    body = b"XXXX"
    async with _run_uvicorn(_make_test_app(), protocol=protocol) as (_server, port):
        reader, writer = await _connect(port)
        try:
            writer.write(first[:-1])
            await writer.drain()
            await asyncio.sleep(0.05)
            writer.write(b"\n" + body + second)
            await writer.drain()
            status_a, _headers_a, body_a = await _read_response(reader, timeout=3.0)
            status_b, _headers_b, body_b = await _read_response(reader, timeout=3.0)
            assert status_a == 200, (status_a, body_a[:200])
            assert json.loads(body_a) == {"len": len(body)}
            assert status_b == 200, (status_b, body_b[:200])
        finally:
            await _close_writer(writer)


# ---------------------------------------------------------------- P2-B：无空格 header 不得误 431（item 161 R3）


@pytest.mark.parametrize("protocol", PROTOCOLS)
async def test_no_space_headers_near_cap_pass(
    monkeypatch: pytest.MonkeyPatch, protocol: Any
) -> None:
    """P2-B：1600 条 `X-<i>:v`（冒号后无空格）线上 ~14.9KB < 16KiB → 200。

    修复前回调计数假设 `": "`（每行多算 1B）→ 14,927B 被误 431；raw 口径只看
    线上字节，无空格/带空格/混合都按真实长度判。
    """
    monkeypatch.setattr(settings, "server_timeout_header_seconds", 5.0)
    head = _dense_head(1600, with_space=False)
    assert MAX_REQUEST_HEADER_BYTES - 4096 < len(head) < MAX_REQUEST_HEADER_BYTES
    async with _run_uvicorn(_make_test_app(), protocol=protocol) as (_server, port):
        status, _headers, body = await _request(port, head, timeout=3.0)
        assert status == 200, (status, body[:200])
        assert json.loads(body) == {"ok": True}


@pytest.mark.parametrize("protocol", PROTOCOLS)
async def test_space_headers_same_count_over_cap_rejected(
    monkeypatch: pytest.MonkeyPatch, protocol: Any
) -> None:
    """同数量带空格的 header 线上 16.5KB > 16KiB → 431（真超限仍拒）。"""
    monkeypatch.setattr(settings, "server_timeout_header_seconds", 5.0)
    head = _dense_head(1600, with_space=True)
    assert len(head) > MAX_REQUEST_HEADER_BYTES
    async with _run_uvicorn(_make_test_app(), protocol=protocol) as (_server, port):
        status, headers, body = await _request(port, head, timeout=3.0)
        assert status == HEADERS_TOO_LARGE_STATUS == 431, (status, body[:200])
        assert headers.get("connection", "").lower() == "close"


@pytest.mark.parametrize("protocol", PROTOCOLS)
async def test_mixed_dense_headers_under_cap_pass(
    monkeypatch: pytest.MonkeyPatch, protocol: Any
) -> None:
    """无空格/带空格混合、线上 < 16KiB → 200（raw 口径不偏）。"""
    monkeypatch.setattr(settings, "server_timeout_header_seconds", 5.0)
    head = (
        b"GET /ok HTTP/1.1\r\nHost: x\r\n"
        + _dense_headers(700, with_space=False)
        + _dense_headers(700, with_space=True)
        + b"\r\n"
    )
    assert len(head) < MAX_REQUEST_HEADER_BYTES
    async with _run_uvicorn(_make_test_app(), protocol=protocol) as (_server, port):
        status, _headers, body = await _request(port, head, timeout=3.0)
        assert status == 200, (status, body[:200])


async def test_mutation_callback_count_cap_rejects_no_space_headers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """变异：把 raw 判据换回回调累计（`len(name)+len(value)+4`）→ 14.9KB 误 431。"""
    from app.core import http_protocols

    def legacy_callback_cap(raw_head: bytes, wire_bytes: int) -> bool:
        lines = raw_head.split(b"\r\n")
        counted = len(lines[0]) + 2
        for line in lines[1:]:
            name, separator, value = line.partition(b":")
            if separator:
                counted += len(name) + len(value.strip()) + 4
        return counted > MAX_REQUEST_HEADER_BYTES

    monkeypatch.setattr(http_protocols, "_header_wire_too_large", legacy_callback_cap)
    monkeypatch.setattr(settings, "server_timeout_header_seconds", 5.0)
    head = _dense_head(1600, with_space=False)
    async with _run_uvicorn(_make_test_app()) as (_server, port):
        status, _headers, _body = await _request(port, head, timeout=3.0)
        assert status == HEADERS_TOO_LARGE_STATUS == 431


# ---------------------------------------------------------------- P2-C：chunked 早拒 / 前导空行（item 161 R3）

_CHUNKED_POST = (
    b"POST /echo HTTP/1.1\r\nHost: x\r\nTransfer-Encoding: chunked\r\n\r\n"
)


async def _burst_and_capture(
    port: int, payload: bytes, *, timeout: float = 2.0
) -> tuple[bytes, bool, float]:
    """一次性写 `payload` 并读回：连接被 RST/关闭时返回已读字节与标记，不抛异常。

    攻击形态（数 MB 空行 / chunk burst）下服务端在读完 payload 前就关连接，TCP 可能
    用 RST 丢弃尚未读走的响应；这同样代表「被拒且没有处理后续字节」，测试据
    `(bytes, reset, elapsed)` 判断。
    """
    reader, writer = await _connect(port)
    started = time.monotonic()
    chunks: list[bytes] = []
    reset = False
    try:
        try:
            writer.write(payload)
            await writer.drain()
        except (ConnectionError, RuntimeError):
            reset = True
        while True:
            remaining = timeout - (time.monotonic() - started)
            if remaining <= 0:
                break
            try:
                chunk = await asyncio.wait_for(reader.read(65536), remaining)
            except TimeoutError:
                break
            except ConnectionError:
                reset = True
                break
            if not chunk:
                break
            chunks.append(chunk)
    finally:
        await _close_writer(writer)
    return b"".join(chunks), reset, time.monotonic() - started


@pytest.mark.parametrize("protocol", PROTOCOLS)
async def test_chunked_request_rejected_411_before_body(
    monkeypatch: pytest.MonkeyPatch, protocol: Any
) -> None:
    """chunked 头收齐即 411 `request.chunked_not_allowed`，一个 chunk 帧都不读。"""
    from app.core.http_protocols import (
        CHUNKED_NOT_ALLOWED_CODE,
        CHUNKED_NOT_ALLOWED_STATUS,
    )

    monkeypatch.setattr(settings, "server_timeout_header_seconds", 5.0)
    async with _run_uvicorn(_make_test_app(), protocol=protocol) as (_server, port):
        reader, writer = await _connect(port)
        try:
            writer.write(_CHUNKED_POST)
            await writer.drain()
            started = time.monotonic()
            status, headers, body = await _read_response(reader, timeout=2.0)
            elapsed = time.monotonic() - started
            assert status == CHUNKED_NOT_ALLOWED_STATUS == 411, (status, body[:200])
            assert _code(body) == CHUNKED_NOT_ALLOWED_CODE
            assert headers.get("connection", "").lower() == "close"
            assert elapsed < 0.5, elapsed
            await _assert_eof(reader)
        finally:
            await _close_writer(writer)


@pytest.mark.parametrize("protocol", PROTOCOLS)
@pytest.mark.parametrize(
    "frames",
    [
        pytest.param(b"".join(b"1\r\nX\r\n" for _ in range(85_000)), id="85k-1B"),
        pytest.param(
            b"".join(b"10\r\nxxxxxxxxxxxxxxxx\r\n" for _ in range(140_000)),
            id="2.3MB-small",
        ),
    ],
)
async def test_chunked_body_burst_rejected_fast(
    monkeypatch: pytest.MonkeyPatch, protocol: Any, frames: bytes
) -> None:
    """85k × 1B / 2.3MB 小 chunk burst：头收齐即 411，耗时与普通请求同量级。

    修复前逐帧喂解析器：249KB 单 burst 40.8ms、2.3MB 1,039ms（~9–12× 放大）。
    """
    from app.core.http_protocols import CHUNKED_NOT_ALLOWED_STATUS

    monkeypatch.setattr(settings, "server_timeout_header_seconds", 5.0)
    payload = _CHUNKED_POST + frames + b"0\r\n\r\n"
    async with _run_uvicorn(_make_test_app(), protocol=protocol) as (_server, port):
        raw, reset, elapsed = await _burst_and_capture(port, payload)
        assert CHUNKED_NOT_ALLOWED_STATUS == 411
        assert raw.startswith(b"HTTP/1.1 411") or reset, (raw[:200], reset)
        assert b"HTTP/1.1 200" not in raw
        assert elapsed < 1.0, elapsed


async def test_mutation_chunked_early_reject_off_parses_frames(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """变异：关掉 chunked 早拒（扫描器与解析器两道防线都拆掉）→ 逐帧读 body 回 200。"""
    from app.core import http_protocols

    original_inspect = http_protocols._inspect_raw_head

    def inspect_without_chunked(raw: bytes) -> tuple[bool, int, bool]:
        _chunked, length, upgrade = original_inspect(raw)
        return False, length, upgrade

    monkeypatch.setattr(http_protocols, "_inspect_raw_head", inspect_without_chunked)
    monkeypatch.setattr(
        http_protocols, "_headers_have_chunked", lambda headers: False
    )
    monkeypatch.setattr(settings, "server_timeout_header_seconds", 5.0)
    payload = _CHUNKED_POST + b"4\r\nXXXX\r\n0\r\n\r\n"
    async with _run_uvicorn(_make_test_app()) as (_server, port):
        reader, writer = await _connect(port)
        try:
            writer.write(payload)
            await writer.drain()
            status, _headers, body = await _read_response(reader, timeout=2.0)
            assert status == 200, (status, body[:200])
            assert json.loads(body) == {"len": 4}
        finally:
            await _close_writer(writer)


@pytest.mark.parametrize("protocol", PROTOCOLS)
async def test_rejected_requests_never_reach_the_app(
    monkeypatch: pytest.MonkeyPatch, protocol: Any
) -> None:
    """超限头 / chunked 在协议层拒绝，handler 一次都不执行（不等建 cycle 后才拒）。"""
    monkeypatch.setattr(settings, "server_timeout_header_seconds", 5.0)
    app = FastAPI()
    hits: list[str] = []

    @app.get("/ok")
    async def ok() -> dict[str, bool]:
        hits.append("ok")
        return {"ok": True}

    @app.post("/echo")
    async def echo() -> dict[str, bool]:
        hits.append("echo")
        return {"ok": True}

    async with _run_uvicorn(app, protocol=protocol) as (_server, port):
        status, _headers, _body = await _request(
            port, _exact_wire_head(MAX_REQUEST_HEADER_BYTES + 1), timeout=3.0
        )
        assert status == HEADERS_TOO_LARGE_STATUS == 431, status
        status2, _headers2, _body2 = await _request(port, _CHUNKED_POST, timeout=3.0)
        assert status2 == 411, status2
    assert hits == []


@pytest.mark.parametrize("protocol", PROTOCOLS)
@pytest.mark.parametrize("blank_lines", [1, 8])
async def test_leading_blank_lines_within_limit(
    monkeypatch: pytest.MonkeyPatch, protocol: Any, blank_lines: int
) -> None:
    """≤8 个合法前导空行：httptools（llhttp）照常 200；h11 自身按非法请求行 400。

    h11 不接受请求行前的空行（`maybe_read_request_line` 直接判非法），本层不改变
    它的严格性；两端一致的是「超限快速 431」与「数 MB 空行不再拖到读头超时」。
    """
    monkeypatch.setattr(settings, "server_timeout_header_seconds", 5.0)
    request = (
        b"\r\n" * blank_lines + b"GET /ok HTTP/1.1\r\nHost: x\r\n\r\n"
    )
    async with _run_uvicorn(_make_test_app(), protocol=protocol) as (_server, port):
        status, headers, body = await _request(port, request, timeout=3.0)
        if protocol is HeaderTimeoutH11Protocol:
            assert status == 400, (status, body[:200])
            assert headers.get("connection", "").lower() == "close"
        else:
            assert status == 200, (status, body[:200])
            assert json.loads(body) == {"ok": True}


@pytest.mark.parametrize("protocol", PROTOCOLS)
async def test_too_many_leading_blank_lines_rejected_431(
    monkeypatch: pytest.MonkeyPatch, protocol: Any
) -> None:
    """9 个前导空行（> `MAX_LEADING_BLANK_LINES = 8`）→ 431。"""
    monkeypatch.setattr(settings, "server_timeout_header_seconds", 5.0)
    request = b"\r\n" * 9 + b"GET /ok HTTP/1.1\r\nHost: x\r\n\r\n"
    async with _run_uvicorn(_make_test_app(), protocol=protocol) as (_server, port):
        status, headers, body = await _request(port, request, timeout=3.0)
        assert status == HEADERS_TOO_LARGE_STATUS == 431, (status, body[:200])
        assert headers.get("connection", "").lower() == "close"


@pytest.mark.parametrize("protocol", PROTOCOLS)
async def test_megabyte_of_leading_blank_lines_rejected_fast(
    monkeypatch: pytest.MonkeyPatch, protocol: Any
) -> None:
    """数 MB 前导空行：快速 431，不拖到读头超时（修复前 2MB 空行烧满一核 ~5s）。"""
    monkeypatch.setattr(settings, "server_timeout_header_seconds", 2.0)
    blanks = b"\r\n" * (1024 * 1024)
    async with _run_uvicorn(_make_test_app(), protocol=protocol) as (_server, port):
        raw, reset, elapsed = await _burst_and_capture(port, blanks)
        assert raw.startswith(b"HTTP/1.1 431") or reset, (raw[:200], reset)
        assert b"HTTP/1.1 200" not in raw
        assert elapsed < 1.5, elapsed


async def test_mutation_leading_blank_limit_off_accepts_excess(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """变异：把前导空行条数/字节上限调成无限 → 9 行空行被放行（httptools 200）。"""
    from app.core import http_protocols

    monkeypatch.setattr(http_protocols, "MAX_LEADING_BLANK_LINES", 10**6)
    monkeypatch.setattr(http_protocols, "MAX_LEADING_BLANK_BYTES", 10**9)
    monkeypatch.setattr(settings, "server_timeout_header_seconds", 5.0)
    request = b"\r\n" * 9 + b"GET /ok HTTP/1.1\r\nHost: x\r\n\r\n"
    async with _run_uvicorn(_make_test_app()) as (_server, port):
        status, _headers, body = await _request(port, request, timeout=3.0)
        assert status == 200, (status, body[:200])


# ---------------------------------------------------------------- P2-1/P2-2：pipelined / 在途响应（item 158）


def _cookie_request(
    cookie_len: int, *, method: bytes = b"GET", path: bytes = b"/ok"
) -> bytes:
    return (
        method
        + b" "
        + path
        + b" HTTP/1.1\r\nHost: localhost\r\nCookie: big="
        + b"a" * cookie_len
        + b"\r\n\r\n"
    )


async def _read_raw_until_eof(
    reader: asyncio.StreamReader, *, timeout: float = 3.0
) -> tuple[bytes, bool]:
    """读到 EOF（或超时）；返回 (原始字节, 是否收到 EOF)。"""
    chunks: list[bytes] = []
    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return b"".join(chunks), False
        try:
            chunk = await asyncio.wait_for(reader.read(65536), remaining)
        except TimeoutError:
            return b"".join(chunks), False
        if not chunk:
            return b"".join(chunks), True
        chunks.append(chunk)


async def _close_writer(writer: asyncio.StreamWriter) -> None:
    writer.close()
    try:
        await writer.wait_closed()
    except (ConnectionResetError, BrokenPipeError):  # pragma: no cover
        pass


async def _read_raw_tolerating_reset(
    reader: asyncio.StreamReader, *, timeout: float = 3.0
) -> tuple[bytes, bool, bool]:
    """读回原始字节直到 EOF/超时/连接重置：返回 `(bytes, eof, reset)`。

    大 payload 下服务端可能先关连接、内核用 RST 丢掉未读走的响应（同
    `_burst_and_capture` 的说明）；RST 与「读到 431 后 EOF」都代表拒绝。
    """
    chunks: list[bytes] = []
    started = time.monotonic()
    while True:
        remaining = timeout - (time.monotonic() - started)
        if remaining <= 0:
            return b"".join(chunks), False, False
        try:
            chunk = await asyncio.wait_for(reader.read(65536), remaining)
        except TimeoutError:
            return b"".join(chunks), False, False
        except ConnectionError:
            return b"".join(chunks), False, True
        if not chunk:
            return b"".join(chunks), True, False
        chunks.append(chunk)


@pytest.mark.parametrize("protocol", PROTOCOLS)
async def test_two_large_header_requests_in_one_write_both_ok(
    monkeypatch: pytest.MonkeyPatch, protocol: Any
) -> None:
    """P2-1：两条各 9KB Cookie 的完整请求一次 write → 200/200（不得误 431）。

    修复前 `_account_raw_header_bytes` 把整条 read（≈18.5KB）都记到最后一个报文的
    头段（`was_open and header_section_open` 在 message_complete 后都为真），
    第一条就被 431、连接关闭。修复后只计当前报文头段。
    """
    monkeypatch.setattr(settings, "server_timeout_header_seconds", 5.0)
    request = _cookie_request(9 * 1024)
    assert len(request) < MAX_REQUEST_HEADER_BYTES  # 单条合法，合计超限才是旧 bug
    async with _run_uvicorn(_make_test_app(), protocol=protocol) as (_server, port):
        reader, writer = await _connect(port)
        try:
            writer.write(request + request)
            await writer.drain()
            status1, _headers1, body1 = await _read_response(reader, timeout=3.0)
            status2, _headers2, body2 = await _read_response(reader, timeout=3.0)
            assert (status1, status2) == (200, 200), (status1, status2)
            assert json.loads(body1) == {"ok": True}
            assert json.loads(body2) == {"ok": True}
        finally:
            await _close_writer(writer)


@pytest.mark.parametrize("protocol", PROTOCOLS)
async def test_many_pipelined_requests_in_one_write_all_ok(
    monkeypatch: pytest.MonkeyPatch, protocol: Any
) -> None:
    """P2-1：24 条 ~1KB 请求一次 write → 200×24（旧逻辑一条 431 + 其余 EOF）。"""
    monkeypatch.setattr(settings, "server_timeout_header_seconds", 5.0)
    count = 24
    request = _cookie_request(1000)
    async with _run_uvicorn(_make_test_app(), protocol=protocol) as (_server, port):
        reader, writer = await _connect(port)
        try:
            writer.write(request * count)
            await writer.drain()
            for index in range(count):
                status, _headers, body = await _read_response(reader, timeout=5.0)
                assert status == 200, (index, status)
                assert json.loads(body) == {"ok": True}
        finally:
            await _close_writer(writer)


@pytest.mark.parametrize("protocol", PROTOCOLS)
async def test_previous_body_tail_and_next_header_in_one_read_not_431(
    monkeypatch: pytest.MonkeyPatch, protocol: Any
) -> None:
    """P2-1：上一条请求的 body 尾 + 下一条请求的头同 read 不误杀（双双 200）。

    修复前原始累计 = 整条 read 减 on_body 字节 = 两条请求的头之和（≈18.5KB）→ 431。
    """
    monkeypatch.setattr(settings, "server_timeout_header_seconds", 5.0)
    body = b"b" * (9 * 1024)
    first = (
        b"POST /echo HTTP/1.1\r\nHost: localhost\r\nCookie: big="
        + b"a" * (9 * 1024)
        + f"\r\nContent-Length: {len(body)}\r\n\r\n".encode()
        + body
    )
    second = _cookie_request(9 * 1024)
    async with _run_uvicorn(_make_test_app(), protocol=protocol) as (_server, port):
        reader, writer = await _connect(port)
        try:
            writer.write(first + second)
            await writer.drain()
            status1, _headers1, body1 = await _read_response(reader, timeout=3.0)
            status2, _headers2, body2 = await _read_response(reader, timeout=3.0)
            assert (status1, status2) == (200, 200), (status1, status2)
            assert json.loads(body1) == {"len": len(body)}
            assert json.loads(body2) == {"ok": True}
        finally:
            await _close_writer(writer)


async def test_mutation_head_budget_off_by_three_reintroduces_false_431(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """变异：头块预算少 3B（等价于旧切段漏看跨 read 的 CRLF 尾）→ 16,383B 合法头变 431。

    P2-A 的行为用例是 `test_header_blank_line_split_across_reads_with_pipeline`；
    这里把有界块扫描器的预算改小，验证该用例确实能抓住「结束空行跨 read」回归。
    """
    from app.core import http_protocols

    monkeypatch.setattr(
        http_protocols,
        "_head_block_budget",
        lambda blank_bytes: http_protocols.MAX_REQUEST_HEADER_BYTES - blank_bytes - 3,
    )
    monkeypatch.setattr(settings, "server_timeout_header_seconds", 5.0)
    async with _run_uvicorn(_make_test_app()) as (_server, port):
        status, _second = await _split_head_pipeline(port, 16_383)
        assert status == HEADERS_TOO_LARGE_STATUS == 431, status


@pytest.mark.parametrize("protocol", PROTOCOLS)
async def test_pipelined_oversized_header_does_not_inject_431_into_in_flight_response(
    monkeypatch: pytest.MonkeyPatch, protocol: Any
) -> None:
    """P2-2：req1（慢响应）在途时收到 req2 真超限头 → 不得把裸 431 写成第一条响应。

    修复前 httptools 在 req2 的 on_header / 原始字节阶段直接 `_write_and_close(431)`，
    req1 尚未写出的 200 被顶掉（客户端只看到一条张冠李戴的 431）。修复后与读头超时
    同口径：有别的在途请求/响应只关连接、不写协议层响应。h11 在 req1 完成后才解析
    req2，可以合法地先回完整 200、再回 431。
    """
    monkeypatch.setattr(settings, "server_timeout_header_seconds", 5.0)
    app = _make_test_app()
    state = app.state.test
    state.slow_target = 1
    async with _run_uvicorn(app, protocol=protocol) as (_server, port):
        reader, writer = await _connect(port)
        try:
            writer.write(b"GET /slow HTTP/1.1\r\nHost: localhost\r\n\r\n")
            await writer.drain()
            await asyncio.wait_for(state.slow_started.wait(), 3.0)
            writer.write(
                b"GET /ok HTTP/1.1\r\nHost: localhost\r\nX-Big: "
                + b"a" * (MAX_REQUEST_HEADER_BYTES + 1024)
                + b"\r\n\r\n"
            )
            await writer.drain()
            # httptools 在数据到达时立即拒绝并关连接；h11 要等 req1 响应完成后才解析
            # req2。给两端各自留出推进窗口后释放慢 handler。
            await asyncio.sleep(0.2)
            state.slow_release.set()
            raw, eof = await _read_raw_until_eof(reader, timeout=3.0)
            assert eof, raw[:200]
            first = raw.find(b"HTTP/1.1 ")
            if first < 0:
                assert raw == b"", raw[:200]
            else:
                assert raw[first : first + 12] == b"HTTP/1.1 200", raw[:300]
                injected = raw.find(b"HTTP/1.1 431")
                if injected >= 0:
                    body_marker = b'{"slow":true}'
                    body_at = raw.find(body_marker, first)
                    assert body_at >= 0, raw[:300]
                    assert injected >= body_at + len(body_marker), raw[:300]
        finally:
            state.slow_release.set()
            await _close_writer(writer)


@pytest.mark.parametrize("protocol", PROTOCOLS)
async def test_pipelined_upgrade_during_inflight_response_keeps_first_200(
    monkeypatch: pytest.MonkeyPatch, protocol: Any
) -> None:
    """P3-1：慢请求 A 的响应在途时 pipelined 的 WS 升级 B 不得吃掉 A 的 200。

    h11 把 B 的 Request 缓在 PAUSED（A 的响应未完成，解析器还没轮到 B）。旧
    fail-closed 在 B 到达的同一条 read 里就判「扫描器说升级、解析器还没升级」
    并直接关连接，A 尚未写出的 200 丢失（base `e2cddcec` 与原生 uvicorn h11
    都是先 200 再 101）。修复后 h11 等响应完成、解析器处理完缓冲再判，A 的
    200 完整保留；httptools 解析器不等在途响应，101 会先于 A 的 200 到达
    （uvicorn 自身语义，见 docs/security.md 协议例外），这里只断言两者都在。
    """
    monkeypatch.setattr(settings, "server_timeout_header_seconds", 5.0)
    handshake = (
        b"GET /ws HTTP/1.1\r\nHost: localhost\r\nUpgrade: websocket\r\n"
        b"Connection: Upgrade\r\nSec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n"
        b"Sec-WebSocket-Version: 13\r\n\r\n"
    )
    app = _make_test_app()
    state = app.state.test
    state.slow_target = 1
    async with _run_uvicorn(app, protocol=protocol) as (_server, port):
        reader, writer = await _connect(port)
        try:
            writer.write(b"GET /slow HTTP/1.1\r\nHost: localhost\r\n\r\n")
            await writer.drain()
            await asyncio.wait_for(state.slow_started.wait(), 3.0)
            writer.write(handshake)
            await writer.drain()
            await asyncio.sleep(0.2)  # 让 B 落到本协议的缓冲/解析器
            state.slow_release.set()
            raw, _eof = await _read_raw_until_eof(reader, timeout=2.0)
        finally:
            state.slow_release.set()
            await _close_writer(writer)
        pos_200 = raw.find(b"HTTP/1.1 200")
        pos_101 = raw.find(b"HTTP/1.1 101")
        assert pos_200 >= 0, raw[:300]
        assert pos_101 >= 0, raw[:300]
        if protocol is HeaderTimeoutH11Protocol:
            assert pos_200 < pos_101, raw[:300]


async def test_mutation_large_header_reject_ignores_in_flight_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """变异：去掉「431 看其它在途响应」的检查 → 在途慢请求的 200 被裸 431 顶掉。"""
    from app.core import http_protocols

    monkeypatch.setattr(
        http_protocols, "_foreign_in_flight_cycles", lambda protocol, own: []
    )
    monkeypatch.setattr(settings, "server_timeout_header_seconds", 5.0)
    app = _make_test_app()
    state = app.state.test
    state.slow_target = 1
    async with _run_uvicorn(app) as (_server, port):
        reader, writer = await _connect(port)
        try:
            writer.write(b"GET /slow HTTP/1.1\r\nHost: localhost\r\n\r\n")
            await writer.drain()
            await asyncio.wait_for(state.slow_started.wait(), 3.0)
            writer.write(
                b"GET /ok HTTP/1.1\r\nHost: localhost\r\nX-Big: "
                + b"a" * (MAX_REQUEST_HEADER_BYTES + 1024)
                + b"\r\n\r\n"
            )
            await writer.drain()
            raw, eof = await _read_raw_until_eof(reader, timeout=2.0)
            assert eof, raw[:200]
            assert raw.startswith(b"HTTP/1.1 431"), raw[:200]
        finally:
            state.slow_release.set()
            await _close_writer(writer)


@pytest.mark.parametrize("protocol", PROTOCOLS)
async def test_oversized_websocket_handshake_rejected_without_keyerror(
    monkeypatch: pytest.MonkeyPatch, protocol: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """超限 WebSocket 握手被拒且不抛 KeyError:'method'（item 158 P3 / item 161）。

    httptools 上 `on_header` 先写 431 并关连接；随后 llhttp 仍抛 `HttpParserUpgrade`，
    旧代码直接进 uvicorn 的升级重建，`self.scope["method"]`（本层提前返回、没设）
    → KeyError，协议回调致命错误。修后 scope 不完整时只关连接。h11 现在也在
    `Request` 事件的缓冲长度差上先拒（431 JSON），不再落到 websockets 库的明文 431。
    """
    monkeypatch.setattr(settings, "server_timeout_header_seconds", 5.0)
    caplog.set_level(logging.ERROR)
    handshake = (
        b"GET /ws HTTP/1.1\r\nHost: x\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
        b"Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\nSec-WebSocket-Version: 13\r\n"
        b"X-Big: " + b"a" * (MAX_REQUEST_HEADER_BYTES + 1024) + b"\r\n\r\n"
    )
    async with _run_uvicorn(_make_test_app(), protocol=protocol) as (_server, port):
        reader, writer = await _connect(port)
        try:
            writer.write(handshake)
            await writer.drain()
            raw, eof = await _read_raw_until_eof(reader, timeout=2.0)
            assert eof, raw[:200]
            first = raw.find(b"HTTP/1.1 ")
            assert first >= 0 and raw[first : first + 12] == b"HTTP/1.1 431", raw[:200]
        finally:
            await _close_writer(writer)
    fatal = [
        record.getMessage()
        for record in caplog.records
        if record.levelno >= logging.ERROR
        and ("KeyError" in record.getMessage() or "Fatal error" in record.getMessage())
    ]
    assert not fatal, fatal


# ---------------------------------------------------------------- P2-C：Expect + 慢鉴权


def _slow_auth_dependency(monkeypatch: pytest.MonkeyPatch, *, seconds: float) -> None:
    """把 apikey 鉴权注入人为延迟（模拟慢 DB）；返回的 identity 不带 api_key_id。"""
    from uuid import UUID

    from app.identity.api import deps as identity_deps

    async def slow_authenticate(key: str) -> Any:
        await asyncio.sleep(seconds)
        return SimpleNamespace(agent=SimpleNamespace(id=UUID(agent_uuid_str)))

    monkeypatch.setattr(identity_deps, "authenticate_key", slow_authenticate)


agent_uuid_str = "d51d9b8e-4a3b-4733-9f2c-000000000001"


def _expect_continue_head(*, content_length: int = 2) -> bytes:
    return (
        b"POST /api/v1/watchlist HTTP/1.1\r\nHost: localhost\r\n"
        b"Authorization: Bearer zt_slow_auth\r\nContent-Type: application/json\r\n"
        + f"Content-Length: {content_length}\r\n".encode()
        + b"Expect: 100-continue\r\nConnection: close\r\n\r\n"
    )


@pytest.mark.parametrize("protocol", PROTOCOLS)
async def test_expect_100_slow_auth_sends_100_before_body_budget(
    monkeypatch: pytest.MonkeyPatch, protocol: Any
) -> None:
    """慢鉴权 + `Expect: 100-continue`：先回 100（不先 408），body 校验才走（P2-C）。

    修复前 body 截止在头收齐时起算，鉴权（1.0s）> 预算（0.3s）时客户端先收到
    408、100 从未发出。
    """
    from app.main import app as real_app

    monkeypatch.setattr(settings, "max_request_body_seconds", 0.3)
    monkeypatch.setattr(settings, "server_timeout_header_seconds", 5.0)
    monkeypatch.setattr(settings, "dev_anonymous_fallback", False)
    monkeypatch.setattr(settings, "zt_owner_key", "")
    _slow_auth_dependency(monkeypatch, seconds=1.0)

    async with _run_uvicorn(real_app, protocol=protocol) as (_server, port):
        reader, writer = await _connect(port)
        try:
            started = time.monotonic()
            writer.write(_expect_continue_head())
            await writer.drain()
            line = await asyncio.wait_for(reader.readline(), timeout=3.0)
            elapsed = time.monotonic() - started
            assert line.startswith(b"HTTP/1.1 100"), (line, elapsed)
            assert await asyncio.wait_for(reader.readline(), timeout=3.0) in (b"\r\n", b"\n")
            assert elapsed >= 0.9, f"100 应在鉴权完成后才发，实际 {elapsed:.2f}s"

            writer.write(b"{}")  # 合法 JSON、缺必填字段 → 依赖求解后 422
            await writer.drain()
            status, _headers, body = await _read_response(reader, timeout=3.0)
            assert status == 422, (status, body[:200])
            await _assert_eof(reader)
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except (ConnectionResetError, BrokenPipeError):  # pragma: no cover
                pass


@pytest.mark.parametrize("protocol", PROTOCOLS)
async def test_expect_100_client_never_sends_body_times_out_after_100(
    monkeypatch: pytest.MonkeyPatch, protocol: Any
) -> None:
    """拿到 100 后不发 body：预算从 100 起算（恢复 P2-2 的钉死防护，不是无限等）。"""
    from app.main import app as real_app

    monkeypatch.setattr(settings, "max_request_body_seconds", 0.3)
    monkeypatch.setattr(settings, "server_timeout_header_seconds", 5.0)
    monkeypatch.setattr(settings, "dev_anonymous_fallback", False)
    monkeypatch.setattr(settings, "zt_owner_key", "")
    _slow_auth_dependency(monkeypatch, seconds=0.6)

    async with _run_uvicorn(real_app, protocol=protocol) as (_server, port):
        reader, writer = await _connect(port)
        try:
            started = time.monotonic()
            writer.write(_expect_continue_head())
            await writer.drain()
            line = await asyncio.wait_for(reader.readline(), timeout=3.0)
            assert line.startswith(b"HTTP/1.1 100"), line
            await asyncio.wait_for(reader.readline(), timeout=3.0)
            status, _headers, body = await _read_response(reader, timeout=3.0)
            elapsed = time.monotonic() - started
            assert status == BODY_TIMEOUT_STATUS == 408
            assert _code(body) == BODY_TIMEOUT_CODE
            # 0.6s 鉴权 + 0.3s 预算；修复前会在 0.3s 就 408（100 都没发）
            assert 0.8 <= elapsed < 2.5, elapsed
            await _assert_eof(reader)
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except (ConnectionResetError, BrokenPipeError):  # pragma: no cover
                pass


async def test_mutation_immediate_body_deadline_reintroduces_pre_100_408(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """变异：body 截止改回头收齐即武装 → 慢鉴权 + Expect 先 408、100 从未发出。"""
    from app.core import http_protocols
    from app.main import app as real_app

    def immediate_arm(protocol: Any, cycle: Any, budget: float) -> None:
        protocol._body_timeout_cycle = cycle
        protocol._body_deadline.arm(budget, protocol._on_body_timeout)

    monkeypatch.setattr(
        http_protocols, "_arm_body_deadline_on_receive", immediate_arm
    )
    monkeypatch.setattr(settings, "max_request_body_seconds", 0.3)
    monkeypatch.setattr(settings, "server_timeout_header_seconds", 5.0)
    monkeypatch.setattr(settings, "dev_anonymous_fallback", False)
    monkeypatch.setattr(settings, "zt_owner_key", "")
    _slow_auth_dependency(monkeypatch, seconds=1.0)

    async with _run_uvicorn(real_app) as (_server, port):
        reader, writer = await _connect(port)
        try:
            writer.write(_expect_continue_head())
            await writer.drain()
            line = await asyncio.wait_for(reader.readline(), timeout=3.0)
            assert line.startswith(b"HTTP/1.1 408"), line
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except (ConnectionResetError, BrokenPipeError):  # pragma: no cover
                pass


@pytest.mark.parametrize("protocol", PROTOCOLS)
@pytest.mark.parametrize(
    ("wire_bytes", "expected_status"),
    [
        (16_136, 200),
        (16_383, 200),
        (MAX_REQUEST_HEADER_BYTES, 200),
        (MAX_REQUEST_HEADER_BYTES + 1, HEADERS_TOO_LARGE_STATUS),
    ],
)
async def test_header_cap_wire_exact_boundary(
    monkeypatch: pytest.MonkeyPatch,
    protocol: Any,
    wire_bytes: int,
    expected_status: int,
) -> None:
    """两套协议同一 raw 口径：16,136 / 16,383 / 16,384 → 200，16,385 → 431（逐字节精确）。"""
    request = _exact_wire_head(wire_bytes)
    assert len(request) == wire_bytes
    monkeypatch.setattr(settings, "server_timeout_header_seconds", 5.0)
    async with _run_uvicorn(_make_test_app(), protocol=protocol) as (_server, port):
        status, _headers, body = await _request(port, request, timeout=3.0)
        assert status == expected_status, (status, body[:200])


# ------------------------------------------- item 161 R4：有界块扫描器（增量复评 P1/P2）


def _padded_head(value_len: int) -> bytes:
    """`X-Big` 值长 `value_len` 的完整 GET 请求头（线上约 value_len + 60B）。"""
    return b"GET /ok HTTP/1.1\r\nHost: x\r\nX-Big: " + b"a" * value_len + b"\r\n\r\n"


_LOOKALIKE_DUP_CONNECTION = (
    b"GET /ok HTTP/1.1\r\nHost: x\r\nConnection: upgrade\r\n"
    b"Connection: keep-alive\r\nUpgrade: websocket\r\n\r\n"
)
_LOOKALIKE_UPGRADE_COMMA = (
    b"GET /ok HTTP/1.1\r\nHost: x\r\nConnection: upgrade\r\n"
    b"Upgrade: websocket, h2c\r\n\r\n"
)

_UPGRADE_LOOKALIKES = [
    pytest.param(_LOOKALIKE_DUP_CONNECTION, id="last-connection-keep-alive"),
    pytest.param(_LOOKALIKE_UPGRADE_COMMA, id="upgrade-value-comma"),
]


@pytest.mark.parametrize("protocol", PROTOCOLS)
async def test_leading_isolated_cr_rejected_not_stalled(
    monkeypatch: pytest.MonkeyPatch, protocol: Any
) -> None:
    """P1-1：`\\r\\r\\n` 前导孤立 CR 立即 400，不再让扫描器永久停在 incomplete。

    修复前扫描器在 `\\r\\r\\n` 处永远 incomplete（`_buf` 只增不减），同连接再发
    1MB 头仍 200（16KiB 封顶失效）；现在第一段就 400 `request.invalid_header_syntax`
    并关连接，后续字节没有任何机会被处理。
    """
    monkeypatch.setattr(settings, "server_timeout_header_seconds", 5.0)
    async with _run_uvicorn(_make_test_app(), protocol=protocol) as (_server, port):
        status, headers, body = await _request(
            port, b"\r\r\nGET /ok HTTP/1.1\r\nHost: x\r\n\r\n", timeout=3.0
        )
        assert status == INVALID_HEADER_SYNTAX_STATUS == 400, (status, body[:200])
        assert _code(body) == INVALID_HEADER_SYNTAX_CODE
        assert headers.get("connection", "").lower() == "close"


@pytest.mark.parametrize("protocol", PROTOCOLS)
async def test_leading_cr_split_across_reads_rejected_when_next_is_not_lf(
    monkeypatch: pytest.MonkeyPatch, protocol: Any
) -> None:
    """孤立 CR 落在 read 末尾：下一条 read 不是 LF 时立即 400（不死等、不 buffer）。"""
    monkeypatch.setattr(settings, "server_timeout_header_seconds", 5.0)
    async with _run_uvicorn(_make_test_app(), protocol=protocol) as (_server, port):
        reader, writer = await _connect(port)
        try:
            writer.write(b"\r")
            await writer.drain()
            await asyncio.sleep(0.05)
            writer.write(b"GET /ok HTTP/1.1\r\nHost: x\r\n\r\n")
            await writer.drain()
            status, headers, body = await _read_response(reader, timeout=3.0)
            assert status == INVALID_HEADER_SYNTAX_STATUS == 400, (status, body[:200])
            if protocol is not HeaderTimeoutH11Protocol:
                # httptools 不会因孤立 CR 自行报错，拒绝来自本层扫描器。
                assert _code(body) == INVALID_HEADER_SYNTAX_CODE
            assert headers.get("connection", "").lower() == "close"
            await _assert_eof(reader)
        finally:
            await _close_writer(writer)


def test_scanner_buffers_are_bounded_on_megabyte_head() -> None:
    """P1-1：1MB 未完成头立即 too_large；前导孤立 CR + 1MB 立即 invalid，缓冲清空。"""
    from app.core import http_protocols as hp

    scanner = hp._RequestHeadScanner()
    assert scanner.feed(_padded_head(1024 * 1024)) == hp._SCAN_TOO_LARGE
    assert len(scanner._buf) == 0

    scanner = hp._RequestHeadScanner()
    assert scanner.feed(b"\r") == hp._SCAN_OK
    assert len(scanner._buf) == 1
    assert scanner.feed(b"GET /ok HTTP/1.1\r\nX: " + b"a" * (1024 * 1024)) == hp._SCAN_INVALID
    assert len(scanner._buf) == 0


async def test_mutation_scanner_off_reintroduces_leading_cr_stall(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """变异：关掉扫描器（等价于旧逐行状态机卡死）→ `\\r\\r\\n` 后 1MB 头 200（红）。"""
    _disable_head_scanner(monkeypatch)
    monkeypatch.setattr(settings, "server_timeout_header_seconds", 5.0)
    async with _run_uvicorn(_make_test_app()) as (_server, port):
        reader, writer = await _connect(port)
        try:
            writer.write(b"\r\r\nGET /ok HTTP/1.1\r\nHost: x\r\n\r\n")
            await writer.drain()
            status1, _headers1, _body1 = await _read_response(reader, timeout=3.0)
            assert status1 == 200, status1
            writer.write(_padded_head(1024 * 1024))
            await writer.drain()
            status2, _headers2, _body2 = await _read_response(reader, timeout=3.0)
            assert status2 == 200, status2
        finally:
            await _close_writer(writer)


@pytest.mark.parametrize("protocol", PROTOCOLS)
@pytest.mark.parametrize("lookalike", _UPGRADE_LOOKALIKES)
@pytest.mark.parametrize("size", [17 * 1024, 1024 * 1024])
async def test_upgrade_lookalike_does_not_disable_header_cap(
    monkeypatch: pytest.MonkeyPatch, protocol: Any, lookalike: bytes, size: int
) -> None:
    """P1-2：lookalike 升级（uvicorn 实际不升级）后同连接的大头仍 431。

    修复前扫描器凭「任一 Connection 含 upgrade + Upgrade 含 websocket 子串」永久停扫，
    17KB/1MB 头都 200；现在严格镜像 uvicorn 的判定，后续请求继续计入 16KiB。
    """
    monkeypatch.setattr(settings, "server_timeout_header_seconds", 5.0)
    async with _run_uvicorn(_make_test_app(), protocol=protocol) as (_server, port):
        reader, writer = await _connect(port)
        try:
            writer.write(lookalike)
            await writer.drain()
            first, _headers1, _body1 = await _read_response(reader, timeout=3.0)
            assert first == 200, first
            try:
                writer.write(_padded_head(size))
                await writer.drain()
            except (ConnectionError, RuntimeError):  # pragma: no cover - 大 payload 提前关闭
                pass
            raw, _eof, reset = await _read_raw_tolerating_reset(reader, timeout=3.0)
            if size <= 17 * 1024:
                assert raw.startswith(b"HTTP/1.1 431"), (raw[:200], reset)
                assert _code(raw.split(b"\r\n\r\n", 1)[-1]) == HEADERS_TOO_LARGE_CODE
            else:
                # 1MB 未读走的响应可能被 RST 丢掉；两种都代表拒绝。
                assert raw.startswith(b"HTTP/1.1 431") or reset, (raw[:120], reset)
            assert b"HTTP/1.1 200" not in raw, raw[:200]
            try:
                await _assert_eof(reader)
            except ConnectionResetError:  # pragma: no cover - 大 payload 已 RST
                pass
        finally:
            await _close_writer(writer)


@pytest.mark.parametrize("protocol", PROTOCOLS)
async def test_mutation_broad_upgrade_detection_reintroduces_permanent_stop(
    monkeypatch: pytest.MonkeyPatch, protocol: Any
) -> None:
    """变异：恢复旧「子串 + 任一头」升级判定 → lookalike 后 17KB 头 200（红）。"""
    from app.core import http_protocols

    def legacy_inspect(raw: bytes) -> tuple[bool, int, bool]:
        chunked = False
        length = 0
        upgrade_token = False
        connection_upgrade = False
        for line in raw.split(b"\r\n")[1:]:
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

    monkeypatch.setattr(http_protocols, "_inspect_raw_head", legacy_inspect)
    # 旧实现没有 fail-closed：扫描器停扫后解析器照常处理后续请求。
    monkeypatch.setattr(
        http_protocols, "_close_if_upgrade_not_realized", lambda protocol, action: None
    )
    monkeypatch.setattr(settings, "server_timeout_header_seconds", 5.0)
    async with _run_uvicorn(_make_test_app(), protocol=protocol) as (_server, port):
        reader, writer = await _connect(port)
        try:
            writer.write(_LOOKALIKE_DUP_CONNECTION)
            await writer.drain()
            status1, _headers1, _body1 = await _read_response(reader, timeout=3.0)
            assert status1 == 200, status1
            writer.write(_padded_head(17 * 1024))
            await writer.drain()
            status2, _headers2, _body2 = await _read_response(reader, timeout=3.0)
            assert status2 == 200, status2
        finally:
            await _close_writer(writer)


# ---------------------------------------------------------------- P2：h11 头语法一致

#: 折行 `Content-Length` 让旧扫描器按 30,000B 跳体、h11 认为无 body；后随 17KB 请求。
_OBS_FOLD_CL_WITH_HIDDEN = (
    b"GET /ok HTTP/1.1\r\nHost: x\r\nX-Fold: y\r\n Content-Length: 30000\r\n\r\n"
    + _padded_head(17 * 1024)
)

_HEAD_SYNTAX_VECTORS = [
    pytest.param(_OBS_FOLD_CL_WITH_HIDDEN, id="obs-fold-content-length"),
    pytest.param(
        b"POST /echo HTTP/1.1\nHost: x\nContent-Length: 100\n\nX: "
        + b"a" * (17 * 1024)
        + b"\n\n",
        id="bare-lf-with-fake-header",
    ),
    pytest.param(
        b"POST /echo HTTP/1.1\r\nHost: x\r\nX-Fold: y\r\n"
        b" Transfer-Encoding: chunked\r\n\r\n"
        + b"0\r\n\r\n"
        + _padded_head(17 * 1024),
        id="obs-fold-transfer-encoding",
    ),
    pytest.param(
        b"GET /ok HTTP/1.1\r\nHost: x\r\nConnection: upgrade\r\n"
        b" Upgrade: websocket\r\n\r\n"
        + _padded_head(17 * 1024),
        id="obs-fold-upgrade",
    ),
]


@pytest.mark.parametrize("protocol", PROTOCOLS)
@pytest.mark.parametrize("payload", _HEAD_SYNTAX_VECTORS)
async def test_head_syntax_mismatch_rejected_before_parsing(
    monkeypatch: pytest.MonkeyPatch, protocol: Any, payload: bytes
) -> None:
    """P2：裸 LF / 折行续行在协议层 400，后续 >16KiB 请求绝不放行。

    修复前 h11 接受裸 LF、把折行并入上一头值，扫描器按 CRLF 宽松解析 → 折行
    `Content-Length` 可让扫描器跳体、h11 认为无 body，17KB 后续请求 200（双 200）。
    """
    monkeypatch.setattr(settings, "server_timeout_header_seconds", 5.0)
    async with _run_uvicorn(_make_test_app(), protocol=protocol) as (_server, port):
        raw, reset, _elapsed = await _burst_and_capture(port, payload)
        assert raw.startswith(b"HTTP/1.1 400") or reset, (raw[:120], reset)
        assert b"HTTP/1.1 200" not in raw, raw[:200]


@pytest.mark.parametrize("protocol", PROTOCOLS)
async def test_head_syntax_rejection_carries_code_and_closes(
    monkeypatch: pytest.MonkeyPatch, protocol: Any
) -> None:
    """裸 LF 请求收到 400 JSON `request.invalid_header_syntax` 并关连接。"""
    monkeypatch.setattr(settings, "server_timeout_header_seconds", 5.0)
    async with _run_uvicorn(_make_test_app(), protocol=protocol) as (_server, port):
        status, headers, body = await _request(
            port, b"GET /ok HTTP/1.1\nHost: x\n\n", timeout=3.0
        )
        assert status == INVALID_HEADER_SYNTAX_STATUS == 400, (status, body[:200])
        assert _code(body) == INVALID_HEADER_SYNTAX_CODE
        assert headers.get("connection", "").lower() == "close"


async def test_mutation_syntax_check_off_hides_17kb_header(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """变异：关掉裸 LF/折行检查 → h11 把折行 CL 当无 body，17KB 后续请求 200（红）。"""
    from app.core import http_protocols

    monkeypatch.setattr(http_protocols, "_head_has_invalid_syntax", lambda raw: False)
    monkeypatch.setattr(
        http_protocols._RequestHeadScanner,
        "_validate_head_prefix",
        lambda self, pos, total: True,
    )
    monkeypatch.setattr(settings, "server_timeout_header_seconds", 5.0)
    async with _run_uvicorn(
        _make_test_app(), protocol=HeaderTimeoutH11Protocol
    ) as (_server, port):
        reader, writer = await _connect(port)
        try:
            writer.write(_OBS_FOLD_CL_WITH_HIDDEN)
            await writer.drain()
            status1, _headers1, body1 = await _read_response(reader, timeout=3.0)
            status2, _headers2, body2 = await _read_response(reader, timeout=3.0)
            assert (status1, status2) == (200, 200), (status1, status2, body1, body2)
        finally:
            await _close_writer(writer)


async def test_mutation_header_cap_off_accepts_megabyte_head(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """变异：拆掉 16KiB 封顶与缓冲硬上限 → 1MB 头 200（红）。"""
    from app.core import http_protocols

    monkeypatch.setattr(http_protocols, "MAX_REQUEST_HEADER_BYTES", 10**9)
    monkeypatch.setattr(http_protocols, "_HARD_BUFFER_CAP", 10**9)
    monkeypatch.setattr(
        http_protocols, "_header_wire_too_large", lambda raw, wire: False
    )
    monkeypatch.setattr(settings, "server_timeout_header_seconds", 5.0)
    async with _run_uvicorn(_make_test_app()) as (_server, port):
        status, _headers, body = await _request(
            port, _padded_head(1024 * 1024), timeout=3.0
        )
        assert status == 200, (status, body[:200])


@pytest.mark.parametrize("protocol", PROTOCOLS)
async def test_same_read_valid_plus_chunked_rejects_whole_read(
    monkeypatch: pytest.MonkeyPatch, protocol: Any
) -> None:
    """已接受行为：同 read「合法 A + chunked B」整段拒绝（A 的 200 丢失，只有 411）。"""
    monkeypatch.setattr(settings, "server_timeout_header_seconds", 5.0)
    first = b"GET /ok HTTP/1.1\r\nHost: x\r\n\r\n"
    second = _CHUNKED_POST
    async with _run_uvicorn(_make_test_app(), protocol=protocol) as (_server, port):
        raw, reset, _elapsed = await _burst_and_capture(port, first + second)
        assert b"HTTP/1.1 200" not in raw, raw[:200]
        assert raw.startswith(b"HTTP/1.1 411") or reset, (raw[:120], reset)


@pytest.mark.parametrize("protocol", PROTOCOLS)
async def test_same_read_valid_plus_invalid_syntax_rejects_whole_read(
    monkeypatch: pytest.MonkeyPatch, protocol: Any
) -> None:
    """已接受行为：同 read「合法 A + 裸 LF B」整段拒绝（A 的 200 丢失，只有 400）。

    扫描器在喂解析器之前完成，B 的裸 LF 让整条 read 判 `invalid`；A 一条字节都没
    进解析器，所以客户端只拿到 400 `request.invalid_header_syntax` + 关连接。
    与 `test_same_read_valid_plus_chunked_rejects_whole_read` 同口径（P3-3 文档）。
    """
    monkeypatch.setattr(settings, "server_timeout_header_seconds", 5.0)
    first = b"GET /ok HTTP/1.1\r\nHost: x\r\n\r\n"
    second = b"GET /ok HTTP/1.1\nHost: x\n\n"
    async with _run_uvicorn(_make_test_app(), protocol=protocol) as (_server, port):
        raw, reset, _elapsed = await _burst_and_capture(port, first + second)
        assert b"HTTP/1.1 200" not in raw, raw[:200]
        assert raw.startswith(b"HTTP/1.1 400") or reset, (raw[:120], reset)
        if not reset:
            assert _code(raw.split(b"\r\n\r\n", 1)[-1]) == INVALID_HEADER_SYNTAX_CODE


@pytest.mark.parametrize("protocol", PROTOCOLS)
async def test_chunked_protected_route_411_protocol_layer_without_app_headers(
    monkeypatch: pytest.MonkeyPatch, protocol: Any
) -> None:
    """匿名 chunked 打受保护路由：协议层 411，不是鉴权预检的 401/403。

    协议层拒绝不进入应用中间件，因此不带 `X-Trace-Id` / 安全响应头（P3 文档口径）。
    """
    from app.main import app as real_app

    monkeypatch.setattr(settings, "server_timeout_header_seconds", 5.0)
    monkeypatch.setattr(settings, "dev_anonymous_fallback", False)
    monkeypatch.setattr(settings, "zt_owner_key", "")
    request = (
        b"POST /api/v1/my/agents HTTP/1.1\r\nHost: x\r\n"
        b"Content-Type: application/json\r\nTransfer-Encoding: chunked\r\n\r\n"
        b"4\r\nXXXX\r\n0\r\n\r\n"
    )
    async with _run_uvicorn(real_app, protocol=protocol) as (_server, port):
        status, headers, body = await _request(port, request, timeout=3.0)
        assert status == 411, (status, body[:200])
        assert _code(body) == CHUNKED_NOT_ALLOWED_CODE
        assert headers.get("connection", "").lower() == "close"
        assert "x-trace-id" not in headers
        assert "x-content-type-options" not in headers


@pytest.mark.parametrize("protocol", PROTOCOLS)
async def test_upgrade_headers_without_ws_protocol_stay_normal_requests(
    monkeypatch: pytest.MonkeyPatch, protocol: Any
) -> None:
    """`ws_protocol_class is None` 时升级头只是普通头：后续大头仍 431。

    扫描器只在 uvicorn 真能升级（`ws_protocol_class` 存在）且头段严格匹配时才停扫；
    关闭 WS 后 `Connection: upgrade` + `Upgrade: websocket` 不会升级，后续请求必须继续计数。
    """
    monkeypatch.setattr(settings, "server_timeout_header_seconds", 5.0)
    async with _run_uvicorn(
        _make_test_app(), protocol=protocol, ws="none"
    ) as (_server, port):
        reader, writer = await _connect(port)
        try:
            writer.write(
                b"GET /ok HTTP/1.1\r\nHost: x\r\nConnection: upgrade\r\n"
                b"Upgrade: websocket\r\n\r\n"
            )
            await writer.drain()
            first, _headers1, _body1 = await _read_response(reader, timeout=3.0)
            assert first == 200, first
            writer.write(_padded_head(17 * 1024))
            await writer.drain()
            raw, _eof, reset = await _read_raw_tolerating_reset(reader, timeout=3.0)
            assert raw.startswith(b"HTTP/1.1 431") or reset, (raw[:120], reset)
            assert b"HTTP/1.1 200" not in raw
        finally:
            await _close_writer(writer)


# ------------------------------------- item 161 R5：Content-Length 分帧分叉（P1）
#
# h11 0.16.0 把「值相同的逗号列表」归一化成单值（`Content-Length: 80, 80` → 80），
# 旧扫描器 `int(value.strip())` 失败后按「该头不存在」处理 → body 长度退化成 0，
# body 被当成下一条请求的头。伪造 body（内含 `Content-Length: 16384`）可让扫描器
# 按 16,384B 跳体、吞掉紧随其后的真实请求头；h11 仍按真实 80B body 解析，那条
# 17,039B 的头照常进 ASGI → 16KiB 封顶被绕过（Codex 在锁定版本复现两条 200）。
# 修复：Content-Length 歧义值一律 `_SCAN_INVALID`（400 + 关连接），绝不退化成无 body。

_AMBIGUOUS_CONTENT_LENGTH_VALUES = [
    pytest.param(b"80, 80", id="comma-equal"),
    pytest.param(b"80,80", id="comma-tight"),
    pytest.param(b"80, 81", id="comma-conflict"),
    pytest.param(b",80", id="leading-comma"),
    pytest.param(b"80,", id="trailing-comma"),
    pytest.param(b"abc", id="non-numeric"),
    pytest.param(b"-1", id="negative"),
    pytest.param(b"+80", id="plus-sign"),
    pytest.param(b"080", id="leading-zero"),
    pytest.param(b"8 0", id="inner-space"),
    pytest.param(b"0x50", id="hex"),
    pytest.param(b"9" * 21, id="too-many-digits"),
    pytest.param(b"", id="empty"),
]

#: 伪造 body 里的头：扫描器若把 `Content-Length: 80, 80` 的 body 当下一请求头，
#: 就会按 16384 跳体，吞掉紧随其后的真实 17KB 请求头。
_FAKE_CL_SMUGGLED_HEAD = b"GET /seed HTTP/1.1\r\nContent-Length: 16384\r\n\r\n"


def _comma_list_smuggle_payload() -> bytes:
    body = _FAKE_CL_SMUGGLED_HEAD + b"P" * (80 - len(_FAKE_CL_SMUGGLED_HEAD))
    assert len(body) == 80
    return (
        b"POST /echo HTTP/1.1\r\nHost: x\r\nContent-Length: 80, 80\r\n\r\n"
        + body
        + _padded_head(17 * 1024)
    )


def _hit_counting_app(hits: list[str]) -> FastAPI:
    app = FastAPI()

    @app.get("/ok")
    async def ok() -> dict[str, bool]:
        hits.append("GET /ok")
        return {"ok": True}

    @app.get("/seed")
    async def seed() -> dict[str, bool]:
        hits.append("GET /seed")
        return {"seed": True}

    @app.post("/echo")
    async def echo() -> dict[str, bool]:
        hits.append("POST /echo")
        return {"echo": True}

    return app


@pytest.mark.parametrize("value", _AMBIGUOUS_CONTENT_LENGTH_VALUES)
def test_inspect_raw_head_rejects_ambiguous_content_length(value: bytes) -> None:
    """扫描器对歧义 Content-Length 一律返回 None（调用方按 400 fail-closed）。"""
    from app.core import http_protocols as hp

    raw = b"POST /echo HTTP/1.1\r\nHost: x\r\nContent-Length: " + value
    assert hp._inspect_raw_head(raw) is None


def test_inspect_raw_head_duplicate_content_lengths() -> None:
    """重复 CL：值全等 → 用该值（与 h11 一致）；不等 → 歧义（None）。"""
    from app.core import http_protocols as hp

    equal = (
        b"POST /echo HTTP/1.1\r\nHost: x\r\n"
        b"Content-Length: 80\r\nContent-Length: 80"
    )
    assert hp._inspect_raw_head(equal) == (False, 80, False)
    unequal = (
        b"POST /echo HTTP/1.1\r\nHost: x\r\n"
        b"Content-Length: 0\r\nContent-Length: 80"
    )
    assert hp._inspect_raw_head(unequal) is None


def test_comma_content_length_cannot_reframe_scanner() -> None:
    """扫描器层面：逗号列表头 + 伪造 body → 立即 invalid，缓冲清空、不进入 body。"""
    from app.core import http_protocols as hp

    scanner = hp._RequestHeadScanner()
    assert scanner.feed(_comma_list_smuggle_payload()) == hp._SCAN_INVALID
    assert len(scanner._buf) == 0
    assert not scanner._in_body
    assert scanner._body_remaining == 0


@pytest.mark.parametrize("protocol", PROTOCOLS)
async def test_comma_content_length_cannot_hide_oversized_head(
    monkeypatch: pytest.MonkeyPatch, protocol: Any
) -> None:
    """端到端：`Content-Length: 80, 80` + 伪造 body → 400/关连接，无第二条 200。

    修复前 h11 上该向量得到两个 200（`POST /echo` 与 17KB `GET /ok`），16KiB 封顶
    被绕过；现在扫描器在喂解析器之前就判 invalid，app 侧一次请求计数都不能有。
    """
    monkeypatch.setattr(settings, "server_timeout_header_seconds", 5.0)
    hits: list[str] = []
    app = _hit_counting_app(hits)
    async with _run_uvicorn(app, protocol=protocol) as (_server, port):
        raw, reset, _elapsed = await _burst_and_capture(
            port, _comma_list_smuggle_payload()
        )
        assert b"HTTP/1.1 200" not in raw, raw[:200]
        assert raw.startswith(b"HTTP/1.1 400") or reset, (raw[:120], reset)
        if not reset:
            assert _code(raw.split(b"\r\n\r\n", 1)[-1]) == INVALID_HEADER_SYNTAX_CODE
    assert hits == [], hits


@pytest.mark.parametrize("protocol", PROTOCOLS)
@pytest.mark.parametrize(
    "value",
    [
        pytest.param(b"4, 4", id="comma-equal"),
        pytest.param(b"abc", id="non-numeric"),
        pytest.param(b"-1", id="negative"),
        pytest.param(b"+4", id="plus-sign"),
        pytest.param(b"0004", id="leading-zero"),
    ],
)
async def test_ambiguous_content_length_rejected_before_parsing(
    monkeypatch: pytest.MonkeyPatch, protocol: Any, value: bytes
) -> None:
    """单值歧义/逗号列表一律协议层 400 `request.invalid_header_syntax` 并关连接。

    修复前：httptools 对 `0004` 回 200（llhttp 接受前导零）、对逗号列表由解析器回
    纯文本 400；h11 对 `4, 4`/`0004` 都回 200。现在两协议同一口径（本层拒绝）。
    """
    monkeypatch.setattr(settings, "server_timeout_header_seconds", 5.0)
    request = (
        b"POST /echo HTTP/1.1\r\nHost: x\r\nContent-Length: " + value + b"\r\n\r\nABCD"
    )
    async with _run_uvicorn(_make_test_app(), protocol=protocol) as (_server, port):
        status, headers, body = await _request(port, request, timeout=3.0)
        assert status == INVALID_HEADER_SYNTAX_STATUS == 400, (status, body[:200])
        assert _code(body) == INVALID_HEADER_SYNTAX_CODE
        assert headers.get("connection", "").lower() == "close"


@pytest.mark.parametrize("protocol", PROTOCOLS)
async def test_conflicting_duplicate_content_length_rejected(
    monkeypatch: pytest.MonkeyPatch, protocol: Any
) -> None:
    """`Content-Length: 0` + `Content-Length: 4`（不等）→ 400 + 关连接。"""
    monkeypatch.setattr(settings, "server_timeout_header_seconds", 5.0)
    request = (
        b"POST /echo HTTP/1.1\r\nHost: x\r\n"
        b"Content-Length: 0\r\nContent-Length: 4\r\n\r\nABCD"
    )
    async with _run_uvicorn(_make_test_app(), protocol=protocol) as (_server, port):
        status, headers, body = await _request(port, request, timeout=3.0)
        assert status == INVALID_HEADER_SYNTAX_STATUS == 400, (status, body[:200])
        assert _code(body) == INVALID_HEADER_SYNTAX_CODE
        assert headers.get("connection", "").lower() == "close"


@pytest.mark.parametrize("protocol", PROTOCOLS)
async def test_chunked_takes_priority_over_ambiguous_content_length(
    monkeypatch: pytest.MonkeyPatch, protocol: Any
) -> None:
    """chunked + 歧义 CL：chunked 优先 → 411 `chunked_not_allowed`（不是 400）。

    RFC 9112 §6.1「Transfer-Encoding 覆盖 Content-Length」：带 chunked 的报文按
    chunked 分帧、CL 被忽略。扫描器先判 chunked（`_inspect_raw_head` 回
    `chunked=True`）→ `_SCAN_CHUNKED`（411），根本不做 CL 分帧，所以
    `Content-Length: 80, 80` 这类歧义值不再先触发 400。两种都是拒绝 + 关连接，
    411 是本项目对 chunked 的统一口径（P3-3；与 `security.md` 一致）。
    变异：把 CL 校验改回 chunked 之前 → 本用例拿 400（红）。
    """
    monkeypatch.setattr(settings, "server_timeout_header_seconds", 5.0)
    request = (
        b"POST /echo HTTP/1.1\r\nHost: x\r\n"
        b"Transfer-Encoding: chunked\r\nContent-Length: 80, 80\r\n\r\n"
        b"4\r\nXXXX\r\n0\r\n\r\n"
    )
    async with _run_uvicorn(_make_test_app(), protocol=protocol) as (_server, port):
        status, headers, body = await _request(port, request, timeout=3.0)
        assert status == CHUNKED_NOT_ALLOWED_STATUS == 411, (status, body[:200])
        assert _code(body) == CHUNKED_NOT_ALLOWED_CODE
        assert headers.get("connection", "").lower() == "close"
    # 同 read「chunked + 歧义 CL + 后续 17KB 头」：扫描器在第一个头就判 chunked 并整段
    # 拒绝（411），后续超限头不被分帧、也不进 ASGI（app 侧零请求）。
    hits: list[str] = []
    app = _hit_counting_app(hits)
    async with _run_uvicorn(app, protocol=protocol) as (_server, port):
        raw, reset, _elapsed = await _burst_and_capture(
            port, request + _padded_head(17 * 1024)
        )
        assert b"HTTP/1.1 200" not in raw, raw[:200]
        assert raw.startswith(b"HTTP/1.1 411") or reset, (raw[:120], reset)
        if not reset:
            assert _code(raw.split(b"\r\n\r\n", 1)[-1]) == CHUNKED_NOT_ALLOWED_CODE
    assert hits == [], hits


#: 冒号前 OWS / 头名首尾空白的写法：解析器（h11/llhttp）一律拒绝，扫描器 `name.strip()`
#: 仍认头名（更宽松）。列为事实锚点——扫描器宽容、解析器兜底（P3-2）。
_OWS_NAME_VARIANTS = [
    pytest.param(
        b"POST /e HTTP/1.1\r\nHost: x\r\nContent-Length : 80",
        (False, 80, False),
        id="cl-space-before-colon",
    ),
    pytest.param(
        b"POST /e HTTP/1.1\r\nHost: x\r\nContent-Length\t: 80",
        (False, 80, False),
        id="cl-tab-before-colon",
    ),
    pytest.param(
        b"GET /e HTTP/1.1\r\nHost: x\r\nConnection : upgrade\r\nUpgrade : websocket",
        (False, 0, True),
        id="upgrade-space-before-colon",
    ),
    pytest.param(
        b"POST /e HTTP/1.1\r\nHost: x\r\nTransfer-Encoding : chunked",
        (True, 0, False),
        id="te-space-before-colon",
    ),
    pytest.param(
        b"POST /e HTTP/1.1\r\nHost: x\r\n : 80",
        (False, 0, False),
        id="empty-name-space-before-colon",
    ),
]


@pytest.mark.parametrize(("raw", "expected"), _OWS_NAME_VARIANTS)
def test_inspect_raw_head_ows_name_variants_lenient(
    raw: bytes, expected: tuple[bool, int, bool]
) -> None:
    """P3-2 自查：扫描器 `name.strip()` 对头名比解析器宽松（这些行解析器会拒）。

    结论：`name.strip()` 只让扫描器**多认**头名变体（冒号前 OWS 的非法行），而能通过
    解析器的头名不含首尾空白（RFC 7230 `field-name = token`），此时 strip 是恒等变换、
    两者识别完全一致——**没有任何变体会让扫描器比解析器更严格**误拒合法请求，因此
    不需要修；安全性由解析器兜底（这些非法行解析器直接 400 关连接，见
    `test_ows_before_colon_content_length_parser_rejects_no_bypass`）。
    - 空头名（` : 80` / `: 80`）：strip 后为空 → 扫描器**不认**（当未知头忽略）；
      h11 接受 ` : 80` 为「空名头」（llhttp 拒绝），但两者都不当 CL，分帧一致、无绕过。
    - 前导空白（行首 SP/HT）是 obs-fold：`_head_has_invalid_syntax` 先判非法，根本到
      不了 `_inspect_raw_head`——所以「前导空白」不是扫描器的宽松点，而是硬拒。
    变异：把 `name.strip()` 改成严格匹配 → 本用例红（识别不到 CL/TE/upgrade）。
    """
    from app.core import http_protocols as hp

    assert hp._inspect_raw_head(raw) == expected
    assert hp._head_has_invalid_syntax(
        b"POST /e HTTP/1.1\r\nHost: x\r\n Content-Length: 80"
    ) is True


@pytest.mark.parametrize("protocol", PROTOCOLS)
async def test_ows_before_colon_content_length_parser_rejects_no_bypass(
    monkeypatch: pytest.MonkeyPatch, protocol: Any
) -> None:
    """`Content-Length : 80`（冒号前 OWS）：扫描器宽容、解析器拒绝，安全由解析器兜底。

    扫描器用 `name.strip()` 认头名，把 `Content-Length : 80` 当 CL=80——比 h11/llhttp
    宽松（两者都按 `illegal header line` / `Invalid header field char` 拒该行，实测）。
    今天不构成绕过：解析器直接关连接，body 与后续字节一条都不进 ASGI。用例钉住当前
    事实：(1) 简单形态由**解析器**的纯文本 400 拒绝（`_code(body) is None`，不是扫描器
    的 JSON 400）；(2) 后随 17KB 头时，扫描器按已识别的 CL=80 跳过 body、随后自己的
    16KiB 封顶先 431，超限头一条都不进 ASGI。
    """
    monkeypatch.setattr(settings, "server_timeout_header_seconds", 5.0)
    hits: list[str] = []
    app = _hit_counting_app(hits)
    async with _run_uvicorn(app, protocol=protocol) as (_server, port):
        status, headers, body = await _request(
            port,
            b"POST /echo HTTP/1.1\r\nHost: x\r\nContent-Length : 80\r\n\r\n"
            + b"P" * 80,
            timeout=3.0,
        )
        assert status == 400, (status, body[:200])
        # 解析器的纯文本 400（无 `data.code`），证明扫描器**没有**把它判成 invalid
        # （扫描器若拒会回 JSON `request.invalid_header_syntax`，`_code` 非 None）。
        assert _code(body) is None, body[:200]
        assert headers.get("connection", "").lower() == "close"
        raw, reset, _elapsed = await _burst_and_capture(
            port,
            b"POST /echo HTTP/1.1\r\nHost: x\r\nContent-Length : 80\r\n\r\n"
            + b"P" * 80
            + _padded_head(17 * 1024),
        )
        assert b"HTTP/1.1 200" not in raw, raw[:200]
        assert raw.startswith(b"HTTP/1.1 431") or reset, (raw[:120], reset)
    assert hits == [], hits


async def test_duplicate_equal_content_length_h11_ok(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """h11：重复 CL 值全等 → 归一化为单值，照常 200（扫描器与 h11 同口径放行）。

    httptools（llhttp）在解析器层就拒绝重复 CL（见下一条用例），因此 200 只在 h11 上断言。
    """
    monkeypatch.setattr(settings, "server_timeout_header_seconds", 5.0)
    request = (
        b"POST /echo HTTP/1.1\r\nHost: x\r\n"
        b"Content-Length: 4\r\nContent-Length: 4\r\n\r\nABCD"
    )
    async with _run_uvicorn(
        _make_test_app(), protocol=HeaderTimeoutH11Protocol
    ) as (_server, port):
        status, _headers, body = await _request(port, request, timeout=3.0)
        assert status == 200, (status, body[:200])
        assert json.loads(body) == {"len": 4}


async def test_duplicate_equal_content_length_httptools_parser_rejects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """记录 httptools 实际行为：重复 CL（即便值全等）由 llhttp 解析器回 400。"""
    if HeaderTimeoutHttpToolsProtocol is None:  # pragma: no cover - uv.lock 总带 httptools
        pytest.skip("httptools 未安装")
    monkeypatch.setattr(settings, "server_timeout_header_seconds", 5.0)
    hits: list[str] = []
    app = _hit_counting_app(hits)
    request = (
        b"POST /echo HTTP/1.1\r\nHost: x\r\n"
        b"Content-Length: 4\r\nContent-Length: 4\r\n\r\nABCD"
    )
    async with _run_uvicorn(app, protocol=HeaderTimeoutHttpToolsProtocol) as (
        _server,
        port,
    ):
        status, _headers, body = await _request(port, request, timeout=3.0)
        assert status == 400, (status, body[:200])
    assert hits == [], hits


# ------------------------------------ item 161 R5：结束符搜索 O(n²)（P2）
#
# 旧实现未完成头（`find` 返回 -1）时 `pos` 不变，下一次 `_process` 又从 `pos` 重扫
# 整个窗口：16,383B 逐字节 feed ≈ 1.34 亿字节搜索量（实测 65.8ms）。现在用
# `_search_from` 游标只搜新字节（-3 覆盖跨 feed 的 `\r\n\r\n` 前缀重叠），`_search_bytes`
# 记账每次 `find` 覆盖的字节数，断言总量是 O(n) 而不是只靠墙钟阈值。


def _unterminated_head(total: int) -> bytes:
    prefix = b"GET /ok HTTP/1.1\r\nX-Pad: "
    assert total > len(prefix)
    data = prefix + b"a" * (total - len(prefix))
    assert b"\r\n\r\n" not in data
    return data


@pytest.mark.parametrize("chunk", [1, 3, 7])
def test_scanner_terminator_search_is_linear(chunk: int) -> None:
    """16,380B 无换行头按 1/3/7B 切分喂入：搜索量 ≤ 4n（O(n)），并能正常收尾。"""
    from app.core import http_protocols as hp

    payload = _unterminated_head(MAX_REQUEST_HEADER_BYTES - 4)
    scanner = hp._RequestHeadScanner()
    started = time.monotonic()
    for start in range(0, len(payload), chunk):
        assert scanner.feed(payload[start : start + chunk]) == hp._SCAN_OK
    searched = scanner._search_bytes
    elapsed = time.monotonic() - started
    # 逐字节时每 feed 最多重搜 3B 前缀 + 1B 新字节 = 4n（实测 65,514/16,380 = 4.00）。
    assert searched <= 4 * len(payload) + 16, (searched, len(payload))
    assert elapsed < 1.0, elapsed  # 次要：只防卡死（修复前 65.8ms 也过，counter 才是主断言）
    assert scanner.feed(b"\r\n\r\n") == hp._SCAN_OK
    assert len(scanner._buf) == 0


def test_scanner_terminator_split_across_feeds_still_found() -> None:
    """`\\r\\n\\r\\n` 四个字节分别落在四条 feed：3 字节重叠仍能找到头结束符。"""
    from app.core import http_protocols as hp

    head = b"GET /ok HTTP/1.1\r\nHost: x\r\n\r\n"
    scanner = hp._RequestHeadScanner()
    for piece in (head[:-4], head[-4:-3], head[-3:-2], head[-2:-1], head[-1:]):
        assert scanner.feed(piece) == hp._SCAN_OK
    assert len(scanner._buf) == 0
    assert not scanner._in_body
    assert scanner.feed(b"GET /ok HTTP/1.1\r\nHost: x\r\n\r\n") == hp._SCAN_OK
    assert len(scanner._buf) == 0


@pytest.mark.parametrize("protocol", PROTOCOLS)
@pytest.mark.parametrize("chunk", [1, 3, 7])
async def test_dripped_unterminated_head_completes_quickly(
    monkeypatch: pytest.MonkeyPatch, protocol: Any, chunk: int
) -> None:
    """端到端：16,383B 无换行头逐字节/3B/7B 滴入，补上结束空行后立即 431。"""
    monkeypatch.setattr(settings, "server_timeout_header_seconds", 5.0)
    payload = _unterminated_head(MAX_REQUEST_HEADER_BYTES - 1)
    async with _run_uvicorn(_make_test_app(), protocol=protocol) as (_server, port):
        reader, writer = await _connect(port)
        try:
            started = time.monotonic()
            for start in range(0, len(payload), chunk):
                writer.write(payload[start : start + chunk])
            writer.write(b"\r\n\r\n")
            await writer.drain()
            status, headers, body = await _read_response(reader, timeout=3.0)
            elapsed = time.monotonic() - started
            assert status == HEADERS_TOO_LARGE_STATUS == 431, (status, body[:200])
            assert headers.get("connection", "").lower() == "close"
            assert elapsed < 3.0, elapsed
        finally:
            await _close_writer(writer)


# ---------------------------------------------------------------- P1/P2 变异（红）


def test_mutation_lenient_content_length_reopens_comma_bypass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """变异：CL 解析退回「失败就当该头不存在」→ 逗号列表退化为 0 body（红）。"""
    from app.core import http_protocols as hp

    def legacy_content_length(values: Any) -> int:
        length = 0
        for value in values:
            try:
                parsed = int(bytes(value).strip())
            except ValueError:
                continue
            length = max(length, parsed)
        return length

    monkeypatch.setattr(hp, "_content_length_from_values", legacy_content_length)
    raw = b"POST /echo HTTP/1.1\r\nHost: x\r\nContent-Length: 80, 80"
    assert hp._inspect_raw_head(raw) == (False, 0, False)
    # 扫描器层面：不再 invalid，body 被当作下一请求头并按其 16384 跳体。
    scanner = hp._RequestHeadScanner()
    assert scanner.feed(_comma_list_smuggle_payload()) == hp._SCAN_OK


async def test_mutation_lenient_content_length_reopens_comma_bypass_e2e(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """变异（端到端红证据）：修复前语义在 h11 上确实得到两条 200、17KB 头进 ASGI。"""
    from app.core import http_protocols as hp

    def legacy_content_length(values: Any) -> int:
        length = 0
        for value in values:
            try:
                parsed = int(bytes(value).strip())
            except ValueError:
                continue
            length = max(length, parsed)
        return length

    monkeypatch.setattr(hp, "_content_length_from_values", legacy_content_length)
    assert hp._inspect_raw_head(
        b"POST /echo HTTP/1.1\r\nHost: x\r\nContent-Length: 80, 80"
    ) == (False, 0, False)
    monkeypatch.setattr(settings, "server_timeout_header_seconds", 5.0)
    hits: list[str] = []
    app = _hit_counting_app(hits)
    async with _run_uvicorn(app, protocol=HeaderTimeoutH11Protocol) as (_server, port):
        raw, reset, _elapsed = await _burst_and_capture(
            port, _comma_list_smuggle_payload()
        )
        assert raw.count(b"HTTP/1.1 200") == 2, (raw[:200], reset)
        assert "GET /ok" in hits, hits
        assert len(_padded_head(17 * 1024)) > MAX_REQUEST_HEADER_BYTES


def test_mutation_conflicting_duplicate_content_length_takes_max(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """变异：重复 CL 取最大值、不因不等而拒绝 → 新单测会红（扫描器与解析器分叉）。"""
    from app.core import http_protocols as hp

    def max_content_length(values: Any) -> int:
        return max([hp._parse_content_length(v) or 0 for v in values] or [0])

    monkeypatch.setattr(hp, "_content_length_from_values", max_content_length)
    raw = (
        b"POST /echo HTTP/1.1\r\nHost: x\r\n"
        b"Content-Length: 0\r\nContent-Length: 80"
    )
    assert hp._inspect_raw_head(raw) == (False, 80, False)


def test_mutation_search_from_pos_reintroduces_quadratic_scan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """变异：结束符每次从 `pos` 重搜（偏移不推进）→ 逐字节 feed 搜索量 O(n²)（红）。"""
    from app.core import http_protocols as hp

    def full_window(self: Any, pos: int, budget: int, total: int) -> tuple[int, int]:
        return pos, min(total, pos + budget)

    monkeypatch.setattr(hp._RequestHeadScanner, "_terminator_search_bounds", full_window)
    payload = _unterminated_head(MAX_REQUEST_HEADER_BYTES - 4)
    scanner = hp._RequestHeadScanner()
    for start in range(0, len(payload), 3):
        scanner.feed(payload[start : start + 3])
    assert scanner._search_bytes > 4 * len(payload), scanner._search_bytes


def test_mutation_search_without_overlap_misses_split_terminator(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """变异：搜索起点不回退 3B → 跨 feed 的 `\\r\\n\\r\\n` 找不到（头永不完成，红）。"""
    from app.core import http_protocols as hp

    def no_overlap(self: Any, pos: int, budget: int, total: int) -> tuple[int, int]:
        return max(pos, self._search_from), min(total, pos + budget)

    monkeypatch.setattr(
        hp._RequestHeadScanner, "_terminator_search_bounds", no_overlap
    )
    head = b"GET /ok HTTP/1.1\r\nHost: x\r\n\r\n"
    scanner = hp._RequestHeadScanner()
    for piece in (head[:-4], head[-4:-3], head[-3:-2], head[-2:-1], head[-1:]):
        assert scanner.feed(piece) == hp._SCAN_OK
    assert len(scanner._buf) == len(head), len(scanner._buf)
