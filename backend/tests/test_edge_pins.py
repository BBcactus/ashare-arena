"""东财边缘钉子：datacenter-web 覆盖 + 未知主机不受影响 + 探测失败回退 DNS。

不联网：`_probe` / `_discover` / `_orig_getaddrinfo` 全部用假实现。真实的候选 IP
实测结果见 `app/shared/net/edge.py` 的 `DEFAULT_PINS` 注释与本次交付报告。
"""
from __future__ import annotations

import json

import pytest

from app.shared.net import edge

HOST = "datacenter-web.eastmoney.com"


@pytest.fixture(autouse=True)
def _reset_edge_state(monkeypatch):
    monkeypatch.setattr(edge, "_state", {})
    monkeypatch.setattr(edge, "_state_ip", {})
    monkeypatch.setattr(edge, "_seed_state", {})
    monkeypatch.setattr(edge, "_enabled", True)
    monkeypatch.setattr(edge, "_pin_override", None)
    monkeypatch.setattr(edge, "_probe_ttl", 600.0)


def test_default_pins_cover_datacenter_web() -> None:
    table = edge.pins()

    assert HOST in table
    assert table[HOST], "datacenter-web 必须有至少一个实测可用的边缘 IP"
    # push2 的既有钉子不能被覆盖掉
    assert table["push2.eastmoney.com"] == ["61.129.249.5"]


def test_datacenter_uses_its_own_probe_path_and_json_field() -> None:
    spec = edge.PROBE_SPECS[HOST]

    assert spec.path.startswith("/api/data/v1/get")
    assert (spec.field, spec.expected) == ("success", True)
    # push2 仍看行情接口的 rc
    assert (edge.PROBE_SPECS["push2.eastmoney.com"].field,
            edge.PROBE_SPECS["push2.eastmoney.com"].expected) == ("rc", 0)


def test_probe_spec_requires_exact_json_success() -> None:
    spec = edge.PROBE_SPECS[HOST]

    assert spec.accepts({"success": True, "result": {"data": []}})
    # `"success": 1` / 字符串 / 缺失都不是上游契约里的 true，不能算活
    assert not spec.accepts({"success": 1})
    assert not spec.accepts({"success": "true"})
    assert not spec.accepts({"code": 0})
    # 空壳/错误页解析不出 dict
    assert not spec.accepts([])
    assert not spec.accepts(None)
    # push2：rc 必须是 0
    assert edge.PROBE_SPECS["push2.eastmoney.com"].accepts({"rc": 0, "data": {}})
    assert not edge.PROBE_SPECS["push2.eastmoney.com"].accepts({"rc": 102})


def _chunked(body: bytes, size: int = 256) -> bytes:
    parts = []
    for i in range(0, len(body), size):
        piece = body[i:i + size]
        parts.append(f"{len(piece):x}\r\n".encode() + piece + b"\r\n")
    parts.append(b"0\r\n\r\n")
    return b"".join(parts)


def _fake_tls(monkeypatch, response: bytes, *, step: int = 4096):
    class _TLS:
        def __init__(self) -> None:
            self._buf = response
            self.closed = False

        def sendall(self, _data) -> None:
            pass

        def recv(self, size: int) -> bytes:
            size = min(size, step)
            chunk, self._buf = self._buf[:size], self._buf[size:]
            return chunk

        def close(self) -> None:
            self.closed = True

    tls = _TLS()

    class _Context:
        def wrap_socket(self, sock, server_hostname):
            return tls

    monkeypatch.setattr(edge.socket, "create_connection", lambda *a, **k: object())
    monkeypatch.setattr(edge.ssl, "create_default_context", lambda: _Context())
    return tls


def test_probe_parses_body_json_instead_of_matching_bytes(monkeypatch) -> None:
    """不带空格的 `{"success":true}` 与带空格的都要能判活；502/非 JSON 判死。"""
    _fake_tls(
        monkeypatch,
        b"HTTP/1.1 200 OK\r\nContent-Length: 28\r\n\r\n"
        b'{"success": true, "code": 0}',
    )
    assert edge._probe(HOST, "120.232.98.100") is True

    _fake_tls(
        monkeypatch,
        b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 28\r\n\r\n"
        b'{"success": true, "code": 0}',
    )
    assert edge._probe(HOST, "120.232.98.100") is False

    _fake_tls(
        monkeypatch, b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\n\r\nhello"
    )
    assert edge._probe(HOST, "120.232.98.100") is False


def test_unknown_host_is_not_pinned_and_never_probed(monkeypatch) -> None:
    def _boom(host: str, ip: str) -> bool:
        raise AssertionError(f"未知主机不应被探测：{host} {ip}")

    monkeypatch.setattr(edge, "_probe", _boom)
    monkeypatch.setattr(edge, "_discover", _boom)

    assert edge.host_ip("example.com") is None


def test_datacenter_pin_returns_verified_ip(monkeypatch) -> None:
    probed: list[tuple[str, str]] = []

    def _probe(host: str, ip: str) -> bool:
        probed.append((host, ip))
        return ip == "120.232.98.100"

    monkeypatch.setattr(edge, "_probe", _probe)
    monkeypatch.setattr(edge, "_discover", lambda host: [])

    assert edge.host_ip(HOST) == "120.232.98.100"
    assert probed[0] == (HOST, edge.DEFAULT_PINS[HOST][0])


def test_pinned_ip_is_returned_from_getaddrinfo(monkeypatch) -> None:
    monkeypatch.setattr(edge, "_probe", lambda host, ip: True)
    monkeypatch.setattr(edge, "_discover", lambda host: [])
    calls: list[str] = []

    def _orig(host, port, family=0, type=0, proto=0, flags=0):
        calls.append(host)
        return [(2, 1, 6, "", (host, port))]

    monkeypatch.setattr(edge, "_orig_getaddrinfo", _orig)

    result = edge._patched_getaddrinfo(HOST.encode(), 443)

    assert calls == [edge.DEFAULT_PINS[HOST][0]]
    assert result[0][4][0] == edge.DEFAULT_PINS[HOST][0]


def test_probe_failure_falls_back_to_normal_dns(monkeypatch) -> None:
    """所有候选都探不通时必须回退 DNS，不能硬失败。"""
    monkeypatch.setattr(edge, "_probe", lambda host, ip: False)
    monkeypatch.setattr(edge, "_discover", lambda host: ["203.0.113.9"])
    calls: list[str] = []

    def _orig(host, port, family=0, type=0, proto=0, flags=0):
        calls.append(host)
        return [(2, 1, 6, "", ("198.51.100.7", port))]

    monkeypatch.setattr(edge, "_orig_getaddrinfo", _orig)

    assert edge.host_ip(HOST) is None
    result = edge._patched_getaddrinfo(HOST.encode(), 443)

    assert calls == [HOST.encode()]  # 回退时按调用方原样传回域名（bytes 进 bytes 出）
    assert result[0][4][0] == "198.51.100.7"


def test_discovery_is_per_host(monkeypatch) -> None:
    """datacenter-web 的候选必须来自它自己的 DoH 域名，不能复用 push2ex。"""
    seen: list[str] = []

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return b'{"Answer":[{"type":1,"data":"203.0.113.5"}]}'

    def _urlopen(req, timeout=0):
        seen.append(req.full_url)
        return _Resp()

    monkeypatch.setattr(edge.urllib.request, "urlopen", _urlopen)

    assert edge._discover(HOST) == ["203.0.113.5"]
    assert "datacenter-web.eastmoney.com" in seen[0]


def test_probe_decodes_chunked_transfer(monkeypatch) -> None:
    """CDN 回 `Transfer-Encoding: chunked`（body 以 `38d\\r\\n` 开头）时也必须判活。"""
    parts = [b'{"success": true, "code": 0, "result": {"data": [']
    for i in range(200):
        parts.append(f'{{"DIM_DATE":"2026-12-01","RZRQYE":{i}}}'.encode() + (b"," if i < 199 else b""))
    parts.append(b"]}}")
    payload = b"".join(parts)
    response = (
        b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\n"
        b"Transfer-Encoding: chunked\r\n\r\n" + _chunked(payload)
    )
    for step in (4096, 7):  # 一次收全 / 逐小片收（跨 chunk 边界）
        _fake_tls(monkeypatch, response, step=step)
        assert edge._probe(HOST, "120.232.98.104") is True, f"step={step}"


def test_probe_chunked_business_failure_is_dead(monkeypatch) -> None:
    response = (
        b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"
        + _chunked(b'{"success": false, "message": "busy"}')
    )
    _fake_tls(monkeypatch, response, step=5)
    assert edge._probe(HOST, "120.232.98.104") is False


def test_probe_content_length_reads_exact_body(monkeypatch) -> None:
    body = b'{"success": true}'
    response = (
        b"HTTP/1.1 200 OK\r\nContent-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body
    )
    _fake_tls(monkeypatch, response, step=3)
    assert edge._probe(HOST, "120.232.98.100") is True


def test_probe_rejects_truncated_content_length_body(monkeypatch) -> None:
    """声明 28 字节、实际只发 12 字节：连接提前 EOF，必须判死而不是解析半截 body。"""
    body = b'{"success": true, "code": 0}'
    response = (
        b"HTTP/1.1 200 OK\r\nContent-Length: "
        + str(len(body)).encode()
        + b"\r\n\r\n"
        + body[:12]
    )
    _fake_tls(monkeypatch, response, step=5)

    assert edge._probe(HOST, "120.232.98.100") is False


def test_probe_rejects_short_body_even_when_json_is_valid(monkeypatch) -> None:
    """声明 40 字节、实际只发 16 字节的**合法** `{"success":true}`：必须判死。

    这才是真正能区分新旧实现的回归：body 本身能解析、业务字段也合格，只看
    `json.loads` 的旧实现会返回 True，把说谎/截断的边缘钉住。新实现按
    `Content-Length` 读满，短读直接判死。
    """
    short = b'{"success":true}'
    assert len(short) == 16
    response = (
        b"HTTP/1.1 200 OK\r\nContent-Length: 40\r\n\r\n" + short
    )
    for step in (4096, 5):  # 一次收全 / 逐小片收，短读都必须暴露
        _fake_tls(monkeypatch, response, step=step)
        assert edge._probe(HOST, "120.232.98.100") is False, f"step={step}"


def test_read_body_rejects_short_read_that_is_valid_json() -> None:
    """直接锁 `_read_body`：短读 + 合法 JSON 返回 None，绝不把半截 body 交给调用方。"""
    short = b'{"success":true}'

    class _TLS:
        def __init__(self) -> None:
            self._chunks = [short[:5], short[5:]]

        def recv(self, size: int) -> bytes:
            return self._chunks.pop(0) if self._chunks else b""

    head = b"HTTP/1.1 200 OK\r\nContent-Length: 40"
    assert edge._read_body(_TLS(), head, b"") is None


def test_probe_rejects_negative_content_length(monkeypatch) -> None:
    _fake_tls(
        monkeypatch,
        b"HTTP/1.1 200 OK\r\nContent-Length: -1\r\n\r\n"
        b'{"success": true, "code": 0}',
    )
    assert edge._probe(HOST, "120.232.98.100") is False


def test_configure_pins_merges_with_defaults_custom_wins() -> None:
    """`EM_EDGE_PINS` 只覆盖自己声明的域名，不能把默认的 datacenter 钉子整表挤掉。"""
    edge.configure(pins={"push2.eastmoney.com": ["203.0.113.9"]})

    table = edge.pins()

    assert table["push2.eastmoney.com"] == ["203.0.113.9"]
    assert table["datacenter-web.eastmoney.com"] == edge.DEFAULT_PINS[
        "datacenter-web.eastmoney.com"
    ]
    assert table["push2his.eastmoney.com"] == edge.DEFAULT_PINS["push2his.eastmoney.com"]


def test_configure_pins_json_string_also_merges() -> None:
    edge.configure(pins=json.dumps({"push2his.eastmoney.com": ["203.0.113.10"]}))

    table = edge.pins()

    assert table["push2his.eastmoney.com"] == ["203.0.113.10"]
    assert table["datacenter-web.eastmoney.com"] == edge.DEFAULT_PINS[
        "datacenter-web.eastmoney.com"
    ]


def test_configure_pins_null_value_falls_back_to_defaults() -> None:
    """`EM_EDGE_PINS` 某域名为 `null`：跳过覆盖、保留默认钉子，不能抛 TypeError。"""
    edge.configure(pins=json.dumps({"push2.eastmoney.com": None}))

    table = edge.pins()

    assert table["push2.eastmoney.com"] == edge.DEFAULT_PINS["push2.eastmoney.com"]
    assert table["datacenter-web.eastmoney.com"] == edge.DEFAULT_PINS[
        "datacenter-web.eastmoney.com"
    ]


def test_configure_pins_empty_list_disables_that_host() -> None:
    """显式 `[]` = 关闭该域名的钉子（走正常 DNS），不是回落默认。"""
    edge.configure(pins={"push2.eastmoney.com": []})

    table = edge.pins()

    assert "push2.eastmoney.com" not in table
    # 其它域名不受影响
    assert table["datacenter-web.eastmoney.com"] == edge.DEFAULT_PINS[
        "datacenter-web.eastmoney.com"
    ]
    # 即使默认表里还有该域名，host_ip 也必须返回 None
    assert edge.host_ip("push2.eastmoney.com") is None


def test_configure_clears_cached_probe_state() -> None:
    """重新配置后旧的探活结论必须失效，否则换了钉子仍按旧 IP 走。"""
    edge._state[HOST] = (True, 1.0)
    edge._state_ip[HOST] = "203.0.113.9"

    edge.configure(pins={HOST: ["203.0.113.10"]})

    assert edge._state == {}
    assert edge._state_ip == {}


def test_probe_failure_falls_back_to_default_pins_for_same_host(monkeypatch) -> None:
    """自定义钉子全部探不通时，先回落默认表同域名的边缘，最后才走 DNS。"""
    edge.configure(pins={HOST: ["203.0.113.9"]})
    monkeypatch.setattr(edge, "_discover", lambda host: [])
    probed: list[str] = []

    def _fake_probe(host: str, ip: str) -> bool:
        probed.append(ip)
        return ip in edge.DEFAULT_PINS[HOST]

    monkeypatch.setattr(edge, "_probe", _fake_probe)

    assert edge.host_ip(HOST) == edge.DEFAULT_PINS[HOST][0]
    # 自定义钉子先试、失败后再试默认钉子的第一台；探到可用即停。
    assert probed == ["203.0.113.9", edge.DEFAULT_PINS[HOST][0]]


def test_probe_failure_falls_back_to_dns_when_disabled_host(monkeypatch) -> None:
    """关闭钉子的域名不探活、也不回落到默认表，直接走 DNS。"""
    edge.configure(pins={HOST: []})
    monkeypatch.setattr(edge, "_probe", lambda host, ip: pytest.fail("不应探活"))
    monkeypatch.setattr(edge, "_discover", lambda host: pytest.fail("不应发现候选"))

    assert edge.host_ip(HOST) is None
