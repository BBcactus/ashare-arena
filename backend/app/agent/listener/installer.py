"""监听进程安装器：把 `python -m app.agent.listener` 装成「登录即启、无窗口、失败自恢复」的系统任务。

设计口径（`docs/agent-listener.md` §7）：

- **先自检后安装**：平台可达、凭据有效、CLI 在 PATH、后端模块可导入，任一失败就报告原因不落地；
- **安装后要证明活着**：注册任务 → 启动 → 查事实（单实例锁 / 平台 `listener/status` 的
  新鲜心跳 / 日志里的心跳成功记录），**不看命令输出的文本**——中文 Windows 上
  `schtasks` 的输出是 GBK，按 UTF-8 读会直接崩（item 135，见 `win_console.py`）；
- **失败全量回滚**：任何一步失败都卸载干净（先 `/End`，再按 workdir 杀残留进程并确认
  消失，最后才删文件），不留半装状态；「任务已注册 + 进程在跑」不回滚；
- **按 agent 隔离**：任务名、产物目录、apikey 文件全部带 agent id
  （规则见 `app.shared.kernel.agent_naming`），同一台机器装两个 agent 不会互相覆盖；
- **产物集中**：脚本、配置、状态、日志都在 `~/.arena-runs/listener/agent-<id>/` 下，
  apikey 在 `~/.arena-runs/agent-<id>/api-key`（0600），卸载只删脚本、保留日志与 key。

用法::

    python -m app.agent.listener.installer pair    --pair-code pair_xxx
    python -m app.agent.listener.installer check   --cli claude --agent-id d51d9b8e-4a3b-4733-9f2c-000000000003
    python -m app.agent.listener.installer install --cli claude --agent-id d51d9b8e-4a3b-4733-9f2c-000000000003 --api-key zt_xxx
    python -m app.agent.listener.installer status  --agent-id d51d9b8e-4a3b-4733-9f2c-000000000003
    python -m app.agent.listener.installer uninstall --agent-id d51d9b8e-4a3b-4733-9f2c-000000000003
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
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path

import httpx

from app.agent.listener.acp.codex_mcp import codex_mcp_server_names
from app.agent.listener.acp.detect import ACP_ONLY_CLIS
from app.agent.listener.acp.transport import arena_mcp_servers
from app.agent.listener.acp_probe import (
    ADAPTERS as ACP_ADAPTERS,
)
from app.agent.listener.acp_probe import (
    DEFAULT_PREFIX as ACP_DEFAULT_PREFIX,
)
from app.agent.listener.acp_probe import (
    STATUS_BROKEN,
    STATUS_DISABLED,
    STATUS_ERROR,
    STATUS_MISSING,
    STATUS_UNSUPPORTED,
    AdapterProbe,
    probe_adapter,
)
from app.agent.listener.codex_config import render_codex_toml_snippet
from app.agent.listener.console_output import configure_stdout_and_stderr, emit
from app.agent.listener.daemon import FileLock
from app.agent.listener.runner import PRESETS
from app.agent.listener.usage import CLI_CODEX
from app.agent.listener.win_console import decode_console, run_win
from app.shared.kernel.agent_naming import (
    LEGACY_TASK_NAME,
    agent_slug,
    canonical_agent_id,
    installer_home_for,
    mcp_server_name,
    task_name,
    unit_name,
    workdir_for,
)

#: 启动后等待「连上了」的最长秒数
START_TIMEOUT_SECONDS = 60.0
#: 探测间隔
START_POLL_SECONDS = 2.0
#: 判断「心跳是否晚于本次安装」时容忍的时钟偏差（秒）
CLOCK_SKEW_SECONDS = 5.0
#: 杀掉残留进程后等它真的消失（taskkill 返回 ≠ 进程已退出）
PROCESS_GONE_TIMEOUT_SECONDS = 5.0
PROCESS_GONE_POLL_SECONDS = 0.25
#: 日志里心跳成功的两个特征：httpx 的请求行 + 200
HEARTBEAT_LOG_MARKERS = ("agent/heartbeat", " 200 ")
#: `npm install` 走网络，慢机器/镜像源给足时间
ACP_INSTALL_TIMEOUT_SECONDS = 300.0


def _default_backend_dir() -> Path:
    # installer.py → listener → agent → app → backend
    return Path(__file__).resolve().parents[3]


@dataclass(slots=True)
class InstallSpec:
    """一次安装的全部参数。值都来自 CLI，不读后端 settings。"""

    cli: str = "claude"
    base_url: str = "http://127.0.0.1:8700"
    api_key: str = ""
    agent_id: str | None = None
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
    #: ACP 策略：`auto`（默认，探测到 adapter 就用，没有就提示并降级 cli；DSH 例外：
    #: 没有聊天 CLI 降级，缺官方 ACP 时明确报错）/ `require`（--with-acp，adapter
    #: 不可用就拒绝安装）/ `off`（--no-acp，不探测直接 cli；DSH 不适用）
    acp_policy: str = "auto"
    #: 真的去装 adapter（`npm install --prefix`，失败只记录、不拦安装）
    install_acp: bool = False
    #: adapter 可执行文件；写进启动脚本的 ARENA_ACP_<ENGINE>，优先级高于 PATH
    acp_command: str = ""
    #: adapter 安装目录；默认 `~/.arena-runs/acp`，**绝不写全局 node_modules**
    acp_prefix: Path | None = None

    @property
    def acp_home(self) -> Path:
        return self.acp_prefix or ACP_DEFAULT_PREFIX

    @property
    def transport_setting(self) -> str:
        """写进启动脚本的显式传输（`auto` 留空，交给 listener 自己探测）。"""
        if self.cli in ACP_ONLY_CLIS:
            # DSH 只能走 ACP：绝不能写 transport=cli（listener 会解析报错）
            return "acp" if self.acp_policy == "require" else ""
        return {"require": "acp", "off": "cli"}.get(self.acp_policy, "")

    @property
    def install_home(self) -> Path:
        """安装产物目录；必须按 agent 分开，否则第二个 agent 会覆盖第一个的脚本与任务。"""
        return self.home or installer_home_for(self.agent_id)

    @property
    def run_script(self) -> Path:
        suffix = ".cmd" if self.os_name == "nt" else ".sh"
        return self.install_home / f"run{suffix}"

    @property
    def launcher_script(self) -> Path:
        """Windows 隐藏启动垫片：wscript 以 0 号窗口样式拉起 `run.cmd`（见 `windowless`）。"""
        return self.install_home / "launch.vbs"

    @property
    def task_xml_path(self) -> Path:
        """`schtasks /Create /XML` 的输入文件；留在安装目录便于事后核对任务定义。"""
        return self.install_home / "task.xml"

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
            return self.workdir.expanduser().resolve() / agent_slug(self.agent_id)
        return workdir_for(self.agent_id)

    @property
    def key_path(self) -> Path:
        """apikey 落盘位置：就在该 agent 的 workdir 内，一个 agent 一份。"""
        return self.resolved_workdir / "api-key"

    def lock_identifier(self) -> str:
        """**必须与 `ListenerConfig.lock_identifier` 逐字同算法**——安装器靠它判断「跑起来了没有」。

        踩过的坑 1（item 135）：两处拼法一不一致，安装器就永远看不到 listener 拿的那把锁，
        于是「已经连上了」被判成「未连上」并回滚掉刚装好的任务。

        踩过的坑 2（item 183）：锁从 apikey 指纹改成 agent 身份——**重装会补发新 key**，
        按指纹分文件时旧进程握旧锁、新进程握新锁，两个 listener 同时轮询同一个 agent，
        旧版抢到唤醒后报不出用量，服务端只能记 `token_measured=false` + 估算。

        `agent_id` 由 CLI 必填，正常情况下走第一支；`lock_key`（install.json 里记下的旧
        指纹）只作 status/uninstall 在没有 apikey 时的兜底。
        """
        if self.agent_id:
            return f"agent-{self.agent_id}"
        if self.lock_key:
            return self.lock_key
        if self.api_key:
            return hashlib.sha256(self.api_key.encode("utf-8")).hexdigest()[:12]
        return "anonymous"

    @property
    def lock_path(self) -> Path:
        return Path.home() / ".arena-runs" / f"listener-{self.lock_identifier()}.lock"

    def lock_paths(self) -> tuple[Path, ...]:
        """与 `ListenerConfig.lock_paths` 同算法：身份锁 + 旧指纹锁（升级过渡期）。

        只看身份锁会漏掉 0.5.0 及更早的残留进程（它们只握旧指纹锁），于是安装器以为
        「没在跑」并启动第二个——那正是 item 183 的现场。
        """
        identifiers = [self.lock_identifier()]
        if self.api_key:
            identifiers.append(
                hashlib.sha256(self.api_key.encode("utf-8")).hexdigest()[:12]
            )
        if self.lock_key:
            identifiers.append(self.lock_key)
        unique = list(dict.fromkeys(identifiers))
        return tuple(
            Path.home() / ".arena-runs" / f"listener-{item}.lock" for item in unique
        )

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
            str(self.resolved_workdir.parent),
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
    #: 失败是否阻断安装。ACP adapter 是可选加速项：缺了/坏了只降级 cli，不拦安装。
    blocking: bool = True

    def to_payload(self) -> dict[str, object]:
        return {
            "name": self.name,
            "ok": self.ok,
            "detail": self.detail,
            "blocking": self.blocking,
        }


@dataclass(slots=True)
class InstallResult:
    ok: bool
    message: str
    checks: list[Check] = field(default_factory=list)
    task_registered: bool = False
    started: bool = False
    #: 回滚/卸载时清掉的残留 listener 进程数（回滚干净没干净，看这个数）
    reaped_processes: int = 0
    #: 这次装完会走哪条传输（`acp` / `cli`）——装不上 adapter 也照样装，只是走 cli
    transport: str = "cli"
    #: 一行总结（走 ACP 还是降级 cli、为什么），安装结束打到终端
    transport_note: str = ""
    #: codex 专属：可复制的 `~/.codex/config.toml` 片段（item 204；非 codex 为空）
    codex_snippet: str = ""

    def to_payload(self) -> dict[str, object]:
        return {
            "ok": self.ok,
            "message": self.message,
            "checks": [c.to_payload() for c in self.checks],
            "task_registered": self.task_registered,
            "started": self.started,
            "reaped_processes": self.reaped_processes,
            "transport": self.transport,
            "transport_note": self.transport_note,
            "codex_snippet": self.codex_snippet,
        }


@dataclass(slots=True)
class PairResult:
    """配对结果：`ok` 为真即意味着 key 已经落盘（`workdir/agent-<id>/api-key`，0600）。"""

    ok: bool
    message: str
    agent_id: str | None = None
    agent_name: str = ""
    key_path: Path | None = None

    def to_payload(self) -> dict[str, object]:
        return {
            "ok": self.ok,
            "message": self.message,
            "agent_id": self.agent_id,
            "agent_name": self.agent_name,
            "key_path": str(self.key_path) if self.key_path else None,
            "mcp_server": mcp_server_name(self.agent_id) if self.agent_id else None,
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
        return Check("credentials", False, "缺少 apikey（--api-key-file 或 --api-key）")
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
    try:
        agent_id = canonical_agent_id(data.get("agent_id"))
    except ValueError as exc:
        return Check("credentials", False, str(exc))
    if spec.agent_id and agent_id != spec.agent_id:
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


def install_acp_adapter(spec: InstallSpec) -> Check:
    """真的去装 ACP adapter：装到 `spec.acp_home`（默认 `~/.arena-runs/acp/`）。

    失败不是安装失败——adapter 只是传输层加速项，缺了就退 cli。
    """
    adapter = ACP_ADAPTERS.get(spec.cli)
    if adapter is None:
        return Check("acp_install", False, f"{spec.cli} 没有 ACP adapter（只有 claude / codex），继续用 cli", blocking=False)
    if not adapter.cli_fallback:
        return Check(
            "acp_install",
            False,
            f"{spec.cli} 的官方 ACP（{spec.cli} --profile acp）随 {spec.cli} 安装自带，"
            "无需也不能用 npm 安装 adapter；请安装官方 DSH，或用 --acp-command 指向本机 "
            f"{spec.cli} 可执行文件（没有聊天 CLI 降级）",
            blocking=False,
        )
    npm = shutil.which("npm")
    if not npm:
        return Check("acp_install", False, "找不到 npm（先装 Node.js），继续用 cli", blocking=False)
    prefix = spec.acp_home
    try:
        prefix.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return Check("acp_install", False, f"建目录 {prefix} 失败：{exc}；继续用 cli", blocking=False)
    # 只装到 prefix，不动全局 node_modules：不污染本机、不需要管理员权限、卸载就是删目录
    completed = _run(
        spec,
        [npm, "install", "--prefix", str(prefix), "--no-fund", "--no-audit", adapter.package],
        timeout=ACP_INSTALL_TIMEOUT_SECONDS,
    )
    if completed.returncode != 0:
        output = " ".join(part for part in (completed.stdout, completed.stderr) if part).strip()
        tail = _last_line(output) or "无输出"
        return Check(
            "acp_install",
            False,
            f"npm install 失败（退出码 {completed.returncode}）：{tail}；继续用 cli",
            blocking=False,
        )
    return Check("acp_install", True, f"已装到 {prefix}（{adapter.package}），继续用 cli 跑不影响交易", blocking=False)


def resolve_transport(
    spec: InstallSpec, *, probe: Callable[..., AdapterProbe] | None = None
) -> AdapterProbe:
    """决定这次安装/运行走 ACP 还是 cli；普通 CLI 探测异常降级 cli，DSH 明确报错。"""
    acp_only = spec.cli in ACP_ONLY_CLIS
    if spec.acp_policy == "off":
        if acp_only:
            return AdapterProbe(
                STATUS_ERROR,
                reason=(
                    f"--no-acp 不适用于 {spec.cli}：{spec.cli} 没有聊天 CLI 降级，"
                    f"只能走官方 ACP（{spec.cli} --profile acp）"
                ),
                cli_fallback=False,
            )
        return AdapterProbe(STATUS_DISABLED, reason="--no-acp：跳过探测，强制走 cli")
    detect = probe or probe_adapter
    try:
        found = detect(spec.cli, configured=spec.acp_command, prefix=spec.acp_home)
    except Exception as exc:  # noqa: BLE001 — 探测写错不能挡住接入（DSH 例外：明确报错）
        return AdapterProbe(
            STATUS_ERROR,
            reason=f"{type(exc).__name__}: {exc}",
            cli_fallback=not acp_only,
        )
    return replace(found, cli_fallback=False) if acp_only else found


def check_acp(
    spec: InstallSpec,
    *,
    result: AdapterProbe | None = None,
    probe: Callable[..., AdapterProbe] | None = None,
) -> Check:
    """体检第 5 项：ACP adapter 三态（可用含版本 / 未安装 / 装但起不来）。"""
    found = result if result is not None else resolve_transport(spec, probe=probe)
    acp_only = spec.cli in ACP_ONLY_CLIS or not found.cli_fallback
    blocking = spec.acp_policy == "require" or acp_only
    if found.available:
        where = f"{found.source or 'path'} " if found.source else ""
        version = found.version or "版本未知"
        detail = f"可用（{where}{version}，{found.path}）→ 传输走 ACP"
        return Check("acp", True, detail, blocking=blocking)
    if not acp_only:
        if found.status == STATUS_DISABLED:
            return Check("acp", True, "已关闭（--no-acp：不探测，直接走 cli）", blocking=blocking)
        if found.status == STATUS_UNSUPPORTED:
            return Check("acp", True, f"{spec.cli} 没有 ACP adapter，直接走 cli", blocking=blocking)
        if found.status == STATUS_BROKEN or found.status == STATUS_ERROR:
            return Check("acp", False, f"{found.reason} → 降级 cli，不影响交易", blocking=blocking)
        if found.status == STATUS_MISSING:
            return Check("acp", False, f"未安装（{found.reason}）→ 降级 cli，不影响交易", blocking=blocking)
        return Check("acp", found.available, f"{found.reason} → 降级 cli，不影响交易", blocking=blocking)
    if found.status == STATUS_MISSING:
        detail = f"未找到官方 ACP（{found.reason}）"
    elif found.status == STATUS_BROKEN:
        detail = f"官方 ACP 装但起不来（{found.reason}）"
    else:
        detail = found.reason
    return Check(
        "acp",
        False,
        f"{detail}；{spec.cli} 只能走官方 ACP（{spec.cli} --profile acp），不会降级聊天 CLI",
        blocking=True,
    )


def _last_line(text: str) -> str:
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    return lines[-1][:200] if lines else ""


def preflight(
    spec: InstallSpec, *, which: Callable[[str], str | None] = shutil.which, acp: AdapterProbe | None = None
) -> list[Check]:
    """体检五项。前四项任一失败不装；第五项（ACP）失败对普通 CLI 只降级 cli，DSH 失败即阻断。"""
    return [
        check_platform(spec),
        check_credentials(spec),
        check_cli(spec, which=which),
        check_backend(spec),
        check_acp(spec, result=acp),
    ]


# ---------------------------------------------------------------- 渲染


def _acp_env(spec: InstallSpec) -> list[tuple[str, str]]:
    """ACP 相关环境变量：传输选择 + adapter 路径。

    走环境变量而不是命令行参数，是因为 listener 的 `--transport` / `--acp-command`
    可能还没落地（另一片在加）；环境变量新老 listener 都无害，传错也不会启动即报错。
    """
    out: list[tuple[str, str]] = []
    setting = spec.transport_setting
    if setting:
        out.append(("ARENA_AGENT_TRANSPORT", setting))
    adapter = ACP_ADAPTERS.get(spec.cli)
    if spec.acp_command and adapter is not None:
        out.append((adapter.env_var, spec.acp_command))
    return out


def render_run_script(spec: InstallSpec) -> str:
    """生成启动脚本：编码、目录、日志重定向都写死，避免任务计划里再拼参数。

    Windows 版是**守护循环**而不是一次 `exec`（item 204）：2026-11-25 00:02:55 agent 4 的
    listener 静默死亡——日志里既没有 traceback 也没有退出行，进程就那么没了，而 schtasks
    只负责登录时启动一次，没人拉起也没人报，直到 owner 手工重装。所以这里自己做看门狗：

    - 进程退出就 5 秒后重来；
    - 「快速失败」连续超过 5 次（每次跑不到 10 分钟就退）按 5s→10s→20s→…→300s 指数退避，
      上限 5 分钟，避免配置坏了的时候把机器刷成崩溃风暴；
    - 每次重来在日志写一行「watchdog 重启（第 N 次）」——静默死亡反过来说就是**必须有字**；
    - 退出码 0 / 2 / 77 是人主动停（77 = apikey 文件缺失）→ 不再拉起，否则填错 key 会
      每 5 秒刷一行日志。
    """
    args = " ".join(_quote_arg(a) for a in spec.launch_args())
    python = _quote_arg(spec.python)
    log = _quote_arg(str(spec.log_path))
    key = _quote_arg(str(spec.key_path))
    acp_env = _acp_env(spec)
    # `set "K=V"` 保留值里的空格；这里只有传输开关和 adapter 路径，不写任何密钥
    nt_env = "".join(f'set "{name}={value}"\r\n' for name, value in acp_env)
    sh_env = "".join(f"export {name}={_shell_quote(value)}\n" for name, value in acp_env)
    if spec.os_name == "nt":
        return (
            "@echo off\r\n"
            "chcp 65001 >nul\r\n"
            # 计划任务里没有控制台，Python 会退回 GBK 写日志，中文全变问号
            "set PYTHONUTF8=1\r\n"
            "set PYTHONIOENCODING=utf-8\r\n"
            f"{nt_env}"
            # key 文件被删/未落盘时立刻停（退出码 77 让 systemd 不无限重试），
            # 绝不退回别的 agent 的环境变量
            f"if not exist {key} (\r\n"
            f"  echo [{_date_time()}] 找不到 apikey 文件：{key} >> {log}\r\n"
            "  exit /b 77\r\n"
            ")\r\n"
            f'cd /d {_quote_arg(str(spec.backend_dir))} || exit /b 1\r\n'
            "set \"ARENA_RESTARTS=0\"\r\n"
            "set \"ARENA_FAST=0\"\r\n"
            ":arena_restart\r\n"
            "call :arena_now ARENA_T0\r\n"
            f"{python} {args} >> {log} 2>&1\r\n"
            "set \"ARENA_RC=%ERRORLEVEL%\"\r\n"
            "call :arena_now ARENA_T1\r\n"
            "rem 0/2/77 是人主动停：人停的不该被拉起来\r\n"
            'if "%ARENA_RC%"=="0" goto arena_end\r\n'
            'if "%ARENA_RC%"=="2" goto arena_end\r\n'
            'if "%ARENA_RC%"=="77" goto arena_end\r\n'
            "set /a ARENA_RAN=ARENA_T1-ARENA_T0\r\n"
            "if %ARENA_RAN% lss 0 set /a ARENA_RAN+=86400\r\n"
            "set /a ARENA_RESTARTS+=1\r\n"
            "rem 跑满 10 分钟算「这回活过来了」，快速失败计数归零；只有连着炸才累计\r\n"
            'if %ARENA_RAN% geq 600 set "ARENA_FAST=0"\r\n'
            "set /a ARENA_FAST+=1\r\n"
            'set "ARENA_WAIT=5"\r\n'
            # 这里两个坑都在本机实测踩到（见 docs/agent-listener.md §13.11）：
            # 1) 不用括号块：cmd 进入 `( … )` 时一次性展开整块，块内 `set /a ARENA_SHIFT=…`
            #    对同一块里的 `%ARENA_SHIFT%` 不可见，空串会让 `if  gtr 6` 报
            #    “6 was unexpected at this time” 并干掉整个脚本；
            # 2) 不用 `set /a x=5*(1<<n)`：`<<` 会被当成重定向，报「系统找不到指定的文件」。
            "if %ARENA_FAST% leq 5 goto arena_wait\r\n"
            "set /a ARENA_SHIFT=ARENA_FAST-5\r\n"
            'if %ARENA_SHIFT% gtr 6 set "ARENA_SHIFT=6"\r\n'
            ":arena_double\r\n"
            "if %ARENA_SHIFT% leq 0 goto arena_wait\r\n"
            "set /a ARENA_WAIT=ARENA_WAIT*2\r\n"
            "set /a ARENA_SHIFT-=1\r\n"
            "goto arena_double\r\n"
            ":arena_wait\r\n"
            'if %ARENA_WAIT% gtr 300 set "ARENA_WAIT=300"\r\n'
            f"echo [{_date_time()}] watchdog 重启（第 %ARENA_RESTARTS% 次，"
            "退出码 %ARENA_RC%，%ARENA_WAIT% 秒后重试） >> "
            f"{log}\r\n"
            # 用 ping 而不是 timeout：计划任务没有控制台，`timeout` 在 stdin 不可用时
            # 立刻返回（等于不等待）——那正是崩溃风暴；ping 的计数天然是「秒」
            "set /a ARENA_PING=ARENA_WAIT+1\r\n"
            "ping -n %ARENA_PING% 127.0.0.1 >nul 2>&1\r\n"
            "goto arena_restart\r\n"
            ":arena_end\r\n"
            "exit /b 0\r\n"
            ":arena_now\r\n"
            "rem 当天秒数：cmd 没有时间函数，H:M:S 逐段补足两位再算；\r\n"
            "rem 去前导零用 1xx-100（set /a 会把 08 当八进制算错）\r\n"
            "setlocal EnableDelayedExpansion\r\n"
            'for /f "tokens=1-3 delims=:., " %%a in ("%TIME%") do (\r\n'
            '  set "_ah=0%%a"\r\n'
            '  set "_am=0%%b"\r\n'
            '  set "_as=0%%c"\r\n'
            ")\r\n"
            "set /a _at=(1!_ah:~-2!-100)*3600+(1!_am:~-2!-100)*60+(1!_as:~-2!-100)\r\n"
            'endlocal & set "%1=%_at%"\r\n'
            "goto :eof\r\n"
        )
    return (
        "#!/bin/sh\n"
        "set -u\n"
        "export PYTHONUTF8=1\n"
        "export PYTHONIOENCODING=utf-8\n"
        f"{sh_env}"
        f"if [ ! -f {_shell_quote(str(spec.key_path))} ]; then\n"
        f"  echo \"找不到 apikey 文件：{spec.key_path}\" >> {_shell_quote(str(spec.log_path))} 2>&1\n"
        "  exit 77\n"
        "fi\n"
        f"cd {_shell_quote(str(spec.backend_dir))} || exit 1\n"
        # POSIX 侧的守护交给 systemd（`Restart=on-failure` + `RestartSec=10`，见
        # `render_systemd_unit`）：任务本身就是 `Type=simple` 常驻，自己再套一层循环
        # 会和 systemd 的重启叠成两层，日志里也说不清是谁拉起的。
        f"exec {python} {args} >> {log} 2>&1\n"
    )


def _date_time() -> str:
    """cmd.exe 的 %DATE% %TIME%；单独成函数是为了渲染逻辑不被转义符淹掉。"""
    return "%DATE% %TIME%"


def render_launcher_script(spec: InstallSpec) -> str:
    """Windows 隐藏启动垫片（VBScript）。

    为什么不能只给计划任务加 `<Hidden>true</Hidden>`：实测（Windows 11 22631）该设置
    只隐藏任务计划程序界面里的条目，任务拉起的 `cmd.exe /c run.cmd` 照样有可见的
    控制台窗口（user32 枚举得到 `PseudoConsoleWindow`）。`schtasks` 也没有隐藏窗口的
    参数，所以让 wscript 以**窗口样式 0**（隐藏）拉起 cmd：

    - `0` = SW_HIDE：cmd 及其子进程（python / claude / codex）共用隐藏控制台，
      `run.cmd` 里的 `>> listener.log 2>&1` 重定向不受影响；
    - 第三个参数 `True` = 等子进程结束：任务状态仍是 Running（与原 cmd 常驻一致），
      `WScript.Quit rc` 把退出码回传给计划任务，安装包依赖的「失败重启」语义不变。

    文件必须写成 UTF-16（带 BOM）：wscript 按 ANSI 读无 BOM 文件，路径里有中文会乱码。
    """
    path = str(spec.run_script).replace('"', '""')
    return (
        "' 由 ashare-arena listener 安装器生成：隐藏窗口并等待 run.cmd 结束\r\n"
        'Set sh = CreateObject("WScript.Shell")\r\n'
        # 取返回值必须写成函数调用式 `sh.Run(...)`；省略括号的语句式 `sh.Run "..."` 只能
        # 当独立语句用，赋值给 rc 会在字符串处报「语句未结束」（cscript 实测 (5,13)）。
        f'rc = sh.Run("cmd.exe /c ""{path}""", 0, True)\r\n'
        "WScript.Quit rc\r\n"
    )


def _xml_escape(value: object) -> str:
    return (
        str(value)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def render_task_xml(spec: InstallSpec, *, start_boundary: str = "") -> str:
    """计划任务 XML（`schtasks /Create /XML` 的输入）。

    与原来那条 `/SC ONLOGON /RL LIMITED` 命令语义逐项对齐（导出 agent-d51d9b8e-4a3b-4733-9f2c-000000000003 的 XML 核对过）：
    `LogonType=InteractiveToken`（登录才跑）、`LeastPrivilege`（LIMITED）、
    `MultipleInstancesPolicy=IgnoreNew`（`/F` 重建 + 同名只跑一个）、
    `DisallowStartIfOnBatteries` / `StopIfGoingOnBatteries` 保持 schtasks 默认值。
    新增两处：

    - `<Hidden>true</Hidden>`：任务计划程序界面里不显示（不是窗口隐藏的全部手段）；
    - Action 改为 `wscript.exe //B //Nologo launch.vbs`，由垫片以隐藏窗口拉起
      `cmd.exe /c run.cmd`——`cmd` 这一层保留不动。

    `<UserId>` 不写：schtasks 会用**当前注册者**的 SID 补全（实测），
    等价于原来不带 `/RU` 的 `/Create`，不会把任务搬到别的账户下。
    """
    boundary = start_boundary or datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
    arguments = f'//B //Nologo "{spec.launcher_script}"'
    return (
        '<?xml version="1.0" encoding="UTF-16"?>\n'
        '<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">\n'
        "  <RegistrationInfo>\n"
        f"    <URI>\\{_xml_escape(task_name(spec.agent_id))}</URI>\n"
        "  </RegistrationInfo>\n"
        "  <Principals>\n"
        '    <Principal id="Author">\n'
        "      <LogonType>InteractiveToken</LogonType>\n"
        "      <RunLevel>LeastPrivilege</RunLevel>\n"
        "    </Principal>\n"
        "  </Principals>\n"
        "  <Settings>\n"
        "    <DisallowStartIfOnBatteries>true</DisallowStartIfOnBatteries>\n"
        "    <StopIfGoingOnBatteries>true</StopIfGoingOnBatteries>\n"
        "    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>\n"
        "    <IdleSettings>\n"
        "      <Duration>PT10M</Duration>\n"
        "      <WaitTimeout>PT1H</WaitTimeout>\n"
        "      <StopOnIdleEnd>true</StopOnIdleEnd>\n"
        "      <RestartOnIdle>false</RestartOnIdle>\n"
        "    </IdleSettings>\n"
        "    <Hidden>true</Hidden>\n"
        "  </Settings>\n"
        "  <Triggers>\n"
        "    <LogonTrigger>\n"
        f"      <StartBoundary>{_xml_escape(boundary)}</StartBoundary>\n"
        "      <Enabled>true</Enabled>\n"
        "    </LogonTrigger>\n"
        "  </Triggers>\n"
        '  <Actions Context="Author">\n'
        "    <Exec>\n"
        "      <Command>wscript.exe</Command>\n"
        f"      <Arguments>{_xml_escape(arguments)}</Arguments>\n"
        "    </Exec>\n"
        "  </Actions>\n"
        "</Task>\n"
    )


def render_systemd_unit(spec: InstallSpec) -> str:
    lines = [
        "[Unit]",
        f"Description=A股竞技场 agent listener (agent {spec.agent_id})",
        "After=network-online.target",
        "",
        "[Service]",
        "Type=simple",
        f"WorkingDirectory={spec.backend_dir}",
        *(f"Environment={name}={value}" for name, value in _acp_env(spec)),
        "ExecStart=" + " ".join([spec.python, *spec.launch_args()]),
        "Restart=on-failure",
        "RestartSec=10",
        # 0/2/77 = 主动停（正常停止 / 已有实例占锁 / 凭据失效）：与分发侧 run.sh 的
        # 守护循环、Windows run.cmd 同口径。没有这行，exit 77 会被 systemd 每 10 秒热拉
        "RestartPreventExitStatus=0 2 77",
        "",
        "[Install]",
        "WantedBy=default.target",
        "",
    ]
    return "\n".join(lines)


# ---------------------------------------------------------------- codex 配置片段


def CODEX_SNIPPET_FILE(spec: InstallSpec) -> Path:
    """codex 片段落盘位置：与 `run.cmd` / `install.json` 同目录，卸载时一起清掉。"""
    return spec.install_home / "codex-config.toml.snippet"


def fetch_bootstrap(spec: InstallSpec, *, timeout: float = 8.0) -> dict[str, object] | None:
    """读平台的 `GET /api/v1/agent/bootstrap`（item 204）。

    只为了拿到 `mcp_servers`——名字/URL/会话头这三样会先于本机安装器变化，
    所以**平台是唯一真源**，安装器不自己拼。取不到返回 `None`（调用方退化成本地一份，
    绝不让「平台一时不可达」变成「装完拿不到可复制的配置」）。
    """
    if not spec.api_key:
        return None
    url = f"{spec.base_url.rstrip('/')}/api/v1/agent/bootstrap"
    try:
        response = httpx.get(
            url,
            headers={"authorization": f"Bearer {spec.api_key}"},
            timeout=timeout,
        )
    except httpx.HTTPError:
        return None
    if response.status_code != 200:
        return None
    try:
        data = response.json().get("data")
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def codex_config_snippet(spec: InstallSpec) -> str:
    """codex 安装结束时打印的 `~/.codex/config.toml` 片段；非 codex 返回空串。

    **只打印、不写用户的配置文件**：那份配置可能已有同名 MCP、可能被 dotfiles 同步，
    安装器改它就是在别人的文件上做不可见手改（判断理由见 `codex_config.py` 模块头）。
    """
    if spec.cli != CLI_CODEX:
        return ""
    data = fetch_bootstrap(spec)
    servers = (data or {}).get("mcp_servers")
    if not servers:
        # 退化：本机按同一份 `arena_mcp_servers()` 拼，名字与平台下发的完全一致
        servers = [
            {
                "name": item["name"],
                "url": item["url"],
                "headers_hint": [f"{h['name']}: {h['value']}" for h in item.get("headers", [])],
            }
            for item in arena_mcp_servers(spec.base_url, name=mcp_server_name(spec.agent_id))
        ]
    return render_codex_toml_snippet(
        servers,  # type: ignore[arg-type]
        key_path=spec.key_path,
        taken=codex_mcp_server_names(),
    )


def _quote_arg(value: str) -> str:
    return f'"{value}"' if " " in value else value


def _shell_quote(value: str) -> str:
    return "'" + value.replace("'", "'\"'\"'") + "'"


# ---------------------------------------------------------------- 系统命令


def _run(
    spec: InstallSpec,
    args: Sequence[str],
    *,
    timeout: float | None = None,
) -> subprocess.CompletedProcess:
    """跑一条外部命令：统一走 `run_win`，输出按控制台编码容错解码（绝不抛 UnicodeDecodeError）。"""
    return run_win(list(args), runner=spec.runner, timeout=timeout)


def _register(spec: InstallSpec) -> tuple[bool, str]:
    task = task_name(spec.agent_id)
    if spec.os_name == "nt":
        # 走 XML 而不是 /TR：schtasks 命令行没有「隐藏窗口」参数，只能写进 XML。
        # 两个文件都留着（安装目录里可直接核对），卸载时随脚本一起清掉。
        spec.install_home.mkdir(parents=True, exist_ok=True)
        # 垫片必须 UTF-16（wscript 不认无 BOM 的 UTF-8），任务 XML 同样
        spec.launcher_script.write_text(render_launcher_script(spec), encoding="utf-16")
        spec.task_xml_path.write_text(render_task_xml(spec), encoding="utf-16")
        result = _run(
            spec,
            ["schtasks", "/Create", "/TN", task, "/XML", str(spec.task_xml_path), "/F"],
        )
        if result.returncode != 0:
            return False, (result.stderr or result.stdout or "").strip()[:300]
        return True, "已注册登录计划任务（隐藏窗口）"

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


def _pids(text: str | None) -> list[int]:
    return [int(token) for token in (text or "").split() if token.strip().isdigit()]


def _find_listener_processes(spec: InstallSpec) -> list[int]:
    """找这个 agent 的 listener 进程：python 本体 + 它的 cmd / wscript 外壳。

    python 用 workdir 匹配（安装器总会带 `--agent-id`，workdir 里带 agent id），
    cmd / wscript 按安装目录里的 `run.cmd` / `launch.vbs` 路径匹配，互不误伤。

    **为什么要连带外壳**：任务 Action 是 `wscript.exe launch.vbs`，而 `schtasks /End`
    只结束任务直接启动的那个进程——wscript 没了，它拉起的 `cmd.exe`（run.cmd 的守护
    循环，item 204）和里面的 python 会活下来；只杀 python 的话循环 5 秒后又把它拉起来，
    卸载/回滚后 listener 还在跑。**杀外壳要带 `/T`**（树杀），见 `_terminate`。
    """
    needle = str(spec.resolved_workdir)
    run_script = str(spec.run_script)
    launcher = str(spec.launcher_script)
    if spec.os_name == "nt":
        script = (
            "Get-CimInstance Win32_Process | "
            "Where-Object { "
            f"($_.Name -eq 'python.exe' -and $_.CommandLine -like '*app.agent.listener*' "
            f"-and $_.CommandLine -like '*{needle}*') -or "
            f"($_.Name -eq 'cmd.exe' -and $_.CommandLine -like '*{run_script}*') -or "
            f"($_.Name -eq 'wscript.exe' -and $_.CommandLine -like '*{launcher}*') "
            "} | ForEach-Object { $_.ProcessId }"
        )
        query = _run(
            spec, ["powershell", "-NoProfile", "-NonInteractive", "-Command", script], timeout=20.0
        )
        return _pids(query.stdout)

    match = _run(spec, ["pgrep", "-f", f"app.agent.listener.*{needle}"], timeout=10.0)
    return _pids(match.stdout)


def _terminate(spec: InstallSpec, pid: int, *, force: bool) -> None:
    if spec.os_name == "nt":
        _run(spec, ["taskkill", "/F", "/T", "/PID", str(pid)], timeout=10.0)
    else:
        _run(spec, ["kill", "-KILL" if force else "-TERM", str(pid)], timeout=10.0)


def _wait_processes_gone(spec: InstallSpec, *, timeout: float = PROCESS_GONE_TIMEOUT_SECONDS) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _find_listener_processes(spec):
            return True
        time.sleep(PROCESS_GONE_POLL_SECONDS)
    return not _find_listener_processes(spec)


def _kill_listener_processes(spec: InstallSpec) -> list[int]:
    """按 workdir 清理 listener 进程，**确认进程真的消失**后返回被杀掉的 pid。

    踩过的坑 1：`schtasks /End` 只结束外层的 cmd.exe，`.cmd` 里拉起的 python 变成孤儿
    继续跑，任务状态却仍算 Running，于是下次 `/Run` 被系统跳过、install 一直等不到锁。

    踩过的坑 2（item 135）：`taskkill` 是**异步**的——返回 0 只代表信号送到了，进程可能还在
    退出；`.cmd` 里的 python 也可能在 kill 之后才起来。所以杀掉之后要轮询确认消失，
    还活着就再杀一轮。回滚后仍有一个 python 在心跳，就是漏了这一步。
    """
    killed: list[int] = []
    for attempt in (1, 2):
        pids = _find_listener_processes(spec)
        if not pids:
            return killed
        for pid in pids:
            if pid not in killed:
                killed.append(pid)
            _terminate(spec, pid, force=attempt > 1)
        if _wait_processes_gone(spec):
            return killed
    return killed


def _stop_and_unregister(spec: InstallSpec) -> tuple[list[str], int]:
    """停任务 + 删注册 + 清残留进程；返回（命令报错文本, 清掉的进程数）。"""
    notes: list[str] = []
    task = task_name(spec.agent_id)
    if spec.os_name == "nt":
        for args in (["schtasks", "/End", "/TN", task], ["schtasks", "/Delete", "/TN", task, "/F"]):
            result = _run(spec, args)
            if result.returncode != 0:
                notes.append((result.stderr or result.stdout or "").strip()[:200])
        return notes, len(_kill_listener_processes(spec))

    unit = unit_name(spec.agent_id)
    _run(spec, ["systemctl", "--user", "stop", unit])
    _run(spec, ["systemctl", "--user", "disable", unit])
    if spec.unit_path.exists():
        spec.unit_path.unlink()
        _run(spec, ["systemctl", "--user", "daemon-reload"])
    return notes, len(_kill_listener_processes(spec))


def task_registered(spec: InstallSpec) -> bool:
    if spec.os_name == "nt":
        result = _run(spec, ["schtasks", "/Query", "/TN", task_name(spec.agent_id)])
        return result.returncode == 0
    return spec.unit_path.exists()


def lock_held(spec: InstallSpec) -> bool:
    """锁被别的进程持有 = listener 真的在跑（比查进程名可靠）。

    两把都看（`spec.lock_paths`）：身份锁挡得住新版，旧指纹锁挡得住 0.5.0 及更早的残留
    进程——只看身份锁会在旧进程还活着时判「没在跑」，然后启动第二个（item 183）。
    """
    for path in spec.lock_paths():
        lock = FileLock(path)
        if lock.acquire():
            lock.release()
            continue
        return True
    return False


def _iso_epoch(value: object) -> float | None:
    """`to_beijing_iso` 出来的 `2026-11-24T09:17:55+08:00` → epoch 秒；解不出来返回 None。"""
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value).timestamp()
    except ValueError:
        return None


def _backend_reports_connected(spec: InstallSpec, *, since: float, timeout: float = 5.0) -> tuple[bool, str]:
    """问平台「这个 agent 现在在线吗」：`GET /api/v1/listener/status`（带该 agent 的 apikey）。

    为什么不用 `/agent/me`：那个接口返回身份与 mandate，**没有心跳时间**，判不了「刚刚连上」。
    `listener/status` 给的 `online + last_seen_at` 才是平台侧的事实（90s 内有心跳算在线）。

    还要卡 `since`：装之前那个旧实例可能刚打过心跳，`online` 会短暂为真，不能算这次装成功。
    """
    if not spec.api_key:
        return False, "没有 apikey，跳过后端在线探测"
    url = f"{spec.base_url.rstrip('/')}/api/v1/listener/status"
    try:
        response = httpx.get(
            url, headers={"authorization": f"Bearer {spec.api_key}"}, timeout=timeout
        )
    except httpx.HTTPError as exc:
        return False, f"后端在线探测失败：{exc.__class__.__name__}"
    if response.status_code != 200:
        return False, f"{url} 返回 HTTP {response.status_code}"
    data = response.json().get("data") or {}
    last_seen = data.get("last_seen_at")
    if not data.get("online"):
        return False, f"后端报告 listener 离线（last_seen_at={last_seen}）"
    last_seen_epoch = _iso_epoch(last_seen)
    if last_seen_epoch is not None and last_seen_epoch < since - CLOCK_SKEW_SECONDS:
        return False, f"后端最近心跳 {last_seen} 早于本次安装时刻"
    return True, f"后端确认在线（last_seen_at={last_seen}）"


def _log_shows_connected(spec: InstallSpec, *, offset: int) -> tuple[bool, str]:
    """日志里这次安装之后有没有心跳成功记录（只认 `offset` 之后新写进去的部分）。"""
    path = spec.log_path
    if not path.exists():
        return False, f"日志不存在：{path}"
    try:
        data = path.read_bytes()
    except OSError as exc:
        return False, f"读日志失败：{exc.__class__.__name__}"
    text = decode_console(data[max(offset, 0) :])
    for line in text.splitlines():
        if all(marker in line for marker in HEARTBEAT_LOG_MARKERS):
            return True, f"日志出现心跳成功：{line.strip()[-100:]}"
    return False, "日志里还没有本次安装的心跳成功记录"


def _is_connected(spec: InstallSpec, *, since: float, log_offset: int) -> tuple[bool, str]:
    """三条事实任一成立就算连上了：单实例锁 / 平台在线 / 日志心跳成功。"""
    if lock_held(spec):
        return True, f"单实例锁已被 listener 持有：{spec.lock_path}"
    backend_ok, backend_detail = _backend_reports_connected(spec, since=since)
    if backend_ok:
        return True, backend_detail
    log_ok, log_detail = _log_shows_connected(spec, offset=log_offset)
    if log_ok:
        return True, log_detail
    return False, f"{backend_detail}；{log_detail}"


def _wait_connected(
    spec: InstallSpec,
    *,
    since: float,
    log_offset: int = 0,
    timeout: float = START_TIMEOUT_SECONDS,
) -> tuple[bool, str]:
    """轮询判活，返回（连上没有, 证据）。

    「证据」无论成败都要留着：成功时写进 message 让人知道凭什么判成功，失败时就是
    `--json` 里的真实失败原因（item 135：不能再只甩一句「未连上」）。
    """
    deadline = time.monotonic() + timeout
    evidence = "还没开始探测"
    while True:
        connected, evidence = _is_connected(spec, since=since, log_offset=log_offset)
        if connected:
            return True, evidence
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False, evidence
        time.sleep(min(START_POLL_SECONDS, remaining))


# ---------------------------------------------------------------- 用例


def _resolve_agent_id(spec: InstallSpec, *, timeout: float = 8.0) -> tuple[str | None, str]:
    """没传 `--agent-id` 时用 key 向服务端问一次：隔离全靠 id，绝不退到共享的 agent-default。"""
    if spec.agent_id:
        return spec.agent_id, ""
    if not spec.api_key:
        return None, (
            "缺少 --agent-id 和 apikey。先加 --agent-id <id> 并传 --api-key-file "
            "（安装器默认写 workdir/agent-<uuid>/api-key），否则两个 agent 会共用同一份配置"
        )
    url = f"{spec.base_url.rstrip('/')}/api/v1/agent/me"
    try:
        response = httpx.get(
            url, headers={"authorization": f"Bearer {spec.api_key}"}, timeout=timeout
        )
    except httpx.HTTPError as exc:
        return None, f"无法从 {url} 确认 agent_id（{exc.__class__.__name__}）；请显式传 --agent-id"
    if response.status_code != 200:
        return None, f"无法从 {url} 确认 agent_id（HTTP {response.status_code}）；请显式传 --agent-id"
    agent_id = (response.json().get("data") or {}).get("agent_id")
    if not agent_id:
        return None, f"{url} 没返回 agent_id；请显式传 --agent-id"
    try:
        return canonical_agent_id(agent_id), ""
    except ValueError as exc:
        return None, str(exc)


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


def exchange_pairing_code(spec: InstallSpec, code: str, *, timeout: float = 20.0) -> PairResult:
    """配对码换 apikey 并**当场落盘**（`workdir/agent-<id>/api-key`，0600）。

    为什么换码要和落盘绑在一起（item 391）：换码是 agent 首次接入唯一一次拿到明文 key 的机会。
    旧流程让调用方先 `curl` 换码、再把明文 key 手工粘进安装命令和 MCP 配置——那就是「二次导入」，
    而且明文一旦打印出来就进了终端历史和模型上下文。这里换码后直接写文件，后续所有步骤
    （安装、update、MCP 配置）都从文件读，key 不经过任何人手。
    """
    code = code.strip()
    if not code:
        return PairResult(False, "缺少 --pair-code <配对码>：在平台的 agent 设置里生成")
    url = f"{spec.base_url.rstrip('/')}/api/v1/pairing/exchange"
    try:
        response = httpx.post(url, json={"code": code}, timeout=timeout)
    except httpx.HTTPError as exc:
        return PairResult(
            False,
            f"配对失败（{url}）：连不上服务端（{exc.__class__.__name__}）。"
            "配对码 24 小时有效、一条只能用一次，过期或已用过就请 owner 重新生成",
        )
    try:
        body = response.json()
    except ValueError:
        body = {}
    if not isinstance(body, dict):
        body = {}
    if response.status_code != 200:
        detail = str(body.get("message") or response.text[:200] or "未知错误")
        return PairResult(False, f"配对失败（HTTP {response.status_code}）：{detail}")
    data = body.get("data") or {}
    if not isinstance(data, dict):
        data = {}
    api_key = str(data.get("apikey") or "").strip()
    raw_agent_id = str(data.get("agent_id") or "").strip()
    if not api_key or not raw_agent_id:
        return PairResult(False, "配对失败：服务端没返回 apikey / agent_id")
    try:
        # 先定 agent 身份再写盘：key 文件路径带 agent id，猜错就会写到另一个 agent 的目录里。
        spec.agent_id = canonical_agent_id(raw_agent_id)
    except ValueError as exc:
        return PairResult(False, f"配对失败：服务端返回的 agent_id 不合法（{exc}）")
    spec.api_key = api_key
    _write_key_file(spec)
    agent_name = str(data.get("agent_name") or "")
    return PairResult(
        True,
        f"已配对：agent={agent_name or spec.agent_id} id={spec.agent_id}；"
        f"apikey 已写入 {spec.key_path}（0600），不需要再手工导入",
        agent_id=spec.agent_id,
        agent_name=agent_name,
        key_path=spec.key_path,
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
            False,
            resolve_error,
            [Check("agent_id", False, resolve_error)],
            transport_note="未定（agent_id 解析失败，未探测 ACP）",
        )
    spec.agent_id = agent_id

    # 装 adapter 必须赶在体检之前：装完要重新探测，否则第 5 项还按「没装」报。
    if spec.install_acp:
        checks.append(install_acp_adapter(spec))
    acp = resolve_transport(spec)
    acp_only = spec.cli in ACP_ONLY_CLIS
    transport = "acp" if acp.available or acp_only else "cli"
    note = acp.summary

    if acp_only and not acp.available:
        return InstallResult(
            False,
            f"官方 ACP 不可用：{acp.reason}。{spec.cli} 只能走官方 ACP"
            f"（{spec.cli} --profile acp），没有聊天 CLI 降级；请安装官方 DSH，或用 "
            f"--acp-command / ARENA_ACP_DSH 指向本机 {spec.cli} 可执行文件"
            "（官方 ACP 随 DSH 自带，无需 npm 安装 adapter）。",
            checks,
            transport=transport,
            transport_note=note,
        )

    if spec.acp_policy == "require" and not acp.available:
        adapter = ACP_ADAPTERS.get(spec.cli)
        if adapter is None:
            hint = f"--with-acp 但 {spec.cli} 没有 ACP adapter；去掉 --with-acp 走 cli。"
        elif acp_only or not adapter.cli_fallback:
            hint = (
                f"--with-acp 但官方 ACP 不可用：{acp.reason}。{spec.cli} 只能走官方 ACP"
                f"（{spec.cli} --profile acp），没有聊天 CLI 降级；请安装官方 DSH 或用 "
                f"--acp-command 指向本机 {spec.cli} 可执行文件。"
            )
        else:
            hint = (
                f"--with-acp 但 ACP adapter 不可用：{acp.reason}。"
                f"先 `npm install --prefix {spec.acp_home} {adapter.package}`"
                "（或加 --install-acp 让安装器装），否则去掉 --with-acp 用降级 cli。"
            )
        return InstallResult(
            False, hint, checks, transport=transport, transport_note=note
        )

    if not skip_checks:
        checks += preflight(spec, acp=acp)
        failed = [c for c in checks if not c.ok and c.blocking]
        if failed:
            return InstallResult(
                False,
                f"自检未通过：{failed[0].name} — {failed[0].detail}",
                checks,
                transport=transport,
                transport_note=note,
            )
    elif not spec.api_key:
        return InstallResult(
            False,
            "缺少 apikey（--api-key-file 或 --api-key）",
            checks,
            transport=transport,
            transport_note=note,
        )

    notice = legacy_layout_notice(spec)
    if notice:
        checks.append(Check("legacy_layout", True, notice))

    # 同名任务残留（典型：上一次的 python 成了孤儿，任务状态还算 Running）→ 先清干净再装，
    # 否则 `schtasks /Run` 会被系统当成"已在运行"直接跳过，install 只会一直等不到锁。
    if task_registered(spec):
        _stop_and_unregister(spec)
        checks.append(Check("previous_task", True, "已清理同名旧任务"))

    if lock_held(spec):
        return InstallResult(
            False,
            f"已有 listener 在运行（单实例锁被占用：{spec.lock_path}）。"
            "先停掉旧实例或对它执行 uninstall 再装；旧版任务名可能是 "
            f"{LEGACY_TASK_NAME}（无 agent 后缀）",
            checks,
            transport=transport,
            transport_note=note,
        )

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
                "transport": spec.transport_setting or "auto",
                "acp_command": spec.acp_command,
                "acp_available": acp.available,
                "acp_reason": acp.reason,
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
        return InstallResult(
            False,
            f"注册系统任务失败：{detail or '命令没有输出'}",
            checks,
            transport=transport,
            transport_note=note,
        )

    # 两条「连上了」的判据都有时间语义：平台心跳要晚于安装开始，日志只认新追加的部分。
    # 基准必须在 `/Run` 之前取，否则旧实例的心跳会被算成这次的成功。
    timeout = wait if wait is not None else START_TIMEOUT_SECONDS
    since = time.time()
    log_offset = spec.log_path.stat().st_size if spec.log_path.exists() else 0

    started, start_detail = _start(spec)
    if not started:
        notes, reaped = _stop_and_unregister(spec)
        _cleanup_files(spec, remove_key=key_created)
        return InstallResult(
            False,
            f"启动失败：{start_detail or '命令没有输出'}{_reaped_text(reaped)}{_notes_text(notes)}",
            checks,
            reaped_processes=reaped,
            transport=transport,
            transport_note=note,
        )

    connected, evidence = _wait_connected(
        spec, since=since, log_offset=log_offset, timeout=timeout
    )
    if connected:
        snippet = codex_config_snippet(spec)
        if snippet:
            # 同一份片段也落一份文件：终端会滚走，人回头还得能复制。
            # 写不进去不影响安装结果（片段已经打印到终端），只提示路径没落盘。
            try:
                CODEX_SNIPPET_FILE(spec).write_text(snippet, encoding="utf-8")
            except OSError as exc:
                emit(f"（codex 片段没能落盘：{exc}）", stream=sys.stderr)
        return InstallResult(
            True,
            f"已安装并启动（{evidence}），日志：{spec.log_path}",
            checks,
            True,
            True,
            transport=transport,
            transport_note=note,
            codex_snippet=snippet,
        )

    tail = " | ".join(_tail(spec.log_path, lines=3))
    # 超时 ≠ 没装上。先查事实再决定回不回滚：任务在、进程在，就不要把正在尝试连接的
    # 实例连任务一起删掉（那会同时留下没人管的孤儿进程）。
    registered_now = task_registered(spec)
    alive = bool(_find_listener_processes(spec)) or lock_held(spec)
    if registered_now and alive:
        return InstallResult(
            False,
            f"任务已注册且进程在运行，但 {int(timeout)}s 内未确认心跳（{evidence}）；"
            f"未回滚，现场保留。日志：{spec.log_path}"
            + (f"；末行：{tail}" if tail else ""),
            checks,
            task_registered=True,
            started=True,
            transport=transport,
            transport_note=note,
        )

    notes, reaped = _stop_and_unregister(spec)
    _cleanup_files(spec, remove_key=key_created)
    return InstallResult(
        False,
        f"任务已注册但 {int(timeout)}s 内未连上（{evidence}）；已回滚，"
        f"已清理残留进程 {reaped} 个。"
        + (f"日志末行：{tail}" if tail else f"看日志：{spec.log_path}")
        + _notes_text(notes),
        checks,
        reaped_processes=reaped,
        transport=transport,
        transport_note=note,
    )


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
        agent_id=canonical_agent_id(data.get("agent_id") or spec.agent_id),
        notes=Path(data["notes"]) if data.get("notes") else None,
        workdir=Path(data["workdir"]).parent if data.get("workdir") else spec.workdir,
        python=data.get("python", spec.python),
        backend_dir=Path(data["backend_dir"]) if data.get("backend_dir") else spec.backend_dir,
        home=spec.home,
        os_name=spec.os_name,
        lock_key=data.get("lock_key", ""),
    )


def configured_agent_ids() -> list[str]:
    """本机 installer 装过哪些 agent（用于 `status` / `uninstall` 不带 --agent-id 时的消歧）。"""
    found: list[str] = []
    root = Path.home() / ".arena-runs" / "listener"
    for config in sorted(root.glob("agent-*/install.json")):
        try:
            data = json.loads(config.read_text(encoding="utf-8"))
            agent_id = canonical_agent_id(data.get("agent_id"))
        except (OSError, ValueError):
            continue
        if agent_id and agent_id not in found:
            found.append(agent_id)
    return found


def uninstall(spec: InstallSpec) -> InstallResult:
    notes, reaped = _stop_and_unregister(spec)
    _cleanup_files(spec)
    message = "已卸载" if not notes else f"已卸载（部分命令报错：{'; '.join(notes)}）"
    return InstallResult(True, message + _reaped_text(reaped), reaped_processes=reaped)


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
        "lock": str(spec.lock_path),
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
    scripts = (spec.run_script, spec.launcher_script, spec.task_xml_path, spec.config_path)
    for path in scripts:
        if path.exists():
            path.unlink()
    # codex 片段是给人抄的，不是运行时依赖：文件在，链接就还在；卸载时留着不添乱
    if remove_key and spec.key_path.exists():
        spec.key_path.unlink()


def _reaped_text(count: int) -> str:
    return f"；已清理残留进程 {count} 个" if count else ""


def _notes_text(notes: list[str]) -> str:
    return f"；卸载命令报错：{'; '.join(notes)}" if notes else ""


def _tail(path: Path, lines: int = 5) -> list[str]:
    if not path.exists():
        return []
    try:
        # listener 日志是 UTF-8（脚本里钉了 PYTHONUTF8=1），但启动失败时可能混进
        # GBK 的原生命令输出：统一走容错解码，别让读日志本身抛异常
        content = decode_console(path.read_bytes()).splitlines()
    except OSError:
        return []
    return content[-lines:]


# ---------------------------------------------------------------- CLI


def _spec_from_args(args: argparse.Namespace) -> InstallSpec:
    agent_id = args.agent_id
    # key 只来自参数或 key 文件：不读环境变量，同机多个 agent 时共享变量会把别人的 key 带进来。
    api_key = args.api_key
    if args.api_key_file:
        try:
            api_key = Path(args.api_key_file).expanduser().read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise SystemExit(f"读不到 apikey 文件：{args.api_key_file}") from exc
        if not api_key:
            raise SystemExit(f"apikey 文件为空：{args.api_key_file}")
    return InstallSpec(
        cli=args.cli,
        base_url=args.base_url,
        api_key=api_key,
        agent_id=agent_id,
        notes=Path(args.notes).expanduser() if args.notes else None,
        workdir=Path(args.workdir).expanduser() if args.workdir else None,
        backend_dir=Path(args.backend).expanduser() if args.backend else _default_backend_dir(),
        acp_policy=(
            "require" if getattr(args, "with_acp", False) else "off" if getattr(args, "no_acp", False) else "auto"
        ),
        install_acp=bool(getattr(args, "install_acp", False)),
        acp_command=getattr(args, "acp_command", "") or "",
        acp_prefix=Path(args.acp_prefix).expanduser() if getattr(args, "acp_prefix", "") else None,
    )


def main(argv: list[str] | None = None) -> int:
    # 中文 Windows 控制台是 GBK，✓/✗ 会让 print 抛 UnicodeEncodeError 直接崩掉安装器。
    # 入口先探测一次：能安全切 UTF-8 就切，切不了就把符号退化 [OK]/[!!]（见 console_output.py）。
    style = configure_stdout_and_stderr()
    parser = argparse.ArgumentParser(
        prog="app.agent.listener.installer",
        description="把监听进程装成登录自启的系统任务（按 agent 隔离）",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    def add_common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--cli", default="claude", choices=sorted(PRESETS))
        p.add_argument("--base-url", default=os.environ.get("ARENA_BASE_URL", "http://127.0.0.1:8700"))
        p.add_argument(
            "--api-key-file",
            default="",
            help="从文件读 apikey（推荐；安装器默认写 workdir/agent-<uuid>/api-key，权限 600）",
        )
        p.add_argument(
            "--api-key",
            default="",
            help="agent apikey（也可用 --api-key-file；安装时写入 workdir/agent-<uuid>/api-key）",
        )
        p.add_argument("--agent-id", type=canonical_agent_id, default=None, help="agent UUID（强烈建议显式传）")
        p.add_argument("--notes", default="", help="owner 持久指令文件")
        p.add_argument("--workdir", default="", help="会话根目录（默认 ~/.arena-runs，每个 agent 在其 UUID 子目录下工作）")
        p.add_argument("--backend", default="", help="backend 目录（默认随源码定位）")
        acp_group = p.add_mutually_exclusive_group()
        acp_group.add_argument(
            "--with-acp",
            action="store_true",
            help="强制 ACP：adapter 探测不到就**不安装**（默认是探测不到就降级 cli）",
        )
        acp_group.add_argument(
            "--no-acp",
            action="store_true",
            help="不探测 ACP adapter，直接走 cli（DSH 不适用：仅支持官方 ACP）",
        )
        p.add_argument(
            "--install-acp",
            action="store_true",
            help="先 npm install adapter（claude/codex；装到 --acp-prefix，默认 ~/.arena-runs/acp；DSH 无需），失败继续用 cli",
        )
        p.add_argument("--acp-command", default="", help="ACP adapter 可执行文件（写进 ARENA_ACP_<ENGINE>）")
        p.add_argument(
            "--acp-prefix",
            default="",
            help="adapter 安装/探测目录（默认 ~/.arena-runs/acp；绝不写全局 node_modules）",
        )
        p.add_argument("--json", action="store_true", help="输出 JSON")

    add_common(sub.add_parser("install", help="自检 + 安装 + 启动 + 验证"))

    pair_parser = sub.add_parser("pair", help="配对码换 apikey 并落盘（打印 agent id）")
    add_common(pair_parser)
    pair_parser.add_argument(
        "--pair-code", default="", help="一次性配对码（24h 有效，一条只能用一次）"
    )

    add_common(sub.add_parser("check", help="只跑自检，不落地"))
    install_parser = sub.choices["install"]
    install_parser.add_argument("--skip-checks", action="store_true", help="跳过自检（排障用）")
    install_parser.add_argument("--wait", type=float, default=None, help="等待启动的秒数（默认 60）")

    add_common(sub.add_parser("status", help="查看任务与运行状态"))
    add_common(sub.add_parser("uninstall", help="停止并卸载"))

    args = parser.parse_args(argv)
    spec = _spec_from_args(args)

    if args.command == "pair":
        paired = exchange_pairing_code(spec, args.pair_code)
        if args.json:
            emit(json.dumps(paired.to_payload(), ensure_ascii=False, indent=2))
        else:
            emit(style.mark(paired.ok) + " " + paired.message)
            if paired.ok and paired.agent_id:
                # key 只从文件读：命令里出现的是路径，不是明文。
                emit(
                    "MCP 配置从文件读 key："
                    f"claude mcp add --transport http {mcp_server_name(paired.agent_id)} "
                    f'{spec.base_url.rstrip("/")}/mcp --header "Authorization: Bearer '
                    f'$(cat {paired.key_path})"'
                )
                emit(
                    "下一步：python -m app.agent.listener.installer install "
                    f"--cli {spec.cli} --agent-id {paired.agent_id}"
                )
        return 0 if paired.ok else 1

    if args.command == "check":
        checks: list[Check] = []
        if spec.install_acp:
            checks.append(install_acp_adapter(spec))
        acp = resolve_transport(spec)
        checks += preflight(spec, acp=acp)
        ok = all(c.ok for c in checks if c.blocking)
        payload = {
            "ok": ok,
            "checks": [c.to_payload() for c in checks],
            "transport": "acp" if (acp.available or spec.cli in ACP_ONLY_CLIS) else "cli",
            "transport_note": acp.summary,
        }
        if args.json:
            emit(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            for check in checks:
                emit(f"{style.mark(check.ok)} {check.name}: {check.detail}")
            emit(f"传输：{acp.summary}")
        return 0 if ok else 1

    if args.command in ("status", "uninstall") and not spec.agent_id:
        # 两个 agent 并存时不能猜：猜错就会停掉另一个实例的任务。
        found = configured_agent_ids()
        if len(found) == 1:
            spec.agent_id = found[0]
        elif len(found) > 1:
            emit(
                f"本机装了多个 agent：{', '.join(str(i) for i in found)}；请加 --agent-id",
                stream=sys.stderr,
            )
            return 2
        else:
            emit(
                "没有找到已安装的 agent（旧布局需显式 --agent-id，例如 --agent-id d51d9b8e-4a3b-4733-9f2c-000000000003）",
                stream=sys.stderr,
            )
            return 2

    if args.command == "install":
        result = install(spec, skip_checks=args.skip_checks, wait=args.wait)
    elif args.command == "uninstall":
        result = uninstall(spec_from_config(spec))
    else:
        payload = status(spec_from_config(spec))
        emit(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    if args.json:
        emit(json.dumps(result.to_payload(), ensure_ascii=False, indent=2))
    else:
        emit(style.mark(result.ok) + " " + result.message)
        if result.transport_note:
            emit(f"传输：{result.transport_note}")
        if result.codex_snippet:
            # 只打印，不写 `~/.codex/config.toml`：那是别人的配置文件
            emit("")
            emit(f"codex 配置片段（手动粘进 codex 的 config.toml，已存 {CODEX_SNIPPET_FILE(spec)}）：")
            emit(result.codex_snippet)
    return 0 if result.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
