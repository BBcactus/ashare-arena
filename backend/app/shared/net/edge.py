"""东财行情域的「钉边缘」兜底（照搬龙头战法的 edge.py 方案）。

2026-11-12 龙头战法侧事故：`push2` / `push2his` 正常 DNS 命中的几台 CDN 边缘对本机出口
握手成功、发完请求直接断连接（`RemoteDisconnected`），而钉到 `61.129.249.5`（`push2ex`
在用的上海电信边缘）后 `ulist/clist/stock/get/kline/fflow` 全部 200。ashare-arena 在
2026-11-19 晚上复现了同一现象（`Server disconnected without sending a response`）。

做法：进程内把这两个域名解析到一个「已验证可用」的边缘 IP，请求本身不变（URL、SNI、
证书全按域名走）。边缘不通就退回正常 DNS，不会比现在更差。

候选边缘：先钉死的默认表，再用 DoH 查 `push2ex.eastmoney.com`（涨停池那条一直活着）当前
的边缘 IP —— 同一批 CDN 边缘通常同时服务 push2/push2his，东财换边缘后下次探测自动跟上。

配置（`core/config.py`）：
- `em_edge_enabled`（默认 True）：关掉就不打补丁；
- `em_edge_pins`：JSON，形如 `{"push2.eastmoney.com":["1.2.3.4"]}`，覆盖默认钉子；
- `em_edge_probe_ttl`：一台边缘好不好，多久内不重复探（默认 600s）。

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

logger = logging.getLogger(__name__)

DEFAULT_PINS: dict[str, list[str]] = {
    "push2.eastmoney.com": ["61.129.249.5"],
    "push2his.eastmoney.com": ["61.129.249.5"],
}

# 拿候选边缘用的「引流域名」：它本身可解析可达，同一批边缘也服务 push2/push2his。
SEED_HOSTS = ("push2ex.eastmoney.com",)
DOH_URL = "http://223.5.5.5/resolve?name={host}&type=A"

PROBE_PATH = "/api/qt/ulist.np/get?fltt=2&secids=1.000001&fields=f2"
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
_seed_state: tuple[bool, float, tuple[str, ...]] = (False, 0.0, ())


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


def pins() -> dict[str, list[str]]:
    """当前生效的钉子表：默认表 ← 环境变量/配置覆盖。"""
    if not _enabled:
        return {}
    if _pin_override:
        return {str(k): [str(x) for x in v] for k, v in _pin_override.items() if v}
    return {k: list(v) for k, v in DEFAULT_PINS.items()}


def _probe(host: str, ip: str) -> bool:
    """直连某台边缘：TLS 握手 + 发一个最小请求，必须 200 且带 `"rc":0` 才算活。

    只看状态行不够：随便一个坏 IP 也能拿到 `502 Bad Gateway`（还带东财证书），
    所以必须看到业务体里的 `"rc":0`。
    """
    sock = None
    try:
        sock = socket.create_connection((ip, 443), timeout=PROBE_TIMEOUT)
        ctx = ssl.create_default_context()
        tls = ctx.wrap_socket(sock, server_hostname=host)
        sock = tls
        req = (
            f"GET {PROBE_PATH} HTTP/1.1\r\nHost: {host}\r\n"
            "User-Agent: Mozilla/5.0\r\nConnection: close\r\n\r\n"
        )
        tls.sendall(req.encode())
        buf = b""
        while len(buf) < 8192:
            chunk = tls.recv(2048)
            if not chunk:
                break
            buf += chunk
        return buf.startswith(b"HTTP/1.") and b" 200" in buf[:64] and b'"rc":0' in buf
    except OSError:
        return False
    finally:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass


def _discover() -> list[str]:
    """用引流域名查一批当前可达的边缘 IP；查不到就返回空，不影响钉子表。"""
    global _seed_state
    with _lock:
        ok, at, ips = _seed_state
        if at and (time.time() - at) < _probe_ttl:
            return list(ips) if ok else []
    found: list[str] = []
    for host in SEED_HOSTS:
        try:
            req = urllib.request.Request(
                DOH_URL.format(host=host), headers={"User-Agent": "curl/8"}
            )
            with urllib.request.urlopen(req, timeout=DOH_TIMEOUT) as resp:
                payload = json.loads(resp.read().decode("utf-8", "replace"))
        except Exception:
            logger.debug("DoH 查询引流域名失败：%s", host, exc_info=True)
            continue
        for ans in (payload or {}).get("Answer") or []:
            ip = str((ans or {}).get("data") or "")
            if (ans or {}).get("type") == 1 and ip.count(".") == 3 and ip not in found:
                found.append(ip)
    with _lock:
        _seed_state = (bool(found), time.time(), tuple(found[:MAX_CANDIDATES]))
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
    for ip in _discover():
        if ip not in cands:
            cands.append(ip)
    for ip in cands[: MAX_CANDIDATES + len(table.get(host) or [])]:
        ok = _probe(host, ip)
        with _lock:
            _state[host] = (ok, time.time())
            _state_ip[host] = ip if ok else None
        if ok:
            logger.info("东财边缘钉住 %s -> %s", host, ip)
            return ip
    logger.warning("东财边缘全部探不通，退回正常 DNS：%s", host)
    return None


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
    for ip in _discover():
        for host, cands in seen.items():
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
