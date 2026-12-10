"""分发面：版本、运行包、一键脚本。

用户机器上没有本仓库，所以「装什么、装哪版」必须由服务端给。这几个用例守的就是这个契约：
包结构不能让绝对导入断掉，脚本里必须内联正确的 base_url。
"""

from __future__ import annotations

import ast
import io
import os
import re
import shutil
import subprocess
import sys
import zipfile
from collections import deque
from pathlib import Path

import pytest

from app.agent.listener import CAPABILITIES, __version__
from app.agent.listener.bundle import build_zip, render_install_ps1, render_install_sh
from tests.listener_uuid_fixtures import AGENT_3


def _names(blob: bytes) -> set[str]:
    return set(zipfile.ZipFile(io.BytesIO(blob)).namelist())


def test_zip_keeps_package_layout_for_absolute_imports() -> None:
    names = _names(build_zip("http://arena.local"))
    # listener 源码用的是 `from app.agent.listener.xxx import ...`，扁平结构会 ImportError
    assert "app/agent/listener/daemon.py" in names
    assert "app/agent/listener/__main__.py" in names
    assert "app/agent/__init__.py" in names
    assert "run_listener.py" in names
    # 命名规则在 shared/kernel：listener 包与安装脚本共用同一份，不能各写各的
    assert "app/shared/kernel/agent_naming.py" in names
    # 子包也要打进去（ACP 拆成了 acp/detect.py + acp/transport.py），漏了运行包直接 ImportError
    assert "app/agent/listener/acp/__init__.py" in names
    assert "app/agent/listener/acp/detect.py" in names
    assert "app/agent/listener/acp/transport.py" in names


def _zip_module_index(archive: zipfile.ZipFile) -> dict[str, str]:
    """包内 `.py` 条目 → 模块名（`app/a/b.py` → `app.a.b`，包的 `__init__.py` 归到包名）。"""
    index: dict[str, str] = {}
    for name in archive.namelist():
        if not name.endswith(".py") or not name.startswith("app/"):
            continue
        module = name[:-3].replace("/", ".").removesuffix(".__init__")
        index[module] = name
    return index


def _missing_app_imports(archive: zipfile.ZipFile) -> list[str]:
    """从 listener 入口走一遍 import 闭包，返回包内缺失的 `app.*` 模块。

    0.7.0 的教训：手写白名单只带了 `app/shared/kernel/agent_naming.py`，
    `prompt.py` 的 `from app.shared.kernel.capabilities import ...` 在用户机器上直接
    ModuleNotFoundError。这个检查按真实 import 关系验证包自洽，不是断言某几个文件名。
    """
    index = _zip_module_index(archive)
    seen: set[str] = set()
    missing: set[str] = set()
    queue: deque[str] = deque(
        [
            "app.agent.listener.__main__",
            "app.agent.listener.prompt",
            "app.shared.kernel.capabilities",
        ]
    )
    while queue:
        module = queue.popleft()
        if module in seen or module not in index:
            continue
        seen.add(module)
        tree = ast.parse(archive.read(index[module]).decode("utf-8"), filename=index[module])
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if not alias.name.startswith("app."):
                        continue
                    if alias.name in index:
                        queue.append(alias.name)
                    else:
                        missing.add(alias.name)
            elif isinstance(node, ast.ImportFrom) and not node.level and node.module:
                if not node.module.startswith("app"):
                    continue
                if node.module in index:
                    queue.append(node.module)
                else:
                    missing.add(node.module)
                # `from app.shared.kernel import capabilities`：name 也可能是子模块
                for alias in node.names:
                    full = f"{node.module}.{alias.name}"
                    if full in index:
                        queue.append(full)
    return sorted(missing)


def test_zip_ships_import_time_data_files() -> None:
    # trading_days 在 import 期按 `__file__` 读 holidays.json；打包只收 *.py 时
    # 1.2.6 的包解压后 `import daemon` 直接 FileNotFoundError，进程启动即崩。
    names = _names(build_zip("http://arena.local"))
    assert "app/marketdata/infrastructure/holidays.json" in names


def test_zip_contains_full_import_closure() -> None:
    archive = zipfile.ZipFile(io.BytesIO(build_zip("http://arena.local")))
    assert _missing_app_imports(archive) == []


def test_zip_ships_whole_shared_kernel() -> None:
    names = _names(build_zip("http://arena.local"))
    # listener 与平台共用内核语义；以后 import 任何一个 kernel 模块都不该再漏
    kernel = sorted(n for n in names if n.startswith("app/shared/kernel/") and n.endswith(".py"))
    assert "app/shared/kernel/capabilities.py" in names
    assert "app/shared/kernel/time.py" in names
    assert len(kernel) >= 16


def test_extracted_package_imports_without_repo_sources(tmp_path: Path) -> None:
    """解压到空目录后只靠包内源码就能 import——这是 0.7.0 崩溃的真实场景。"""
    zipfile.ZipFile(io.BytesIO(build_zip("http://arena.local"))).extractall(tmp_path)
    code = (
        "import sys; sys.path.insert(0, '.'); "
        "import app.agent.listener.__main__, app.agent.listener.prompt, "
        "app.shared.kernel.capabilities, app.agent.listener.daemon"
    )
    env = {key: value for key, value in os.environ.items() if key not in ("PYTHONPATH", "PYTHONHOME")}
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_extracted_bootstrap_runs_help(tmp_path: Path) -> None:
    zipfile.ZipFile(io.BytesIO(build_zip("http://arena.local"))).extractall(tmp_path)
    env = {key: value for key, value in os.environ.items() if key not in ("PYTHONPATH", "PYTHONHOME")}
    result = subprocess.run(
        [sys.executable, "run_listener.py", "--help"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_zip_is_self_contained() -> None:
    archive = zipfile.ZipFile(io.BytesIO(build_zip("http://arena.local")))
    names = set(archive.namelist())
    assert "requirements.txt" in names
    assert archive.read("VERSION").decode() == __version__
    assert "httpx" in archive.read("requirements.txt").decode()
    assert "mcp" not in archive.read("requirements.txt").decode().lower()
    # 开发用的安装器不该混进运行包
    assert "app/agent/listener/installer.py" not in names


def test_zip_bootstrap_points_at_packaged_entrypoint() -> None:
    archive = zipfile.ZipFile(io.BytesIO(build_zip("http://arena.local")))
    bootstrap = archive.read("run_listener.py").decode()
    assert "from app.agent.listener.__main__ import main" in bootstrap


def test_install_ps1_inlines_base_url_and_actions() -> None:
    script = render_install_ps1("https://arena.example.com")
    assert "https://arena.example.com/api/v1/listener/install.ps1" in script
    # 运行时拼地址：默认值已内联，包与状态的路径由 $BaseUrl 拼接
    assert 'Param' not in script
    assert "$BaseUrl/api/v1/listener/package" in script
    for action in ("install", "update", "status", "uninstall"):
        assert action in script
    # 自启与探活是这套脚本的核心承诺（用 ScheduledTasks 模块，避免 schtasks.exe 的引号坑）
    assert "Register-ScheduledTask" in script
    assert "/api/v1/listener/status" in script
    # 启动前 import 自检：能启动但 import 失败的包（0.7.0）必须在安装阶段就拦住
    assert "Assert-PackageImports" in script


def test_install_ps1_run_loop_exit_guards_are_syntactically_valid() -> None:
    """三行 `if "%RC%"==... goto :done` 必须整行精确，少一个反引号就是事故。

    run.cmd 的 `:loop` 是 listener 更新/崩溃后唯一的自愈机制；模板里引号靠 PowerShell 的
    `` `" `` 转义，多写或少写一个反引号，生成的 run.cmd 就变成 `if "%RC%=="2"`（引号错位），
    cmd 解析直接语法错误退出 255 —— 退出码 2（需要更新）/ 77（凭据问题）永远走不到
    `goto :done`，看门狗失效，只能人工重装。只数 `goto :done` 出现次数测不出这类手误
    （2026-11-30 实测事故），所以这里按整行比对。
    """
    script = render_install_ps1("https://arena.example.com")
    actual = {line.strip() for line in script.splitlines() if "goto :done" in line}
    expected = {f'"if `"%RC%`"==`"{code}`" goto :done",' for code in ("0", "2", "77")}
    assert actual == expected


def test_install_sh_inlines_base_url_and_systemd() -> None:
    script = render_install_sh("https://arena.example.com")
    assert 'BASE_URL="https://arena.example.com"' in script
    assert '$BASE_URL/api/v1/listener/package' in script
    # 单元名按 agent 分：两个 agent 不能共用 arena-listener.service
    assert 'UNIT_NAME="arena-listener-$AGENT_ID.service"' in script
    assert 'systemctl --user enable --now "$UNIT_NAME"' in script
    assert "wait_online" in script
    # 启动前 import 自检 + 心跳后进程存活确认
    assert "assert_package_imports" in script
    assert "supervisor_alive" in script
    assert "listener_python_alive" in script
    # key 落盘到 agent workdir，不再是共享环境变量
    assert 'KEY_FILE="$WORK_DIR/api-key"' in script
    assert "--api-key-file" in script
    assert "chmod 600" in script


def _sh_function(script: str, name: str) -> str:
    start = script.index(f"{name}() {{")
    return script[start:].split("\n}", 1)[0] + "\n}"


def _powershell_exe() -> str | None:
    for exe in ("powershell", "pwsh"):
        found = shutil.which(exe)
        if found:
            return found
    return None


def test_ps_listener_proc_match_requires_path_boundary(tmp_path: Path) -> None:
    """agent 3 与 agent 30 共存时，谁也不能认领对方的进程（前缀关系误判）。

    0.7.x 的 `-like "*$Root*"` 会让 `...agent-d51d9b8e-4a3b-4733-9f2c-000000000003` 匹配 `...agent-d51d9b8e-4a3b-4733-9f2c-00000000001e`：安装器可能把
    另一个 agent 的进程当成自己的，误报「已连上」，卸载时又误杀。这里真跑一遍
    发布脚本里的匹配函数，不是断言字符串长得对。
    """
    ps = _powershell_exe()
    if ps is None:
        pytest.skip("本机没有 PowerShell")
    script = render_install_ps1("https://arena.example.com")
    start = script.index("function Test-CommandLineHasPath")
    func = script[start:].split("\n}", 1)[0] + "\n}"

    root = r"C:\Users\u\.arena\listener\agent-d51d9b8e-4a3b-4733-9f2c-000000000003"
    work = r"C:\Users\u\.arena-runs\agent-d51d9b8e-4a3b-4733-9f2c-000000000003"
    other_root = r"C:\Users\u\.arena\listener\agent-d51d9b8e-4a3b-4733-9f2c-00000000001e"
    other_work = r"C:\Users\u\.arena-runs\agent-d51d9b8e-4a3b-4733-9f2c-00000000001e"
    cases = [
        ("own run.cmd", f'cmd.exe /c "{root}\\run.cmd"', root, "True"),
        ("other run.cmd", f'cmd.exe /c "{other_root}\\run.cmd"', root, "False"),
        ("own listener", f'python.exe run_listener.py --workdir "{work}"', work, "True"),
        ("other listener", f'python.exe run_listener.py --workdir "{other_work}"', work, "False"),
        # 反向：agent 30 的检查也不能认领 agent 3 的进程
        ("reverse listener", f'python.exe run_listener.py --workdir "{work}"', other_work, "False"),
        ("reverse run.cmd", f'cmd.exe /c "{root}\\run.cmd"', other_root, "False"),
    ]
    lines = [func, ""]
    for name, cmdline, path, want in cases:
        lines.append(
            f"$got = Test-CommandLineHasPath '{cmdline}' '{path}'; "
            f"if ($got -ne ${want}) {{ Write-Output 'FAIL: {name}'; exit 1 }}"
        )
    lines.append("Write-Output 'ok'; exit 0")
    runner = tmp_path / "match.ps1"
    runner.write_text("\n".join(lines), encoding="utf-8")
    result = subprocess.run(
        [ps, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(runner)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "ok" in result.stdout


def test_sh_listener_pattern_requires_agent_id_boundary() -> None:
    # 同一套边界规则在 sh 侧：pkill/pgrep 的 ERE 里 agent-d51d9b8e-4a3b-4733-9f2c-000000000003 不能匹配 agent-d51d9b8e-4a3b-4733-9f2c-00000000001e
    sh = shutil.which("sh")
    if sh is None:
        pytest.skip("本机没有 sh")
    script = render_install_sh("https://arena.example.com")
    func = _sh_function(script, "listener_pid_pattern")
    for work, other in (
        ("d51d9b8e-4a3b-4733-9f2c-000000000003", "d51d9b8e-4a3b-4733-9f2c-00000000001e"),
        ("d51d9b8e-4a3b-4733-9f2c-00000000001e", "d51d9b8e-4a3b-4733-9f2c-000000000003"),
    ):
        code = f"AGENT_ID='{work}'\n{func}\nlistener_pid_pattern\n"
        result = subprocess.run(
            [sh, "-c", code],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        assert result.returncode == 0, result.stderr
        pattern = result.stdout
        assert re.search(pattern, f'python run_listener.py --agent-id "{work}"')
        assert re.search(pattern, f"python run_listener.py --agent-id {work}")
        assert re.search(pattern, f"python run_listener.py --agent-id {work} --other 1")
        assert not re.search(pattern, f'python run_listener.py --agent-id "{other}"')


def test_install_sh_errors_with_expected_key_path(tmp_path: Path) -> None:
    # 真跑一遍：缺 key 文件时安装必须在动系统之前停下，并报出期望路径
    sh = shutil.which("sh")
    if sh is None:
        pytest.skip("本机没有 sh")
    script = render_install_sh("http://127.0.0.1:1")
    result = subprocess.run(
        [sh, "-s", "--", "--action", "install", "--agent-id", AGENT_3],
        input=script,
        text=True,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        env={"PATH": os.environ.get("PATH", ""), "HOME": str(tmp_path)},
    )
    assert result.returncode == 2
    # sh 里 $HOME 可能是 MSYS 映射后的路径，按相对后缀断言更稳
    assert ".arena-runs/agent-d51d9b8e-4a3b-4733-9f2c-000000000003/api-key" in result.stderr
    assert "找不到 apikey" in result.stderr


def test_pair_action_persists_key_before_anything_else() -> None:
    """配对必须排在解析 agent id 之前，并且换码即落盘（item 391）。

    首次接入时本机还没有 key，agent id 正是换码响应带回来的；顺序反了就成了
    「必须先有 key 才能换 key」——用户只能去控制台手工复制一遍再导入。
    """
    ps1 = render_install_ps1("https://arena.example.com")
    assert '"pair", "install", "update", "status", "uninstall"' in ps1
    assert "[string]$PairCode" in ps1
    pair_dispatch = ps1.index('if ($Action -eq "pair")')
    assert pair_dispatch < ps1.index("$AgentId     = Resolve-AgentId")
    pair_body = ps1[ps1.index("function Invoke-Pair") : pair_dispatch]
    assert "/api/v1/pairing/exchange" in pair_body
    # 响应里的 key 直接进 key 文件，不再要求把明文传进安装命令
    assert "$script:ApiKey  = $data.apikey" in pair_body
    assert '$script:KeyFile = Join-Path $WorkDir "api-key"' in pair_body
    assert "Write-KeyFile" in pair_body

    sh = render_install_sh("https://arena.example.com")
    assert '--pair-code) PAIR_CODE="$2"; shift 2 ;;' in sh
    pair_dispatch = sh.index('if [ "$ACTION" = "pair" ]')
    assert pair_dispatch < sh.index('AGENT_ID="$(resolve_agent_id)"')
    pair_body = sh[sh.index("do_pair() {") : pair_dispatch]
    assert "/api/v1/pairing/exchange" in pair_body
    assert 'KEY_FILE="$WORK_DIR/api-key"' in pair_body
    assert "write_key_file" in pair_body


def test_install_sh_pair_fails_before_writing_an_empty_key(tmp_path: Path) -> None:
    """配对连不上服务端就必须在落盘前退出：不能留一个空 key 文件让 listener 反复重启。"""
    sh = shutil.which("sh")
    if sh is None:
        pytest.skip("本机没有 sh")
    script = render_install_sh("http://127.0.0.1:1")
    result = subprocess.run(
        [sh, "-s", "--", "--action", "pair", "--pair-code", "pair_abc"],
        input=script,
        text=True,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        env={"PATH": os.environ.get("PATH", ""), "HOME": str(tmp_path)},
    )
    assert result.returncode == 2
    assert "配对失败" in result.stderr
    # 没换到 key 就不该建出 agent 目录
    assert not list(Path(tmp_path).glob(".arena-runs/agent-*/api-key"))


def test_install_ps1_isolates_agent_paths_and_names() -> None:
    script = render_install_ps1("https://arena.example.com")
    assert "ArenaAgentListener-$AgentId" in script
    assert "--api-key-file" in script
    # key 由脚本写进 agent workdir，不再 setx 一个全机共享的 ARENA_API_KEY
    assert "setx" not in script.lower()
    # env 回退已删：脚本里不再出现任何 apikey 环境变量（ARENA_AGENT_ID 是 agent id，不算 key）
    assert "ARENA_API_KEY" not in script
    assert "GetEnvironmentVariable" not in script


def test_generated_install_scripts_never_read_api_key_from_env() -> None:
    # 防回退：Windows / Linux 两段生成文本都不许再把 apikey 从环境变量读回来，
    # 且必须仍然用 --api-key-file 把落盘的 key 交给 listener。
    for script in (
        render_install_ps1("https://arena.example.com"),
        render_install_sh("https://arena.example.com"),
    ):
        assert "ARENA_API_KEY" not in script
        assert "--api-key-file" in script


def test_install_scripts_accept_api_key_file_first() -> None:
    """key 进命令行会留在进程列表 / WMI / shell 历史里，所以文件入口必须存在且优先。"""
    ps1 = render_install_ps1("https://arena.example.com")
    assert "[string]$ApiKeyFile" in ps1
    assert "function Read-ApiKeyFile" in ps1
    # 解析顺序写死：文件优先于明文，两者都没有才回落到落盘的 key 文件
    assert "if ($ApiKeyFile) { return (Read-ApiKeyFile $ApiKeyFile) }" in ps1
    assert ps1.index("if ($ApiKeyFile) { return (Read-ApiKeyFile $ApiKeyFile) }") < ps1.index(
        "if ($ApiKey) { return $ApiKey }"
    )

    sh = render_install_sh("https://arena.example.com")
    assert '--api-key-file) API_KEY_FILE="$2"; shift 2 ;;' in sh
    # 文件读不出来就直接停，不静默退回 --api-key
    assert "找不到 --api-key-file 指定的文件" in sh


def test_install_ps1_resolves_api_key_file_before_inline_key(tmp_path: Path) -> None:
    # 真跑发布脚本里的 Read-ApiKeyFile + Resolve-ApiKey：文件优先于 -ApiKey。
    ps = _powershell_exe()
    if ps is None:
        pytest.skip("本机没有 PowerShell")
    key_file = tmp_path / "api-key.txt"
    key_file.write_text("zt_from_file\r\n", encoding="ascii")
    script = render_install_ps1("https://arena.example.com")

    def _function(name: str) -> str:
        start = script.index(f"function {name}")
        return script[start:].split("\n}", 1)[0] + "\n}"

    wrapper = tmp_path / "resolve.ps1"
    wrapper.write_text(
        "$ApiKeyFile = '" + str(key_file).replace("'", "''") + "'\n"
        "$ApiKey = 'zt_inline'\n"
        "$KeyFile = '" + str(tmp_path / "missing").replace("'", "''") + "'\n"
        + _function("Read-ApiKeyFile")
        + "\n\n"
        + _function("Resolve-ApiKey")
        + "\n\nResolve-ApiKey\n",
        encoding="utf-8-sig",
    )
    result = subprocess.run(
        [ps, "-NoProfile", "-NonInteractive", "-File", str(wrapper)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == "zt_from_file"


def test_install_sh_api_key_file_wins_over_inline_key(tmp_path: Path) -> None:
    # 真跑：同时给 --api-key-file（不存在）与 --api-key 时必须报文件错误退出 2，
    # 证明文件优先、且不会悄悄用明文 key 继续装。
    sh = shutil.which("sh")
    if sh is None:
        pytest.skip("本机没有 sh")
    script = render_install_sh("http://127.0.0.1:1")
    missing = tmp_path / "nope.txt"
    result = subprocess.run(
        [
            sh,
            "-s",
            "--",
            "--api-key-file",
            str(missing),
            "--api-key",
            "zt_inline",
            "--action",
            "install",
            "--agent-id",
            AGENT_3,
        ],
        input=script,
        text=True,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        env={"PATH": os.environ.get("PATH", ""), "HOME": str(tmp_path)},
    )
    assert result.returncode == 2
    assert "找不到 --api-key-file 指定的文件" in result.stderr


def test_generated_install_ps1_parses(tmp_path: Path) -> None:
    # 发布出去的脚本语法错 = 用户第一条命令就红；PowerShell Parser 是唯一真判据。
    ps = _powershell_exe()
    if ps is None:
        pytest.skip("本机没有 PowerShell")
    script = tmp_path / "install.ps1"
    # 服务端按 BOM 下发（PowerShell 5.1 没有 BOM 会用 GBK 解码中文注释，直接语法报错）
    script.write_text(render_install_ps1("https://arena.example.com"), encoding="utf-8-sig")
    quoted = str(script).replace("'", "''")
    command = (
        f"$errs = $null; "
        f"[System.Management.Automation.Language.Parser]::ParseFile('{quoted}', [ref]$null, [ref]$errs) | Out-Null; "
        f"if ($errs) {{ $errs | ForEach-Object {{ $_.Message }}; exit 1 }}; 'PARSE_OK'"
    )
    result = subprocess.run(
        [ps, "-NoProfile", "-NonInteractive", "-Command", command],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "PARSE_OK" in result.stdout


def test_capabilities_cover_listener_features() -> None:
    # 能力清单是前端「你缺什么」的唯一依据，写死在这里防止悄悄少一项
    assert set(CAPABILITIES) >= {"turn_stream", "blocks", "cancel", "room_chat", "attachments"}


def _release_version_hits(text: str) -> int:
    """数一段文本里出现了几次「发布版本号」，按 token 匹配而不是裸子串。

    裸子串 `1.2.3` 会命中合法示例 IP `1.2.3.4`（`core/config.py` 与 `shared/net/edge.py`
    的注释里各有一处），旧写法因此把注释误报成第二处版本源。版本号两侧不允许再是
    数字或点（前面 `(?<![\\d.])`），后面也不允许接 `.数字`，于是 `1.2.3.4` 与 `1.2.30`
    都不算，而 `__version__ = "1.2.3"` 这种真正的字面量仍会被抓到。
    """
    token = re.compile(rf"(?<![\d.]){re.escape(__version__)}(?!\d|\.\d)")
    return len(token.findall(text))


def test_release_version_has_single_source() -> None:
    """发布版本只能出现在 `listener/__init__.py`：接口、心跳、安装脚本都从它读。

    踩过的坑：能力更新了但版本没 bump，`/listener/version` 与心跳都显示「已最新」，
    自动更新通道静默失效，owner 只能手工换包。版本号一旦散落成第二处常量，
    两处比对就会各说各话。能力下限（如「要求 listener ≥ 1.2.0」）不是发布版本，
    不受这条约束。
    """
    package_init = (
        Path(__file__).resolve().parents[1] / "app" / "agent" / "listener" / "__init__.py"
    )
    app_root = package_init.parents[2]  # backend/app
    offenders = sorted(
        path.relative_to(app_root).as_posix()
        for path in app_root.rglob("*.py")
        if path != package_init and _release_version_hits(path.read_text(encoding="utf-8"))
    )
    assert offenders == []


def test_release_version_scan_ignores_dotted_quad_examples() -> None:
    # 回归：示例 IP 1.2.3.4 曾让「版本只出现一次」在全量里误红，注释不是第二处版本源
    assert _release_version_hits(f'__version__ = "{__version__}"') == 1
    assert _release_version_hits('"1.2.3.4"') == 0
    assert _release_version_hits(f'"{__version__}.4"') == 0
    assert _release_version_hits(f'"{__version__}0"') == 0


def test_run_script_rereads_version_inside_the_loop() -> None:
    # 自更新只改 current.txt；如果 cd 写在循环外，同一个 cmd 进程会一直跑安装时那一版
    # （实测踩过：更新写成功、进程始终是旧版本）。顺序断言比字符串存在更贴近这个约束。
    script = render_install_ps1("https://arena.example.com")
    loop_at = script.index(":loop")
    read_at = script.index("set /p ARENA_VER=<")
    assert loop_at < read_at
    # 每次拉起都留一行版本、agent 与目录，排障时能看出跑的是哪个包、哪个 agent
    assert "listener version %ARENA_VER% agent $AgentId dir %CD%" in script
    # 版本目录暂缺时重试而不是退出，避免 pkg 还没解压完就放弃
    assert "goto loop)" in script
    # 守护循环只对 0/2/77 收手，75（自更新）要走重试（模板里引号是反引号转义的，按片段断言）
    # 三处：0 正常停、2 已有实例、77 凭据吊销；75（自更新）不在此列，落到 timeout 重试
    assert script.count("goto :done") == 3


def test_run_cmd_retries_when_current_txt_missing_or_empty() -> None:
    """正确性评审 P3-2：current.txt 缺失时 `set /p` 会把 ARENA_VER 留空，`cd` 到 pkg
    根目录反而成功，入口不在那儿 → exit 2 被当永久停。必须与 POSIX 循环同构：
    记日志、5 秒重试，而不是掉进「永久停」分支。"""
    script = render_install_ps1("https://arena.example.com")
    loop_at = script.index(":loop")
    guard_at = script.index('if not exist `"$Root\\current.txt`" (')
    read_at = script.index("set /p ARENA_VER=<")
    assert loop_at < guard_at < read_at, "缺失检查必须在循环内、set /p 之前"
    assert "if not defined ARENA_VER (" in script, "空文件（变量未定义）也要重试"
    # 先清空变量：否则上一轮残留的版本号会骗过空文件检查，跑向已删掉的目录
    assert 'set `"ARENA_VER=`"' in script
    assert script.count("goto loop") >= 3, "缺失 / 为空 / 目录不存在三条路径都要回到循环"
