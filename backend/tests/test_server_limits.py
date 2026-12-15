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
    HEADER_TIMEOUT_CODE,
    HEADER_TIMEOUT_STATUS,
    HeaderTimeoutH11Protocol,
    HeaderTimeoutProtocol,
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
            server_limit_concurrency=1,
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
    )
    app.state.test = state

    @app.get("/ok")
    async def ok() -> dict[str, bool]:
        return {"ok": True}

    @app.get("/slow")
    async def slow() -> dict[str, bool]:
        state.slow_count += 1
        if state.slow_count >= 2:
            state.slow_started.set()
        await state.slow_release.wait()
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
async def test_concurrency_limit_returns_503_then_recovers(
    monkeypatch: pytest.MonkeyPatch, protocol: Any
) -> None:
    """超过 server_limit_concurrency → uvicorn 原生 503；释放后新请求恢复 200。"""
    monkeypatch.setattr(settings, "server_limit_concurrency", 3)
    app = _make_test_app()
    async with _run_uvicorn(app, protocol=protocol) as (_server, port):
        slow_reader1, slow_writer1 = await _connect(port)
        slow_reader2, slow_writer2 = await _connect(port)
        try:
            # 两条慢请求占住并发（uvicorn 按连接计数含自身：limit=3 时 2 条活跃）
            slow_request = (
                b"GET /slow HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n"
            )
            slow_writer1.write(slow_request)
            slow_writer2.write(slow_request)
            await slow_writer1.drain()
            await slow_writer2.drain()
            await asyncio.wait_for(app.state.test.slow_started.wait(), timeout=3.0)

            status, _headers, body = await _request(
                port,
                "GET /ok HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n",
                timeout=3.0,
            )
            assert status == 503, (status, body[:200])

            # 释放慢请求 → 它们正常完成 → 并发恢复
            app.state.test.slow_release.set()
            for reader in (slow_reader1, slow_reader2):
                status, _headers, body = await _read_response(reader, timeout=3.0)
                assert status == 200
                assert json.loads(body) == {"slow": True}
        finally:
            for writer in (slow_writer1, slow_writer2):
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
