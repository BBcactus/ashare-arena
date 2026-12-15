"""开发启动器 run.py 的重启方式：先优雅关闭，超时才硬杀（item 140）。

背景：早先 run.py 用 `proc.kill()` 换 worker。开发期一次 `git pull` 会改写几十个
`.py`，于是每合并一次就把在途 HTTP 连接全部 RST 掉 —— agent 正在跑的 MCP 调用
（例如 minute_get）会收到 ECONNRESET，随后几十秒 MCP 客户端显示 server not
connected。

这里用真 uvicorn（最小的 ASGI app）验证停 worker 的两条路：
- 能被打断的走优雅关闭（CTRL_BREAK → uvicorn 自己收尾、在途请求做完）；
- 赖着不退的（忽略 SIGBREAK）等满 `wait` 后被硬杀兜底。
"""

from __future__ import annotations

import importlib.util
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from app.core.config import Settings

RUN_PY = Path(__file__).resolve().parents[1] / "run.py"

MINIMAL_APP = '''
async def app(scope, receive, send):
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"ok"})
'''


def _load_run_module():
    spec = importlib.util.spec_from_file_location("dev_run", RUN_PY)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


run = _load_run_module()

windows_only = pytest.mark.skipif(os.name != "nt", reason="CTRL_BREAK 是 Windows 语义")

# `CREATE_NEW_PROCESS_GROUP` 只有 Windows 有，Linux CI 直接取会 AttributeError。
# 与 `run.py` 的 `_NEW_GROUP` 同一写法：拿不到就当 0（无标志），让不依赖
# CTRL_BREAK 的用例在 POSIX 上也能真跑。
_NEW_PROCESS_GROUP = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)


def _spawn(code: str) -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, "-c", code],
        creationflags=_NEW_PROCESS_GROUP,
    )


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _wait_listening(port: int, timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with socket.socket() as sock:
            sock.settimeout(0.2)
            if sock.connect_ex(("127.0.0.1", port)) == 0:
                return
        time.sleep(0.1)
    raise AssertionError(f"uvicorn 没在 {timeout}s 内监听 {port}")


def test_uvicorn_args_follow_host_and_port_env(monkeypatch) -> None:
    """生产/局域网调试靠 HOST/PORT 换监听地址，默认仍是 0.0.0.0:8700。"""
    monkeypatch.setenv("HOST", "127.0.0.1")
    monkeypatch.setenv("PORT", "9188")
    args = run.uvicorn_args(Settings())
    assert args[args.index("--host") + 1] == "127.0.0.1"
    assert args[args.index("--port") + 1] == "9188"


def test_uvicorn_args_keep_dev_defaults_without_env(monkeypatch) -> None:
    monkeypatch.delenv("HOST", raising=False)
    monkeypatch.delenv("PORT", raising=False)
    args = run.uvicorn_args(Settings(_env_file=None, host="0.0.0.0", port=8700))
    assert args[args.index("--host") + 1] == "0.0.0.0"
    assert args[args.index("--port") + 1] == "8700"


def test_uvicorn_args_align_proxy_headers_with_trust_switch() -> None:
    """uvicorn 代理头层与应用层 TRUST_PROXY_HEADERS 必须一致（评审 P2-1）。"""
    plain = run.uvicorn_args(Settings(trust_proxy_headers=False, _env_file=None))
    assert "--no-proxy-headers" in plain
    assert "--proxy-headers" not in plain
    assert "--no-server-header" in plain
    trusted = run.uvicorn_args(Settings(trust_proxy_headers=True, _env_file=None))
    assert "--proxy-headers" in trusted
    assert "--no-proxy-headers" not in trusted


def test_stop_worker_on_exited_process_is_noop() -> None:
    proc = _spawn("pass")
    proc.wait(timeout=30)

    assert run.stop_worker(proc) == "none"


@windows_only
def test_stop_worker_shuts_uvicorn_down_gracefully(tmp_path: Path) -> None:
    """run.py 的生产路径：CTRL_BREAK 让 uvicorn 自己走优雅关闭，不等超时硬杀。"""
    (tmp_path / "minimal_app.py").write_text(MINIMAL_APP, encoding="utf-8")
    port = _free_port()
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "minimal_app:app",
            "--port",
            str(port),
            "--timeout-graceful-shutdown",
            "3",
        ],
        cwd=tmp_path,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=_NEW_PROCESS_GROUP,
    )
    try:
        _wait_listening(port)
        started = time.monotonic()
        how = run.stop_worker(proc)
        elapsed = time.monotonic() - started
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()

    assert how == "graceful"
    # 走的是「等它自己退」，不是「等满 GRACEFUL_WAIT 再杀」
    assert elapsed < run.GRACEFUL_WAIT


@windows_only
def test_stop_worker_kills_when_worker_ignores_ctrl_break() -> None:
    proc = _spawn(
        "import signal, time\n"
        "signal.signal(signal.SIGBREAK, signal.SIG_IGN)\n"
        "time.sleep(60)\n"
    )
    try:
        time.sleep(0.5)
        how = run.stop_worker(proc, wait=0.5)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()

    assert how == "hard"
    assert proc.poll() is not None
