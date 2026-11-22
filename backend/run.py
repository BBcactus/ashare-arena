"""本机开发启动器：watchfiles 监督 uvicorn（替代 `uvicorn --reload`）。

为什么不用 `--reload`：
- Windows 上 uvicorn 的重启靠给 worker 发 `CTRL_C_EVENT`，然后无限 `join()`；
  本应用有 SSE/事件流长连接，worker 迟迟不退出时 reloader 就永久卡在
  「Reloading...」，新 worker 永远不启动（`timeout_graceful_shutdown` 管不到这段）。
- 这里改成「watchfiles 看到变化 → 直接 kill worker → 重新拉起」，牺牲优雅关闭
  （dev 下 SSE 断了会自动重连），换来确定性的重启。

用法：`cd backend && .venv/Scripts/python run.py`
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from watchfiles import watch

ROOT = Path(__file__).resolve().parent
CMD = [
    sys.executable,
    "-m",
    "uvicorn",
    "app.main:app",
    "--host",
    # 0.0.0.0 = 监听所有网卡，局域网内其他设备可达 http://<本机IPv4>:8700/docs
    "0.0.0.0",
    "--port",
    "8700",
    "--timeout-graceful-shutdown",
    "3",
]


def main() -> None:
    proc = subprocess.Popen(CMD, cwd=ROOT)
    print(f"[dev] backend started pid={proc.pid}", flush=True)
    try:
        for changes in watch(ROOT / "app", yield_on_timeout=True):
            changed = {Path(p) for _, p in changes if Path(p).suffix == ".py"}
            if not changed:
                continue
            paths = ", ".join(sorted(str(path.relative_to(ROOT)) for path in changed))
            print(f"[dev] changed: {paths} -> restart", flush=True)
            proc.kill()
            proc.wait()
            proc = subprocess.Popen(CMD, cwd=ROOT)
            print(f"[dev] backend started pid={proc.pid}", flush=True)
    except KeyboardInterrupt:
        pass
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


if __name__ == "__main__":
    main()
