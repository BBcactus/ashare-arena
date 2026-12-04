"""东财行情域的「钉边缘」兜底。

2026-11-12 事故：`push2` / `push2his` 正常 DNS 命中的几台 CDN 边缘对本机出口
握手成功、发完请求直接断连接（`RemoteDisconnected`），而钉到 `61.129.249.5`（`push2ex`
在用的上海电信边缘）后 `ulist/clist/stock/get/kline/fflow` 全部 200。ashare-arena 在
2026-11-19 晚上复现了同一现象（`Server disconnected without sending a response`）。

2026-12-01：`datacenter-web.eastmoney.com`（龙虎榜 / 两融的上游）没在覆盖内，DNS
抖动时这两条链路直接失败。现在它也进钉子表，探活走自己的数据接口并解析 JSON
检查 `success is True`（不再做字节级标记匹配）；候选边缘按该域名自己的 DoH 结果发现，
不再复用 push2 的。

做法：进程内把域名解析到一个「已验证可用」的边缘 IP，请求本身不变（URL、SNI、
证书全按域名走）。边缘不通就退回正常 DNS，不会比现在更差。

候选边缘：先钉死的默认表，再用 DoH 查该域名的引流域名当前边缘 IP——同一批 CDN
边缘通常同时服务同域，东财换边缘后下次探测自动跟上。

配置（`core/config.py`）：
- `em_edge_enabled`（默认 True）：关掉就不打补丁；
- `em_edge_pins`：JSON，形如 `{"push2.eastmoney.com":["1.2.3.4"]}`，按域名覆盖默认钉子；
  值为 `null` = 回落默认钉子，值为 `[]` = **关闭该域名的钉子**（走正常 DNS）；
- `em_edge_probe_ttl`：一台边缘好不好，多久内不重复探（默认 600s）。

2026-12-04：补丁只覆盖 `socket.getaddrinfo`，而 uvicorn 默认选 uvloop——uvloop 的
`getaddrinfo` 走 libc，被补丁的 Python 函数根本不会被调用，钉子在生产上一直是空转。
现在连接层的钉子由 `marketdata/infrastructure/pinned_backend.py` 承担（与事件循环
无关）；socket 补丁保留，兜住同步调用（探活自检、urllib）。请求层断连时调用
`report_failure(host)` 把当前钉子判坏、换下一台（见 eastmoney `_get_json`）。

自检：`python -m app.shared.net.edge`
"""
from __future__ import annotations

import json
import logging
import socket
import ssl
import threading
import time
import urllib.request
from dataclasses import dataclass

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ProbeSpec:
    """一台边缘的「探活请求 + 业务成功判据」。

    不同域名的最小可用路径不一样：`push2` 走行情接口、看 `rc == 0`；
    `datacenter-web` 走数据接口、看 `success is True`。只看 HTTP 200 不够——
    坏 IP 也可能返回 502 或一份空壳 JSON，所以必须把响应体当 JSON 解析后看字段。
    """

    path: str
    field: str
    expected: object

    def accepts(self, payload: object) -> bool:
        """响应体必须能解析成 JSON 对象，且指定字段等于期望值。

        布尔字段用 `is` 严格比较：`"success": 1` 不是上游契约里的 `true`，不能算活。
        """
        if not isinstance(payload, dict):
            return False
        value = payload.get(self.field)
        if isinstance(self.expected, bool):
            return value is self.expected
        return value == self.expected


PUSH2_PROBE = ProbeSpec(
    "/api/qt/ulist.np/get?fltt=2&secids=1.000001&fields=f2", "rc", 0
)
#: 两融汇总（`RPTA_RZRQ_LSHJ`）是 datacenter 上最轻的一条报表，一次一行。
DATACENTER_PROBE = ProbeSpec(
    "/api/data/v1/get?reportName=RPTA_RZRQ_LSHJ&columns=ALL"
    "&sortColumns=DIM_DATE&sortTypes=-1&pageNumber=1&pageSize=1&source=WEB&client=WEB",
    "success",
    True,
)

# 2026-12-01 事故补充：`datacenter-web`（龙虎榜 / 两融）不在钉子里，DNS 抖动时
# 这两条链路直接打穿。下面的 IP 是 2026-12-02 对当前 DNS 返回的 8 个候选逐个做
# 「TLS 握手 + 证书校验 + JSON 业务响应」实测可用的三台边缘（HTTP 200、success=true、
# 响应 {version,result{pages,data,count},success,message,code}，单次 89–147ms）。
DEFAULT_PINS: dict[str, list[str]] = {
    "push2.eastmoney.com": ["61.129.249.5"],
    "push2his.eastmoney.com": ["61.129.249.5"],
    "datacenter-web.eastmoney.com": [
        "120.232.98.104",
        "120.232.98.100",
        "183.232.174.111",
    ],
}

PROBE_SPECS: dict[str, ProbeSpec] = {
    "push2.eastmoney.com": PUSH2_PROBE,
    "push2his.eastmoney.com": PUSH2_PROBE,
    "datacenter-web.eastmoney.com": DATACENTER_PROBE,
}
DEFAULT_PROBE = PUSH2_PROBE

# 拿候选边缘用的「引流域名」：它本身可解析可达，同一批边缘也服务目标域名。
# `datacenter-web` 有独立的 CDN 边缘，不能拿 push2 的候选去探它。
DEFAULT_SEED_HOSTS = ("push2ex.eastmoney.com",)
DISCOVERY_SEEDS: dict[str, tuple[str, ...]] = {
    "push2.eastmoney.com": DEFAULT_SEED_HOSTS,
    "push2his.eastmoney.com": DEFAULT_SEED_HOSTS,
    "datacenter-web.eastmoney.com": ("datacenter-web.eastmoney.com",),
}
DOH_URL = "http://223.5.5.5/resolve?name={host}&type=A"

PROBE_TIMEOUT = 3.0
DOH_TIMEOUT = 2.5
MAX_CANDIDATES = 6

_orig_getaddrinfo = socket.getaddrinfo
_lock = threading.Lock()
_installed = False
_enabled = True
_pin_override: dict[str, list[str]] | None = None
_probe_ttl = 600.0
_state: dict[str, tuple[bool, float]] = {}
_state_ip: dict[str, str | None] = {}
#: 每个域名各自缓存的 DoH 探测结果；`datacenter-web` 不能复用 push2 的候选。
_seed_state: dict[str, tuple[bool, float, tuple[str, ...]]] = {}
#: 请求层判坏的钉子：`f"{host}|{ip}" -> 冷却截止时间`，期内不再尝试这台。
#: 探活能过但发完请求就断的边缘（2026-11-12 / 11-19 事故形态）只能靠这条兜。
_bad_edges: dict[str, float] = {}


def configure(*, enabled: bool = True, pins: str | dict | None = None, probe_ttl: float = 600.0) -> None:
    """从 settings 注入配置（必须在 install 之前调）。"""
    global _enabled, _pin_override, _probe_ttl
    _enabled = enabled
    _probe_ttl = probe_ttl
    if isinstance(pins, str):
        try:
            parsed = json.loads(pins) if pins.strip() else None
        except ValueError:
            logger.warning("EM_EDGE_PINS 不是合法 JSON，忽略：%s", pins)
            parsed = None
        _pin_override = parsed if isinstance(parsed, dict) else None
    elif isinstance(pins, dict):
        _pin_override = pins
    else:
        _pin_override = None
    # 配置变了，旧的探活结论不再可信：清掉已缓存的「这个域名钉哪台」结果，
    # 下一次 host_ip() 按新表重新探活。
    with _lock:
        _state.clear()
        _state_ip.clear()


def pins() -> dict[str, list[str]]:
    """当前生效的钉子表：默认表 ← 环境变量/配置覆盖（自定义优先）。

    覆盖是**按域名合并**而不是整表替换：`EM_EDGE_PINS` 只声明 `push2` 时，
    默认表里的 `datacenter-web` 钉子仍要保留，不能被整表覆盖悄悄挤掉。

    单个域名的语义：
    - `null` → 回落默认钉子（该域名仍走默认表）；
    - `[]`   → 关闭该域名的钉子（从结果里移除，走正常 DNS）；
    - 非空列表 → 覆盖该域名的钉子。
    """
    if not _enabled:
        return {}
    merged = {host: list(ips) for host, ips in DEFAULT_PINS.items()}
    if _pin_override:
        for host, ips in _pin_override.items():
            key = str(host)
            if ips is None:
                # 显式 `null` = 不覆盖该域名，保留默认钉子（不能迭代 None）。
                continue
            values = [str(x) for x in ips]
            if not values:
                # 显式空列表 = 关闭该域名的钉子（恢复「不钉、走 DNS」的旧能力）。
                merged.pop(key, None)
                continue
            merged[key] = values
    return {host: ips for host, ips in merged.items() if ips}


def _recv_head(tls) -> tuple[bytes, bytes] | None:
    """读到 `\\r\\n\\r\\n` 为止，返回（响应头, 头之后已收到的字节）；连不上/读空返回 None。"""
    buf = b""
    while b"\r\n\r\n" not in buf and len(buf) < 16384:
        chunk = tls.recv(4096)
        if not chunk:
            break
        buf += chunk
    head, separator, rest = buf.partition(b"\r\n\r\n")
    return (head, rest) if separator else None


def _read_chunked(tls, rest: bytes) -> bytes:
    """解 HTTP/1.1 chunked 传输（CDN 边缘会按需在 chunked / Content-Length 之间切换）。

    原始报文形如 `38d\\r\\n{json}\\r\\n0\\r\\n\\r\\n`，直接 `json.loads` 会解析失败、
    把真边缘误判成死。
    """
    body = b""
    pending = rest
    while True:
        while b"\r\n" not in pending:
            chunk = tls.recv(4096)
            if not chunk:
                return body
            pending += chunk
        line, _, pending = pending.partition(b"\r\n")
        try:
            size = int(line.split(b";", 1)[0].strip() or b"0", 16)
        except ValueError:
            return body
        if size == 0:
            return body
        while len(pending) < size + 2:
            chunk = tls.recv(4096)
            if not chunk:
                return body + pending[:size]
            pending += chunk
        body += pending[:size]
        pending = pending[size + 2:]  # 跳过 chunk 结尾的 CRLF


def _read_body(tls, head: bytes, rest: bytes) -> bytes | None:
    """按响应头的传输方式取完整 body：chunked 解块，Content-Length 按长度读，其余读到 EOF。"""
    headers = {}
    for line in head.split(b"\r\n")[1:]:
        name, _, value = line.partition(b":")
        headers[name.strip().lower()] = value.strip().lower()
    if b"chunked" in headers.get(b"transfer-encoding", b""):
        return _read_chunked(tls, rest)
    length = headers.get(b"content-length")
    if length is not None:
        try:
            want = int(length)
        except ValueError:
            return None
        if want < 0:
            return None
        body = rest
        while len(body) < want:
            chunk = tls.recv(4096)
            if not chunk:
                # 声明了 N 字节却只收到 < N：连接被截断或边缘说谎，判死。
                # 拿半截 body 去 json.loads 可能恰好解析成功（例如截在字符串外），
                # 那会把坏边缘当成活 IP 钉住。
                return None
            body += chunk
        return body[:want]
    body = rest
    while len(body) < 32768:
        chunk = tls.recv(4096)
        if not chunk:
            break
        body += chunk
    return body


def _probe(host: str, ip: str) -> bool:
    """直连某台边缘：TLS 握手 + 发一个最小请求，必须 200 且 JSON 业务字段合格才算活。

    只看状态行不够：随便一个坏 IP 也能拿到 `502 Bad Gateway`（还带东财证书）；
    响应体也可能是空壳/错误页。所以按 `ProbeSpec` 解析 JSON 再看字段
    （push2 的 `rc == 0` / datacenter 的 `success is True`），不做字节级标记匹配。

    传输层两种都要处理：CDN 边缘可能回 `Transfer-Encoding: chunked`（body 以
    `38d\\r\\n` 开头），也可能回 `Content-Length`；上游 `Content-Type` 是 `text/plain`。
    """
    spec = PROBE_SPECS.get(host, DEFAULT_PROBE)
    sock = None
    try:
        sock = socket.create_connection((ip, 443), timeout=PROBE_TIMEOUT)
        ctx = ssl.create_default_context()
        tls = ctx.wrap_socket(sock, server_hostname=host)
        sock = tls
        req = (
            f"GET {spec.path} HTTP/1.1\r\nHost: {host}\r\n"
            "User-Agent: Mozilla/5.0\r\nConnection: close\r\n\r\n"
        )
        tls.sendall(req.encode())
        head_rest = _recv_head(tls)
        if head_rest is None:
            return False
        head, rest = head_rest
        if not head.startswith(b"HTTP/1.") or b" 200" not in head[:64]:
            return False
        body = _read_body(tls, head, rest)
        if not body:
            return False
        try:
            payload = json.loads(body.decode("utf-8", "replace"))
        except ValueError:
            return False
        return spec.accepts(payload)
    except OSError:
        return False
    finally:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass


def _discover(host: str) -> list[str]:
    """用该域名的引流域名查一批当前可达的边缘 IP；查不到就返回空，不影响钉子表。"""
    seeds = DISCOVERY_SEEDS.get(host, DEFAULT_SEED_HOSTS)
    with _lock:
        ok, at, ips = _seed_state.get(host, (False, 0.0, ()))
        if at and (time.time() - at) < _probe_ttl:
            return list(ips) if ok else []
    found: list[str] = []
    for seed in seeds:
        try:
            req = urllib.request.Request(
                DOH_URL.format(host=seed), headers={"User-Agent": "curl/8"}
            )
            with urllib.request.urlopen(req, timeout=DOH_TIMEOUT) as resp:
                payload = json.loads(resp.read().decode("utf-8", "replace"))
        except Exception:
            logger.debug("DoH 查询引流域名失败：%s（目标 %s）", seed, host, exc_info=True)
            continue
        for ans in (payload or {}).get("Answer") or []:
            ip = str((ans or {}).get("data") or "")
            if (ans or {}).get("type") == 1 and ip.count(".") == 3 and ip not in found:
                found.append(ip)
    with _lock:
        _seed_state[host] = (bool(found), time.time(), tuple(found[:MAX_CANDIDATES]))
    return found[:MAX_CANDIDATES]


def host_ip(host: str) -> str | None:
    """这个域名该钉哪台边缘；没配或探不通返回 None（走正常 DNS）。"""
    table = pins()
    if host not in table:
        return None
    with _lock:
        ok, at = _state.get(host, (False, 0.0))
        warm = at and (time.time() - at) < _probe_ttl
        warm_ip = _state_ip.get(host)
    if warm:
        return warm_ip if ok else None
    cands = list(table.get(host) or [])
    # 自定义钉子全部探不通时，先回落到默认表里同域名的边缘，再试 DoH 发现的候选，
    # 都失败才走正常 DNS——覆盖配置写错不该让整条采集链路直接降级。
    for ip in DEFAULT_PINS.get(host, ()):
        if ip not in cands:
            cands.append(ip)
    for ip in _discover(host):
        if ip not in cands:
            cands.append(ip)
    now = time.time()
    for ip in cands[: MAX_CANDIDATES + len(table.get(host) or ())]:
        with _lock:
            until = _bad_edges.get(f"{host}|{ip}", 0.0)
        if until > now:
            logger.debug(
                "跳过已判坏的边缘 %s -> %s（%.0fs 后重试）", host, ip, until - now
            )
            continue
        ok = _probe(host, ip)
        with _lock:
            _state[host] = (ok, time.time())
            _state_ip[host] = ip if ok else None
        if ok:
            logger.info("东财边缘钉住 %s -> %s", host, ip)
            return ip
    logger.warning("东财边缘全部探不通，退回正常 DNS：%s", host)
    return None


def enabled() -> bool:
    """钉子功能总开关（`em_edge_enabled`）。"""
    return _enabled


def report_failure(host: str) -> None:
    """调用方在「连上了但请求被断」时上报，把当前钉子判坏、下次换下一台。

    探活只发一个最小请求：能握手、能过业务判据，仍然可能发完就断。只在探活层判死
    拦不住这种边缘，必须让拿到现场失败的调用方把结论喂回来。
    """
    if not host:
        return
    with _lock:
        ip = _state_ip.get(host)
        if ip:
            _bad_edges[f"{host}|{ip}"] = time.time() + _probe_ttl
        _state.pop(host, None)
        _state_ip.pop(host, None)
    if ip:
        logger.warning(
            "东财边缘上报失败 %s -> %s（%.0fs 内不再尝试）", host, ip, _probe_ttl
        )


def _patched_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
    ip = None
    # anyio 会把域名 IDNA 编码成 bytes 再传进来（`b'push2.eastmoney.com'`），
    # 只认 str 会漏掉 httpx/httpcore 这条主路径 —— 这是「钉了 IP 还是断连」的真因。
    name = host.decode("ascii", "ignore") if isinstance(host, bytes) else host
    if isinstance(name, str):
        try:
            ip = host_ip(name)
        except Exception:  # noqa: BLE001 - 兜底路径绝不允许把请求搞挂
            ip = None
    if ip:
        try:
            # 返回结果要按调用方传进来的类型（bytes 进 bytes 出），否则严格校验会炸
            return [
                (af, st, pr, cn, sa)
                for af, st, pr, cn, sa in _orig_getaddrinfo(ip, port, family, type, proto, flags)
            ]
        except OSError:
            pass
    return _orig_getaddrinfo(host, port, family, type, proto, flags)


def install() -> None:
    """装一次就够；重复调用无副作用。"""
    global _installed
    if _installed:
        return
    with _lock:
        if _installed:
            return
        socket.getaddrinfo = _patched_getaddrinfo  # type: ignore[assignment]
        _installed = True


def status() -> list[dict]:
    """给人看的自检结果：默认钉子 + 现查出的一批候选边缘，各自通不通。"""
    rows = []
    seen: dict[str, list[str]] = {}
    for host, cands in pins().items():
        seen[host] = list(cands)
    for host, cands in seen.items():
        for ip in _discover(host):
            if ip not in cands:
                cands.append(ip)
    for host, cands in seen.items():
        for ip in cands:
            t0 = time.time()
            ok = _probe(host, ip)
            rows.append({"host": host, "ip": ip, "ok": ok, "ms": int((time.time() - t0) * 1000)})
    return rows


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    rows = status()
    for row in rows:
        flag = "OK " if row["ok"] else "BAD"
        print(f"{flag} {row['host']:<24} -> {row['ip']:<15} {row['ms']}ms")
    alive = {r["host"] for r in rows if r["ok"]}
    missing = [h for h in pins() if h not in alive]
    if missing:
        print(f"没有可用边缘：{', '.join(missing)}")
    raise SystemExit(1 if missing else 0)
