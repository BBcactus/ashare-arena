"""POSIX 安装脚本的守护循环与安装成功判定（审计 P1-2 / P2-1 / 复审 F-1 / F-5 / F-B）。

分发侧 `install.sh`（`app/agent/listener/install_scripts.py` 的 `SH`）以前用
`exec` 启动单个 python：没有 systemd 的 macOS 上，自更新（75）或崩溃一次就永久
离线。现在 POSIX run script 是守护循环，退出码口径与 Windows `run.cmd` 一致：

- `0` / `2` / `77` → 停止（正常停 / 已有实例占锁 / 凭据失效）；
- 其余（含 `75` 自更新、崩溃）→ 5 秒后重拉；
- 每一轮重读 `current.txt` 并 `cd pkg/<version>` 再跑入口（复审 F-1：入口只在
  版本目录里，在 `$ROOT` 下跑会 exit 2；不读指针自更新永远切不到新版）；
- supervisor 自己的 PID 落 pidfile；`stop_listener` 先杀 supervisor 再杀 python，
  否则杀掉 python 后循环 5 秒内又拉起来（stop 等于没停）。

复审 F-B（同版本重装假成功）的三条不变量：

1. `wait_online` 要求 `last_seen_at` 严格晚于安装开始前记下的服务端水位——旧实例
   的 online 有 90 秒 TTL，光看 online+版本无法区分新旧实例；
2. `stop_listener` 在 TERM 后有界等待旧 python 真正退出（默认 30 秒），超时 KILL；
3. 安装成功要求 `supervisor_alive`：pidfile 存在、pid 存活、命令行是本 run.sh。

增量评审 F-C（水位读取时机与失败语义）：

- 水位在 `stop_listener` **之后**读（旧实例已确认退出，之后的心跳只可能来自新实例；
  读在 stop 之前时，软收尾期间的在途心跳会越过水位、掩盖新实例的崩溃循环）；
- 读水位失败（网络 / HTTP / JSON / 格式错误）必须重试，仍失败时首装与重装都中止安装
  （fail closed），不能退化为「任意心跳通过」或空水位；
- 只有一次成功的权威服务端响应明确表示从未有心跳（`data.last_seen_at` 为 null / 缺字段 /
  空串）才允许建立空基线；空基线仍要求存在一条合法心跳；已有旧心跳时必须把旧水位记为基线。

本文件两部分：

1. 单元断言：从 `SH` 模板里抽出真实函数，渲染出 run.sh / systemd 单元，断言
   循环与退出码语义、`RestartPreventExitStatus`、stop 的先后顺序；
2. sh 级集成：真跑生成的 run.sh —— 真实布局（真 python + `pkg/<ver>/run_listener.py`）
   从 current.txt 起入口并在 75 后切版本；stub python 验 75 重启、77 停、
   `stop_listener` 后 6 秒内没有新进程；同版本重装等旧 python 软收尾 8 秒后成功、
   stale online + 崩溃循环必须判失败、TERM 被忽略时超时 KILL。不联网、不装 listener。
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
            "listener_python_alive",
            "stop_listener",
            "write_run_script",
            "supervisor_alive",
            "json_agent_id",
            "json_listener_version",
            "json_last_seen_at",
            "json_heartbeat_after",
            "status_last_seen",
            "read_baseline_last_seen",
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
    # 复审 F-B：TERM 后必须等旧 python 真正退出（软收尾可能数秒），不能只 sleep 1
    assert "listener_python_alive" in body
    assert "STOP_WAIT_SECONDS" in body
    assert 'pkill -9 -f "$(listener_pid_pattern)"' in body, "超时必须 KILL 兜底"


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


# ------------------------------------------------- 存活/在线判定（复审 F-5 / F-B）


def _sh_call(env_file: Path, snippet: str, *, env: dict[str, str] | None = None):
    return subprocess.run(
        ["sh", "-c", f'. "$1"\n{snippet}', "sh", str(env_file)],
        env={**os.environ, **(env or {})},
        check=False,
        capture_output=True,
        text=True,
        timeout=120,
    )


def _curl_stub(tmp_path: Path) -> tuple[Path, Path]:
    """把 curl 换成本地文件读取：status 响应的「服务端」由测试直接改写。"""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    curl = bin_dir / "curl"
    curl.write_text('#!/bin/sh\ncat "$CURL_RESPONSE_FILE"\n', encoding="utf-8")
    curl.chmod(0o755)
    status = tmp_path / "status.json"
    return bin_dir, status


def _status_json(version: str, last_seen: str | None, *, online: bool = True) -> str:
    seen = "null" if last_seen is None else f'"{last_seen}"'
    return (
        f'{{"data": {{"online": {"true" if online else "false"}, '
        f'"agent_id": "{AGENT_ID}", "listener_version": "{version}", '
        f'"last_seen_at": {seen}}}}}'
    )


T0 = "2026-12-10T00:00:00+08:00"
T1 = "2026-12-10T00:01:00+08:00"


@pytest.mark.skipif(os.name != "posix", reason="POSIX install script")
def test_supervisor_alive_requires_pidfile_pointing_at_run_script(tmp_path: Path) -> None:
    """安装成功判定必须落在「supervisor 真活着」（复审 F-B），不是「有 python 在跑」。"""
    env_file = _write_harness(tmp_path)
    root = tmp_path / "listener"
    dummy = root / "run.sh"
    dummy.write_text("#!/bin/sh\nsleep 60\n", encoding="utf-8")
    proc = subprocess.Popen(["sh", str(dummy)], start_new_session=True)
    try:
        (root / "run.pid").write_text(str(proc.pid), encoding="utf-8")
        out = _sh_call(env_file, 'supervisor_alive; echo "rc=$?"')
        assert "rc=0" in out.stdout, f"supervisor 活着应判成功：{out.stdout}{out.stderr}"
    finally:
        os.killpg(proc.pid, 9)
        proc.wait(timeout=10)

    # pidfile 指向一个恰好存活、但不是本 run.sh 的进程（陈旧 pid 复用）：不能认
    unrelated = subprocess.Popen(["sh", "-c", "sleep 60"], start_new_session=True)
    try:
        (root / "run.pid").write_text(str(unrelated.pid), encoding="utf-8")
        out = _sh_call(env_file, 'supervisor_alive; echo "rc=$?"')
        assert "rc=1" in out.stdout, f"无关进程不能当成 supervisor：{out.stdout}{out.stderr}"
    finally:
        os.killpg(unrelated.pid, 9)
        unrelated.wait(timeout=10)

    (root / "run.pid").unlink()
    out = _sh_call(env_file, 'supervisor_alive; echo "rc=$?"')
    assert "rc=1" in out.stdout, f"没有 pidfile 应判失败：{out.stdout}{out.stderr}"


@pytest.mark.skipif(os.name != "posix", reason="POSIX install script")
def test_wait_online_requires_matching_listener_version(tmp_path: Path) -> None:
    """在线状态有 90s TTL：版本对不上不能算「新版本连上了」（对齐 Windows，复审 F-5）。"""
    env_file = _write_harness(tmp_path)
    bin_dir, status = _curl_stub(tmp_path)
    env = {"PATH": f"{bin_dir}:{os.environ['PATH']}", "CURL_RESPONSE_FILE": str(status)}
    # sleep 换空操作：wait_online 的 20 次轮询不真等 60 秒
    driver = 'sleep() { :; }\nwait_online 1.2.13; echo "rc=$?"'

    status.write_text(_status_json("1.2.12", T0), encoding="utf-8")
    out = _sh_call(env_file, driver, env=env)
    assert "rc=1" in out.stdout, f"旧版本在线不能算装好：{out.stdout}{out.stderr}"

    status.write_text(_status_json("1.2.13", T0), encoding="utf-8")
    out = _sh_call(env_file, driver, env=env)
    assert "rc=0" in out.stdout, f"版本一致应判在线：{out.stdout}{out.stderr}"


@pytest.mark.skipif(os.name != "posix", reason="POSIX install script")
def test_wait_online_requires_heartbeat_newer_than_install_baseline(tmp_path: Path) -> None:
    """同版本重装：旧实例的 online+版本都「对」，只有 last_seen_at 前进才算新实例（F-B）。"""
    env_file = _write_harness(tmp_path)
    bin_dir, status = _curl_stub(tmp_path)
    env = {"PATH": f"{bin_dir}:{os.environ['PATH']}", "CURL_RESPONSE_FILE": str(status)}
    driver = f'sleep() {{ :; }}\nwait_online 1.0.0 "{T0}"; echo "rc=$?"'

    # 旧实例的心跳（等于安装前水位）：online=true、版本相同，也不能算成功
    status.write_text(_status_json("1.0.0", T0), encoding="utf-8")
    out = _sh_call(env_file, driver, env=env)
    assert "rc=1" in out.stdout, (
        f"心跳没有前进（旧实例的 TTL 在线）不能算装好：{out.stdout}{out.stderr}"
    )

    # 心跳停在安装前（时钟回拨/更旧）：同样不算
    status.write_text(_status_json("1.0.0", "2026-12-09T23:59:00+08:00"), encoding="utf-8")
    out = _sh_call(env_file, driver, env=env)
    assert "rc=1" in out.stdout, f"心跳早于水位不能算成功：{out.stdout}{out.stderr}"

    # 新心跳严格晚于水位：成功
    status.write_text(_status_json("1.0.0", T1), encoding="utf-8")
    out = _sh_call(env_file, driver, env=env)
    assert "rc=0" in out.stdout, f"心跳前进应判在线：{out.stdout}{out.stderr}"


@pytest.mark.skipif(os.name != "posix", reason="POSIX install script")
def test_wait_online_first_install_has_no_baseline(tmp_path: Path) -> None:
    """首次安装没有水位：要求「存在一条心跳」，从没心跳过（null）仍判失败（F-B）。"""
    env_file = _write_harness(tmp_path)
    bin_dir, status = _curl_stub(tmp_path)
    env = {"PATH": f"{bin_dir}:{os.environ['PATH']}", "CURL_RESPONSE_FILE": str(status)}
    driver = 'sleep() { :; }\nwait_online 1.0.0 ""; echo "rc=$?"'

    status.write_text(_status_json("1.0.0", None), encoding="utf-8")
    out = _sh_call(env_file, driver, env=env)
    assert "rc=1" in out.stdout, f"从没心跳过不能算在线：{out.stdout}{out.stderr}"

    status.write_text(_status_json("1.0.0", T1), encoding="utf-8")
    out = _sh_call(env_file, driver, env=env)
    assert "rc=0" in out.stdout, f"首条心跳应判在线：{out.stdout}{out.stderr}"


@pytest.mark.skipif(os.name != "posix", reason="POSIX install script")
def test_wait_online_cross_version_upgrade_still_succeeds(tmp_path: Path) -> None:
    """跨版本升级不能因水位检查回归（F-5）：新版本 + 新心跳 → 成功。"""
    env_file = _write_harness(tmp_path)
    bin_dir, status = _curl_stub(tmp_path)
    env = {"PATH": f"{bin_dir}:{os.environ['PATH']}", "CURL_RESPONSE_FILE": str(status)}
    driver = f'sleep() {{ :; }}\nwait_online 2.0.0 "{T0}"; echo "rc=$?"'

    # 旧实例仍在 TTL 内（1.0.0 + 旧心跳）：版本不符，不能算
    status.write_text(_status_json("1.0.0", T0), encoding="utf-8")
    out = _sh_call(env_file, driver, env=env)
    assert "rc=1" in out.stdout, f"旧版本在线不能算升级成功：{out.stdout}{out.stderr}"

    status.write_text(_status_json("2.0.0", T1), encoding="utf-8")
    out = _sh_call(env_file, driver, env=env)
    assert "rc=0" in out.stdout, f"新版本 + 新心跳应判成功：{out.stdout}{out.stderr}"


# ------------------------------------------- 同版本重装 / 崩溃循环（复审 F-B 集成）


#: 软收尾 stub python：第 1 次启动 = 旧实例（TERM 后软收尾 8 秒才退出）；
#: 第 2 次起 = 新实例（启动即写一条新心跳到 status 文件，然后长驻）。
SOFT_WRAP_STUB = r'''#!/bin/sh
n=$(cat "$FB_COUNT" 2>/dev/null || echo 0)
n=$((n + 1))
echo "$n" > "$FB_COUNT"
if [ "$n" -eq 1 ]; then
  trap 'sleep 8; exit 0' TERM
else
  printf '{"data": {"online": true, "agent_id": "%s", "listener_version": "%s", "last_seen_at": "%s"}}' \
    "$FB_AGENT_ID" "$FB_VERSION" "$FB_NEW_SEEN" > "$FB_STATUS_FILE"
  trap 'exit 0' TERM
fi
while :; do sleep 1; done
'''


def _install_soft_wrap_stub(root: Path) -> None:
    stub = root / "venv" / "bin" / "python"
    stub.unlink()
    stub.write_text(SOFT_WRAP_STUB, encoding="utf-8")
    stub.chmod(0o755)


def _fb_env(root: Path, tmp_path: Path, *, version: str, new_seen: str) -> dict[str, str]:
    return {
        "FB_COUNT": str(root / "fb.count"),
        "FB_STATUS_FILE": str(tmp_path / "status.json"),
        "FB_AGENT_ID": AGENT_ID,
        "FB_VERSION": version,
        "FB_NEW_SEEN": new_seen,
    }


def _wait_count(path: Path, at_least: int, *, timeout: float = 15) -> bool:
    def hit() -> bool:
        try:
            return int(path.read_text(encoding="utf-8").strip() or 0) >= at_least
        except (OSError, ValueError):
            return False

    return _wait_for(hit, timeout=timeout)


@pytest.mark.skipif(os.name != "posix", reason="POSIX run script")
def test_same_version_reinstall_waits_old_soft_wrap_then_succeeds(tmp_path: Path) -> None:
    """同版本重装，旧 python 软收尾 8 秒（复审 F-B 的原始复现口径）。

    旧行为：`stop_listener` 只 `sleep 1` 就返回，新 supervisor 起来时旧进程还占着
    单实例锁 → exit 2 → 永久退出；安装器看到旧实例 TTL 内的 online+同版本就报成功，
    8 秒后机器上没有任何 listener。修复后：stop 有界等待旧进程真正退出 → 新
    supervisor 写新心跳 → wait_online 要求心跳严格晚于安装前水位 → 成功。
    """
    env_file = _write_harness(tmp_path)
    root = tmp_path / "listener"
    _install_soft_wrap_stub(root)
    (tmp_path / "status.json").write_text(_status_json("1.0.0", T0), encoding="utf-8")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    curl = bin_dir / "curl"
    curl.write_text('#!/bin/sh\ncat "$FB_STATUS_FILE"\n', encoding="utf-8")
    curl.chmod(0o755)
    env = {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        **_fb_env(root, tmp_path, version="1.0.0", new_seen=T1),
    }
    old = subprocess.Popen(
        ["sh", str(root / "run.sh")],
        env={**os.environ, **env},
        start_new_session=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        assert _wait_count(root / "fb.count", 1), "旧实例没起来"
        driver = (
            't0=$(date +%s)\n'
            "stop_listener\n"
            't1=$(date +%s)\n'
            'if listener_python_alive; then echo "old_python_alive=1"; else echo "old_python_alive=0"; fi\n'
            'baseline=$(read_baseline_last_seen 1)\n'
            'nohup "$RUN_SCRIPT" >/dev/null 2>&1 &\n'
            'wait_online 1.0.0 "$baseline"; echo "online_rc=$?"\n'
            'supervisor_alive; echo "supervisor_rc=$?"\n'
            'echo "stop_seconds=$((t1 - t0))"\n'
            'echo "baseline=$baseline"'
        )
        out = _sh_call(env_file, driver, env=env)
        assert f"baseline={T0}" in out.stdout, f"水位没读到旧心跳：{out.stdout}{out.stderr}"
        assert "stop_seconds=" in out.stdout
        stop_seconds = int(re.search(r"stop_seconds=(\d+)", out.stdout).group(1))
        assert stop_seconds >= 7, (
            f"stop 必须等旧 python 软收尾退出（实测 {stop_seconds}s，旧实现只等 1s）："
            f"{out.stdout}{out.stderr}"
        )
        assert "old_python_alive=0" in out.stdout, f"stop 返回时旧 python 还活着：{out.stdout}"
        assert "online_rc=0" in out.stdout, f"新心跳应判在线：{out.stdout}{out.stderr}"
        assert "supervisor_rc=0" in out.stdout, f"新 supervisor 应活着：{out.stdout}{out.stderr}"
        assert old.poll() is not None, "旧 supervisor 应已退出"
        assert old.returncode == 0, f"旧 supervisor 应以 0 退出：{old.returncode}"
    finally:
        if old.poll() is None:
            os.killpg(old.pid, 9)
        _stop(env_file)


@pytest.mark.skipif(os.name != "posix", reason="POSIX run script")
def test_stale_online_with_crashing_new_python_is_not_success(tmp_path: Path) -> None:
    """旧实例心跳还在 TTL 内、新 python 一直崩溃（没有新心跳）：必须判失败（F-B）。

    旧行为：`wait_online` 只看 online+版本 → 旧实例的 stale 心跳让安装报成功，
    实际新 supervisor 在崩溃循环里。修复后：`last_seen_at` 没前进 → rc=1。
    同时确认 supervisor 本身活着（`supervisor_alive` rc=0）——这正是「只看有没有
    进程」会误判成功的反证。
    """
    env_file = _write_harness(tmp_path)
    root = tmp_path / "listener"
    status = tmp_path / "status.json"
    status.write_text(_status_json("1.0.0", T0), encoding="utf-8")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    curl = bin_dir / "curl"
    curl.write_text('#!/bin/sh\ncat "$CURL_RESPONSE_FILE"\n', encoding="utf-8")
    curl.chmod(0o755)
    env = _stub_env(root, [])  # 空计划 → stub python 每次都以 1 崩溃，永不写心跳
    env.update(PATH=f"{bin_dir}:{os.environ['PATH']}", CURL_RESPONSE_FILE=str(status))
    proc = subprocess.Popen(
        ["sh", str(root / "run.sh")],
        env={**os.environ, **env},
        start_new_session=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        assert _wait_count(root / "stub.count", 1), "崩溃循环没起来"
        driver = (
            f'sleep() {{ :; }}\nwait_online 1.0.0 "{T0}"; echo "online_rc=$?"\n'
            'supervisor_alive; echo "supervisor_rc=$?"'
        )
        out = _sh_call(env_file, driver, env=env)
        assert "online_rc=1" in out.stdout, (
            f"没有新心跳（stale online）必须判失败，不能报成功：{out.stdout}{out.stderr}"
        )
        assert "supervisor_rc=0" in out.stdout, (
            f"supervisor 在崩溃循环里活着——「看进程」口径会误判成功：{out.stdout}{out.stderr}"
        )
    finally:
        try:
            _stop(env_file)
        finally:
            if proc.poll() is None:
                os.killpg(proc.pid, 9)


@pytest.mark.skipif(os.name != "posix", reason="POSIX run script")
def test_stop_listener_kills_when_python_ignores_term(tmp_path: Path) -> None:
    """旧 python 忽略 TERM：有界等待超时后必须 KILL 并记日志（复审 F-B）。"""
    env_file = _write_harness(tmp_path)
    root = tmp_path / "listener"
    stub = root / "venv" / "bin" / "python"
    stub.unlink()
    stub.write_text(
        "#!/bin/sh\ntrap '' TERM\necho 1 > \"$STUB_COUNT\"\nwhile :; do sleep 1; done\n",
        encoding="utf-8",
    )
    stub.chmod(0o755)
    env = _stub_env(root, [])
    proc = subprocess.Popen(
        ["sh", str(root / "run.sh")],
        env={**os.environ, **env},
        start_new_session=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        assert _wait_count(root / "stub.count", 1), "stub 没起来"
        driver = (
            "STOP_WAIT_SECONDS=2\n"
            't0=$(date +%s)\n'
            "stop_listener\n"
            't1=$(date +%s)\n'
            'listener_python_alive; echo "alive_rc=$?"\n'
            'echo "stop_seconds=$((t1 - t0))"'
        )
        out = _sh_call(env_file, driver, env=env)
        assert "alive_rc=1" in out.stdout, f"超时 KILL 后不应再有 python：{out.stdout}{out.stderr}"
        stop_seconds = int(re.search(r"stop_seconds=(\d+)", out.stdout).group(1))
        assert stop_seconds >= 2, f"应等满 STOP_WAIT_SECONDS 再 KILL：{out.stdout}"
        log = (root / "listener.log").read_text(encoding="utf-8")
        assert "强制 KILL" in log, f"超时 KILL 必须记日志：{log}"
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, 9)


# ------------------------------------- 水位读取时机与失败语义（增量评审 F-C）


def _install_custom_stub(root: Path, text: str) -> None:
    stub = root / "venv" / "bin" / "python"
    stub.unlink()
    stub.write_text(text, encoding="utf-8")
    stub.chmod(0o755)


#: F-C 路径 a：旧实例（第 1 次启动）TERM 后先落一条「在途心跳」（T1）再软收尾 8 秒；
#: 新实例（第 2 次起）启动即崩（exit 1），永不写心跳。
ADVANCE_THEN_CRASH_STUB = r'''#!/bin/sh
write_status() {
  printf '{"data": {"online": true, "agent_id": "%s", "listener_version": "%s", "last_seen_at": "%s"}}' \
    "$FC_AGENT_ID" "$FC_VERSION" "$1" > "$FC_STATUS_FILE"
}
n=$(cat "$FC_COUNT" 2>/dev/null || echo 0)
n=$((n + 1))
echo "$n" > "$FC_COUNT"
if [ "$n" -eq 1 ]; then
  trap 'write_status "$FC_ADVANCED_SEEN"; sleep 8; exit 0' TERM
  while :; do sleep 1; done
else
  exit 1
fi
'''


def _flaky_curl_stub(tmp_path: Path) -> Path:
    """前 N 次调用失败（exit 22）的 curl：模拟水位请求瞬时不可用。"""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    curl = bin_dir / "curl"
    curl.write_text(
        "#!/bin/sh\n"
        'n=$(cat "$CURL_COUNT" 2>/dev/null || echo 0)\n'
        "n=$((n + 1))\n"
        'echo "$n" > "$CURL_COUNT"\n'
        'if [ "$n" -le "${CURL_FAIL_TIMES:-1}" ]; then exit 22; fi\n'
        'cat "$CURL_RESPONSE_FILE"\n',
        encoding="utf-8",
    )
    curl.chmod(0o755)
    return bin_dir


def test_do_install_reads_watermark_after_stopping_old_listener() -> None:
    """F-C：水位必须在 stop_listener 之后、新 supervisor 启动之前读。"""
    body = _extract_function("do_install")
    stop_at = body.index("stop_listener")
    read_at = body.index('read_baseline_last_seen "$reinstall"')
    assert stop_at < read_at, "水位不能读在 stop 之前（软收尾在途心跳会越过水位）"
    start_at = min(
        body.index('nohup "$RUN_SCRIPT"'),
        body.index('systemctl --user enable --now "$UNIT_NAME"'),
    )
    assert read_at < start_at, "水位必须在新 supervisor 启动之前读"
    assert 'read_baseline_last_seen "$reinstall")" || {' in body, "读水位失败必须中止安装"
    # 重装判定要在 stop 之前做（stop 之后进程已死，判不出「刚才有实例在跑」）
    assert body.index("reinstall=1") < stop_at


@pytest.mark.skipif(os.name != "posix", reason="POSIX run script")
def test_old_heartbeat_during_stop_does_not_mask_crashing_new_python(tmp_path: Path) -> None:
    """F-C 路径 a：旧实例软收尾期间的在途心跳不能让崩溃的新实例假成功。

    旧实现水位读在 stop 之前：在途心跳（T1）「严格晚于水位」（T0），新 python 从未
    心跳也会被 wait_online 判成功。水位改到 stop 之后读，T1 已计入水位 → 必须失败。
    """
    env_file = _write_harness(tmp_path)
    root = tmp_path / "listener"
    _install_custom_stub(root, ADVANCE_THEN_CRASH_STUB)
    bin_dir, status = _curl_stub(tmp_path)
    status.write_text(_status_json("1.0.0", T0), encoding="utf-8")
    env = {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "CURL_RESPONSE_FILE": str(status),
        "FC_COUNT": str(root / "fc.count"),
        "FC_STATUS_FILE": str(status),
        "FC_AGENT_ID": AGENT_ID,
        "FC_VERSION": "1.0.0",
        "FC_ADVANCED_SEEN": T1,
    }
    old = subprocess.Popen(
        ["sh", str(root / "run.sh")],
        env={**os.environ, **env},
        start_new_session=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        assert _wait_count(root / "fc.count", 1), "旧实例没起来"
        driver = (
            "stop_listener\n"
            'baseline=$(read_baseline_last_seen 1); echo "baseline=$baseline"\n'
            'nohup "$RUN_SCRIPT" >/dev/null 2>&1 &\n'
            "sleep() { :; }\n"
            'wait_online 1.0.0 "$baseline"; echo "online_rc=$?"\n'
            'supervisor_alive; echo "supervisor_rc=$?"'
        )
        out = _sh_call(env_file, driver, env=env)
        assert f"baseline={T1}" in out.stdout, (
            f"在途心跳必须在 stop 之后计入水位：{out.stdout}{out.stderr}"
        )
        assert "online_rc=1" in out.stdout, (
            f"新 python 从未心跳，旧在途心跳不能让它假成功：{out.stdout}{out.stderr}"
        )
        assert "supervisor_rc=0" in out.stdout, (
            f"崩溃循环里 supervisor 活着——「看进程」口径会误判成功：{out.stdout}{out.stderr}"
        )
        assert old.poll() is not None, "旧 supervisor 应已退出"
    finally:
        if old.poll() is None:
            os.killpg(old.pid, 9)
        _stop(env_file)


@pytest.mark.skipif(os.name != "posix", reason="POSIX install script")
def test_watermark_request_failure_retries_then_fails_closed_for_both_scopes(
    tmp_path: Path,
) -> None:
    """F-C 路径 b：水位请求失败必须重试，耗尽后首装与重装都中止（fail closed）。

    旧实现把读失败当成首装空水位：wait_online 会把旧心跳 T0 当成新心跳 → 假成功。
    现在只有「一次成功的权威响应明确没有心跳」才能建立空基线；网络/HTTP 失败不是无历史。
    """
    env_file = _write_harness(tmp_path)
    bin_dir = _flaky_curl_stub(tmp_path)
    status = tmp_path / "status.json"
    status.write_text(_status_json("1.0.0", T0), encoding="utf-8")
    count_file = tmp_path / "curl.count"
    env = {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "CURL_RESPONSE_FILE": str(status),
        "CURL_COUNT": str(count_file),
        "CURL_FAIL_TIMES": "1",
    }
    driver = (
        "sleep() { :; }\n"
        'if baseline=$(read_baseline_last_seen 1); then echo "read_rc=0 baseline=$baseline"; '
        'else echo "read_rc=1"; fi\n'
        'wait_online 1.0.0 "$baseline"; echo "online_rc=$?"'
    )
    out = _sh_call(env_file, driver, env=env)
    assert "read_rc=0" in out.stdout, f"瞬时失败应重试成功：{out.stdout}{out.stderr}"
    assert f"baseline={T0}" in out.stdout, (
        f"重试后水位必须取到旧心跳，而不是退化为空：{out.stdout}{out.stderr}"
    )
    assert int(count_file.read_text(encoding="utf-8")) >= 2, "必须发生过重试"
    assert "online_rc=1" in out.stdout, (
        f"旧心跳不能让「新实例从未心跳」假成功：{out.stdout}{out.stderr}"
    )

    # 一直失败：首装与重装都必须 fail closed（返回 1），各重试 3 次，绝不退化为空水位
    env["CURL_FAIL_TIMES"] = "99"
    for scope in (1, 0):
        count_file.unlink(missing_ok=True)
        out = _sh_call(
            env_file,
            "sleep() { :; }\n"
            f"if baseline=$(read_baseline_last_seen {scope}); then "
            'echo "rc=0 baseline=<$baseline>"; else echo "rc=1"; fi',
            env=env,
        )
        assert "rc=1" in out.stdout and "rc=0" not in out.stdout, (
            f"scope={scope} 读不到水位必须中止安装，不能退化为任意心跳/空水位："
            f"{out.stdout}{out.stderr}"
        )
        assert int(count_file.read_text(encoding="utf-8")) == 3, (
            f"scope={scope} 必须重试到 3 次耗尽：{out.stdout}{out.stderr}"
        )


@pytest.mark.skipif(os.name != "posix", reason="POSIX install script")
def test_watermark_confirmed_no_history_establishes_empty_baseline(tmp_path: Path) -> None:
    """只有一次成功的权威响应明确无历史（null / 缺字段 / 空串）才允许空基线。"""
    env_file = _write_harness(tmp_path)
    bin_dir = _flaky_curl_stub(tmp_path)
    status = tmp_path / "status.json"
    count_file = tmp_path / "curl.count"
    env = {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "CURL_RESPONSE_FILE": str(status),
        "CURL_COUNT": str(count_file),
        "CURL_FAIL_TIMES": "0",
    }
    missing_field = (
        f'{{"data": {{"online": false, "agent_id": "{AGENT_ID}", "listener_version": "1.0.0"}}}}'
    )
    payloads = [
        ("null", _status_json("1.0.0", None)),
        ("missing", missing_field),
        ("empty", _status_json("1.0.0", "")),
    ]
    for scope in (0, 1):
        for label, payload in payloads:
            status.write_text(payload, encoding="utf-8")
            count_file.unlink(missing_ok=True)
            out = _sh_call(
                env_file,
                "sleep() { :; }\n"
                f"if baseline=$(read_baseline_last_seen {scope}); then "
                'printf "rc=0 baseline=<%s>\\n" "$baseline"; else echo "rc=1"; fi',
                env=env,
            )
            assert "rc=0 baseline=<>" in out.stdout, (
                f"{label} scope={scope} 权威无历史应建立空基线：{out.stdout}{out.stderr}"
            )
            assert int(count_file.read_text(encoding="utf-8")) == 1, (
                f"{label} scope={scope} 一次成功不应重试：{out.stdout}{out.stderr}"
            )

    # 空基线仍要求存在合法心跳：仍无心跳（null）失败，新心跳 T1 成功
    status.write_text(_status_json("1.0.0", None), encoding="utf-8")
    out = _sh_call(
        env_file, 'sleep() { :; }\nwait_online 1.0.0 ""; echo "online_rc=$?"', env=env
    )
    assert "online_rc=1" in out.stdout, f"空基线不能接受无心跳：{out.stdout}{out.stderr}"
    status.write_text(_status_json("1.0.0", T1), encoding="utf-8")
    out = _sh_call(
        env_file, 'sleep() { :; }\nwait_online 1.0.0 ""; echo "online_rc=$?"', env=env
    )
    assert "online_rc=0" in out.stdout, f"空基线应接受首条合法心跳：{out.stdout}{out.stderr}"


@pytest.mark.skipif(os.name != "posix", reason="POSIX install script")
def test_watermark_malformed_responses_retry_then_fail_closed(tmp_path: Path) -> None:
    """HTTP/JSON/格式错误不是「无历史」：重试 3 次后按失败关闭处理。"""
    env_file = _write_harness(tmp_path)
    bin_dir = _flaky_curl_stub(tmp_path)
    status = tmp_path / "status.json"
    count_file = tmp_path / "curl.count"
    env = {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "CURL_RESPONSE_FILE": str(status),
        "CURL_COUNT": str(count_file),
        "CURL_FAIL_TIMES": "0",
    }
    malformed = [
        ("invalid-json", "not-json"),
        ("empty-body", ""),
        ("non-dict", "[]"),
        ("missing-data", '{"code": 0}'),
        ("data-not-dict", '{"data": []}'),
        ("non-string-watermark", '{"data": {"last_seen_at": 123}}'),
        ("invalid-watermark", _status_json("1.0.0", "not-a-time")),
        ("whitespace-watermark", _status_json("1.0.0", "   ")),
    ]
    for scope in (0, 1):
        for label, payload in malformed:
            status.write_text(payload, encoding="utf-8")
            count_file.unlink(missing_ok=True)
            out = _sh_call(
                env_file,
                "sleep() { :; }\n"
                f"if baseline=$(read_baseline_last_seen {scope}); then "
                'echo "rc=0 baseline=<$baseline>"; else echo "rc=1"; fi',
                env=env,
            )
            assert "rc=1" in out.stdout and "rc=0" not in out.stdout, (
                f"{label} scope={scope} 畸形响应不能伪装无历史：{out.stdout}{out.stderr}"
            )
            assert int(count_file.read_text(encoding="utf-8")) == 3, (
                f"{label} scope={scope} 必须重试到耗尽：{out.stdout}{out.stderr}"
            )


@pytest.mark.skipif(os.name != "posix", reason="POSIX install script")
def test_existing_heartbeat_never_yields_empty_baseline(tmp_path: Path) -> None:
    """已有旧心跳时必须把旧水位记为基线，不能放空；旧心跳不能通过水位验证。"""
    env_file = _write_harness(tmp_path)
    bin_dir = _flaky_curl_stub(tmp_path)
    status = tmp_path / "status.json"
    count_file = tmp_path / "curl.count"
    status.write_text(_status_json("1.0.0", T0), encoding="utf-8")
    env = {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "CURL_RESPONSE_FILE": str(status),
        "CURL_COUNT": str(count_file),
        "CURL_FAIL_TIMES": "0",
    }
    for scope in (0, 1):
        count_file.unlink(missing_ok=True)
        out = _sh_call(
            env_file,
            "sleep() { :; }\n"
            f"if baseline=$(read_baseline_last_seen {scope}); then "
            'printf "rc=0 baseline=<%s>\\n" "$baseline"; else echo "rc=1"; fi\n'
            'echo "read_count=$(cat "$CURL_COUNT")"\n'
            'wait_online 1.0.0 "$baseline"; echo "online_rc=$?"',
            env=env,
        )
        assert f"rc=0 baseline=<{T0}>" in out.stdout, (
            f"scope={scope} 旧心跳必须记为水位：{out.stdout}{out.stderr}"
        )
        assert "read_count=1" in out.stdout, (
            f"scope={scope} 成功读到水位不应重试：{out.stdout}{out.stderr}"
        )
        assert "online_rc=1" in out.stdout, (
            f"scope={scope} 旧心跳不能通过水位验证：{out.stdout}{out.stderr}"
        )

    # 对照：新实例把心跳推进到 T1 后，同一条水位校验必须成功
    status.write_text(_status_json("1.0.0", T1), encoding="utf-8")
    out = _sh_call(
        env_file, f'sleep() {{ :; }}\nwait_online 1.0.0 "{T0}"; echo "online_rc=$?"', env=env
    )
    assert "online_rc=0" in out.stdout, f"新心跳应通过水位验证：{out.stdout}{out.stderr}"


# ---------------------------------------------------------------- listener 2.0 迁移提示


def test_both_installers_print_the_workspace_migration_notice() -> None:
    """listener 2.0（review P2）：安装/重装成功路径必须打印迁移边界。

    工作区同步只接回「已上传」的 AGENTS.md / SOUL.md / MEMORY.md / 合规 memory 文件与
    服务端会话摘要；tools/ 自建脚本、自建 Skill、runs/、outputs/、程序依赖与 CLI 原生
    会话不迁移。这条提示只在文档里等于没有——换机的人不会去读文档。
    """
    from app.agent.listener.install_scripts import PS1

    # POSIX：提示函数存在，且调用点在「写 install.json 之后、回滚 else 之前」的成功分支里
    body = _extract_function("do_install")
    assert "print_migration_notice" in body
    write_at = body.index('> "$INSTALL_FILE"')
    notice_at = body.index("\n    print_migration_notice")
    rollback_at = body.index("没连上服务端，已回滚")
    assert write_at < notice_at < rollback_at, "迁移提示必须在成功分支里、报告成功之前打印"
    notice = _extract_function("print_migration_notice")
    for line in ("会接回", "不会迁移", "memory/archive/"):
        assert line in notice, f"迁移提示缺少「{line}」"

    # Windows：同一份边界，调用点在 Invoke-Install 报告成功之后
    assert "function Show-MigrationNotice" in PS1
    assert "    Show-MigrationNotice" in PS1
    ps_notice = PS1[PS1.index("function Show-MigrationNotice") :]
    ps_notice = ps_notice[: ps_notice.index("\n}")]
    for line in ("会接回", "不会迁移", "memory/archive/"):
        assert line in ps_notice, f"PowerShell 迁移提示缺少「{line}」"
    # 调用点必须落在 Invoke-Install 里（而不是 Show-Status 之类的只读命令）
    invoke = PS1[PS1.index("function Invoke-Install") :]
    invoke = invoke[: invoke.index("\nfunction Show-Status")]
    assert "Show-MigrationNotice" in invoke
