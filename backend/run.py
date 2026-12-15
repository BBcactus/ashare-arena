"""本机开发启动器：watchfiles 监督 uvicorn（替代 `uvicorn --reload`）。

为什么不用 `--reload`：
- Windows 上 uvicorn 的重启靠给 worker 发 `CTRL_C_EVENT`，然后无限 `join()`；
  本应用有 SSE/事件流长连接，worker 迟迟不退出时 reloader 就永久卡在
  「Reloading...」，新 worker 永远不启动（`timeout_graceful_shutdown` 管不到这段）。

重启方式：**先优雅关闭，超时才硬杀**。
- 早先直接 `proc.kill()`（Windows 上就是 TerminateProcess）。代价是 worker 被瞬间
  结束，所有在途 HTTP 连接被 RST：正在跑的 MCP 工具调用会直接收到
  `ECONNRESET`，之后几十秒 MCP 客户端都显示 `server is not connected`。
  开发期一次 `git pull` 会改写几十个 `.py`，于是每合并一次就打掉一次在途请求。
  2026-11-24 01:20:49 那次 pull（改了 backend/app 下 20+ 个文件）就是这样把
  awu-alpha 的 `minute_get` 打断的（item 140 的事故）。
- 现在改成给 worker 发 `CTRL_BREAK`（uvicorn 在 Windows 上注册了 SIGBREAK 处理器），
  由 uvicorn 自己走 `--timeout-graceful-shutdown`：等在途请求做完，再退出；
  超过 `GRACEFUL_WAIT` 秒还没退才 `kill()` 兜底。
  代价：有 SSE/事件流长连接时每次 reload 要多等约 3 秒（长连接不可能自己结束，
  只能等 uvicorn 的 3 秒超时），换来在途请求不被打断。

用法：`cd backend && .venv/Scripts/python run.py`
"""

from __future__ import annotations

import signal
import subprocess
import sys
from pathlib import Path

from watchfiles import watch

from app.core.config import Settings

ROOT = Path(__file__).resolve().parent


def uvicorn_proxy_header_args(trust_proxy_headers: bool) -> list[str]:
    """按应用层 `TRUST_PROXY_HEADERS` 显式决定 uvicorn 的代理头层（评审 P2-1）。

    uvicorn 默认 `proxy_headers=True`、`forwarded_allow_ips=127.0.0.1,::1`：来自
    本机反代的 `X-Forwarded-Proto` 会被直接改写成 `scope["scheme"]="https"`，
    绕过应用层 `TRUST_PROXY_HEADERS=false` 的开关（明文 HTTP 也会发 HSTS，审计
    client IP 也会被 X-Forwarded-For 改写）。默认（false）显式 `--no-proxy-headers`，
    让 scheme / client_ip 的信任边界只由应用层一处决定；只有开启信任开关时才让
    uvicorn 也按最后一个 `X-Forwarded-Proto` 处理。
    """
    if trust_proxy_headers:
        return ["--proxy-headers"]
    return ["--no-proxy-headers"]


def _settings() -> Settings:
    """读 `backend/.env` + 环境变量的配置（与 app 启动用的是同一套字段）。"""
    env_file = ROOT / ".env"
    return Settings(_env_file=str(env_file) if env_file.exists() else None)


def uvicorn_args(config: Settings) -> list[str]:
    """uvicorn 启动参数。

    `HOST` / `PORT` 从配置读（默认 `0.0.0.0:8700`，本地开发行为不变）。生产**不要**跑
    `run.py`（它带 watchfiles 热重启），用 systemd 直接起 uvicorn 并显式
    `--host 127.0.0.1`（见 `deploy/systemd/ashare-arena.service`），监听面交给 nginx。
    """
    return [
        sys.executable,
        "-m",
        "uvicorn",
        "app.main:app",
        "--host",
        config.host,
        "--port",
        str(config.port),
        # 优雅关闭时等在途请求的上限；SSE 长连接到点被强关，reload 才不会卡住
        "--timeout-graceful-shutdown",
        "3",
        # 不让 uvicorn 注入默认的 `server: uvicorn` 头（安全整改 D：VULN-09）。
        # 应用层中间件也会删响应里的 Server 头，但 uvicorn 的默认头在 ASGI 之外拼接，
        # 只能靠启动参数去掉。
        "--no-server-header",
        *uvicorn_proxy_header_args(config.trust_proxy_headers),
    ]


CMD = uvicorn_args(_settings())
# 优雅关闭等 worker 自己退出的上限。要大于 CMD 里的 --timeout-graceful-shutdown，
# 否则会在 uvicorn 已经开始收尾时被我们抢先硬杀。
GRACEFUL_WAIT = 5.0
# Windows 上只有独立进程组的进程才能收到 CTRL_BREAK；其它平台用 terminate()。
_NEW_GROUP = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)


def start_worker() -> subprocess.Popen:
    return subprocess.Popen(CMD, cwd=ROOT, creationflags=_NEW_GROUP)


def stop_worker(proc: subprocess.Popen, *, wait: float = GRACEFUL_WAIT) -> str:
    """停 worker：先优雅（CTRL_BREAK / SIGTERM），`wait` 秒内没退才硬杀。

    返回实际走的路子：`graceful`（自己退了）/ `hard`（超时被杀）/ `none`（已经不在）。
    """
    if proc.poll() is not None:
        return "none"
    try:
        if _NEW_GROUP and hasattr(signal, "CTRL_BREAK_EVENT"):
            proc.send_signal(signal.CTRL_BREAK_EVENT)
        else:
            proc.terminate()
    except OSError:  # 进程刚好已经退出
        return "none"
    try:
        proc.wait(timeout=wait)
        return "graceful"
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
        return "hard"


def main() -> None:
    proc = start_worker()
    print(f"[dev] backend started pid={proc.pid}", flush=True)
    try:
        for changes in watch(ROOT / "app", yield_on_timeout=True):
            changed = {Path(p) for _, p in changes if Path(p).suffix == ".py"}
            if not changed:
                continue
            paths = ", ".join(sorted(str(path.relative_to(ROOT)) for path in changed))
            print(f"[dev] changed: {paths} -> restart", flush=True)
            how = stop_worker(proc)
            print(f"[dev] old worker stopped ({how})", flush=True)
            proc = start_worker()
            print(f"[dev] backend started pid={proc.pid}", flush=True)
    except KeyboardInterrupt:
        pass
    finally:
        stop_worker(proc)


if __name__ == "__main__":
    main()
