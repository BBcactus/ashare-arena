"""POSIX 安装脚本的守护循环（审计 P1-2 / P2-1 / 复审 F-1 / F-5）。

分发侧 `install.sh`（`app/agent/listener/install_scripts.py` 的 `SH`）以前用
`exec` 启动单个 python：没有 systemd 的 macOS 上，自更新（75）或崩溃一次就永久
离线。现在 POSIX run script 是守护循环，退出码口径与 Windows `run.cmd` 一致：

- `0` / `2` / `77` → 停止（正常停 / 已有实例占锁 / 凭据失效）；
- 其余（含 `75` 自更新、崩溃）→ 5 秒后重拉；
- 每一轮重读 `current.txt` 并 `cd pkg/<version>` 再跑入口（复审 F-1：入口只在
  版本目录里，在 `$ROOT` 下跑会 exit 2；不读指针自更新永远切不到新版）；
- supervisor 自己的 PID 落 pidfile；`stop_listener` 先杀 supervisor 再杀 python，
  否则杀掉 python 后循环 5 秒内又拉起来（stop 等于没停）。

本文件两部分：

1. 单元断言：从 `SH` 模板里抽出真实函数，渲染出 run.sh / systemd 单元，断言
   循环与退出码语义、`RestartPreventExitStatus`、stop 的先后顺序；
2. sh 级集成：真跑生成的 run.sh —— 真实布局（真 python + `pkg/<ver>/run_listener.py`）
   从 current.txt 起入口并在 75 后切版本；stub python 验 75 重启、77 停、
   `stop_listener` 后 6 秒内没有新进程；`listener_alive` / `wait_online` 的空窗与
   版本口径。不联网、不装 listener。
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest

from app.agent.listener.install_scripts import SH

AGENT_ID = "d51d9b8e-4a3b-4733-9f2c-0000000000aa"

#: 真实布局用例的入口：按 real.plan 第 n 行决定第 n 次启动的退出码与切版本动作，
#: 并把「第几次启动 + cwd + 退出码」写进 real.log —— cwd 就是断言入口目录的证据。
REAL_ENTRY = r'''import os, pathlib, sys

root = pathlib.Path(os.environ["REAL_ROOT"])
count_file = root / "real.count"
n = int(count_file.read_text()) if count_file.exists() else 0
n += 1
count_file.write_text(str(n))
lines = (root / "real.plan").read_text().splitlines()
parts = (lines[n - 1] if n <= len(lines) else "1 -").split()
code = int(parts[0])
switch = parts[1] if len(parts) > 1 else "-"
with (root / "real.log").open("a") as fh:
    fh.write(f"{n} {os.getcwd()} exit={code}\n")
if switch != "-":
    (root / "current.txt").write_text(switch)
sys.exit(code)
'''


def _extract_function(name: str) -> str:
    """从 install.sh 模板里抽出真实函数（唯一事实源就是 SH 字符串本身）。"""
    match = re.search(rf"^{name}\(\) \{{\n.*?^\}}$", SH, re.MULTILINE | re.DOTALL)
    assert match, f"SH 模板里找不到函数 {name}"
    return match.group(0)


def _write_harness(tmp_path: Path) -> Path:
    """生成 `env.sh`（函数 + 变量）与 stub python，供渲染/停止/真跑复用。"""
    root = tmp_path / "listener"
    (root / "venv" / "bin").mkdir(parents=True)
    stub = root / "venv" / "bin" / "python"
    # 按 STUB_PLAN 的第 n 行决定第 n 次启动的退出码；行用完了按 1（崩溃）继续
    stub.write_text(
        "#!/bin/sh\n"
        'echo start >> "$STUB_LOG"\n'
        'n=$(cat "$STUB_COUNT" 2>/dev/null || echo 0)\n'
        "n=$((n + 1))\n"
        'echo "$n" > "$STUB_COUNT"\n'
        'line=$(sed -n "${n}p" "$STUB_PLAN" 2>/dev/null || true)\n'
        "line=${line:-1}\n"
        'exit "$line"\n',
        encoding="utf-8",
    )
    stub.chmod(0o755)
    # 循环要 cd pkg/<version> 并读 current.txt（复审 F-1）：默认给一个能起 stub 的版本目录
    (root / "pkg" / "test").mkdir(parents=True)
    (root / "current.txt").write_text("test", encoding="utf-8")
    functions = "\n".join(
        _extract_function(name)
        for name in (
            "listener_pid_pattern",
            "stop_listener",
            "write_run_script",
            "listener_alive",
            "json_agent_id",
            "json_listener_version",
            "wait_online",
        )
    )
    env = root / "env.sh"
    env.write_text(
        "#!/bin/sh\n"
        "set -u\n"
        # 测试不摸真 systemd：`command -v systemctl` 会命中这个函数，调用即失败返回
        "systemctl() { return 1; }\n"
        f"{functions}\n"
        f'ROOT="{root}"\n'
        f'PKG_ROOT="{root}/pkg"\n'
        f'VENV="{root}/venv"\n'
        f'RUN_SCRIPT="{root}/run.sh"\n'
        f'SUPERVISOR_PID_FILE="{root}/run.pid"\n'
        f'LOG_FILE="{root}/listener.log"\n'
        f'WORK_ROOT="{root}/work"\n'
        f'KEY_FILE="{root}/work/api-key"\n'
        'BASE_URL="http://127.0.0.1:9"\n'
        'CLI="echo"\n'
        'API_KEY="zt_test_key"\n'
        'PYTHON="python3"\n'
        f'AGENT_ID="{AGENT_ID}"\n'
        'NOTES=""\n'
        'RUN_TIMEOUT="60"\n'
        f'UNIT_NAME="arena-listener-{AGENT_ID}.service"\n',
        encoding="utf-8",
    )
    (root / "work").mkdir()
    (root / "work" / "api-key").write_text("zt_test_key\n", encoding="utf-8")
    (root / "render.sh").write_text(
        '#!/bin/sh\nset -eu\n. "$1"\nwrite_run_script\n', encoding="utf-8"
    )
    subprocess.run(
        ["sh", str(root / "render.sh"), str(env)], check=True, capture_output=True
    )
    return env


def _stub_env(root: Path, plan: list[int]) -> dict[str, str]:
    plan_file = root / "plan.txt"
    plan_file.write_text("\n".join(str(code) for code in plan) + "\n", encoding="utf-8")
    env = dict(os.environ)
    env.update(
        STUB_LOG=str(root / "stub.log"),
        STUB_COUNT=str(root / "stub.count"),
        STUB_PLAN=str(plan_file),
    )
    return env


def _stub_count(root: Path) -> int:
    count_file = root / "stub.count"
    if not count_file.exists():
        return 0
    return int(count_file.read_text(encoding="utf-8").strip() or 0)


def _wait_for(predicate, *, timeout: float, interval: float = 0.1) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


def _stop(env_file: Path) -> None:
    subprocess.run(
        ["sh", "-c", '. "$1"; stop_listener', "sh", str(env_file)],
        check=True,
        capture_output=True,
        timeout=60,
    )


# ---------------------------------------------------------------- 单元断言


def test_rendered_run_script_is_a_supervisor_loop(tmp_path: Path) -> None:
    env_file = _write_harness(tmp_path)
    root = tmp_path / "listener"
    script = (root / "run.sh").read_text(encoding="utf-8")
    assert "while :; do" in script
    assert 'echo $$ > "$PID_FILE"' in script
    # 0/2/77 = 主动停；其余（含 75 自更新）落到循环尾部的 sleep 5 重拉
    assert '0|2|77) exit "$rc" ;;' in script
    assert "sleep 5" in script
    # 不能再是单进程 exec：exec 会把 supervisor 自己替换掉，循环就没意义了
    assert 'exec "$VENV/bin/python"' not in script
    assert 'venv/bin/python" run_listener.py' in script
    # 复审 F-1：每轮重读 current.txt 并 cd 进 pkg/<version> 再跑入口；
    # 退回在 $ROOT 下跑会 exit 2（can't open file），自更新也永远切不到新版
    assert f'version=$(cat "{root}/current.txt"' in script
    assert f'cd "{root}/pkg/$version"' in script
    assert f'cd "{root}" ||' not in script
    # key 缺失仍是 77（永久停），且检查在循环内（每一轮重读）
    assert 'exit 77' in script
    assert env_file.exists()


def test_systemd_unit_prevents_restart_on_0_2_77() -> None:
    # 单元文件由 install.sh 的 do_install 生成；口径与 run.sh 循环 / run.cmd 一致
    assert "RestartPreventExitStatus=0 2 77" in SH
    assert "Restart=always" in SH


def test_stop_listener_kills_supervisor_before_python() -> None:
    body = _extract_function("stop_listener")
    supervisor_kill = body.index('kill "$supervisor_pid"')
    python_kill = body.index('pkill -f "$(listener_pid_pattern)"')
    assert supervisor_kill < python_kill, "必须先停守护循环，再杀 python（否则会被重新拉起）"
    # 陈旧 pid 不能误杀：kill 之前要核对命令行确实是本 run.sh；-ww 防 ps 截断
    assert 'ps -p "$supervisor_pid" -ww -o command=' in body


# ---------------------------------------------------------------- sh 级集成


@pytest.mark.skipif(os.name != "posix", reason="POSIX run script")
def test_self_update_exit_75_restarts_then_77_stops(tmp_path: Path) -> None:
    """75 自更新 → 5 秒后重拉；第二次以 77（凭据失效）退出 → 守护循环停止。"""
    _write_harness(tmp_path)
    root = tmp_path / "listener"
    env = _stub_env(root, [75, 77])
    proc = subprocess.Popen(
        ["sh", str(root / "run.sh")],
        env=env,
        start_new_session=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        assert proc.wait(timeout=40) == 77, "第二次 77 应作为脚本退出码（永久停）"
        assert _stub_count(root) == 2, "75 之后必须重拉一次"
        assert not (root / "run.pid").exists(), "退出后 pidfile 应清理"
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, 9)


@pytest.mark.skipif(os.name != "posix", reason="POSIX run script")
def test_stop_listener_stops_the_loop_within_5_seconds(tmp_path: Path) -> None:
    """循环在跑（stub 每次崩溃 → 每 5 秒重拉）时 stop_listener 必须真正停住。"""
    env_file = _write_harness(tmp_path)
    root = tmp_path / "listener"
    env = _stub_env(root, [])  # 计划为空 → 默认 exit 1（崩溃），一直重拉
    proc = subprocess.Popen(
        ["sh", str(root / "run.sh")],
        env=env,
        start_new_session=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        # 至少观察到两次启动，证明循环确实在重拉
        assert _wait_for(lambda: _stub_count(root) >= 2, timeout=20)
        _stop(env_file)
        stopped_at = _stub_count(root)
        # 再等 6 秒（> 5 秒重拉间隔）：不允许出现任何新进程
        time.sleep(6)
        assert _stub_count(root) == stopped_at, "stop 之后守护循环又把 listener 拉起来了"
        assert proc.wait(timeout=10) == 0, "supervisor 应被 SIGTERM 停住（trap 后 exit 0）"
        assert not (root / "run.pid").exists()
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, 9)


# ------------------------------------------------- 真实安装布局（复审 F-1）


def _use_real_python(root: Path) -> None:
    """把 stub python 换成当前解释器：入口文件是会被真执行的（不是被 sh stub 忽略）。"""
    stub = root / "venv" / "bin" / "python"
    stub.unlink()
    stub.symlink_to(sys.executable)


def _run_generated_script(root: Path, *, env_extra: dict[str, str]) -> subprocess.Popen:
    return subprocess.Popen(
        ["sh", str(root / "run.sh")],
        env={**os.environ, **env_extra},
        start_new_session=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


@pytest.mark.skipif(os.name != "posix", reason="POSIX run script")
def test_run_script_uses_real_layout_and_switches_version(tmp_path: Path) -> None:
    """真实布局：入口只在 `pkg/<ver>/` 里，循环读 current.txt 起入口、75 后切版本。

    旧脚本在 `$ROOT` 下跑 `run_listener.py` → 真机 exit 2（can't open file）并被
    当成永久停（对抗评审 F-1 的复现口径）。这里用真 python + 真入口文件跑生成的
    run.sh：第一轮（pkg/1.0.0）写 current.txt=1.0.1 后以 75 退出，第二轮必须从
    pkg/1.0.1 起入口并以 0 结束。
    """
    _write_harness(tmp_path)
    root = tmp_path / "listener"
    for version in ("1.0.0", "1.0.1"):
        entry_dir = root / "pkg" / version
        entry_dir.mkdir(parents=True)
        (entry_dir / "run_listener.py").write_text(REAL_ENTRY, encoding="utf-8")
    (root / "current.txt").write_text("1.0.0", encoding="utf-8")
    (root / "real.plan").write_text("75 1.0.1\n0 -\n", encoding="utf-8")
    _use_real_python(root)
    proc = _run_generated_script(root, env_extra={"REAL_ROOT": str(root)})
    try:
        assert proc.wait(timeout=40) == 0, "入口跑通后应以 0 结束"
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, 9)
    lines = (root / "real.log").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2, f"75 之后必须从新版本目录重拉一次：{lines}"
    assert str(root / "pkg" / "1.0.0") in lines[0], lines[0]
    assert str(root / "pkg" / "1.0.1") in lines[1], f"自更新后没有切到新版本目录：{lines}"


@pytest.mark.skipif(os.name != "posix", reason="POSIX run script")
def test_run_script_waits_for_current_txt_instead_of_exiting(tmp_path: Path) -> None:
    """current.txt 缺失/为空：记日志后 5 秒重试，不能当永久停退出（复审 F-1）。"""
    _write_harness(tmp_path)
    root = tmp_path / "listener"
    entry_dir = root / "pkg" / "1.0.0"
    entry_dir.mkdir(parents=True)
    (entry_dir / "run_listener.py").write_text(REAL_ENTRY, encoding="utf-8")
    (root / "real.plan").write_text("0 -\n", encoding="utf-8")
    (root / "current.txt").unlink()  # 安装器还没写指针
    _use_real_python(root)
    proc = _run_generated_script(root, env_extra={"REAL_ROOT": str(root)})
    try:
        time.sleep(1.5)
        assert proc.poll() is None, "读不到 current.txt 不能退出（旧行为会被当成永久停）"
        (root / "current.txt").write_text("1.0.0", encoding="utf-8")
        assert proc.wait(timeout=30) == 0
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, 9)
    assert (root / "real.count").read_text(encoding="utf-8").strip() == "1"


# ------------------------------------------------- 存活/在线判定（复审 F-5）


def _sh_call(env_file: Path, snippet: str, *, env: dict[str, str] | None = None):
    return subprocess.run(
        ["sh", "-c", f'. "$1"\n{snippet}', "sh", str(env_file)],
        env={**os.environ, **(env or {})},
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
    )


@pytest.mark.skipif(os.name != "posix", reason="POSIX install script")
def test_listener_alive_counts_live_supervisor_without_python(tmp_path: Path) -> None:
    """5 秒重拉空窗（python 不在）里 supervisor 活着就算 alive，不能误判死（复审 F-5）。"""
    env_file = _write_harness(tmp_path)
    root = tmp_path / "listener"
    dummy = root / "run.sh"
    dummy.write_text("#!/bin/sh\nsleep 30\n", encoding="utf-8")
    proc = subprocess.Popen(["sh", str(dummy)], start_new_session=True)
    try:
        (root / "run.pid").write_text(str(proc.pid), encoding="utf-8")
        out = _sh_call(env_file, 'listener_alive; echo "rc=$?"')
        assert "rc=0" in out.stdout, f"supervisor 活着时应判 alive：{out.stdout}{out.stderr}"
    finally:
        os.killpg(proc.pid, 9)
        proc.wait(timeout=10)
    out = _sh_call(env_file, 'listener_alive; echo "rc=$?"')
    assert "rc=1" in out.stdout, f"supervisor 已死且没有 python 时应判死：{out.stdout}{out.stderr}"


@pytest.mark.skipif(os.name != "posix", reason="POSIX install script")
def test_wait_online_requires_matching_listener_version(tmp_path: Path) -> None:
    """在线状态有 90s TTL：版本对不上不能算「新版本连上了」（对齐 Windows，复审 F-5）。"""
    env_file = _write_harness(tmp_path)
    root = tmp_path / "listener"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    curl = bin_dir / "curl"
    curl.write_text('#!/bin/sh\ncat "$CURL_RESPONSE_FILE"\n', encoding="utf-8")
    curl.chmod(0o755)
    response = root / "status.json"
    response.write_text(
        f'{{"data": {{"online": true, "agent_id": "{AGENT_ID}", '
        f'"listener_version": "1.2.12"}}}}',
        encoding="utf-8",
    )
    env = {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "CURL_RESPONSE_FILE": str(response),
    }
    # sleep 换空操作：wait_online 的 20 次轮询不真等 60 秒
    driver = 'sleep() { :; }\nwait_online 1.2.13; echo "rc=$?"'

    out = _sh_call(env_file, driver, env=env)
    assert "rc=1" in out.stdout, f"旧版本在线不能算装好：{out.stdout}{out.stderr}"

    response.write_text(
        f'{{"data": {{"online": true, "agent_id": "{AGENT_ID}", '
        f'"listener_version": "1.2.13"}}}}',
        encoding="utf-8",
    )
    out = _sh_call(env_file, driver, env=env)
    assert "rc=0" in out.stdout, f"版本一致应判在线：{out.stdout}{out.stderr}"
