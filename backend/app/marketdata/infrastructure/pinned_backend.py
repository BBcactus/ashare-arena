"""把「钉边缘 IP」放在连接层：与事件循环实现无关。

为什么不能只补 `socket.getaddrinfo`：uvicorn 默认 `--loop auto`，机器上装了 uvloop
就选 uvloop；uvloop 的 `getaddrinfo` 是 C 实现（走 libc），被补丁的 Python 函数不会
被调用。2026-12-04 实测同一进程、同一钉子表：

    uvloop  loop.getaddrinfo("push2.eastmoney.com") -> 101.226.30.206（被封的 DNS 边缘）
    asyncio socket.getaddrinfo("push2.eastmoney.com") -> 61.129.249.5（钉子）

所以在 httpcore 的网络后端这一层把 host 换成 `edge.host_ip(host)`：连接打到钉子边缘，
TLS 的 `server_hostname` 仍是域名（httpcore 用 URL 的 host 做 SNI 与证书校验），等价于
`curl --resolve`。没配钉子或探不通时原样透传，不会比现在更差。
"""
from __future__ import annotations

import asyncio
import typing

import httpcore

from app.shared.net import edge


class PinnedNetworkBackend(httpcore.AsyncNetworkBackend):
    """连接前把 host 换成钉住的边缘 IP；`edge.host_ip()` 自身带探活缓存与 TTL。"""

    def __init__(self, inner: httpcore.AsyncNetworkBackend | None = None) -> None:
        self._inner = inner or httpcore.AnyIOBackend()

    @property
    def inner(self) -> httpcore.AsyncNetworkBackend:
        return self._inner

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: typing.Iterable[httpcore.SOCKET_OPTION] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        target = host
        if isinstance(host, str):
            try:
                # 探活是同步（socket + TLS）的，第一次可能要几百毫秒：放到线程里，
                # 别把事件循环钉住；命中缓存后就是一次字典查询。
                ip = await asyncio.to_thread(edge.host_ip, host)
            except Exception:  # noqa: BLE001 - 兜底路径不允许把请求搞挂
                ip = None
            if ip:
                target = ip
        return await self._inner.connect_tcp(
            target,
            port,
            timeout=timeout,
            local_address=local_address,
            socket_options=socket_options,
        )

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: typing.Iterable[httpcore.SOCKET_OPTION] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        return await self._inner.connect_unix_socket(
            path, timeout=timeout, socket_options=socket_options
        )

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)
