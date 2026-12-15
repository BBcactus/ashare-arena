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

import json
from collections.abc import Iterable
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

    sent: list[dict] = []

    async def send(message: dict) -> None:
        sent.append(message)

    scope = {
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
    await app(scope, receive, send)

    start = next(m for m in sent if m["type"] == "http.response.start")
    body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return int(start["status"]), body, consumed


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


async def test_chunked_oversize_counts_received_bytes_and_stops() -> None:
    """无 Content-Length 的分块请求：按实际收到字节计数，超限立即断。"""
    chunks = [b"x" * MIB for _ in range(20)]  # 20MiB > 12MiB，且分 20 次到
    status, body, consumed = await _call_asgi(
        _app(),
        method="POST",
        path="/api/v1/rooms/1/messages",
        headers={"host": "test", "content-type": "application/json", "transfer-encoding": "chunked"},
        chunks=chunks,
    )

    assert status == 413
    assert _code(body) == "request.body_too_large"
    assert sum(consumed) <= LIMIT + MIB  # 越过上限的那一块之后不再继续拉
    assert len(consumed) < len(chunks)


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