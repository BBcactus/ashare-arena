"""钉边缘 IP 的连接层实现：与事件循环无关 + 请求层换钉子。

2026-12-04 事故：uvicorn 选了 uvloop，uvloop 的 `getaddrinfo` 走 libc，`socket.getaddrinfo`
补丁从来没被调用过，钉子在生产上一直空转（请求全打到被封的 DNS 边缘后 `Server disconnected`）。
这里锁住两条回归：连接层的 host 改写、以及请求层判坏后换下一台。
"""
from __future__ import annotations

import time

import httpcore

from app.marketdata.infrastructure import transport as transport_mod
from app.marketdata.infrastructure.pinned_backend import PinnedNetworkBackend
from app.shared.net import edge

HOST = "push2.eastmoney.com"


class _FakeStream:
    """connect_tcp 的返回值只被透传，内容无所谓。"""


class _RecordingBackend(httpcore.AsyncNetworkBackend):
    def __init__(self) -> None:
        self.calls: list[tuple[str, int]] = []

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        self.calls.append((host, port))
        return _FakeStream()

    async def connect_unix_socket(self, path, timeout=None, socket_options=None):
        return _FakeStream()

    async def sleep(self, seconds: float) -> None:
        return None


def _reset(host: str, *, bad: str | None = None) -> None:
    with edge._lock:
        edge._state.pop(host, None)
        edge._state_ip.pop(host, None)
        if bad:
            edge._bad_edges[f"{host}|{bad}"] = time.time() + 60


def _cleanup(*keys: str) -> None:
    with edge._lock:
        for key in keys:
            edge._bad_edges.pop(key, None)
        edge._state.pop(HOST, None)
        edge._state_ip.pop(HOST, None)


async def test_backend_rewrites_only_pinned_hosts(monkeypatch):
    monkeypatch.setattr(
        edge, "host_ip", lambda host: "61.129.249.5" if host == HOST else None
    )
    inner = _RecordingBackend()
    backend = PinnedNetworkBackend(inner)
    await backend.connect_tcp(HOST, 443)
    await backend.connect_tcp("qt.gtimg.cn", 443)
    assert inner.calls == [("61.129.249.5", 443), ("qt.gtimg.cn", 443)]


async def test_backend_passes_through_when_probe_raises(monkeypatch):
    def boom(host: str) -> str | None:
        raise RuntimeError("探活炸了")

    monkeypatch.setattr(edge, "host_ip", boom)
    inner = _RecordingBackend()
    await PinnedNetworkBackend(inner).connect_tcp(HOST, 443)
    assert inner.calls == [(HOST, 443)]


def test_report_failure_marks_current_edge_bad(monkeypatch):
    monkeypatch.setattr(edge, "_probe_ttl", 60.0)
    _reset(HOST)
    with edge._lock:
        edge._state[HOST] = (True, time.time())
        edge._state_ip[HOST] = "1.1.1.1"
    try:
        edge.report_failure(HOST)
        with edge._lock:
            assert f"{HOST}|1.1.1.1" in edge._bad_edges
            assert HOST not in edge._state
            assert HOST not in edge._state_ip
    finally:
        _cleanup(f"{HOST}|1.1.1.1")


def test_host_ip_skips_edges_marked_bad(monkeypatch):
    probed: list[str] = []
    _reset(HOST, bad="1.1.1.1")
    monkeypatch.setattr(edge, "pins", lambda: {HOST: ["1.1.1.1", "2.2.2.2"]})
    monkeypatch.setattr(edge, "_discover", lambda host: [])
    monkeypatch.setattr(edge, "_probe", lambda host, ip: probed.append(ip) or True)
    try:
        assert edge.host_ip(HOST) == "2.2.2.2"
        assert probed == ["2.2.2.2"]  # 判坏的那台根本没探
    finally:
        _cleanup(f"{HOST}|1.1.1.1")


def test_build_client_installs_network_backend():
    backend = _RecordingBackend()
    client = transport_mod.build_client(network_backend=backend)
    pool = client._transport._pool
    assert isinstance(pool, httpcore.AsyncConnectionPool)
    assert pool._network_backend is backend


def test_build_client_without_backend_keeps_default_backend():
    client = transport_mod.build_client()
    assert not isinstance(
        getattr(client._transport._pool, "_network_backend", None), PinnedNetworkBackend
    )
