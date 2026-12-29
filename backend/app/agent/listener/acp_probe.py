"""ACP adapter 探测（接入侧体检用）：装了没、是什么、能不能起来。

平台不打包 claude / codex 的 adapter，由接入方自己 `npm i -g`；DSH 是例外：官方 ACP
入口（`dsh --profile acp`）随官方 DSH 安装自带，不需要也不能用 npm 装 adapter，且 DSH
没有聊天 CLI 降级路径——探测不到/起不来就明确报错。

探测顺序与传输层同一份契约（`app/agent/listener/acp/detect.py`）：
`acp_command` → 专属环境变量（`ARENA_ACP_CLAUDE` / `ARENA_ACP_CODEX`）→ PATH
→ `~/.arena-runs/acp/`（含 `node_modules/.bin/`）。传输层模块已合并时直接转调
`detect_adapter`（它只查「文件在不在」）；本模块再往前一步，真跑一次 `--version`
/ `--help`，把「装但起不来」单独区分出来。传输层模块还没合并时（本分支单独可用）
退回本地同序探测。

只读：不装包、不改配置、不写文件。
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from app.agent.listener.win_console import run_win

#: 体检三态 + 该客户端根本没有 adapter
STATUS_AVAILABLE = "available"
STATUS_MISSING = "missing"
STATUS_BROKEN = "broken"
STATUS_UNSUPPORTED = "unsupported"
#: `--no-acp`：不探测，强制走 cli
STATUS_DISABLED = "disabled"
#: 探测本身炸了（不是 adapter 的问题），同样降级 cli
STATUS_ERROR = "error"

#: Windows 上 npm 装出来的是 `.cmd` 垫片，其它平台只有裸名
_RUNNABLE_SUFFIXES: tuple[str, ...] = (".cmd", ".bat", ".exe") if os.name == "nt" else ()
#: Windows 上 npm 会同时生成 POSIX shim（无扩展名，跑不了）和 `.cmd`（能跑），先试能跑的
_SUFFIXES: tuple[str, ...] = (*_RUNNABLE_SUFFIXES, "") if _RUNNABLE_SUFFIXES else ("",)


@dataclass(frozen=True, slots=True)
class AcpAdapter:
    """一种 CLI 对应的 adapter：可执行文件名、npm 包、专属环境变量。"""

    engine: str
    executable: str
    package: str
    env_var: str
    #: 探测失败时能不能降级聊天 CLI；DSH 为 False（只能走官方 ACP）
    cli_fallback: bool = True


#: 版本号沿用接入文档里给出的那一个；adapter 升级由接入方决定，
#: 平台只给「验证过的那一版」，不锁死。
ADAPTERS: dict[str, AcpAdapter] = {
    "claude": AcpAdapter(
        engine="claude",
        executable="claude-agent-acp",
        package="@agentclientprotocol/claude-agent-acp@0.110.1",
        env_var="ARENA_ACP_CLAUDE",
    ),
    "codex": AcpAdapter(
        engine="codex",
        executable="codex-acp",
        package="@agentclientprotocol/codex-acp@2.11.0",
        env_var="ARENA_ACP_CODEX",
    ),
    "dsh": AcpAdapter(
        engine="dsh",
        executable="dsh",
        # 官方 ACP 随 DSH 安装自带（如 @deepseek-ai/dsh-acp@0.3.0-rc.4），不能 npm 装
        package="",
        env_var="ARENA_ACP_DSH",
        cli_fallback=False,
    ),
}

#: 本机约定安装目录（`npm i -g` 不想动全局时用 `npm i --prefix` 装到这里）
DEFAULT_PREFIX = Path.home() / ".arena-runs" / "acp"

#: `--version` 是真跑 node，给足冷启动时间；探测只在体检/安装时做，不在每轮唤醒里跑
VERSION_TIMEOUT_SECONDS = 10.0

_SEMVER_RE = re.compile(r"\b(\d+\.\d+\.\d+)\b")


@dataclass(frozen=True, slots=True)
class AdapterProbe:
    """一次探测的结果：`status` 是「可用 / 未安装 / 装但起不来 / 该客户端没 adapter」。"""

    status: str
    path: str = ""
    source: str = ""
    version: str = ""
    reason: str = ""
    #: 探测失败时是否可降级聊天 CLI；DSH 为 False，摘要不会写「降级 cli」
    cli_fallback: bool = True

    @property
    def available(self) -> bool:
        return self.status == STATUS_AVAILABLE

    @property
    def installed(self) -> bool:
        """文件在不在——「装但起不来」也算装过，用来提示「修它」而不是「装它」。"""
        return self.status in (STATUS_AVAILABLE, STATUS_BROKEN)

    @property
    def summary(self) -> str:
        """一行话（给安装器收尾用），不出现环境变量全文与凭据。"""
        if self.status == STATUS_AVAILABLE:
            where = f"，{self.path}" if self.path else ""
            version = f" {self.version}" if self.version else ""
            return f"走 ACP（{self.source or 'adapter'}{version}{where}）"
        if not self.cli_fallback:
            if self.status == STATUS_MISSING:
                return f"不可用（未找到官方 ACP 可执行文件：{self.reason}）"
            if self.status == STATUS_BROKEN:
                return f"不可用（官方 ACP 装但起不来：{self.reason}）"
            if self.status == STATUS_DISABLED:
                return f"不可用（{self.reason}）"
            if self.status == STATUS_ERROR:
                return f"不可用（ACP 探测失败：{self.reason}）"
            return f"走 cli（{self.reason}）"
        if self.status == STATUS_MISSING:
            return f"降级 cli（未安装 ACP adapter：{self.reason}）"
        if self.status == STATUS_BROKEN:
            return f"降级 cli（ACP adapter 装但起不来：{self.reason}）"
        if self.status == STATUS_DISABLED:
            return "走 cli（--no-acp：未探测 ACP adapter）"
        if self.status == STATUS_ERROR:
            return f"降级 cli（ACP 探测失败：{self.reason}）"
        return f"走 cli（{self.reason}）"


def probe_adapter(
    engine: str,
    *,
    configured: str = "",
    prefix: Path | None = None,
    env: Mapping[str, str] | None = None,
    which: Callable[[str], str | None] = shutil.which,
    run: Callable[..., subprocess.CompletedProcess] = run_win,
    timeout: float = VERSION_TIMEOUT_SECONDS,
) -> AdapterProbe:
    """探测 `engine` 的 ACP adapter。

    找不到文件 → `missing`；找得到但 `--version` / `--help` 都起不来 → `broken`。
    任何异常都折成探测结果（`broken` + 原因），不向安装流程抛。
    """
    adapter = ADAPTERS.get(engine)
    if adapter is None:
        return AdapterProbe(
            STATUS_UNSUPPORTED,
            reason=f"{engine} 没有 ACP adapter（支持：{', '.join(sorted(ADAPTERS))}）",
        )
    source = os.environ if env is None else env
    found = _detect(adapter, configured=configured, env=source, prefix=prefix, which=which)
    path = _prefer_runnable(str(found.get("path") or ""))
    if not found.get("available") or not path:
        return AdapterProbe(
            STATUS_MISSING,
            reason=str(found.get("reason") or _missing_reason(adapter)),
            cli_fallback=adapter.cli_fallback,
        )
    return _verify(
        path,
        str(found.get("source") or ""),
        run=run,
        timeout=timeout,
        cli_fallback=adapter.cli_fallback,
    )


def _detect(
    adapter: AcpAdapter,
    *,
    configured: str,
    env: Mapping[str, str],
    prefix: Path | None,
    which: Callable[[str], str | None],
) -> dict[str, object]:
    """优先转调传输层的 `detect_adapter`；它还没合并时用本地同序探测。"""
    upstream = _upstream_detect()
    if upstream is not None:
        # 注入的 `which` / `prefix` 必须传给传输层，否则体检探测的东西和真正起进程时用的
        # 不是同一条路径（装了 adapter 的机器上单测也钉不住）。传输层签名对不上就逐级退化，
        # 不能因为多传一个关键字把体检搞挂。
        raw: object = None
        for extra in ({"which": which, "home": prefix}, {"which": which}, {}):
            try:
                raw = upstream(
                    adapter.engine, configured=configured, env=env, probe_version=False, **extra
                )
            except TypeError:  # 老签名的 detect_adapter：去掉注入再试
                raw = None
                continue
            except Exception:  # noqa: BLE001 - 探测失败不能拖垮安装，退本地实现
                raw = None
            break
        normalized = _normalize(raw, adapter)
        if normalized is not None:
            if prefix is None or Path(prefix).expanduser() == DEFAULT_PREFIX:
                return normalized
            # 自定义 prefix 传输层还不认识（它只看约定目录），本地再找一遍
            local = _local_detect(adapter, configured, env, prefix, which)
            return normalized if normalized.get("available") else local
    return _local_detect(adapter, configured, env, prefix, which)


def _upstream_detect() -> Callable[..., object] | None:
    try:
        from app.agent.listener.acp.detect import detect_adapter
    except ImportError:
        return None
    return detect_adapter


def _normalize(raw: object, adapter: AcpAdapter) -> dict[str, object] | None:
    if raw is None:
        return None
    if isinstance(raw, Mapping):
        data = raw
    elif _dataclass_fields(raw):
        data = {key: getattr(raw, key) for key in _dataclass_fields(raw)}
    else:
        return None
    if "available" not in data:
        return None
    source = str(data.get("source") or data.get("kind") or "")
    path = str(data.get("path") or "")
    return {
        "available": bool(data.get("available")),
        "path": path,
        "source": _source_label(source, path),
        "reason": str(data.get("reason") or _missing_reason(adapter)),
    }


def _source_label(source: str, path: str) -> str:
    """传输层的来源是最小 token（config/env/PATH/home），体检要展示成人话。

    约定目录那条要带目录本身：接入方常见困惑是「明明装了却在别的 prefix」。
    """
    if source == "home":
        return f"约定目录 {Path(path).parent if path else DEFAULT_PREFIX}"
    return source


def _dataclass_fields(raw: object) -> tuple[str, ...]:
    """上游可能返回 dataclass 而不是 dict（契约只约定字段名）；不是就返回空。"""
    fields = getattr(raw, "__dataclass_fields__", None)
    return tuple(fields) if fields else ()


def _local_detect(
    adapter: AcpAdapter,
    configured: str,
    env: Mapping[str, str],
    prefix: Path | None,
    which: Callable[[str], str | None],
) -> dict[str, object]:
    """本地探测：顺序与 `acp/detect.py` 逐条对齐，显式指路径但不存在时不往下找。"""
    for label, origin, value in (
        ("acp_command", "config", configured.strip()),
        (f"环境变量 {adapter.env_var}", "env", str(env.get(adapter.env_var, "")).strip()),
    ):
        if not value:
            continue
        resolved = _resolve_executable(value, which)
        if resolved:
            return {"available": True, "path": resolved, "source": origin, "reason": ""}
        if not adapter.cli_fallback:
            reason = (
                f"{label} 指向的 {adapter.engine} 可执行文件不存在或不可执行：{value}"
                f"（{adapter.engine} 仅支持官方 ACP `{adapter.engine} --profile acp`，"
                f"没有聊天 CLI 降级）；请修正该路径，或用 {adapter.env_var} 指向已安装的 "
                f"{adapter.engine}"
            )
        else:
            reason = f"{label} 指向的 ACP adapter 不存在或不可执行：{value}"
        return {
            "available": False,
            "path": "",
            "source": origin,
            "reason": reason,
        }

    found = which(adapter.executable)
    if found:
        return {"available": True, "path": found, "source": "PATH", "reason": ""}
    for candidate in _prefix_candidates(adapter, prefix or DEFAULT_PREFIX):
        if candidate.is_file():
            return {
                "available": True,
                "path": str(candidate),
                "source": f"约定目录 {candidate.parent}",
                "reason": "",
            }
    return {
        "available": False,
        "path": "",
        "source": "",
        "reason": _missing_reason(adapter),
    }


def _missing_reason(adapter: AcpAdapter) -> str:
    if not adapter.cli_fallback:
        return (
            f"未找到 {adapter.executable} 可执行文件（{adapter.executable} 不在 PATH，"
            f"{DEFAULT_PREFIX} 下也没有）；{adapter.engine} 仅支持官方 ACP"
            f"（{adapter.executable} --profile acp），没有聊天 CLI 降级，官方 ACP 随 "
            f"{adapter.engine} 安装提供、不能用 npm 安装 adapter——请安装官方 DSH，"
            f"或用 {adapter.env_var} 指向 {adapter.executable} 可执行文件"
        )
    return (
        f"未安装（{adapter.executable} 不在 PATH，{DEFAULT_PREFIX} 下也没有；"
        f"装：npm i -g {adapter.package}）"
    )


def _prefer_runnable(path: str) -> str:
    """Windows 上 `node_modules/.bin/` 里同名文件有两个：无扩展名的 POSIX shim 与 `.cmd`。

    前者用 `subprocess` 直接起会报 `WinError 193 不是有效的 Win32 应用程序`，
    所以拿到无扩展名路径时，优先换成旁边的 `.cmd` / `.bat` / `.exe`。
    （上游 `acp/detect.py` 也按无扩展名优先找，这里统一兜一次，不管路径是是谁找到的。）
    """
    if not path or not _RUNNABLE_SUFFIXES:
        return path
    if Path(path).suffix.lower() in _RUNNABLE_SUFFIXES:
        return path
    for suffix in _RUNNABLE_SUFFIXES:
        sibling = Path(f"{path}{suffix}")
        if sibling.is_file():
            return str(sibling)
    return path


def _resolve_executable(value: str, which: Callable[[str], str | None]) -> str:
    """显式值先当路径；看起来是路径（含分隔符 / 绝对路径）却不存在就**不再**去 PATH 找。

    留个名字（如 `codex-acp`）才当 PATH 别名解析——配置里写错的绝对路径要报错，
    而不是悄悄用上一个同名的别的东西。
    """
    path = Path(value).expanduser()
    if path.is_file():
        return str(path)
    if path.is_absolute() or os.sep in value or (os.altsep and os.altsep in value):
        return ""
    return which(value) or ""


def _prefix_candidates(adapter: AcpAdapter, prefix: Path) -> list[Path]:
    home = Path(prefix).expanduser()
    out: list[Path] = []
    for suffix in _SUFFIXES:
        name = f"{adapter.executable}{suffix}"
        out.append(home / "node_modules" / ".bin" / name)
        out.append(home / name)
        out.append(home / "bin" / name)
    return out


def _verify(
    path: str,
    source: str,
    *,
    run: Callable[..., subprocess.CompletedProcess],
    timeout: float,
    cli_fallback: bool = True,
) -> AdapterProbe:
    """文件在 ≠ 能起来：真跑一次 `--version`（兜底 `--help`）。"""
    completed, error = _run(run, [path, "--version"], timeout)
    if error:
        return AdapterProbe(
            STATUS_BROKEN, path, source, reason=error, cli_fallback=cli_fallback
        )
    assert completed is not None
    if completed.returncode == 0:
        return AdapterProbe(
            STATUS_AVAILABLE,
            path,
            source,
            version=_semver(_output(completed)),
            cli_fallback=cli_fallback,
        )
    detail = f"--version 退出码 {completed.returncode}：{_tail(_output(completed))}"
    help_done, help_error = _run(run, [path, "--help"], timeout)
    if help_error:
        return AdapterProbe(
            STATUS_BROKEN, path, source, reason=help_error, cli_fallback=cli_fallback
        )
    assert help_done is not None
    if help_done.returncode == 0:
        # 有些不带 --version 的 adapter 仍然能正常握手
        return AdapterProbe(
            STATUS_AVAILABLE, path, source, reason="", cli_fallback=cli_fallback
        )
    return AdapterProbe(
        STATUS_BROKEN, path, source, reason=detail, cli_fallback=cli_fallback
    )


def _run(
    run: Callable[..., subprocess.CompletedProcess],
    args: list[str],
    timeout: float,
) -> tuple[subprocess.CompletedProcess | None, str]:
    try:
        return run(args, timeout=timeout), ""
    except subprocess.TimeoutExpired:
        return None, f"超过 {int(timeout)}s 没有响应"
    except (OSError, subprocess.SubprocessError) as exc:
        return None, f"启动失败：{exc}"


def _output(completed: subprocess.CompletedProcess) -> str:
    out = completed.stdout or ""
    err = completed.stderr or ""
    if isinstance(out, bytes):
        out = out.decode("utf-8", "replace")
    if isinstance(err, bytes):
        err = err.decode("utf-8", "replace")
    return f"{out}\n{err}".strip()


def _semver(text: str) -> str:
    match = _SEMVER_RE.search(text)
    return match.group(1) if match else ""


def _tail(text: str, limit: int = 120) -> str:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return "没有输出"
    return lines[-1][:limit]
