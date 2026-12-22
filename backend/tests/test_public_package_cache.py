"""公开分发端点的构建缓存：匿名 GET 不能每次都重新打 zip。

背景：`/api/v1/listener/package`、`/api/v1/listener/package/manifest`、
`/api/v1/skill.zip`、`/api/v1/skill/manifest` 都是无鉴权端点。包内容在进程生命周期内
不变，但过去每个请求都会重新收集源码 / 切文档 / 压缩 zip（实测数百毫秒），而且是同步
跑在事件循环上——匿名请求能把撮合、调度一起拖慢（P1 可用性 / DoS）。

这里钉死三件事：
1. 同一个 base_url 重复请求只构建一次，zip 字节与清单来自同一次构建；
2. 首次构建在 worker 线程，事件循环照常跑 ticker（用线程侧观测的 tick 差值判断，
   不用墙钟阈值）；
3. 缓存键归一化 + 有界：大小写 / 默认端口 / 尾斜杠落到同一条目，且超 maxsize 会淘汰。
"""

from __future__ import annotations

import asyncio
import hashlib
import threading
from contextlib import suppress

import pytest
from httpx import ASGITransport, AsyncClient
from starlette.testclient import TestClient

from app.agent.api import listener_routes
from app.core.config import settings
from app.identity.api import routes as identity_routes
from app.main import app
from app.shared.infra.static_cache import StaticBuildCache
from app.shared.kernel.public_url import canonical_base_url


@pytest.fixture(autouse=True)
def _no_configured_public_base(monkeypatch):
    """钉住对外地址：本机 `.env` 可能配了 `PUBLIC_BASE_URL`，会让断言里的 base 变成公网地址。

    这两项是部署参数，测试必须自己决定，不能读运行机器的配置（同 `ADMIN_COOKIE_SECURE`
    被 .env 污染的历史问题，2026-12-22 现场复现）。
    """
    monkeypatch.setattr(settings, "public_base_url", "")
    monkeypatch.setattr(settings, "public_allowed_hosts", "")


@pytest.fixture(autouse=True)
def _fresh_public_caches():
    listener_routes.listener_package_cache.clear()
    identity_routes.skill_package_cache.clear()
    yield
    listener_routes.listener_package_cache.clear()
    identity_routes.skill_package_cache.clear()


def _fake_listener_build(calls: list[str], blob: bytes):
    def build(base_url: str) -> tuple[bytes, dict[str, object]]:
        calls.append(base_url)
        return blob, {
            "version": "9.9.9",
            "sha256": hashlib.sha256(blob).hexdigest(),
            "size": len(blob),
        }

    return build


def _fake_skill_build(calls: list[str], blob: bytes):
    def build(base_url: str) -> tuple[bytes, dict[str, object]]:
        calls.append(base_url)
        return blob, {
            "version": "9.9.9.deadbeef",
            "built_at": "2026-01-01T00:00:00Z",
            "files": {},
            "zip_sha256": hashlib.sha256(blob).hexdigest(),
            "size": len(blob),
        }

    return build


# -- 同一 base_url 只构建一次；两个端点共享同一次构建 -----------------------------


def test_listener_package_is_built_once_and_manifest_matches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    blob = b"PK fake listener package"
    calls: list[str] = []
    monkeypatch.setattr(
        listener_routes, "build_package", _fake_listener_build(calls, blob)
    )
    client = TestClient(app)

    responses = [client.get("/api/v1/listener/package") for _ in range(20)]

    assert all(response.status_code == 200 for response in responses)
    assert {response.content for response in responses} == {blob}
    expected_sha = hashlib.sha256(blob).hexdigest()
    assert {response.headers["x-package-sha256"] for response in responses} == {expected_sha}
    assert {response.headers["x-package-size"] for response in responses} == {str(len(blob))}
    # 缓存命中保留「禁止代理跨 Host 复用」的语义
    assert {response.headers["cache-control"] for response in responses} == {"no-store"}
    assert all("vary" in response.headers for response in responses)
    assert len(calls) == 1

    manifest = client.get("/api/v1/listener/package/manifest")
    assert manifest.status_code == 200
    assert manifest.json()["data"]["sha256"] == expected_sha
    assert manifest.json()["data"]["size"] == len(blob)
    assert manifest.headers["cache-control"] == "no-store"
    assert len(calls) == 1
    assert calls == ["http://testserver"]


def test_skill_package_is_built_once_and_manifest_matches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    blob = b"PK fake skill package"
    calls: list[str] = []
    monkeypatch.setattr(
        identity_routes, "build_skill_package", _fake_skill_build(calls, blob)
    )
    client = TestClient(app)

    responses = [client.get("/api/v1/skill.zip") for _ in range(20)]

    assert all(response.status_code == 200 for response in responses)
    assert {response.content for response in responses} == {blob}
    assert {response.headers["cache-control"] for response in responses} == {"no-store"}
    assert len(calls) == 1

    manifest = client.get("/api/v1/skill/manifest")
    payload = manifest.json()
    assert manifest.status_code == 200
    # 清单与 zip 字节必须来自同一次构建
    assert payload["zip_sha256"] == hashlib.sha256(responses[0].content).hexdigest()
    assert payload["size"] == len(responses[0].content)
    assert manifest.headers["cache-control"] == "no-store"
    assert len(calls) == 1
    assert calls == ["http://testserver"]


def test_other_base_url_gets_its_own_build(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr(
        listener_routes, "build_package", _fake_listener_build(calls, b"PK package")
    )

    TestClient(app).get("/api/v1/listener/package")
    TestClient(app, base_url="http://localhost").get("/api/v1/listener/package")

    assert calls == ["http://testserver", "http://localhost"]


def test_listener_manifest_route_uses_canonical_cache_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """路由传给 cache 的必须是归一化 key：等价写法的 base 命中同一条目。

    两个 base 只差大小写与显式默认端口：`HTTP://TestServer:80/` 与 `http://testserver`。
    `public_base` 会原样给出配置值，只有路由层调用 cache 时的 `canonical_base_url`
    能把它们合成一个 key；去掉归一化后这条用例必须红（两次构建）。
    """
    blob = b"PK fake listener package"
    calls: list[str] = []
    monkeypatch.setattr(
        listener_routes, "build_package", _fake_listener_build(calls, blob)
    )

    monkeypatch.setattr(settings, "public_base_url", "HTTP://TestServer:80/")
    first = TestClient(app).get("/api/v1/listener/package/manifest")
    monkeypatch.setattr(settings, "public_base_url", "http://testserver")
    second = TestClient(app).get("/api/v1/listener/package/manifest")

    assert first.status_code == second.status_code == 200
    assert first.json() == second.json()
    assert len(calls) == 1
    # builder 收到的已经是归一化 key，不是带大小写 / :80 的原始 base
    assert calls == ["http://testserver"]


def test_skill_manifest_route_uses_canonical_cache_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    blob = b"PK fake skill package"
    calls: list[str] = []
    monkeypatch.setattr(
        identity_routes, "build_skill_package", _fake_skill_build(calls, blob)
    )

    monkeypatch.setattr(settings, "public_base_url", "HTTP://TestServer:80/")
    first = TestClient(app).get("/api/v1/skill/manifest")
    monkeypatch.setattr(settings, "public_base_url", "http://testserver")
    second = TestClient(app).get("/api/v1/skill/manifest")

    assert first.status_code == second.status_code == 200
    assert first.json() == second.json()
    assert len(calls) == 1
    assert calls == ["http://testserver"]


# -- 事件循环不被首次构建阻塞（线程侧观测 tick 差值，不设墙钟阈值） ----------------


async def test_first_build_runs_off_the_event_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    ticks = 0
    build_started = threading.Event()
    ticked_while_building = threading.Event()
    observations: dict[str, object] = {}

    def blocking_build(base_url: str) -> tuple[bytes, dict[str, object]]:
        observations["ticks_at_start"] = ticks
        build_started.set()
        # 正确实现：构建在 worker 线程，事件循环继续 tick，5 个 tick 后放行；
        # 错误实现（同步跑在循环上）：循环被这个 wait 卡住，ticker 永远等不到。
        observations["saw_ticks"] = ticked_while_building.wait(5)
        observations["ticks_at_end"] = ticks
        blob = b"PK slow package"
        return blob, {
            "version": "9.9.9",
            "sha256": hashlib.sha256(blob).hexdigest(),
            "size": len(blob),
        }

    monkeypatch.setattr(listener_routes, "build_package", blocking_build)

    async def ticker() -> None:
        nonlocal ticks
        while True:
            if (
                build_started.is_set()
                and ticks - int(observations.get("ticks_at_start", ticks)) >= 5
            ):
                ticked_while_building.set()
            ticks += 1
            await asyncio.sleep(0.001)

    ticking = asyncio.create_task(ticker())
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            response = await client.get("/api/v1/listener/package")
    finally:
        ticking.cancel()
        with suppress(asyncio.CancelledError):
            await ticking

    assert response.status_code == 200
    assert observations["saw_ticks"] is True
    start = int(observations["ticks_at_start"])  # type: ignore[arg-type]
    end = int(observations["ticks_at_end"])  # type: ignore[arg-type]
    assert end - start >= 5


async def test_cached_requests_keep_the_event_loop_live(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr(
        listener_routes, "build_package", _fake_listener_build(calls, b"PK package")
    )
    ticks = 0

    async def ticker() -> None:
        nonlocal ticks
        while True:
            ticks += 1
            await asyncio.sleep(0.001)

    ticking = asyncio.create_task(ticker())
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            await client.get("/api/v1/listener/package")
            before = ticks
            for _ in range(20):
                response = await client.get("/api/v1/listener/package")
                assert response.status_code == 200
            await asyncio.sleep(0.01)
    finally:
        ticking.cancel()
        with suppress(asyncio.CancelledError):
            await ticking

    assert len(calls) == 1
    assert ticks > before


# -- 缓存底层：归一化、有界、single-flight、异常不缓存 ----------------------------


def test_canonical_base_url_collapses_case_port_and_trailing_slash() -> None:
    assert canonical_base_url("HTTP://Arena.Example.com:80/") == "http://arena.example.com"
    assert canonical_base_url("https://Arena.Example.com:443") == "https://arena.example.com"
    assert canonical_base_url("https://arena.example.com/arena/") == (
        "https://arena.example.com/arena"
    )
    assert canonical_base_url("https://arena.example.com/?x=1") == "https://arena.example.com"


def test_canonical_base_url_only_strips_the_scheme_default_port() -> None:
    # 四种 scheme×端口组合：只有与 scheme 匹配的默认端口被剥离
    assert canonical_base_url("http://h:80") == "http://h"
    assert canonical_base_url("https://h:443") == "https://h"
    assert canonical_base_url("http://h:443") == "http://h:443"
    assert canonical_base_url("https://h:80") == "https://h:80"
    assert canonical_base_url("http://h:8080") == "http://h:8080"
    # 语义不同的 base 不能合成同一个缓存键（http://h:443 是 443 端口的明文监听）
    assert canonical_base_url("http://h:443") != canonical_base_url("http://h")


async def test_static_cache_is_bounded_and_single_flight() -> None:
    cache: StaticBuildCache[str] = StaticBuildCache(
        name="test", maxsize=2, normalize=str.strip
    )
    calls = 0
    started = threading.Event()
    release = threading.Event()

    def build(key: str) -> str:
        nonlocal calls
        calls += 1
        started.set()
        assert release.wait(2)
        return key.upper()

    results: list[str] = []

    async def one() -> None:
        results.append(await cache.get(" a ", build))

    tasks = [asyncio.create_task(one()) for _ in range(5)]
    assert await asyncio.to_thread(started.wait, 2)
    release.set()
    await asyncio.gather(*tasks)

    assert results == ["A"] * 5
    assert calls == 1
    assert cache.stats() == {"hits": 4, "builds": 1, "entries": 1, "maxsize": 2}

    for key in ("b", "c"):
        assert await cache.get(key, lambda value: value) == key
    assert cache.stats()["entries"] == 2
    builds_before = cache.stats()["builds"]

    # LRU：刚读过的 b 移到队尾，插入 d 时淘汰 c 而不是 b
    assert await cache.get("b", lambda value: value) == "b"
    assert cache.stats()["builds"] == builds_before
    assert await cache.get("d", lambda value: value) == "d"
    assert await cache.get("c", lambda value: value) == "c"
    assert cache.stats()["builds"] == builds_before + 2
    assert cache.stats()["entries"] == 2


async def test_static_cache_does_not_cache_failures() -> None:
    cache: StaticBuildCache[str] = StaticBuildCache(name="test")
    calls = 0

    def flaky(key: str) -> str:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("boom")
        return key.upper()

    with pytest.raises(RuntimeError):
        await cache.get("a", flaky)
    assert await cache.get("a", flaky) == "A"
    assert calls == 2


async def test_static_cache_keeps_non_default_scheme_ports_distinct() -> None:
    cache: StaticBuildCache[str] = StaticBuildCache(
        name="port-defaults", normalize=canonical_base_url
    )
    seen: list[str] = []

    def build(key: str) -> str:
        seen.append(key)
        return key

    # http://h:443 与 http://h 是两个不同端口，缓存不能合并
    assert await cache.get("http://h:443", build) == "http://h:443"
    assert await cache.get("http://h", build) == "http://h"
    assert seen == ["http://h:443", "http://h"]
    assert cache.stats()["builds"] == 2
