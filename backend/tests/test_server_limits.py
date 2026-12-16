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
    HEADER_TIMEOUT_CODE,
    HEADER_TIMEOUT_STATUS,
    HEADERS_TOO_LARGE_CODE,
    HEADERS_TOO_LARGE_STATUS,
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
@pytest.mark.parametrize("declaration", ["content-length", "chunked"])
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
            if declaration == "content-length":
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
            else:
                writer.write(
                    b"POST /echo HTTP/1.1\r\nHost: localhost\r\n"
                    b"Transfer-Encoding: chunked\r\n\r\n"
                )
                await writer.drain()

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


async def test_mutation_raw_header_accounting_off_buffers_incomplete_line(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """变异：关掉绝对偏移记账（`_message_start` 恒为 None）→ 未完成 header 行不再
    被拒（回调给的字节不足，解析器静默缓冲到读头超时）。"""
    assert HeaderTimeoutHttpToolsProtocol is not None
    original_on_message_begin = HeaderTimeoutHttpToolsProtocol.on_message_begin

    def on_message_begin_without_start(protocol: Any) -> None:
        original_on_message_begin(protocol)
        protocol._message_start = None

    monkeypatch.setattr(
        HeaderTimeoutHttpToolsProtocol,
        "on_message_begin",
        on_message_begin_without_start,
    )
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

    httptools 的 llhttp 对未知方法直接 400（超长方法根本到不了 ASGI）；h11 由
    `_request_header_bytes`（含 method）回 431。两者都必须关闭连接。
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
    """同一条 write 里「合法请求 A + 前导空白大头 B」：B 不得被放行（R1-a/c）。

    h11 等 A 的响应完成后才解析 B（A 200、B 431）；httptools 在同一次 read 里解析
    两条，B 超限时 A 也在途，按 P2-2 口径只关连接、不写裸 431——关键是客户端
    **拿不到** B 的成功响应。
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
            if protocol is HeaderTimeoutH11Protocol:
                # h11 等 A 的响应完成后才解析 B：A 得到 200，B 得到 431。
                assert raw.count(b"HTTP/1.1 200") == 1, raw[:400]
                assert raw.count(b"HTTP/1.1 431") == 1, raw[:400]
            else:
                # httptools 同一次 read 里解析两条：B 超限时 A 也在途，按 P2-2
                # 只关连接；客户端拿不到任何成功响应（B 绝不放行）。
                assert b"HTTP/1.1 200" not in raw, raw[:200]
        finally:
            await _close_writer(writer)


@pytest.mark.parametrize("protocol", PROTOCOLS)
async def test_body_tail_and_ows_header_same_read_cannot_bypass(
    monkeypatch: pytest.MonkeyPatch, protocol: Any
) -> None:
    """上一条 body 尾 + 下一条前导空白大头同 read：大头仍被拒（R1-d）。"""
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
            if protocol is HeaderTimeoutH11Protocol:
                assert raw.count(b"HTTP/1.1 431") == 1, raw[:400]
            else:
                assert b"HTTP/1.1 200" not in raw, raw[:200]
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
    """变异：关掉绝对偏移记账（回到回调求和口径）→ 单 read 的前导空白大头 200。"""
    assert HeaderTimeoutHttpToolsProtocol is not None
    original_on_message_begin = HeaderTimeoutHttpToolsProtocol.on_message_begin

    def on_message_begin_without_start(protocol: Any) -> None:
        original_on_message_begin(protocol)
        protocol._message_start = None

    monkeypatch.setattr(
        HeaderTimeoutHttpToolsProtocol,
        "on_message_begin",
        on_message_begin_without_start,
    )
    monkeypatch.setattr(settings, "server_timeout_header_seconds", 5.0)
    async with _run_uvicorn(_make_test_app()) as (_server, port):
        status, _headers, body = await _request(
            port, _ows_head(MAX_REQUEST_HEADER_BYTES + 2048), timeout=3.0
        )
        assert status == 200, (status, body[:200])


async def test_mutation_h11_exact_buffer_measure_off_lets_ows_header_through(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """变异：h11 退回回调求和口径（不用接收缓冲长度差）→ 前导空白大头 200。"""
    from uvicorn.protocols.http.h11_impl import H11Protocol

    def legacy_handle_events(protocol: Any) -> None:
        previous_scope = protocol.scope
        previous_cycle = protocol.cycle
        protocol._exact_header_measure = False
        H11Protocol.handle_events(protocol)
        protocol._after_handle_events(previous_scope, previous_cycle)

    monkeypatch.setattr(
        HeaderTimeoutH11Protocol, "handle_events", legacy_handle_events
    )
    monkeypatch.setattr(settings, "server_timeout_header_seconds", 5.0)
    async with _run_uvicorn(
        _make_test_app(), protocol=HeaderTimeoutH11Protocol
    ) as (_server, port):
        status, _headers, body = await _request(
            port, _ows_head(MAX_REQUEST_HEADER_BYTES + 2048), timeout=3.0
        )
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


async def test_mutation_whole_read_accounting_reintroduces_false_431(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """变异：整条 read 一次喂解析器并把 read 末尾当 header 段结束（旧「整条 read
    累计」口径）→ 两条 9KB 请求一次 write 变 431（或一条响应都拿不到）。"""
    from uvicorn.protocols.http.httptools_impl import HttpToolsProtocol

    assert HeaderTimeoutHttpToolsProtocol is not None

    def whole_read_feed(protocol: Any, data: bytes) -> None:
        protocol._segment_start = protocol._bytes_fed
        protocol._segment_end = protocol._bytes_fed + len(data)
        HttpToolsProtocol.data_received(protocol, data)
        protocol._bytes_fed += len(data)

    monkeypatch.setattr(
        HeaderTimeoutHttpToolsProtocol, "_feed_segmented", whole_read_feed
    )
    monkeypatch.setattr(settings, "server_timeout_header_seconds", 5.0)
    request = _cookie_request(9 * 1024)
    async with _run_uvicorn(_make_test_app()) as (_server, port):
        reader, writer = await _connect(port)
        try:
            writer.write(request + request)
            await writer.drain()
            raw, eof = await _read_raw_until_eof(reader, timeout=2.0)
            assert eof, raw[:200]
            # 旧口径在 read 结束就拒绝：两条合法请求一条响应都拿不到（P2-2 的
            # 在途检查让这条拒绝只关连接、不写裸 431；正常用例断言 200/200）。
            assert raw.count(b"HTTP/1.1 200") == 0, raw[:200]
        finally:
            await _close_writer(writer)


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


@pytest.mark.parametrize(
    ("wire_bytes", "expected_status"),
    [
        (MAX_REQUEST_HEADER_BYTES, 200),
        (MAX_REQUEST_HEADER_BYTES + 1, HEADERS_TOO_LARGE_STATUS),
    ],
)
async def test_http_tools_header_cap_wire_exact_boundary(
    monkeypatch: pytest.MonkeyPatch, wire_bytes: int, expected_status: int
) -> None:
    """httptools 原始字节口径的 16KiB±1 精确边界（含方法/分隔符/版本）。

    h11 的计数是 `method + 12` 近似（请求行分隔符/版本少算 2–3 字节），精确到字节的
    边界只对 httptools 断言；h11 的 16KiB 不完整事件上限另有既有用例覆盖。
    """
    assert HeaderTimeoutHttpToolsProtocol is not None
    overhead = len(b"GET /ok HTTP/1.1\r\nHost: x\r\nX: \r\n\r\n")
    request = (
        b"GET /ok HTTP/1.1\r\nHost: x\r\nX: "
        + b"a" * (wire_bytes - overhead)
        + b"\r\n\r\n"
    )
    assert len(request) == wire_bytes
    monkeypatch.setattr(settings, "server_timeout_header_seconds", 5.0)
    async with _run_uvicorn(_make_test_app()) as (_server, port):
        status, _headers, body = await _request(port, request, timeout=3.0)
        assert status == expected_status, (status, body[:200])
