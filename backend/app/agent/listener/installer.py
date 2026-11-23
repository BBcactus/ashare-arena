"""监听进程安装器：把 `python -m app.agent.listener` 装成「登录即启、无窗口、失败自恢复」的系统任务。

设计口径（`docs/agent-listener.md` §7）：

- **先自检后安装**：平台可达、凭据有效、CLI 在 PATH、后端模块可导入，任一失败就报告原因不落地；
- **安装后要证明活着**：注册任务 → 启动 → 探测单实例锁是否被持有；
- **失败全量回滚**：任何一步失败都卸载干净，不留半装状态；
- **按 agent 隔离**：任务名、产物目录、apikey 文件全部带 agent id
  （规则见 `app.shared.kernel.agent_naming`），同一台机器装两个 agent 不会互相覆盖；
- **产物集中**：脚本、配置、状态、日志都在 `~/.arena-runs/listener/agent-<id>/` 下，
  apikey 在 `~/.arena-runs/agent-<id>/api-key`（0600），卸载只删脚本、保留日志与 key。

用法::

    python -m app.agent.listener.installer check   --cli claude --agent-id 3
    python -m app.agent.listener.installer install --cli claude --agent-id 3 --api-key zt_xxx
    python -m app.agent.listener.installer status  --agent-id 3
    python -m app.agent.listener.installer uninstall --agent-id 3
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
from app.shared.kernel.agent_naming import (
    env_var_name,
    installer_home_for,
    task_name,
    unit_name,
    workdir_for,
)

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
    #: 安装产物目录；None 时按 agent id 推导（`~/.arena-runs/listener/agent-<id>`）
    home: Path | None = None
    runner: Callable[..., subprocess.CompletedProcess] | None = None
    os_name: str = field(default_factory=lambda: os.name)
    #: 锁标识（写入 install.json，让 status/uninstall 不依赖 apikey 也能定位锁）
    lock_key: str = ""

    @property
    def install_home(self) -> Path:
        """安装产物目录；必须按 agent 分开，否则第二个 agent 会覆盖第一个的脚本与任务。"""
        return self.home or installer_home_for(self.agent_id)

    @property
    def run_script(self) -> Path:
        suffix = ".cmd" if self.os_name == "nt" else ".sh"
        return self.install_home / f"run{suffix}"

    @property
    def config_path(self) -> Path:
        return self.install_home / "install.json"

    @property
    def log_path(self) -> Path:
        return self.install_home / "listener.log"

    @property
    def state_path(self) -> Path:
        return self.install_home / "state.json"

    @property
    def unit_path(self) -> Path:
        return Path.home() / ".config" / "systemd" / "user" / unit_name(self.agent_id)

    @property
    def resolved_workdir(self) -> Path:
        if self.workdir is not None:
            return self.workdir.expanduser()
        return workdir_for(self.agent_id)

    @property
    def key_path(self) -> Path:
        """apikey 落盘位置：就在该 agent 的 workdir 内，一个 agent 一份。"""
        return self.resolved_workdir / "api-key"

    def lock_identifier(self) -> str:
        """与 `ListenerConfig.lock_path` 同一算法——安装器靠它判断「跑起来了没有」。

        有 agent id 时用 id：换 key（轮换）后锁名不变，重装不会被自己上一把锁挡住。
        """
        if self.lock_key:
            return self.lock_key
        if self.agent_id:
            return f"agent-{self.agent_id}"
        if self.api_key:
            return hashlib.sha256(self.api_key.encode("utf-8")).hexdigest()[:12]
        return "agent-default"

    @property
    def lock_path(self) -> Path:
        return Path.home() / ".arena-runs" / f"listener-{self.lock_identifier()}.lock"

    def launch_args(self) -> list[str]:
        """传给 `python -m app.agent.listener` 的参数（两端复用，便于测试断言）。

        key 用 `--api-key-file` 传路径，不把明文写进命令行（进程列表/WMI 里看得到）也不
        依赖共享环境变量——后装的 agent 一旦 `setx` 同名变量就会顶掉前一个的凭证。
        """
        args = [
            "-m",
            "app.agent.listener",
            "--base-url",
            self.base_url,
            "--cli",
            self.cli,
            "--workdir",
            str(self.resolved_workdir),
            "--api-key-file",
            str(self.key_path),
        ]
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
    key = _quote_arg(str(spec.key_path))
    if spec.os_name == "nt":
        return (
            "@echo off\r\n"
            "chcp 65001 >nul\r\n"
            # 计划任务里没有控制台，Python 会退回 GBK 写日志，中文全变问号
            "set PYTHONUTF8=1\r\n"
            "set PYTHONIOENCODING=utf-8\r\n"
            # key 文件被删/未落盘时立刻停（退出码 77 让 systemd 不无限重试），
            # 绝不退回别的 agent 的环境变量
            f"if not exist {key} (\r\n"
            f"  echo [{_date_time()}] 找不到 apikey 文件：{key} >> {log}\r\n"
            "  exit /b 77\r\n"
            ")\r\n"
            f'cd /d {_quote_arg(str(spec.backend_dir))} || exit /b 1\r\n'
            f"{python} {args} >> {log} 2>&1\r\n"
        )
    return (
        "#!/bin/sh\n"
        "set -u\n"
        "export PYTHONUTF8=1\n"
        "export PYTHONIOENCODING=utf-8\n"
        f"if [ ! -f {_shell_quote(str(spec.key_path))} ]; then\n"
        f"  echo \"找不到 apikey 文件：{spec.key_path}\" >> {_shell_quote(str(spec.log_path))} 2>&1\n"
        "  exit 77\n"
        "fi\n"
        f"cd {_shell_quote(str(spec.backend_dir))} || exit 1\n"
        f"exec {python} {args} >> {log} 2>&1\n"
    )


def _date_time() -> str:
    """cmd.exe 的 %DATE% %TIME%；单独成函数是为了渲染逻辑不被转义符淹掉。"""
    return "%DATE% %TIME%"


def render_systemd_unit(spec: InstallSpec) -> str:
    lines = [
        "[Unit]",
        f"Description=A股竞技场 agent listener (agent {spec.agent_id})",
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
    task = task_name(spec.agent_id)
    if spec.os_name == "nt":
        result = _run(
            spec,
            [
                "schtasks",
                "/Create",
                "/TN",
                task,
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
    result = _run(spec, ["systemctl", "--user", "enable", unit_name(spec.agent_id)])
    if result.returncode != 0:
        return False, (result.stderr or "").strip()[:300]
    return True, f"已安装 {spec.unit_path}"


def _start(spec: InstallSpec) -> tuple[bool, str]:
    if spec.os_name == "nt":
        result = _run(spec, ["schtasks", "/Run", "/TN", task_name(spec.agent_id)])
        if result.returncode != 0:
            return False, (result.stderr or result.stdout or "").strip()[:300]
        return True, "已触发计划任务"
    result = _run(spec, ["systemctl", "--user", "start", unit_name(spec.agent_id)])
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
    task = task_name(spec.agent_id)
    if spec.os_name == "nt":
        for args in (["schtasks", "/End", "/TN", task], ["schtasks", "/Delete", "/TN", task, "/F"]):
            result = _run(spec, args)
            if result.returncode != 0:
                notes.append((result.stderr or result.stdout or "").strip()[:200])
        _kill_listener_processes(spec)
        return notes

    unit = unit_name(spec.agent_id)
    _run(spec, ["systemctl", "--user", "stop", unit])
    _run(spec, ["systemctl", "--user", "disable", unit])
    if spec.unit_path.exists():
        spec.unit_path.unlink()
        _run(spec, ["systemctl", "--user", "daemon-reload"])
    _kill_listener_processes(spec)
    return notes


def task_registered(spec: InstallSpec) -> bool:
    if spec.os_name == "nt":
        result = _run(spec, ["schtasks", "/Query", "/TN", task_name(spec.agent_id)])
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


def _resolve_agent_id(spec: InstallSpec, *, timeout: float = 8.0) -> tuple[int, str]:
    """没传 `--agent-id` 时用 key 向服务端问一次：隔离全靠 id，绝不退到共享的 agent-default。"""
    if spec.agent_id:
        return spec.agent_id, ""
    if not spec.api_key:
        return 0, (
            "缺少 --agent-id 和 apikey。先加 --agent-id <id>"
            f"（或设 {env_var_name('<id>')}），否则两个 agent 会共用同一份配置"
        )
    url = f"{spec.base_url.rstrip('/')}/api/v1/agent/me"
    try:
        response = httpx.get(
            url, headers={"authorization": f"Bearer {spec.api_key}"}, timeout=timeout
        )
    except httpx.HTTPError as exc:
        return 0, f"无法从 {url} 确认 agent_id（{exc.__class__.__name__}）；请显式传 --agent-id"
    if response.status_code != 200:
        return 0, f"无法从 {url} 确认 agent_id（HTTP {response.status_code}）；请显式传 --agent-id"
    agent_id = (response.json().get("data") or {}).get("agent_id")
    if not agent_id:
        return 0, f"{url} 没返回 agent_id；请显式传 --agent-id"
    return int(agent_id), ""


def legacy_layout_notice(spec: InstallSpec) -> str | None:
    """老布局只提示迁移，不静默删除——里面可能还有正在跑的实例和会话记录。"""
    legacy_home = Path.home() / ".arena-runs" / "listener"
    legacy_workdir = Path.home() / ".arena-runs" / "agent-default"
    if spec.install_home == legacy_home:
        return None
    found = [str(p) for p in (legacy_home, legacy_workdir) if p.exists()]
    if not found:
        return None
    return (
        f"检测到旧布局：{', '.join(found)}。安装器不会自动删除或搬动；"
        "确认新实例在线后，对旧实例执行 uninstall，再把旧 workdir 里的会话记录手工挪到 "
        f"{spec.resolved_workdir}"
    )


def _write_key_file(spec: InstallSpec) -> bool:
    """把 key 落到 workdir 内（0600），返回「是不是这次新建的」用于失败回滚判断。"""
    created = not spec.key_path.exists()
    spec.key_path.parent.mkdir(parents=True, exist_ok=True)
    spec.key_path.write_text(spec.api_key.strip() + "\n", encoding="utf-8")
    if spec.os_name != "nt":
        spec.key_path.chmod(0o600)
    return created


def install(spec: InstallSpec, *, skip_checks: bool = False, wait: float | None = None) -> InstallResult:
    checks: list[Check] = []
    agent_id, resolve_error = _resolve_agent_id(spec)
    if resolve_error:
        return InstallResult(
            False, resolve_error, [Check("agent_id", False, resolve_error)]
        )
    spec.agent_id = agent_id

    if not skip_checks:
        checks = preflight(spec)
        failed = [c for c in checks if not c.ok]
        if failed:
            return InstallResult(False, f"自检未通过：{failed[0].name} — {failed[0].detail}", checks)
    elif not spec.api_key:
        return InstallResult(False, "缺少 apikey（--api-key 或 ARENA_API_KEY_AGENT_<id>）", checks)

    notice = legacy_layout_notice(spec)
    if notice:
        checks.append(Check("legacy_layout", True, notice))

    # 同名任务残留（典型：上一次的 python 成了孤儿，任务状态还算 Running）→ 先清干净再装，
    # 否则 `schtasks /Run` 会被系统当成"已在运行"直接跳过，install 只会一直等不到锁。
    if task_registered(spec):
        _stop_and_unregister(spec)
        checks.append(Check("previous_task", True, "已清理同名旧任务"))

    if lock_held(spec):
        return InstallResult(False, "已有 listener 在运行（锁被占用），先 uninstall 或退出旧进程", checks)

    spec.install_home.mkdir(parents=True, exist_ok=True)
    key_created = _write_key_file(spec)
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
                "key_path": str(spec.key_path),
                "task_name": task_name(spec.agent_id),
                "unit_name": unit_name(spec.agent_id),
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
        _cleanup_files(spec, remove_key=key_created)
        return InstallResult(False, f"注册系统任务失败：{detail}", checks)

    started, start_detail = _start(spec)
    if not started:
        _stop_and_unregister(spec)
        _cleanup_files(spec, remove_key=key_created)
        return InstallResult(False, f"启动失败：{start_detail}", checks, task_registered=False)

    if not _wait_started(spec, timeout=wait if wait is not None else START_TIMEOUT_SECONDS):
        _stop_and_unregister(spec)
        _cleanup_files(spec, remove_key=key_created)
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


def configured_agent_ids() -> list[int]:
    """本机 installer 装过哪些 agent（用于 `status` / `uninstall` 不带 --agent-id 时的消歧）。"""
    found: list[int] = []
    root = Path.home() / ".arena-runs" / "listener"
    for config in sorted(root.glob("agent-*/install.json")):
        try:
            data = json.loads(config.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        agent_id = int(data.get("agent_id") or 0)
        if agent_id and agent_id not in found:
            found.append(agent_id)
    return found


def uninstall(spec: InstallSpec) -> InstallResult:
    notes = _stop_and_unregister(spec)
    _cleanup_files(spec)
    message = "已卸载" if not notes else f"已卸载（部分命令报错：{'; '.join(notes)}）"
    return InstallResult(True, message)


def status(spec: InstallSpec) -> dict[str, object]:
    return {
        "task_registered": task_registered(spec),
        "running": lock_held(spec),
        "agent_id": spec.agent_id,
        "task_name": task_name(spec.agent_id),
        "unit_name": unit_name(spec.agent_id),
        "cli": spec.cli,
        "base_url": spec.base_url,
        "workdir": str(spec.resolved_workdir),
        "key_file": str(spec.key_path),
        "script": str(spec.run_script),
        "log": str(spec.log_path),
        "log_tail": _tail(spec.log_path),
    }


def _tighten_permissions(spec: InstallSpec) -> None:
    """POSIX 上把带凭据的文件收紧到 600；Windows 用 icacls 只留当前用户。

    踩过的坑：Windows 对**目录**用 `icacls /inheritance:r` 会把 SYSTEM/Administrators
    的继承权限一并剥掉，目录里的脚本随即不可执行、日志也写不进去。所以这里只收紧
    key 文件本身，而且授予当前用户完全控制（轮换 key 时要能覆盖写）。
    """
    if spec.os_name == "nt":
        _restrict_windows_key_file(spec)
        return
    try:
        spec.install_home.chmod(0o700)
        # workdir 里有 key 与会话记录：目录也收成 700，别让同机其他用户列目录
        spec.resolved_workdir.chmod(0o700)
        for path in (spec.run_script, spec.config_path, spec.key_path):
            if path.exists():
                path.chmod(0o600)
    except OSError:
        pass


def _restrict_windows_key_file(spec: InstallSpec) -> None:
    """Windows 没有 0600：去掉继承、只给当前用户。失败不中断安装（默认继承仍可用）。"""
    if not spec.key_path.exists():
        return
    who = _run(spec, ["whoami"])
    user = (who.stdout or "").strip()
    if who.returncode != 0 or not user:
        return
    _run(
        spec,
        ["icacls", str(spec.key_path), "/inheritance:r", "/grant:r", f"{user}:(F)"],
    )


def _cleanup_files(spec: InstallSpec, *, remove_key: bool = False) -> None:
    for path in (spec.run_script, spec.config_path):
        if path.exists():
            path.unlink()
    if remove_key and spec.key_path.exists():
        spec.key_path.unlink()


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
    agent_id = args.agent_id
    per_agent_key = os.environ.get(env_var_name(agent_id), "") if agent_id else ""
    return InstallSpec(
        cli=args.cli,
        base_url=args.base_url,
        api_key=args.api_key or per_agent_key or os.environ.get("ARENA_API_KEY", ""),
        agent_id=agent_id,
        notes=Path(args.notes).expanduser() if args.notes else None,
        workdir=Path(args.workdir).expanduser() if args.workdir else None,
        backend_dir=Path(args.backend).expanduser() if args.backend else _default_backend_dir(),
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="app.agent.listener.installer",
        description="把监听进程装成登录自启的系统任务（按 agent 隔离）",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    def add_common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--cli", default="claude", choices=sorted(PRESETS))
        p.add_argument("--base-url", default=os.environ.get("ARENA_BASE_URL", "http://127.0.0.1:8700"))
        p.add_argument(
            "--api-key",
            default="",
            help="agent apikey（默认取 ARENA_API_KEY_AGENT_<id> / ARENA_API_KEY；安装时写入 workdir/api-key）",
        )
        p.add_argument("--agent-id", type=int, default=0, help="agent id（强烈建议显式传）")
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

    if args.command in ("status", "uninstall") and not spec.agent_id:
        # 两个 agent 并存时不能猜：猜错就会停掉另一个实例的任务。
        found = configured_agent_ids()
        if len(found) == 1:
            spec.agent_id = found[0]
        elif len(found) > 1:
            print(
                f"本机装了多个 agent：{', '.join(str(i) for i in found)}；请加 --agent-id",
                file=sys.stderr,
            )
            return 2
        else:
            print(
                "没有找到已安装的 agent（旧布局需显式 --agent-id，例如 --agent-id 3）",
                file=sys.stderr,
            )
            return 2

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
