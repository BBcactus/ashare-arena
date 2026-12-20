"""把 listener 打成一个可直接运行的 zip（用户不必拉仓库）。

包里保持 `app/agent/listener/` 的原目录结构——listener 内部用的是
`from app.agent.listener.xxx import ...` 绝对导入，改成扁平结构会直接 ImportError
（早期版本就这么错过一次）。

**源码收集按 import 闭包走**，不是手写白名单：0.7.0 的包只带了
`app/shared/kernel/agent_naming.py`，`prompt.py` 里的
`from app.shared.kernel.capabilities import ...` 在用户机器上直接 ModuleNotFoundError，
进程起来发完心跳就崩。手写名单每加一条 import 就得记得同步，迟早再漏一次；
这里从 listener 入口静态解析 `app.*` 导入并递归收文件，新增 import 自动进包。
`app/shared/kernel/**` 另外整目录带上：内核是所有领域共用的语义层，listener 以后
import 其中任何一个都不该再让打包逻辑跟着改；这些模块没被 import 时是惰性的，
带进包不影响启动。
"""

from __future__ import annotations

import ast
import hashlib
import io
import pathlib
import zipfile
from collections import deque

from app.agent.listener import MIN_PYTHON, __version__
from app.agent.listener.install_scripts import PS1, SH

#: 固定条目时间戳：同样输入必须产出同样字节，否则 manifest 的 sha256 跨秒就对不上。
_FIXED_TIME = (2026, 1, 1, 0, 0, 0)

BOOTSTRAP = '''"""一行启动：python run_listener.py --base-url ... --api-key ... --cli codex"""
import importlib.metadata
import pathlib
import re
import subprocess
import sys

# 计划任务里没有控制台，Windows 会把 stdout 落到 ANSI 代码页，日志就成了乱码。
# 显式钉成 UTF-8，运维照着日志排障时能直接读中文。
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


def _missing_requirements(requirements: pathlib.Path) -> list[str]:
    if not requirements.is_file():
        return []
    missing: list[str] = []
    for raw in requirements.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        match = re.match(r"([A-Za-z0-9][A-Za-z0-9._-]*)", line)
        if not match:
            continue
        name = match.group(1)
        try:
            importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError:
            missing.append(name)
    return missing


# 运行包只带源码，依赖由目标机器的 venv 提供；老节点自动升级时，旧 run.cmd/run.sh
# 只 cd 进新版本目录并用原 venv 拉起入口，不会重新跑安装器。所以入口必须按
# requirements.txt 自检并在缺包时补装（2.2.9 的 PyYAML 就是这样导致升级后全体
# ImportError 崩溃循环的）。依赖齐全时只查 metadata，不碰网络、不拉慢启动。
_REQUIREMENTS = pathlib.Path(__file__).resolve().parent / "requirements.txt"
_MISSING = _missing_requirements(_REQUIREMENTS)
if _MISSING:
    print(f"运行包依赖缺失，正在安装：{', '.join(_MISSING)}", flush=True)
    _rc = subprocess.call(
        [
            sys.executable,
            "-m",
            "pip",
            "install",
            "--quiet",
            "--disable-pip-version-check",
            "-r",
            str(_REQUIREMENTS),
        ]
    )
    _MISSING = _missing_requirements(_REQUIREMENTS)
    if _rc != 0 or _MISSING:
        print(
            f"运行包依赖安装失败（pip 退出码 {_rc}，缺失：{', '.join(_MISSING)}）",
            file=sys.stderr,
            flush=True,
        )
        sys.exit(1)

from app.agent.listener.__main__ import main

if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
'''

README = """# Arena Listener v{version}

用户机器上不需要本仓库，这个包就是全部。

1. `pip install -r requirements.txt`
2. 用配对码换 apikey 并落盘（`install.ps1 -Action pair -PairCode <配对码>` /
   `install.sh --action pair --pair-code <配对码>`），key 写进
   `~/.arena-runs/agent-<id>/api-key`（权限 600），再跑
   `python run_listener.py --base-url {base} --api-key-file ~/.arena-runs/agent-<id>/api-key --cli codex`
3. 常驻交给系统（Windows 计划任务 / systemd），**别用 python -m app.agent.listener.installer**
   —— 那是给开发者在本仓库里用的。

同一台机器接多个 agent 时，每个 agent 一份 workdir、一份 key 文件、一个 `--agent-id`。
key 只从 `--api-key-file` 或 `--api-key` 来，**不接受环境变量**；本包要求 listener ≥ 1.2.0
（运行包就是当前版本，直接用 `install.ps1` / `install.sh` 装或 `-Action update` 升级即可）。

权限：owner 指令 = full（可下单，仍受 mandate/熔断约束）；平台事件 = held（与 full 同权挂单：
凡是能挂单的时段都能限量下单，含开盘/收盘竞价；只在盘前/收盘后/非交易日不能下，且撤单同样受
交易所撤单锁约束）。
"""

# tzdata 不是可选依赖：`app/shared/kernel/time.py` 在 import 时就 `ZoneInfo("Asia/Shanghai")`，
# Windows 没有系统 IANA 时区库，缺这个包会立刻 ZoneInfoNotFoundError（0.7.0 修好 import 闭包
# 后暴露的第二个装完即崩点）。Linux/macOS 装了也只是无害地提供同一份数据。
# 依赖清单必须覆盖运行包源码里的全部第三方顶层 import（由 test_listener_distribution 的
# 静态门禁守住）：漏一个就是「开发机 venv 里碰巧有，用户机器装完即崩」。PyYAML 是 DSH ACP
# 读取 cordis.patch.yml 用的（#552 引入，2.2.9 漏进本清单导致在线 Listener 升级后全崩）；
# zstandard 是 DSH 本地会话日志（多帧 zstd JSONL）解析真实 token 用量用的（item 570）。
REQUIREMENTS = "httpx>=0.27\ntzdata>=2024.1\npyyaml>=6.0\nzstandard>=0.25\n"

#: 不打进包里：本仓库专用的安装器（分发侧由 install.ps1 / install.sh 负责）
EXCLUDED = {"bundle.py", "install_scripts.py", "installer.py"}

#: 后端根目录（`app` 的上一级）。模块名与文件路径按它解析。
APP_DIR = pathlib.Path(__file__).resolve().parents[2]

#: 整目录带上的共享内核：listener 与平台共用这套语义，不按当前 import 裁剪。
ALWAYS_INCLUDE_DIRS = ("shared/kernel",)

#: 运行包要带的非代码数据文件（相对 `app/`）：模块在 import 期按 `__file__` 相对路径直接读，
#: 漏了就是进程启动即崩。`trading_days` 在 import 期读 `holidays.json`，
#: 而打包只收 `*.py`，用户自更新到引入它之后的版本会立即 FileNotFoundError（2026-12-05 实测）。
DATA_FILES = ("marketdata/infrastructure/holidays.json",)


def _imported_modules(source: pathlib.Path) -> list[str]:
    """静态解析一个 .py 里的顶层 `app.*` 导入（含 `from pkg import name` 的 name）。"""
    tree = ast.parse(source.read_text(encoding="utf-8"), filename=str(source))
    names: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and not node.level and node.module:
            names.append(node.module)
            # `from app.shared.kernel import capabilities`：真正的模块是第三段
            names.extend(f"{node.module}.{alias.name}" for alias in node.names)
    return [name for name in names if name.split(".", 1)[0] == "app"]


def _module_sources(module: str) -> list[pathlib.Path]:
    """把 `app.a.b` 解析成磁盘文件；沿途每个包的 `__init__.py` 也带上。"""
    parts = module.split(".")
    if parts[0] != "app":
        return []
    # APP_DIR 本身就是 `app/`，去掉模块名里的 `app` 前缀再拼，否则会找成 app/app/...
    parts = parts[1:]
    if not parts:
        return []
    base = APP_DIR.joinpath(*parts)
    module_file = base.with_suffix(".py")
    if module_file.is_file():
        found = [module_file]
    elif (base / "__init__.py").is_file():
        found = [base / "__init__.py"]
    else:
        return []
    # 缺了中间层的 __init__.py，`app.shared.kernel.xxx` 在用户机器上会成为 namespace
    # 包的一部分——能 import，但包边界不对，容易和别的 shadow 目录混在一起。
    for depth in range(1, len(parts)):
        init = APP_DIR.joinpath(*parts[:depth], "__init__.py")
        if init.is_file() and init not in found:
            found.append(init)
    return found


def _runtime_sources() -> list[pathlib.Path]:
    """运行包要带的全部源码：listener 自身 + 它 import 闭包里的 `app.*` + 共享内核整目录。"""
    package = pathlib.Path(__file__).parent
    seeds = [
        path
        for path in sorted(package.rglob("*.py"))
        if path.relative_to(package).as_posix() not in EXCLUDED
    ]

    ordered: list[pathlib.Path] = []
    seen: set[pathlib.Path] = set()
    queue: deque[pathlib.Path] = deque(seeds)
    while queue:
        source = queue.popleft()
        if source in seen:
            continue
        seen.add(source)
        ordered.append(source)
        for module in _imported_modules(source):
            queue.extend(path for path in _module_sources(module) if path not in seen)

    # 共享内核整目录作为额外载荷：不跟着它继续展开 import（那些模块没被 listener 用到时
    # 是惰性的，展开只会把 app.core.config 之类无关文件也拖进包）。
    for rel in ALWAYS_INCLUDE_DIRS:
        for source in sorted((APP_DIR / rel).rglob("*.py")):
            if source not in seen:
                seen.add(source)
                ordered.append(source)
    return ordered


def _write_entry(zf: zipfile.ZipFile, name: str, data: bytes | str) -> None:
    """固定时间戳 + 固定权限写 zip 条目，保证同一输入字节级可复现。"""
    info = zipfile.ZipInfo(name, date_time=_FIXED_TIME)
    info.compress_type = zipfile.ZIP_DEFLATED
    info.external_attr = 0o644 << 16
    zf.writestr(info, data.encode("utf-8") if isinstance(data, str) else data)


def build_zip(base_url: str) -> bytes:
    backend_dir = APP_DIR.parent
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        # 包内保留 app.agent.listener 的层次，绝对导入才不会断
        _write_entry(zf, "app/__init__.py", "")
        for source in _runtime_sources():
            rel = source.relative_to(backend_dir).as_posix()
            _write_entry(zf, rel, source.read_text(encoding="utf-8"))
        # 分发侧模块给个空壳：运行包里万一有 `import ...` 也不会断，但不带安装器实现
        _write_entry(zf, "app/agent/listener/bundle.py", "# 分发侧模块，运行包内不需要\n")
        _write_entry(
            zf, "app/agent/listener/install_scripts.py", "# 分发侧模块，运行包内不需要\n"
        )
        # 数据文件按 `__file__` 相对路径读，必须放在包内同一位置（见 DATA_FILES）
        for rel in DATA_FILES:
            path = APP_DIR / rel
            if not path.is_file():
                raise FileNotFoundError(f"运行包缺少数据文件：{path}")
            _write_entry(zf, f"app/{rel}", path.read_bytes())
        _write_entry(zf, "run_listener.py", BOOTSTRAP)
        _write_entry(zf, "requirements.txt", REQUIREMENTS)
        _write_entry(zf, "README.md", README.format(base=base_url, version=__version__))
        _write_entry(zf, "VERSION", __version__)
    return buf.getvalue()


def build_package(base_url: str) -> tuple[bytes, dict[str, object]]:
    """一次构建产出（zip 字节, 清单）：清单的 `sha256`/`size` 与字节同一来源。"""
    blob = build_zip(base_url)
    return blob, {
        "version": __version__,
        "sha256": hashlib.sha256(blob).hexdigest(),
        "size": len(blob),
    }


def render_install_ps1(base_url: str) -> str:
    return PS1.replace("__BASE_URL__", base_url)


def render_install_sh(base_url: str) -> str:
    return SH.replace("__BASE_URL__", base_url)


def min_python_text() -> str:
    return ".".join(str(part) for part in MIN_PYTHON)
