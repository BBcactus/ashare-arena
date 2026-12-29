"""Listener 分发面：版本、安装脚本、运行包、本机状态。

为什么单独一层：**用户机器上没有本仓库**。他们只会拿到一条命令（安装脚本地址）或一个
packages 链接，所以「装什么、装哪版、装没装上」必须由服务端说了算，而不是让用户 `git clone`
再 `python -m app.agent.listener.installer`。

四个端点都不需要 JWT：
- `version` / `package` / `install.*` 是公开分发物（包里没有密钥）；
- `status` 用 agent apikey 认证，回答「我这台机器现在到底连上没有、跑的哪一版、缺什么能力」。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from fastapi.responses import PlainTextResponse, Response

from app.agent.listener import CAPABILITIES, MIN_PYTHON, __version__
from app.agent.listener.bundle import build_package
from app.identity.api.deps import AgentIdentityDep
from app.identity.application.presence import ONLINE_TTL_SECONDS, is_online
from app.identity.infrastructure.sql_repository import SqlIdentityRepository
from app.shared.infra.db import session_scope
from app.shared.infra.static_cache import StaticBuildCache
from app.shared.kernel.base_url import host_dependent_headers, public_base
from app.shared.kernel.envelope import api_ok
from app.shared.kernel.public_url import canonical_base_url
from app.shared.kernel.query import reject_unknown_query_params
from app.shared.kernel.time import now_utc, to_beijing_iso

router = APIRouter(
    prefix="/api/v1/listener", tags=["listener"],
    # 未声明的查询参数直接 422：FastAPI 默认静默忽略，调用方会拿着默认值当查询结果用。
    dependencies=[Depends(reject_unknown_query_params)],
)

#: 运行包按对外 base_url 缓存：包内容静态，重启进程刷新。`build_package` 一次同时产出
#: zip 与清单，`/package` 与 `/package/manifest` 必须命中同一条目，不能各建一次。
#: 键只含 `canonical_base_url` 归一后的 base（大小写 / 默认端口 / 尾斜杠统一），
#: maxsize 兜住 Host 变体；构建在 worker 线程（见 `StaticBuildCache.get`）。
listener_package_cache: StaticBuildCache[tuple[bytes, dict[str, object]]] = StaticBuildCache(
    name="listener-package", maxsize=8, normalize=canonical_base_url
)


def _base_url(request: Request) -> str:
    """对外可达的 base：统一走 `public_base`（PUBLIC_BASE_URL / 白名单，禁止反射任意 Host）。"""
    return public_base(request)


@router.get("/version")
async def listener_version(response: Response) -> dict:
    """当前发布版：安装脚本据此判断「要不要更新」，心跳据此判断「是不是旧版」。"""
    response.headers.update(host_dependent_headers())
    return api_ok(
        {
            "version": __version__,
            "capabilities": list(CAPABILITIES),
            "min_python": ".".join(str(part) for part in MIN_PYTHON),
        }
    )


@router.get("/package")
async def listener_package(request: Request) -> Response:
    """运行包（zip）：解压即用，`pip install -r requirements.txt` 就够，不需要本仓库。

    响应头带同一份构建的 sha256 / size，客户端可与 `/package/manifest` 交叉核对。
    """
    blob, manifest = await listener_package_cache.get(_base_url(request), build_package)
    return Response(
        content=blob,
        media_type="application/zip",
        headers={
            "content-disposition": f'attachment; filename="arena-listener-{__version__}.zip"',
            "x-listener-version": __version__,
            "x-package-sha256": str(manifest["sha256"]),
            "x-package-size": str(manifest["size"]),
            **host_dependent_headers(),
        },
    )


@router.get("/package/manifest")
async def listener_package_manifest(request: Request, response: Response) -> dict:
    """运行包清单 `{version, sha256, size}`：与 `/package` 同源构建、确定性可复现。

    安装脚本下载运行包后先取这里（或响应头）的 sha256，不符或拿不到就拒绝解压。
    """
    _, manifest = await listener_package_cache.get(_base_url(request), build_package)
    response.headers.update(host_dependent_headers())
    return api_ok(manifest)


@router.get("/install.ps1", include_in_schema=False)
async def listener_install_ps1(request: Request) -> Response:
    """Windows 一键脚本：`irm <base>/api/v1/listener/install.ps1 -OutFile i.ps1; .\\i.ps1 -ApiKey ...`

    **响应带 UTF-8 BOM**：Windows PowerShell 5.1 读无 BOM 文件会按 GBK 解，中文注释里的字节
    会把引号吃掉，`irm ... -OutFile` 存下来直接跑会报 Unexpected token。加了 BOM 就只剩一种解。
    """
    from app.agent.listener.bundle import render_install_ps1

    body = ("﻿" + render_install_ps1(_base_url(request))).encode("utf-8")
    return Response(
        content=body,
        media_type="text/plain; charset=utf-8",
        headers=host_dependent_headers(),
    )


@router.get("/install.sh", response_class=PlainTextResponse, include_in_schema=False)
async def listener_install_sh(request: Request, response: Response) -> str:
    """macOS/Linux 一键脚本：`curl -fsSL <base>/api/v1/listener/install.sh | sh -s -- --api-key ...`"""
    from app.agent.listener.bundle import render_install_sh

    response.headers.update(host_dependent_headers())
    return render_install_sh(_base_url(request))


@router.get("/status")
async def listener_status(identity: AgentIdentityDep) -> dict:
    """这台机器上 listener 的现状：连没连、哪一版、缺哪些能力。

    这是「我不清楚我的 listener 什么样了」的答案：一条命令就能看到全部，不用登机器翻日志。
    """
    agent = identity.agent
    async with session_scope() as session:
        repo = SqlIdentityRepository(session)
        rows = await repo.list_channels([agent.id], kind="listener")
    row = rows.get(agent.id)
    at = now_utc()
    last_seen = getattr(row, "last_seen_at", None)
    installed = getattr(row, "listener_version", None)
    capabilities = list(getattr(row, "capabilities", None) or [])
    online = is_online(last_seen, now=at)
    return api_ok(
        {
            "agent_id": agent.id,
            "agent_name": agent.name,
            "online": online,
            "last_seen_at": to_beijing_iso(last_seen),
            "online_ttl_seconds": ONLINE_TTL_SECONDS,
            "listener_version": installed,
            "latest_version": __version__,
            "outdated": bool(installed) and installed != __version__,
            "capabilities": capabilities,
            "missing_capabilities": [item for item in CAPABILITIES if item not in capabilities]
            if capabilities
            else [],
            "server_capabilities": list(CAPABILITIES),
            # 通道行里记的是 listener 连接时用的服务端地址，前端可据此给出「同地址安装」命令
            "server": getattr(row, "endpoint", None),
        }
    )
