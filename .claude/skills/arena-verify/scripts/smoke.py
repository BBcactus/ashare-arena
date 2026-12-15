#!/usr/bin/env python
"""最小冒烟：起服务 / 探测只读接口，确认「跑起来了」而不是只看进程存在。

为什么需要：`pytest` 用 ASGI 内存直连，绕过真实 HTTP 栈；`ruff` 只看静态。
交付前要证明**真的能起服务、真的能响应只读接口**（路由注册、中间件、DB 连接、
序列化都参与），这一层只能靠打 HTTP。

默认探测已运行的实例（`ARENA_BASE_URL` 或 http://127.0.0.1:8700）；
`--start` 自己在 8799 端口拉起一个 uvicorn（不抢占别人的 8700），探完杀掉。

探测项（只读、无副作用、不需要 apikey）：
  GET /health                        → 200 + JSON
  GET /                              → 200
  GET /openapi.json                  → 200 + 有 openapi 字段
  GET /api/v1/market/quote/600519    → 200（行情读接口）
  GET /api/v1/market/limit-up-pool   → 200（涨停池读接口）

用法（仓库任意目录）：

    python .claude/skills/arena-verify/scripts/smoke.py            # 探 8700
    python .claude/skills/arena-verify/scripts/smoke.py --start    # 自己起 8799

退出码：0 全过；1 有探测失败；2 服务不可达且未加 --start。
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

SCRIPT = Path(__file__).resolve()
DEFAULT_BASE = os.environ.get("ARENA_BASE_URL", "http://127.0.0.1:8700")
START_PORT = 8799
START_TIMEOUT = 60.0


@dataclass
class Probe:
    path: str
    expect: int = 200
    json_key: str | None = None


PROBES = [
    Probe("/health"),
    Probe("/"),
    Probe("/openapi.json", json_key="openapi"),
    Probe("/api/v1/market/quote/600519"),
    Probe("/api/v1/market/limit-up-pool"),
]


def find_root() -> Path:
    for parent in SCRIPT.parents:
        if (parent / "backend" / "app" / "main.py").is_file() and (parent / ".git").exists():
            return parent
    raise SystemExit("找不到仓库根（需要 backend/app/main.py 与 .git）")


def get_json(url: str, timeout: float = 10.0) -> tuple[int, str]:
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")
    except (urllib.error.URLError, TimeoutError) as exc:
        raise ConnectionError(str(exc)) from exc


def wait_health(base: str, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            status, _ = get_json(f"{base}/health", timeout=3.0)
            if status == 200:
                return True
        except ConnectionError:
            pass
        time.sleep(1.0)
    return False


def run_probes(base: str) -> int:
    failures = 0
    for probe in PROBES:
        url = f"{base}{probe.path}"
        try:
            status, body = get_json(url)
        except ConnectionError as exc:
            print(f"FAIL  {probe.path}  连不上：{exc}")
            failures += 1
            continue
        ok = status == probe.expect
        detail = f"{status}"
        if ok and probe.json_key:
            try:
                payload = json.loads(body)
                ok = probe.json_key in payload
                detail += f" 缺字段 {probe.json_key}" if not ok else "  ok"
            except json.JSONDecodeError:
                ok = False
                detail += " 非 JSON"
        print(f"{'ok  ' if ok else 'FAIL'}  {probe.path}  {detail}")
        failures += 0 if ok else 1
    return failures


def start_server(root: Path, python: str) -> subprocess.Popen[bytes]:
    cmd = [
        python,
        "-m",
        "uvicorn",
        "app.main:app",
        "--host",
        "127.0.0.1",
        "--port",
        str(START_PORT),
        "--log-level",
        "warning",
        # 与 run.py 默认一致：不透传 uvicorn 的 server 头，也不让 loopback 的
        # X-Forwarded-* 改写 scheme/client（安全整改 D，评审 P2-1）。
        "--no-server-header",
        "--no-proxy-headers",
    ]
    flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    return subprocess.Popen(cmd, cwd=root / "backend", creationflags=flags)


def stop_server(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
            capture_output=True,
            check=False,
        )
    else:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


def _ensure_utf8_stdout() -> None:
    """Windows 控制台默认 GBK，中文打印会糊成乱码；统一走 UTF-8（同 backend/scripts 约定）。"""
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")


def main() -> int:
    _ensure_utf8_stdout()
    parser = argparse.ArgumentParser(description="起服务并打只读接口冒烟")
    parser.add_argument("--start", action="store_true", help=f"自起 uvicorn（127.0.0.1:{START_PORT}）")
    parser.add_argument("--base", default=DEFAULT_BASE, help=f"探测基址（默认 {DEFAULT_BASE}）")
    args = parser.parse_args()

    root = find_root()
    base = args.base.rstrip("/")
    proc: subprocess.Popen[bytes] | None = None

    if args.start:
        base = f"http://127.0.0.1:{START_PORT}"
        print(f"启动服务：{base}（cwd={root / 'backend'}）")
        proc = start_server(root, sys.executable)
        if not wait_health(base, START_TIMEOUT):
            stop_server(proc)
            print(f"FAIL  服务 {START_TIMEOUT:.0f}s 内没有就绪", file=sys.stderr)
            return 1
    else:
        try:
            status, _ = get_json(f"{base}/health", timeout=5.0)
        except ConnectionError as exc:
            print(f"服务不可达：{base}/health（{exc}）", file=sys.stderr)
            print("先起服务，或加 --start 让脚本自己拉起。", file=sys.stderr)
            return 2
        if status != 200:
            print(f"服务在 {base} 但不健康：/health -> {status}", file=sys.stderr)
            return 1

    try:
        failures = run_probes(base)
    finally:
        if proc is not None:
            stop_server(proc)

    print(f"\n{len(PROBES) - failures}/{len(PROBES)} 通过")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
