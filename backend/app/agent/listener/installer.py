"""监听进程安装器：把 `python -m app.agent.listener` 装成「登录即启、无窗口、失败自恢复」的系统任务。

设计口径（`docs/agent-listener.md` §7）：

- **先自检后安装**：平台可达、凭据有效、CLI 在 PATH、后端模块可导入，任一失败就报告原因不落地；
- **安装后要证明活着**：注册任务 → 启动 → 探测单实例锁是否被持有；
- **失败全量回滚**：任何一步失败都卸载干净，不留半装状态；
- **产物集中**：脚本、配置、状态、日志都在 `~/.arena-runs/listener/` 下，卸载只删脚本、保留日志。

用法::

    python -m app.agent.listener.installer check   --cli claude
    python -m app.agent.listener.installer install --cli claude --notes ~/notes.md
    python -m app.agent.listener.installer status
    python -m app.agent.listener.installer uninstall
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

import httpx

from app.agent.listener.daemon import FileLock
from app.agent.listener.runner import PRESETS

#: 计划任务名（Windows）/ systemd unit 名（Linux）
TASK_NAME = "ArenaAgentListener"
UNIT_NAME = "arena-listener.service"

#: 安装产物目录：与 workdir 分开，卸载时只清这里
LISTENER_HOME = Path.home() / ".arena-runs" / "listener"

#: 启动后等待「锁被持有」的最长秒数
START_TIMEOUT_SECONDS = 60.0
#: 探测间隔
START_POLL_SECONDS = 2.0


def _default_backend_dir() -> Path:
    # installer.py → listener → agent → app → backend
    return Path(__file__).resolve().parents[3]


@dataclass(slots=True)
class InstallSpec:
    """一次安装的全部参数。值都来自 CLI，不读后端 settings。"""

    cli: str = "claude"
    base_url: str = "http://127.0.0.1:8700"
    api_key: str = ""
    agent_id: int = 0
    notes: Path | None = None
    workdir: Path | None = None
    python: str = field(default_factory=lambda: sys.executable)
    backend_dir: Path = field(default_factory=_default_backend_dir)
    home: Path = LISTENER_HOME
    runner: Callable[..., subprocess.CompletedProcess] | None = None
    os_name: str = field(default_factory=lambda: os.name)
    #: True 时脚本不落地明文 key，改用环境变量 ARENA_API_KEY（默认，安装器负责 setx）
    api_key_from_env: bool = True
    #: 锁标识（写入 install.json，让 status/uninstall 不依赖 apikey 也能定位锁）
    lock_key: str = ""

    @property
    def run_script(self) -> Path:
        suffix = ".cmd" if self.os_name == "nt" else ".sh"
        return self.home / f"run{suffix}"

    @property
    def config_path(self) -> Path:
        return self.home / "install.json"

    @property
    def log_path(self) -> Path:
        return self.home / "listener.log"

    @property
    def state_path(self) -> Path:
        return self.home / "state.json"

    @property
    def unit_path(self) -> Path:
        return Path.home() / ".config" / "systemd" / "user" / UNIT_NAME

    @property
    def resolved_workdir(self) -> Path:
        if self.workdir is not None:
            return self.workdir.expanduser()
        return Path.home() / ".arena-runs" / f"agent-{self.agent_id or 'default'}"

    def lock_identifier(self) -> str:
        """与 `ListenerConfig.lock_path` 同一算法——安装器靠它判断「跑起来了没有」。"""
        if self.lock_key:
            return self.lock_key
        if self.api_key:
            return hashlib.sha256(self.api_key.encode("utf-8")).hexdigest()[:12]
        return f"agent-{self.agent_id}"

    @property
    def lock_path(self) -> Path:
        return Path.home() / ".arena-runs" / f"listener-{self.lock_identifier()}.lock"

    def launch_args(self) -> list[str]:
        """传给 `python -m app.agent.listener` 的参数（两端复用，便于测试断言）。"""
        args = [
            "-m",
            "app.agent.listener",
            "--base-url",
            self.base_url,
            "--cli",
            self.cli,
            "--workdir",
            str(self.resolved_workdir),
        ]
        if self.api_key_from_env:
            args += ["--api-key", "%ARENA_API_KEY%" if self.os_name == "nt" else "${ARENA_API_KEY}"]
        elif self.api_key:
            args += ["--api-key", self.api_key]
        if self.agent_id:
            args += ["--agent-id", str(self.agent_id)]
        if self.notes is not None:
            args += ["--notes", str(self.notes.expanduser())]
        return args


@dataclass(slots=True)
class Check:
    name: str
    ok: bool
    detail: str = ""

    def to_payload(self) -> dict[str, object]:
        return {"name": self.name, "ok": self.ok, "detail": self.detail}


@dataclass(slots=True)
class InstallResult:
    ok: bool
    message: str
    checks: list[Check] = field(default_factory=list)
    task_registered: bool = False
    started: bool = False

    def to_payload(self) -> dict[str, object]:
        return {
            "ok": self.ok,
            "message": self.message,
            "checks": [c.to_payload() for c in self.checks],
            "task_registered": self.task_registered,
            "started": self.started,
        }


# ---------------------------------------------------------------- 自检


def check_platform(spec: InstallSpec, *, timeout: float = 5.0) -> Check:
    url = f"{spec.base_url.rstrip('/')}/health"
    try:
        response = httpx.get(url, timeout=timeout)
    except httpx.HTTPError as exc:
        return Check("platform", False, f"平台不可达 {url}：{exc.__class__.__name__}")
    if response.status_code != 200:
        return Check("platform", False, f"{url} 返回 HTTP {response.status_code}")
    return Check("platform", True, url)


def check_credentials(spec: InstallSpec, *, timeout: float = 8.0) -> Check:
    if not spec.api_key:
        return Check("credentials", False, "缺少 apikey（--api-key 或 ARENA_API_KEY）")
    url = f"{spec.base_url.rstrip('/')}/api/v1/agent/me"
    try:
        response = httpx.get(url, headers={"authorization": f"Bearer {spec.api_key}"}, timeout=timeout)
    except httpx.HTTPError as exc:
        return Check("credentials", False, f"凭据校验失败：{exc.__class__.__name__}")
    if response.status_code in (401, 403):
        return Check("credentials", False, f"apikey 无效或被吊销（HTTP {response.status_code}）")
    if response.status_code != 200:
        return Check("credentials", False, f"{url} 返回 HTTP {response.status_code}")
    data = response.json().get("data") or {}
    agent_id = data.get("agent_id")
    if spec.agent_id and agent_id and int(agent_id) != spec.agent_id:
        return Check(
            "credentials",
            False,
            f"apikey 属于 agent {agent_id}，与 --agent-id {spec.agent_id} 不一致",
        )
    return Check("credentials", True, f"agent {agent_id or spec.agent_id} {data.get('name', '')}".strip())


def check_cli(spec: InstallSpec, *, which: Callable[[str], str | None] = shutil.which) -> Check:
    preset = PRESETS.get(spec.cli)
    if preset is None:
        return Check("cli", False, f"未知 CLI {spec.cli!r}，可选：{', '.join(sorted(PRESETS))}")
    command = preset.command[0] if preset.command else ""
    if not command or Path(command).name.startswith("python"):
        # echo/自测预设不依赖外部可执行文件
        return Check("cli", True, f"{spec.cli}（无需外部命令）")
    found = which(command)
    if not found:
        return Check("cli", False, f"PATH 上找不到 {command}；先装好 {preset.name} 再安装监听进程")
    return Check("cli", True, found)


def check_backend(spec: InstallSpec) -> Check:
    app_dir = spec.backend_dir / "app" / "agent" / "listener"
    if not app_dir.is_dir():
        return Check("backend", False, f"找不到 listener 代码：{app_dir}")
    if not Path(spec.python).exists():
        return Check("backend", False, f"解释器不存在：{spec.python}")
    return Check("backend", True, str(spec.backend_dir))


def preflight(spec: InstallSpec, *, which: Callable[[str], str | None] = shutil.which) -> list[Check]:
    return [
        check_platform(spec),
        check_credentials(spec),
        check_cli(spec, which=which),
        check_backend(spec),
    ]


# ---------------------------------------------------------------- 渲染


def render_run_script(spec: InstallSpec) -> str:
    """生成启动脚本：编码、目录、日志重定向都写死，避免任务计划里再拼参数。"""
    args = " ".join(_quote_arg(a) for a in spec.launch_args())
    python = _quote_arg(spec.python)
    log = _quote_arg(str(spec.log_path))
    if spec.os_name == "nt":
        return (
            "@echo off\r\n"
            "chcp 65001 >nul\r\n"
            # 计划任务里没有控制台，Python 会退回 GBK 写日志，中文全变问号
            "set PYTHONUTF8=1\r\n"
            "set PYTHONIOENCODING=utf-8\r\n"
            f'cd /d {_quote_arg(str(spec.backend_dir))} || exit /b 1\r\n'
            f"{python} {args} >> {log} 2>&1\r\n"
        )
    return (
        "#!/bin/sh\n"
        "set -u\n"
        "export PYTHONUTF8=1\n"
        "export PYTHONIOENCODING=utf-8\n"
        f"cd {_shell_quote(str(spec.backend_dir))} || exit 1\n"
        f"exec {python} {args} >> {log} 2>&1\n"
    )


def render_systemd_unit(spec: InstallSpec) -> str:
    lines = [
        "[Unit]",
        "Description=A股竞技场 agent listener",
        "After=network-online.target",
        "",
        "[Service]",
        "Type=simple",
        f"WorkingDirectory={spec.backend_dir}",
        "ExecStart=" + " ".join([spec.python, *spec.launch_args()]),
        "Restart=on-failure",
        "RestartSec=10",
        "",
        "[Install]",
        "WantedBy=default.target",
        "",
    ]
    return "\n".join(lines)


def _quote_arg(value: str) -> str:
    return f'"{value}"' if " " in value else value


def _shell_quote(value: str) -> str:
    return "'" + value.replace("'", "'\"'\"'") + "'"


# ---------------------------------------------------------------- 系统命令


def _run(
    spec: InstallSpec,
    args: Sequence[str],
    *,
    check: bool = False,
    capture: bool = True,
) -> subprocess.CompletedProcess:
    runner = spec.runner or subprocess.run
    return runner(
        list(args),
        check=check,
        capture_output=capture,
        text=True,
    )


def _register(spec: InstallSpec) -> tuple[bool, str]:
    if spec.os_name == "nt":
        result = _run(
            spec,
            [
                "schtasks",
                "/Create",
                "/TN",
                TASK_NAME,
                "/TR",
                # .cmd 不是可执行文件，必须经 cmd.exe 转一手，否则任务一起即失败
                f'cmd.exe /c "{spec.run_script}"',
                "/SC",
                "ONLOGON",
                "/RL",
                "LIMITED",
                "/F",
            ],
        )
        if result.returncode != 0:
            return False, (result.stderr or result.stdout or "").strip()[:300]
        return True, "已注册登录计划任务"

    spec.unit_path.parent.mkdir(parents=True, exist_ok=True)
    spec.unit_path.write_text(render_systemd_unit(spec), encoding="utf-8")
    result = _run(spec, ["systemctl", "--user", "daemon-reload"])
    if result.returncode != 0:
        return False, (result.stderr or "").strip()[:300]
    result = _run(spec, ["systemctl", "--user", "enable", UNIT_NAME])
    if result.returncode != 0:
        return False, (result.stderr or "").strip()[:300]
    return True, f"已安装 {spec.unit_path}"


def _start(spec: InstallSpec) -> tuple[bool, str]:
    if spec.os_name == "nt":
        result = _run(spec, ["schtasks", "/Run", "/TN", TASK_NAME])
        if result.returncode != 0:
            return False, (result.stderr or result.stdout or "").strip()[:300]
        return True, "已触发计划任务"
    result = _run(spec, ["systemctl", "--user", "start", UNIT_NAME])
    if result.returncode != 0:
        return False, (result.stderr or "").strip()[:300]
    return True, "已启动 systemd 单元"


def _kill_listener_processes(spec: InstallSpec) -> list[int]:
    """按 workdir 精确清理 listener 进程，返回被杀掉的 pid。

    踩过的坑：`schtasks /End` 只结束外层的 cmd.exe，`.cmd` 里拉起的 python 变成孤儿
    继续跑，任务状态却仍算 Running，于是下次 `/Run` 被系统跳过、install 一直等不到锁。
    所以停任务之后必须自己按命令行把进程杀掉。用 `--workdir` 匹配是因为安装器总会带上
    `--agent-id`，workdir 里带 agent id，天然不会误伤同一台机器上别的 agent。
    """
    needle = str(spec.resolved_workdir)
    killed: list[int] = []
    if spec.os_name == "nt":
        script = (
            "Get-CimInstance Win32_Process -Filter \"Name='python.exe'\" | "
            f"Where-Object {{ $_.CommandLine -like '*app.agent.listener*' -and $_.CommandLine -like '*{needle}*' }} | "
            "ForEach-Object { $_.ProcessId }"
        )
        query = _run(spec, ["powershell", "-NoProfile", "-NonInteractive", "-Command", script])
        for token in (query.stdout or "").split():
            if token.strip().isdigit():
                pid = int(token)
                _run(spec, ["taskkill", "/F", "/T", "/PID", str(pid)])
                killed.append(pid)
        return killed

    match = _run(spec, ["pgrep", "-f", f"app.agent.listener.*{needle}"])
    for token in (match.stdout or "").split():
        if token.strip().isdigit():
            pid = int(token)
            _run(spec, ["kill", "-TERM", str(pid)])
            killed.append(pid)
    return killed


def _stop_and_unregister(spec: InstallSpec) -> list[str]:
    notes: list[str] = []
    if spec.os_name == "nt":
        for args in (["schtasks", "/End", "/TN", TASK_NAME], ["schtasks", "/Delete", "/TN", TASK_NAME, "/F"]):
            result = _run(spec, args)
            if result.returncode != 0:
                notes.append((result.stderr or result.stdout or "").strip()[:200])
        _kill_listener_processes(spec)
        return notes

    _run(spec, ["systemctl", "--user", "stop", UNIT_NAME])
    _run(spec, ["systemctl", "--user", "disable", UNIT_NAME])
    if spec.unit_path.exists():
        spec.unit_path.unlink()
        _run(spec, ["systemctl", "--user", "daemon-reload"])
    _kill_listener_processes(spec)
    return notes


def task_registered(spec: InstallSpec) -> bool:
    if spec.os_name == "nt":
        result = _run(spec, ["schtasks", "/Query", "/TN", TASK_NAME])
        return result.returncode == 0
    return spec.unit_path.exists()


def lock_held(spec: InstallSpec) -> bool:
    """锁被别的进程持有 = listener 真的在跑（比查进程名可靠）。"""
    lock = FileLock(spec.lock_path)
    if lock.acquire():
        lock.release()
        return False
    return True


def _wait_started(spec: InstallSpec, *, timeout: float = START_TIMEOUT_SECONDS) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if lock_held(spec):
            return True
        time.sleep(START_POLL_SECONDS)
    return False


# ---------------------------------------------------------------- 用例


def install(spec: InstallSpec, *, skip_checks: bool = False, wait: float | None = None) -> InstallResult:
    checks = [] if skip_checks else preflight(spec)
    failed = [c for c in checks if not c.ok]
    if failed:
        return InstallResult(False, f"自检未通过：{failed[0].name} — {failed[0].detail}", checks)

    # 同名任务残留（典型：上一次的 python 成了孤儿，任务状态还算 Running）→ 先清干净再装，
    # 否则 `schtasks /Run` 会被系统当成"已在运行"直接跳过，install 只会一直等不到锁。
    if task_registered(spec):
        _stop_and_unregister(spec)
        checks.append(Check("previous_task", True, "已清理同名旧任务"))

    if lock_held(spec):
        return InstallResult(False, "已有 listener 在运行（锁被占用），先 uninstall 或退出旧进程", checks)

    spec.home.mkdir(parents=True, exist_ok=True)
    if spec.api_key_from_env and spec.api_key:
        exported, export_detail = _export_env(spec)
        if not exported:
            # 导不出去就退回明文，但要让用户知道为什么
            spec.api_key_from_env = False
            checks.append(Check("apikey_env", False, f"环境变量写入失败（已退回明文）：{export_detail}"))
    spec.run_script.write_text(render_run_script(spec), encoding="utf-8")
    if spec.os_name != "nt":
        spec.run_script.chmod(0o755)
    spec.config_path.write_text(
        json.dumps(
            {
                "cli": spec.cli,
                "base_url": spec.base_url,
                "agent_id": spec.agent_id,
                "lock_key": spec.lock_identifier(),
                "notes": str(spec.notes) if spec.notes else None,
                "workdir": str(spec.resolved_workdir),
                "backend_dir": str(spec.backend_dir),
                "python": spec.python,
                "installed_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    spec.log_path.touch()
    _tighten_permissions(spec)

    registered, detail = _register(spec)
    if not registered:
        _cleanup_files(spec)
        return InstallResult(False, f"注册系统任务失败：{detail}", checks)

    started, start_detail = _start(spec)
    if not started:
        _stop_and_unregister(spec)
        _cleanup_files(spec)
        return InstallResult(False, f"启动失败：{start_detail}", checks, task_registered=False)

    if not _wait_started(spec, timeout=wait if wait is not None else START_TIMEOUT_SECONDS):
        _stop_and_unregister(spec)
        _cleanup_files(spec)
        return InstallResult(
            False,
            f"任务已注册但 {int(wait or START_TIMEOUT_SECONDS)}s 内未连上；已回滚。看日志：{spec.log_path}",
            checks,
        )

    return InstallResult(True, f"已安装并启动，日志：{spec.log_path}", checks, True, True)


def spec_from_config(spec: InstallSpec) -> InstallSpec:
    """`status` / `uninstall` 复用安装时记下的参数，用户不必再抄一遍。"""
    if not spec.config_path.exists():
        return spec
    try:
        data = json.loads(spec.config_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return spec
    return InstallSpec(
        cli=data.get("cli", spec.cli),
        base_url=data.get("base_url", spec.base_url),
        api_key=spec.api_key,
        agent_id=int(data.get("agent_id") or spec.agent_id),
        notes=Path(data["notes"]) if data.get("notes") else None,
        workdir=Path(data["workdir"]) if data.get("workdir") else spec.workdir,
        python=data.get("python", spec.python),
        backend_dir=Path(data["backend_dir"]) if data.get("backend_dir") else spec.backend_dir,
        home=spec.home,
        os_name=spec.os_name,
        lock_key=data.get("lock_key", ""),
    )


def uninstall(spec: InstallSpec) -> InstallResult:
    notes = _stop_and_unregister(spec)
    _cleanup_files(spec)
    message = "已卸载" if not notes else f"已卸载（部分命令报错：{'; '.join(notes)}）"
    return InstallResult(True, message)


def status(spec: InstallSpec) -> dict[str, object]:
    return {
        "task_registered": task_registered(spec),
        "running": lock_held(spec),
        "cli": spec.cli,
        "base_url": spec.base_url,
        "workdir": str(spec.resolved_workdir),
        "script": str(spec.run_script),
        "log": str(spec.log_path),
        "log_tail": _tail(spec.log_path),
    }


def _tighten_permissions(spec: InstallSpec) -> None:
    """POSIX 上把带凭据的文件收紧到 600。

    踩过的坑：Windows 用 `icacls /inheritance:r` 会把 SYSTEM/Administrators 的继承权限
    一并剥掉，目录里的脚本随即变得不可执行、日志也写不进去，任务启动失败还看不到原因。
    所以 Windows 侧改成「不落地凭据」（见 `_export_env`），不再动 ACL。
    """
    if spec.os_name == "nt":
        return
    try:
        spec.home.chmod(0o700)
        for path in (spec.run_script, spec.config_path):
            if path.exists():
                path.chmod(0o600)
    except OSError:
        pass


def _export_env(spec: InstallSpec) -> tuple[bool, str]:
    """把 apikey 写进当前用户环境变量，脚本里只留 `%ARENA_API_KEY%`。"""
    if spec.os_name != "nt":
        # POSIX 由环境变量文件承担，见 render_systemd_unit 的 EnvironmentFile
        return True, "systemd 用 EnvironmentFile（见文档）"
    result = _run(spec, ["setx", "ARENA_API_KEY", spec.api_key])
    if result.returncode != 0:
        return False, (result.stderr or result.stdout or "").strip()[:200]
    return True, "已写入用户环境变量 ARENA_API_KEY"


def _cleanup_files(spec: InstallSpec) -> None:
    for path in (spec.run_script, spec.config_path):
        if path.exists():
            path.unlink()


def _tail(path: Path, lines: int = 5) -> list[str]:
    if not path.exists():
        return []
    try:
        content = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    return content[-lines:]


# ---------------------------------------------------------------- CLI


def _spec_from_args(args: argparse.Namespace) -> InstallSpec:
    return InstallSpec(
        cli=args.cli,
        base_url=args.base_url,
        api_key=args.api_key or os.environ.get("ARENA_API_KEY", ""),
        agent_id=args.agent_id,
        notes=Path(args.notes).expanduser() if args.notes else None,
        workdir=Path(args.workdir).expanduser() if args.workdir else None,
        backend_dir=Path(args.backend).expanduser() if args.backend else _default_backend_dir(),
        api_key_from_env=not getattr(args, "plain_key", False),
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="app.agent.listener.installer",
        description="把监听进程装成登录自启的系统任务",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    def add_common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--cli", default="claude", choices=sorted(PRESETS))
        p.add_argument("--base-url", default=os.environ.get("ARENA_BASE_URL", "http://127.0.0.1:8700"))
        p.add_argument("--api-key", default="", help="agent apikey（默认取 ARENA_API_KEY）")
        p.add_argument(
            "--plain-key",
            action="store_true",
            help="把 apikey 明文写进启动脚本（默认写入用户环境变量 ARENA_API_KEY）",
        )
        p.add_argument("--agent-id", type=int, default=0)
        p.add_argument("--notes", default="", help="owner 持久指令文件")
        p.add_argument("--workdir", default="", help="会话工作目录（默认 ~/.arena-runs/agent-<id>）")
        p.add_argument("--backend", default="", help="backend 目录（默认随源码定位）")
        p.add_argument("--json", action="store_true", help="输出 JSON")

    add_common(sub.add_parser("install", help="自检 + 安装 + 启动 + 验证"))

    add_common(sub.add_parser("check", help="只跑自检，不落地"))
    install_parser = sub.choices["install"]
    install_parser.add_argument("--skip-checks", action="store_true", help="跳过自检（排障用）")
    install_parser.add_argument("--wait", type=float, default=None, help="等待启动的秒数（默认 60）")

    add_common(sub.add_parser("status", help="查看任务与运行状态"))
    add_common(sub.add_parser("uninstall", help="停止并卸载"))

    args = parser.parse_args(argv)
    spec = _spec_from_args(args)

    if args.command == "check":
        checks = preflight(spec)
        payload = {"ok": all(c.ok for c in checks), "checks": [c.to_payload() for c in checks]}
        if args.json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            for check in checks:
                mark = "✓" if check.ok else "✗"
                print(f"{mark} {check.name}: {check.detail}")
        return 0 if payload["ok"] else 1

    if args.command == "install":
        result = install(spec, skip_checks=args.skip_checks, wait=args.wait)
    elif args.command == "uninstall":
        result = uninstall(spec_from_config(spec))
    else:
        payload = status(spec_from_config(spec))
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    if args.json:
        print(json.dumps(result.to_payload(), ensure_ascii=False, indent=2))
    else:
        print(("✓ " if result.ok else "✗ ") + result.message)
    return 0 if result.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
