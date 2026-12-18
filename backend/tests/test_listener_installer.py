"""安装器单测：渲染、自检、安装/回滚/卸载的状态机。

不碰真实计划任务与网络：`preflight` 的检查项逐个替换，`runner` 注入记账用的假进程。
"""
from __future__ import annotations

import json
import os
import stat
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.agent.listener import installer
from app.agent.listener.acp_probe import (
    STATUS_ERROR,
    STATUS_AVAILABLE,
    STATUS_BROKEN,
    STATUS_MISSING,
    AdapterProbe,
)
from app.agent.listener.daemon import FileLock, ListenerConfig
from app.agent.listener.installer import Check, InstallSpec
from app.agent.listener.win_console import EXIT_NOT_FOUND, decode_console, run_win
from app.shared.kernel.agent_naming import (
    key_path_for,
    mcp_server_name,
    task_name,
    unit_name,
    workdir_for,
)
from tests.listener_uuid_fixtures import AGENT_3, AGENT_4, AGENT_7, AGENT_8, AGENT_97


class FakeRunner:
    """记录命令并按命令关键字返回预设退出码（输出可以是 bytes，模拟真实管道）。"""

    def __init__(
        self,
        codes: dict[str, int] | None = None,
        outputs: dict[str, bytes | str] | None = None,
    ) -> None:
        self.calls: list[list[str]] = []
        self.codes = codes or {}
        self.outputs = outputs or {}

    def __call__(self, args, *, check=False, capture_output=True, text=True, timeout=None, **_kw):
        self.calls.append(list(args))
        head = Path(args[0]).name if args else ""
        verb = args[1] if len(args) > 1 else ""
        code = self.codes.get(f"{head} {verb}", self.codes.get(head, 0))
        out = self.outputs.get(f"{head} {verb}", self.outputs.get(head, ""))
        return subprocess.CompletedProcess(args=list(args), returncode=code, stdout=out, stderr="")

    @property
    def commands(self) -> list[str]:
        return [" ".join(call) for call in self.calls]


@pytest.fixture()
def spec(tmp_path: Path) -> InstallSpec:
    return InstallSpec(
        cli="claude",
        base_url="http://127.0.0.1:8700",
        api_key="zt_test",
        agent_id=AGENT_7,
        notes=tmp_path / "notes.md",
        workdir=tmp_path / "work",
        home=tmp_path / "listener",
        backend_dir=tmp_path / "backend",
        python="/usr/bin/python3",
        os_name="nt",
    )


def _passing(monkeypatch) -> None:
    monkeypatch.setattr(installer, "preflight", lambda spec, **_: [Check("all", True, "ok")])


@pytest.fixture(autouse=True)
def _no_acp_adapter(monkeypatch) -> None:
    """本机有没有 adapter 不该影响单测：默认「没装」，要别的状态就在用例里再 monkeypatch。"""
    monkeypatch.setattr(
        installer,
        "probe_adapter",
        lambda *_a, **_kw: AdapterProbe(STATUS_MISSING, reason="找不到 ACP adapter claude-agent-acp"),
    )


class FakeResponse:
    """最小 httpx.Response 替身：只给 `_backend_reports_connected` 需要的两样。"""

    def __init__(self, payload: dict, status_code: int = 200) -> None:
        self._payload = payload
        self.status_code = status_code

    def json(self) -> dict:
        return self._payload


def _offline_get(*_args, **_kwargs):
    raise installer.httpx.ConnectError("offline")


def _online_get(payload: dict):
    def _get(*_args, **_kwargs):
        return FakeResponse(payload)

    return _get


def _beijing_now() -> str:
    """后端 `last_seen_at` 的口径（+08:00 ISO），心跳就是刚刚。"""
    at = datetime.now(timezone(timedelta(hours=8))).replace(microsecond=0)
    return at.isoformat()


# ---------------------------------------------------------------- 渲染


def test_run_script_windows_has_encoding_cwd_and_launch_args(spec: InstallSpec) -> None:
    script = installer.render_run_script(spec)
    assert script.startswith("@echo off")
    assert "chcp 65001" in script
    assert f"cd /d {spec.backend_dir}" in script
    assert "-m app.agent.listener" in script
    assert "--cli claude" in script
    assert "--agent-id d51d9b8e-4a3b-4733-9f2c-000000000007" in script
    assert str(spec.log_path) in script


def test_run_script_posix_uses_exec_and_single_quoted_cwd(spec: InstallSpec) -> None:
    spec.os_name = "posix"
    script = installer.render_run_script(spec)
    assert script.startswith("#!/bin/sh")
    assert "exec " in script
    # 一次写启动日志、一次把 listener 输出追加进日志（不再有多余的重定向）
    assert script.count(">>") == 2
    assert "--api-key-file" in script
    assert str(spec.key_path) in script


def test_run_script_reads_key_file_and_never_embeds_clear_text_key(spec: InstallSpec) -> None:
    for os_name in ("nt", "posix"):
        spec.os_name = os_name
        script = installer.render_run_script(spec)
        # key 只从落盘文件读：不进命令行、不进环境变量（同机另一个 agent 会串）
        assert "--api-key-file" in script
        assert str(spec.key_path) in script
        assert "zt_test" not in script
        assert "ARENA_API_KEY" not in script


def test_installer_ignores_api_key_environment(monkeypatch, tmp_path) -> None:
    # 防回退：安装器只认 --api-key / --api-key-file；环境里留着旧变量也不能被读进来。
    monkeypatch.setenv("ARENA_API_KEY", "zt_env_global")
    monkeypatch.setenv("ARENA_API_KEY_AGENT_" + AGENT_3.replace("-", ""), "zt_env_agent")
    args = SimpleNamespace(
        agent_id=AGENT_3,
        api_key="",
        api_key_file="",
        cli="claude",
        base_url="http://h",
        notes="",
        workdir=str(tmp_path),
        backend=str(tmp_path),
    )
    spec = installer._spec_from_args(args)
    assert spec.api_key == ""


def test_listener_runtime_ignores_api_key_environment(monkeypatch) -> None:
    # 运行时同样只认参数 / key 文件：环境变量里有 key 也不读。
    from app.agent.listener.__main__ import _resolve_keys

    monkeypatch.setenv("ARENA_API_KEY", "zt_env_global")
    args = SimpleNamespace(api_keys="", api_key="", api_key_file="", agent_id=AGENT_3)
    assert _resolve_keys(args) == [""]


def test_key_file_lives_in_agent_workdir(spec: InstallSpec) -> None:
    assert spec.key_path == spec.resolved_workdir / "api-key"
    assert spec.key_path == spec.workdir / f"agent-{spec.agent_id}" / "api-key"
    # 没有显式 --workdir 时才回落到 ~/.arena-runs/agent-<id>（见 test_naming_helpers_are_per_agent）
    assert workdir_for(AGENT_7).name == "agent-d51d9b8e-4a3b-4733-9f2c-000000000007"


def test_two_agents_get_distinct_paths_and_names(spec: InstallSpec) -> None:
    other = InstallSpec(
        cli="claude",
        base_url=spec.base_url,
        api_key="zt_other",
        agent_id=AGENT_8,
        notes=spec.notes,
        workdir=spec.workdir.parent / "work-8",
        home=spec.home.parent / "listener-8",
        backend_dir=spec.backend_dir,
        python=spec.python,
        os_name="nt",
    )
    assert spec.key_path != other.key_path
    assert spec.run_script != other.run_script
    assert task_name(AGENT_3) != task_name(AGENT_4)
    assert unit_name(AGENT_3) != unit_name(AGENT_4)
    assert mcp_server_name(AGENT_3) != mcp_server_name(AGENT_4)


def test_key_file_is_written_into_workdir(spec: InstallSpec, monkeypatch) -> None:
    _passing(monkeypatch)
    monkeypatch.setattr(installer, "lock_held", lambda _s: False)
    monkeypatch.setattr(installer, "_wait_connected", lambda _s, **_kw: (True, "假心跳"))
    spec.runner = FakeRunner()
    result = installer.install(spec, wait=0.1)
    assert result.ok is True
    assert spec.key_path.exists()
    assert spec.key_path.read_text(encoding="utf-8").strip() == "zt_test"
    # key 不写进日志/配置
    assert "zt_test" not in spec.run_script.read_text(encoding="utf-8")
    assert "zt_test" not in spec.config_path.read_text(encoding="utf-8")


@pytest.mark.skipif(os.name == "nt", reason="Windows 用 ACL 而不是 POSIX mode，见文档")
def test_key_file_permissions_600(spec: InstallSpec) -> None:
    spec.os_name = "posix"
    installer._write_key_file(spec)
    assert stat.S_IMODE(spec.key_path.stat().st_mode) == 0o600


def _paired_response(api_key: str = "zt_paired_secret", agent_id: str = AGENT_3) -> FakeResponse:
    return FakeResponse(
        {
            "code": 0,
            "message": "ok",
            "data": {"apikey": api_key, "agent_id": agent_id, "agent_name": "alpha"},
        }
    )


def test_pairing_code_writes_key_file_without_manual_import(monkeypatch, tmp_path) -> None:
    """配对码换回的 apikey 必须**当场落盘**（item 391）。

    旧流程把 key 回给调用方就结束了，用户还得去控制台取一份、手工粘进安装命令和 MCP 配置——
    那就是「二次导入」。换码即落盘之后，install/update 只传 `--api-key-file`，明文不经过
    命令行（进程列表里看得到）也不进模型上下文。
    """
    posted: dict[str, object] = {}

    def _post(url, *, json=None, timeout=None):
        posted["url"] = url
        posted["body"] = json
        return _paired_response()

    monkeypatch.setattr(installer.httpx, "post", _post)
    spec = InstallSpec(cli="claude", base_url="http://arena.local/", workdir=tmp_path)

    # 从网页复制的配对码常带首尾空白：归一后再发
    result = installer.exchange_pairing_code(spec, "  pair_code_123  ")

    assert result.ok, result.message
    assert posted["url"] == "http://arena.local/api/v1/pairing/exchange"
    assert posted["body"] == {"code": "pair_code_123"}
    assert result.agent_id == AGENT_3
    assert result.key_path is not None
    # 一个 agent 一个文件：路径由服务端返回的 agent_id 决定
    assert result.key_path.parent.name == f"agent-{AGENT_3}"
    assert result.key_path.name == "api-key"
    assert result.key_path.read_text(encoding="utf-8").strip() == "zt_paired_secret"
    # 落盘即就绪：后续步骤只传路径，明文不进命令行
    args = spec.launch_args()
    assert args[args.index("--api-key-file") + 1] == str(result.key_path)
    assert "zt_paired_secret" not in " ".join(args)


def test_pairing_rotation_overwrites_existing_key(monkeypatch, tmp_path) -> None:
    """轮换 apikey：新配对码覆盖同一个 key 文件，listener 重启即读到新 key。"""
    spec = InstallSpec(workdir=tmp_path)
    spec.agent_id = AGENT_3
    key_path = spec.key_path
    key_path.parent.mkdir(parents=True)
    key_path.write_text("zt_old\n", encoding="utf-8")
    monkeypatch.setattr(installer.httpx, "post", lambda *_a, **_kw: _paired_response("zt_new"))

    result = installer.exchange_pairing_code(spec, "pair_code_456")

    assert result.ok, result.message
    assert key_path.read_text(encoding="utf-8").strip() == "zt_new"


def test_pairing_failure_leaves_no_key_file(monkeypatch, tmp_path) -> None:
    """配对码已用过/过期：报服务端原因，且不落文件（不能拿空 key 装出个连不上的 listener）。"""
    monkeypatch.setattr(
        installer.httpx,
        "post",
        lambda *_a, **_kw: FakeResponse(
            {"code": 400, "message": "配对码已使用", "data": None}, status_code=400
        ),
    )
    spec = InstallSpec(workdir=tmp_path)

    result = installer.exchange_pairing_code(spec, "pair_code_123")

    assert result.ok is False
    assert "配对码已使用" in result.message
    assert not spec.key_path.exists()


def test_pairing_requires_code(tmp_path) -> None:
    result = installer.exchange_pairing_code(InstallSpec(workdir=tmp_path), "   ")

    assert result.ok is False
    assert "缺少 --pair-code" in result.message


def test_pair_command_prints_paths_not_the_key(monkeypatch, tmp_path, capsys) -> None:
    """CLI 的 pair 子命令只打印路径与下一步，明文 key 不落终端历史。"""
    monkeypatch.setattr(
        installer,
        "exchange_pairing_code",
        lambda spec, code, **_kw: installer.PairResult(
            True,
            f"已配对：apikey 已写入 {spec.key_path}",
            agent_id=AGENT_3,
            agent_name="alpha",
            key_path=workdir_for(AGENT_3, tmp_path) / "api-key",
        ),
    )

    code = installer.main(
        ["pair", "--pair-code", "pair_code_123", "--base-url", "http://arena.local", "--workdir", str(tmp_path)]
    )

    out = capsys.readouterr().out
    assert code == 0
    assert mcp_server_name(AGENT_3) in out
    assert "api-key" in out
    assert "zt_paired_secret" not in out


def test_install_requires_agent_id_when_it_cannot_resolve(spec: InstallSpec, monkeypatch) -> None:
    spec.agent_id = None

    def _boom(*_a, **_k):
        raise installer.httpx.HTTPError("offline")

    monkeypatch.setattr(installer.httpx, "get", _boom)
    result = installer.install(spec, skip_checks=True)
    assert result.ok is False
    assert "--agent-id" in result.message
    assert not spec.home.exists()


def test_naming_helpers_are_per_agent() -> None:
    assert workdir_for(AGENT_3) != workdir_for(AGENT_4)
    assert key_path_for(AGENT_3) != key_path_for(AGENT_4)
    assert key_path_for(AGENT_3).name == "api-key"


def test_systemd_unit_restarts_on_failure(spec: InstallSpec) -> None:
    unit = installer.render_systemd_unit(spec)
    assert "ExecStart=" in unit
    assert "Restart=on-failure" in unit
    assert "WantedBy=default.target" in unit


def test_task_name_matches_query_target(spec: InstallSpec) -> None:
    runner = FakeRunner()
    spec.runner = runner
    assert installer.task_registered(spec) is True
    assert runner.calls[0][:3] == ["schtasks", "/Query", "/TN"]


# ---------------------------------------------------------------- 自检


def test_preflight_collects_all_five_kinds(spec: InstallSpec, monkeypatch) -> None:
    monkeypatch.setattr(installer, "check_platform", lambda s, **_: Check("platform", True))
    monkeypatch.setattr(installer, "check_credentials", lambda s, **_: Check("credentials", True))
    monkeypatch.setattr(installer, "check_cli", lambda s, **_: Check("cli", True))
    monkeypatch.setattr(installer, "check_backend", lambda s: Check("backend", True))
    checks = installer.preflight(spec)
    assert [c.name for c in checks] == ["platform", "credentials", "cli", "backend", "acp"]
    # 缺 adapter 不是安装失败：这一项不阻断
    assert checks[-1].ok is False
    assert checks[-1].blocking is False
    assert "降级 cli" in checks[-1].detail


# ---------------------------------------------------------------- ACP adapter


def test_check_acp_reports_available_with_version(spec: InstallSpec) -> None:
    found = AdapterProbe(
        STATUS_AVAILABLE, path="/opt/acp/claude-agent-acp", source="PATH", version="0.110.1"
    )
    check = installer.check_acp(spec, result=found)
    assert check.ok is True
    assert check.blocking is False
    assert "0.110.1" in check.detail and "ACP" in check.detail


def test_check_acp_reports_missing(spec: InstallSpec) -> None:
    check = installer.check_acp(spec, result=AdapterProbe(STATUS_MISSING, reason="没找到"))
    assert check.ok is False
    assert "未安装" in check.detail and "降级 cli" in check.detail


def test_check_acp_reports_broken_with_reason(spec: InstallSpec) -> None:
    found = AdapterProbe(STATUS_BROKEN, path="/opt/acp/x", source="PATH", reason="--version 退出码 1：boom")
    check = installer.check_acp(spec, result=found)
    assert check.ok is False
    assert "--version 退出码 1" in check.detail


def test_check_acp_is_blocking_when_required(spec: InstallSpec) -> None:
    spec.acp_policy = "require"
    check = installer.check_acp(spec, result=AdapterProbe(STATUS_MISSING, reason="没找到"))
    assert check.blocking is True


def test_no_acp_skips_probe_entirely(spec: InstallSpec) -> None:
    spec.acp_policy = "off"

    def _boom(*_a, **_kw):
        raise AssertionError("--no-acp 不该去探测 adapter")

    spec.runner = FakeRunner()
    result = installer.resolve_transport(spec, probe=_boom)
    assert result.available is False
    assert "cli" in result.summary
    assert spec.transport_setting == "cli"


def test_probe_crash_degrades_to_cli(spec: InstallSpec) -> None:
    def _boom(*_a, **_kw):
        raise RuntimeError("探测写错了")

    result = installer.resolve_transport(spec, probe=_boom)
    assert result.available is False
    assert "探测失败" in result.summary


def test_install_without_adapter_still_installs_and_says_cli(spec: InstallSpec, monkeypatch) -> None:
    _passing(monkeypatch)
    monkeypatch.setattr(installer, "lock_held", lambda _s: False)
    monkeypatch.setattr(installer, "_wait_connected", lambda _s, **_kw: (True, "假心跳"))
    spec.runner = FakeRunner()
    result = installer.install(spec, wait=0.1)
    assert result.ok is True
    assert result.transport == "cli"
    assert "降级 cli" in result.transport_note
    # auto 不往启动脚本里写死传输，交给 listener 自己探测（adapter 以后装上就自动生效）
    assert "ARENA_AGENT_TRANSPORT" not in spec.run_script.read_text(encoding="utf-8")
    # install.json 里记下这次探测结论，status 不用重新猜
    config = json.loads(spec.config_path.read_text(encoding="utf-8"))
    assert config["transport"] == "auto" and config["acp_available"] is False


def test_with_acp_refuses_install_when_adapter_missing(spec: InstallSpec, monkeypatch) -> None:
    _passing(monkeypatch)
    monkeypatch.setattr(installer, "lock_held", lambda _s: False)
    spec.acp_policy = "require"
    spec.runner = FakeRunner()
    result = installer.install(spec)
    assert result.ok is False
    assert "--with-acp" in result.message
    assert not spec.run_script.exists()


def test_install_acp_uses_prefix_never_global(
    spec: InstallSpec, tmp_path: Path, monkeypatch
) -> None:
    runner = FakeRunner()
    spec.runner = runner
    spec.acp_prefix = tmp_path / "acp"
    monkeypatch.setattr(installer.shutil, "which", lambda _name: "/usr/bin/npm")
    check = installer.install_acp_adapter(spec)
    assert check.ok is True
    command = runner.calls[0]
    assert command[0] == "/usr/bin/npm"
    assert command[1:3] == ["install", "--prefix"]
    assert command[3] == str(tmp_path / "acp")
    assert "@agentclientprotocol/claude-agent-acp@0.110.1" in command
    assert "-g" not in command and "--global" not in command


def test_install_acp_failure_records_and_continues(
    spec: InstallSpec, monkeypatch, tmp_path: Path
) -> None:
    _passing(monkeypatch)
    monkeypatch.setattr(installer, "lock_held", lambda _s: False)
    monkeypatch.setattr(installer, "_wait_connected", lambda _s, **_kw: (True, "假心跳"))
    monkeypatch.setattr(installer.shutil, "which", lambda _name: "/usr/bin/npm")
    spec.install_acp = True
    spec.acp_prefix = tmp_path / "acp"
    spec.runner = FakeRunner({"npm install": 1})
    result = installer.install(spec, wait=0.1)
    assert result.ok is True
    install_check = next(c for c in result.checks if c.name == "acp_install")
    assert install_check.ok is False
    assert "npm install 失败" in install_check.detail


def test_install_acp_success_forces_acp_transport(spec: InstallSpec, monkeypatch) -> None:
    _passing(monkeypatch)
    monkeypatch.setattr(installer, "lock_held", lambda _s: False)
    monkeypatch.setattr(installer, "_wait_connected", lambda _s, **_kw: (True, "假心跳"))
    monkeypatch.setattr(
        installer,
        "probe_adapter",
        lambda *_a, **_kw: AdapterProbe(STATUS_AVAILABLE, path="/x/claude-agent-acp", source="PATH"),
    )
    spec.acp_policy = "require"
    spec.acp_command = "/x/claude-agent-acp"
    spec.runner = FakeRunner()
    result = installer.install(spec, wait=0.1)
    assert result.ok is True
    assert result.transport == "acp"
    script = spec.run_script.read_text(encoding="utf-8")
    assert 'set "ARENA_AGENT_TRANSPORT=acp"' in script
    assert 'set "ARENA_ACP_CLAUDE=/x/claude-agent-acp"' in script


def test_check_cli_reports_missing_binary(spec: InstallSpec) -> None:
    check = installer.check_cli(spec, which=lambda _name: None)
    assert check.ok is False
    assert "claude" in check.detail


def test_check_credentials_requires_key(spec: InstallSpec) -> None:
    spec.api_key = ""
    assert installer.check_credentials(spec).ok is False


def test_check_backend_rejects_missing_code(spec: InstallSpec) -> None:
    check = installer.check_backend(spec)
    assert check.ok is False
    assert "listener" in check.detail


# ---------------------------------------------------------------- 安装


def test_install_aborts_before_touching_disk_when_check_fails(spec: InstallSpec, monkeypatch) -> None:
    monkeypatch.setattr(
        installer, "preflight", lambda s, **_: [Check("platform", False, "不可达")]
    )
    runner = FakeRunner()
    spec.runner = runner
    result = installer.install(spec)
    assert result.ok is False
    assert "自检未通过" in result.message
    assert runner.calls == []
    assert not spec.home.exists()


def test_install_writes_script_registers_and_starts(spec: InstallSpec, monkeypatch) -> None:
    _passing(monkeypatch)
    monkeypatch.setattr(installer, "lock_held", lambda _s: False)
    monkeypatch.setattr(installer, "_wait_connected", lambda _s, **_kw: (True, "假心跳"))
    runner = FakeRunner()
    spec.runner = runner
    result = installer.install(spec, wait=0.1)
    assert result.ok is True
    assert result.task_registered and result.started
    assert spec.run_script.exists()
    assert spec.config_path.exists()
    joined = " | ".join(runner.commands)
    # 走 XML 注册：schtasks 命令行没有隐藏窗口的参数，任务定义只能整份放进 XML
    assert f"schtasks /Create /TN {task_name(AGENT_7)} /XML {spec.task_xml_path} /F" in joined
    assert "schtasks /Run" in joined


def test_register_writes_hidden_task_xml_and_launcher(spec: InstallSpec, monkeypatch) -> None:
    _passing(monkeypatch)
    monkeypatch.setattr(installer, "lock_held", lambda _s: False)
    monkeypatch.setattr(installer, "_wait_connected", lambda _s, **_kw: (True, "假心跳"))
    runner = FakeRunner()
    spec.runner = runner
    assert installer.install(spec, wait=0.1).ok is True

    # wscript 与 schtasks 都按 ANSI 读无 BOM 文件，两个文件必须 UTF-16（带 BOM）
    assert spec.launcher_script.read_bytes()[:2] == b"\xff\xfe"
    assert spec.task_xml_path.read_bytes()[:2] == b"\xff\xfe"

    xml = spec.task_xml_path.read_text(encoding="utf-16")
    # 登录触发 + 最小权限 + 单实例，语义与原来的 /SC ONLOGON /RL LIMITED /F 一致
    assert "<LogonTrigger>" in xml
    assert "<LogonType>InteractiveToken</LogonType>" in xml
    assert "<RunLevel>LeastPrivilege</RunLevel>" in xml
    assert "<MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>" in xml
    # 隐藏：任务条目隐藏 + 真正让窗口不出现的是 wscript 垫片
    assert "<Hidden>true</Hidden>" in xml
    assert "<Command>wscript.exe</Command>" in xml
    assert str(spec.launcher_script) in xml

    vbs = spec.launcher_script.read_text(encoding="utf-16")
    # cmd.exe /c run.cmd 这一层保留；窗口样式 0 = 隐藏；True = 等结束并回传退出码。
    # 必须是函数调用式 `sh.Run(...)`——语句式 `sh.Run "..."` 不能取返回值，
    # cscript 会报「语句未结束」（Windows 11 实测）。
    assert f'rc = sh.Run("cmd.exe /c ""{spec.run_script}""", 0, True)' in vbs
    assert "WScript.Quit rc" in vbs
    assert 'sh.Run "cmd.exe' not in vbs


def test_render_task_xml_escapes_paths(tmp_path: Path) -> None:
    spec = InstallSpec(
        agent_id=AGENT_97,
        home=tmp_path / "a&b",
        backend_dir=tmp_path / "backend",
        os_name="nt",
    )
    xml = installer.render_task_xml(spec, start_boundary="2026-11-25T12:00:00")
    assert "&amp;b" in xml
    assert "2026-11-25T12:00:00" in xml
    assert "\\ArenaAgentListener-d51d9b8e-4a3b-4733-9f2c-000000000061" in xml


def test_uninstall_removes_launcher_and_task_xml(spec: InstallSpec, monkeypatch) -> None:
    _passing(monkeypatch)
    monkeypatch.setattr(installer, "lock_held", lambda _s: False)
    monkeypatch.setattr(installer, "_wait_connected", lambda _s, **_kw: (True, "假心跳"))
    spec.runner = FakeRunner()
    assert installer.install(spec, wait=0.1).ok is True
    assert spec.launcher_script.exists() and spec.task_xml_path.exists()

    assert installer.uninstall(spec).ok is True
    assert not spec.launcher_script.exists()
    assert not spec.task_xml_path.exists()


def test_install_refuses_when_lock_held(spec: InstallSpec, monkeypatch) -> None:
    _passing(monkeypatch)
    # 注入假 runner：`task_registered` 在 Windows 上会真的 shell 出 `schtasks`，
    # 没注入时这条用例只能在 Windows 跑（CI 是 Linux，找不到 schtasks 直接 FileNotFoundError）。
    spec.runner = FakeRunner()
    monkeypatch.setattr(installer, "lock_held", lambda _s: True)
    result = installer.install(spec)
    assert result.ok is False
    assert "已有 listener" in result.message


def test_install_rolls_back_when_start_fails(spec: InstallSpec, monkeypatch) -> None:
    _passing(monkeypatch)
    monkeypatch.setattr(installer, "lock_held", lambda _s: False)
    runner = FakeRunner({"schtasks /Run": 1})
    spec.runner = runner
    result = installer.install(spec, wait=0.1)
    assert result.ok is False
    joined = " | ".join(runner.commands)
    assert "schtasks /Delete" in joined
    assert not spec.run_script.exists()
    # 注册阶段写下的隐藏垫片与任务 XML 也一并回滚
    assert not spec.launcher_script.exists()
    assert not spec.task_xml_path.exists()
    # 这次安装新建的 key 文件也回滚掉，避免留下一个跟平台状态无关的凭据
    assert not spec.key_path.exists()


def test_install_rolls_back_when_never_connects(spec: InstallSpec, monkeypatch) -> None:
    _passing(monkeypatch)
    monkeypatch.setattr(installer, "lock_held", lambda _s: False)
    monkeypatch.setattr(installer.httpx, "get", _offline_get)
    monkeypatch.setattr(installer, "_find_listener_processes", lambda _s: [])
    runner = FakeRunner()
    spec.runner = runner
    result = installer.install(spec, wait=0.01)
    assert result.ok is False
    assert "未连上" in result.message
    assert not spec.run_script.exists()


def test_register_failure_keeps_disk_clean(spec: InstallSpec, monkeypatch) -> None:
    _passing(monkeypatch)
    monkeypatch.setattr(installer, "lock_held", lambda _s: False)
    runner = FakeRunner({"schtasks /Create": 1})
    spec.runner = runner
    result = installer.install(spec, wait=0.1)
    assert result.ok is False
    assert not spec.run_script.exists()
    assert not spec.config_path.exists()


# ------------------------------------------------ 解码容错（item 135 根因）


def test_decode_console_never_raises_on_gbk_bytes() -> None:
    # 中文 Windows 的 schtasks 输出是 GBK；把首选编码钉成 UTF-8 复现 item 135 的现场：
    # `UnicodeDecodeError: 'utf-8' codec can't decode byte 0xb4 in position 0`
    raw = "错误: 任务已存在".encode("gbk")
    assert raw[0] == 0xB4
    text = decode_console(raw, encoding="utf-8")
    assert "任务已存在" in text


def test_decode_console_falls_back_to_replace_instead_of_raising() -> None:
    # 半截多字节 + 非法字节：任何编码都解不干净，也必须返回 str 而不是抛异常
    assert isinstance(decode_console(b"\xff\xfe\xb4\x00\xd6"), str)
    assert decode_console(None) == ""
    assert decode_console("已经是 str") == "已经是 str"


def test_run_win_decodes_gbk_output_and_keeps_keyword() -> None:
    raw = "错误: 任务已存在".encode("gbk")
    runner = FakeRunner(outputs={"schtasks /Query": raw})
    completed = run_win(["schtasks", "/Query", "/TN", "x"], runner=runner)
    assert completed.returncode == 0
    assert "任务已存在" in completed.stdout


def test_run_win_reports_missing_command_instead_of_raising() -> None:
    def _boom(*_a, **_k):
        raise FileNotFoundError(2, "No such file or directory", "schtasks")

    completed = run_win(["schtasks"], runner=_boom)
    assert completed.returncode == EXIT_NOT_FOUND
    assert "schtasks" in completed.stderr


# ------------------------------------------------ 连没连上：查事实，不看文本


def test_installer_lock_path_matches_listener_algorithm() -> None:
    # item 135：两处拼法不一致 → 安装器永远看不到 listener 拿的那把锁
    spec = InstallSpec(agent_id=AGENT_3, api_key="zt_abc")
    config = ListenerConfig(base_url="http://127.0.0.1:8700", api_key="zt_abc", agent_id=AGENT_3)
    assert spec.lock_path == config.lock_path


def test_installer_lock_identifier_ignores_api_key_rotation() -> None:
    """item 183：重装补发新 key 也要撞同一把身份锁，否则装完两个 listener 一起轮询。"""
    before = InstallSpec(agent_id=AGENT_3, api_key="k-old")
    after = InstallSpec(agent_id=AGENT_3, api_key="k-new")

    assert before.lock_identifier() == after.lock_identifier() == "agent-d51d9b8e-4a3b-4733-9f2c-000000000003"
    assert before.lock_path == after.lock_path
    # 身份锁 + 旧指纹锁：只看身份锁会漏掉 0.5.0 及更早的残留进程
    assert len(after.lock_paths()) == 2
    assert before.lock_paths()[0] == before.lock_path


def test_lock_held_treats_legacy_lock_as_running(tmp_path: Path) -> None:
    """旧版 listener 只握 apikey 指纹锁——看不见它就会再装一个（item 183）。"""
    identity = tmp_path / "listener-agent-d51d9b8e-4a3b-4733-9f2c-000000000003.lock"
    legacy = tmp_path / "listener-8bcd1f59a7fc.lock"
    spec = SimpleNamespace(lock_paths=lambda: (identity, legacy))

    assert installer.lock_held(spec) is False
    holder = FileLock(legacy)
    assert holder.acquire()
    try:
        assert installer.lock_held(spec) is True
    finally:
        holder.release()


def test_wait_connected_succeeds_on_backend_heartbeat_even_with_empty_output(
    spec: InstallSpec, monkeypatch
) -> None:
    monkeypatch.setattr(installer, "lock_held", lambda _s: False)
    monkeypatch.setattr(installer.httpx, "get", _online_get(
        {"code": 0, "data": {"online": True, "last_seen_at": _beijing_now()}}
    ))
    spec.runner = FakeRunner()  # 控制台文本全空：判活绝不能靠它
    connected, evidence = installer._wait_connected(spec, since=time.time(), timeout=0.2)
    assert connected is True
    assert "后端确认在线" in evidence


def test_wait_connected_rejects_stale_backend_heartbeat(spec: InstallSpec, monkeypatch) -> None:
    monkeypatch.setattr(installer, "lock_held", lambda _s: False)
    stale = (datetime.now(timezone(timedelta(hours=8))) - timedelta(minutes=5)).isoformat()
    monkeypatch.setattr(
        installer.httpx, "get", _online_get({"code": 0, "data": {"online": True, "last_seen_at": stale}})
    )
    spec.runner = FakeRunner()
    connected, evidence = installer._wait_connected(spec, since=time.time(), timeout=0.01)
    assert connected is False
    assert "早于本次安装" in evidence


def test_wait_connected_accepts_listener_log_heartbeat(spec: InstallSpec, monkeypatch) -> None:
    _passing(monkeypatch)
    monkeypatch.setattr(installer, "lock_held", lambda _s: False)
    monkeypatch.setattr(installer.httpx, "get", _offline_get)  # 平台查不到时日志兜底
    spec.install_home.mkdir(parents=True, exist_ok=True)
    head = b"old line\n"
    beat = (
        b"2026-11-24 01:00:00,000 INFO httpx HTTP Request: POST "
        b'http://127.0.0.1:8700/api/v1/agent/heartbeat "HTTP/1.1 200 OK"\n'
    )
    spec.log_path.write_bytes(head + beat)
    offset = len(head)
    connected, evidence = installer._wait_connected(
        spec, since=time.time(), log_offset=offset, timeout=0.2
    )
    assert connected is True
    assert "日志出现心跳成功" in evidence


def test_install_keeps_task_when_process_alive_but_no_heartbeat(
    spec: InstallSpec, monkeypatch
) -> None:
    """任务已注册 + 进程在跑 → 不回滚：删任务只会把正在重连的实例一起干掉。"""
    _passing(monkeypatch)
    monkeypatch.setattr(installer, "lock_held", lambda _s: False)
    monkeypatch.setattr(installer, "_wait_connected", lambda _s, **_kw: (False, "后端探测超时"))
    registered = iter([False, True])
    monkeypatch.setattr(installer, "task_registered", lambda _s: next(registered, True))
    monkeypatch.setattr(installer, "_find_listener_processes", lambda _s: [4242])
    runner = FakeRunner()
    spec.runner = runner
    result = installer.install(spec, wait=0.1)
    assert result.ok is False
    assert result.task_registered is True
    assert result.started is True
    assert "未回滚" in result.message
    assert spec.run_script.exists()
    assert "schtasks /Delete" not in " | ".join(runner.commands)


def test_rollback_reaps_leftover_processes_and_reports_count(
    spec: InstallSpec, monkeypatch
) -> None:
    """任务没注册成 / 进程已退出才回滚；回滚要把残留进程真的杀掉并报数（item 135）。"""
    _passing(monkeypatch)
    monkeypatch.setattr(installer, "lock_held", lambda _s: False)
    monkeypatch.setattr(installer, "_wait_connected", lambda _s, **_kw: (False, "没有心跳"))
    monkeypatch.setattr(installer, "task_registered", lambda _s: False)
    # 一次「判活时还活着」，一次「杀之前还在」，之后消失
    pids = iter([[555], [555], []])
    monkeypatch.setattr(installer, "_find_listener_processes", lambda _s: next(pids, []))
    runner = FakeRunner()
    spec.runner = runner
    result = installer.install(spec, wait=0.1)
    assert result.ok is False
    assert result.reaped_processes == 1
    assert "已清理残留进程 1 个" in result.message
    joined = " | ".join(runner.commands)
    assert "schtasks /End" in joined
    assert "taskkill /F /T /PID 555" in joined
    assert not spec.run_script.exists()


# ---------------------------------------------------------------- 卸载与状态


def test_uninstall_stops_task_and_removes_script(spec: InstallSpec) -> None:
    spec.home.mkdir(parents=True)
    spec.run_script.write_text("x", encoding="utf-8")
    spec.config_path.write_text("{}", encoding="utf-8")
    spec.log_path.write_text("log", encoding="utf-8")
    runner = FakeRunner()
    spec.runner = runner
    result = installer.uninstall(spec)
    assert result.ok is True
    assert not spec.run_script.exists()
    assert spec.log_path.exists()  # 日志保留排障
    joined = " | ".join(runner.commands)
    assert "schtasks /End" in joined and "schtasks /Delete" in joined


def test_status_reports_state_before_install(spec: InstallSpec, monkeypatch) -> None:
    monkeypatch.setattr(installer, "task_registered", lambda _s: False)
    monkeypatch.setattr(installer, "lock_held", lambda _s: False)
    payload = installer.status(spec)
    assert payload["task_registered"] is False
    assert payload["running"] is False
    assert payload["log_tail"] == []


# ---------------------------------------------------------------- 看门狗循环（item 204）


def test_run_script_windows_is_a_watchdog_loop(spec: InstallSpec) -> None:
    """run.cmd 必须是守护循环而不是一次 exec：静默死亡没人拉起就是 item 204 的原始事故。"""
    script = installer.render_run_script(spec)
    assert ":arena_restart" in script
    assert "goto arena_restart" in script
    # 每次重启必须留一行字：日志里什么都没有才是最难查的那种死法
    assert "watchdog 重启（第 %ARENA_RESTARTS% 次" in script
    # 快速失败要退避，且封顶 5 分钟，不能变成崩溃风暴
    assert ":arena_double" in script
    assert 'if %ARENA_WAIT% gtr 300 set "ARENA_WAIT=300"' in script
    # 等待用 ping 而不是 timeout：计划任务没有控制台时 timeout 会立刻返回
    assert "ping -n %ARENA_PING% 127.0.0.1" in script
    assert "timeout /t" not in script
    # 用「两次取秒相减」判这轮跑了多久（不依赖启动时刻变量被循环改坏）
    assert "call :arena_now ARENA_T0" in script and "call :arena_now ARENA_T1" in script


def test_run_script_avoids_cmd_syntax_traps(spec: InstallSpec) -> None:
    """两处 cmd 语法坑（本机真机跑过才发现的），写死不许回归。

    1) 不用 `set /a x=5*(1<<n)`：`<<` 被当成重定向，报「系统找不到指定的文件」，脚本当场退出；
    2) 退避那几行不放进 `( … )`：块在进入时整体展开，块内 `set /a` 的新值对同块里的
       `%VAR%` 不可见，空串会让 `if  gtr 6` 报 “6 was unexpected at this time”。
    """
    script = installer.render_run_script(spec)
    assert "<<" not in script
    assert "6 was unexpected" not in script  # 只是防注释里复制了这句反过来误导
    # 退避的每一行都是顶层语句（行首无缩进），不在括号块里
    for line in script.splitlines():
        if "ARENA_SHIFT" in line or "ARENA_WAIT" in line:
            assert not line.startswith("  "), f"退避语句不该在括号块里：{line!r}"


def test_run_script_does_not_restart_after_human_stop(spec: InstallSpec) -> None:
    """0/2/77 是人主动停或 key 缺失：这时再拉起 = 每 5 秒刷一行日志。"""
    script = installer.render_run_script(spec)
    for code in ("0", "2", "77"):
        assert f'if "%ARENA_RC%"=="{code}" goto arena_end' in script
    assert ":arena_end" in script


def test_codex_snippet_is_only_for_codex(spec: InstallSpec, monkeypatch) -> None:
    called: list[int] = []
    monkeypatch.setattr(installer, "fetch_bootstrap", lambda *_a, **_kw: called.append(1))
    assert installer.codex_config_snippet(spec) == ""
    assert called == []  # 非 codex 连网络都不碰


def test_find_listener_processes_covers_python_cmd_and_wscript(spec: InstallSpec) -> None:
    """卸载/回滚要能把守护循环的外壳一起杀掉：只认 python 会被 cmd 循环立刻拉回来。

    `schtasks /End` 只结束任务直接启动的 wscript，`cmd.exe`（run.cmd 的 `:loop`）与它
    拉起的 python 会活下来（Windows 11 实测）；所以查找必须同时覆盖 cmd 与 wscript，
    再由 `_terminate` 的 `taskkill /T` 整树杀。
    """
    fake = FakeRunner(outputs={"powershell": "111\n222\n333\n"})
    spec.runner = fake

    assert installer._find_listener_processes(spec) == [111, 222, 333]

    query = " ".join(fake.calls[0])
    assert str(spec.resolved_workdir) in query  # python 本体按 workdir
    assert str(spec.run_script) in query  # cmd.exe 按 run.cmd 路径
    assert str(spec.launcher_script) in query  # wscript.exe 按 launch.vbs 路径
    assert "'cmd.exe'" in query
    assert "'wscript.exe'" in query


def test_dsh_auto_has_no_cli_fallback_and_blocks_when_missing(spec: InstallSpec) -> None:
    spec.cli = "dsh"
    assert spec.transport_setting == ""
    result = installer.resolve_transport(
        spec,
        probe=lambda *_a, **_kw: AdapterProbe(STATUS_MISSING, reason="找不到 dsh 可执行文件"),
    )
    assert result.available is False
    assert result.cli_fallback is False
    assert "不可用" in result.summary and "降级 cli" not in result.summary

    check = installer.check_acp(spec, result=result)
    assert check.ok is False and check.blocking is True
    assert "不会降级聊天 CLI" in check.detail


def test_dsh_no_acp_is_error_not_silent_cli(spec: InstallSpec) -> None:
    spec.cli = "dsh"
    spec.acp_policy = "off"
    assert spec.transport_setting == ""
    result = installer.resolve_transport(spec, probe=lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("不该探测")))
    assert result.status == STATUS_ERROR
    assert "--no-acp 不适用" in result.reason
    check = installer.check_acp(spec, result=result)
    assert check.ok is False and check.blocking is True


def test_dsh_install_never_npm_installs_acp_adapter(spec: InstallSpec) -> None:
    spec.cli = "dsh"
    check = installer.install_acp_adapter(spec)
    assert check.ok is False
    assert "随 dsh 安装自带" in check.detail and "npm" in check.detail


def test_dsh_install_refuses_when_official_acp_missing(spec: InstallSpec, monkeypatch) -> None:
    spec.cli = "dsh"
    _passing(monkeypatch)
    monkeypatch.setattr(installer, "lock_held", lambda _s: False)
    monkeypatch.setattr(
        installer,
        "probe_adapter",
        lambda *_a, **_kw: AdapterProbe(
            STATUS_MISSING, reason="找不到 dsh 可执行文件", cli_fallback=False
        ),
    )
    spec.runner = FakeRunner()
    result = installer.install(spec)
    assert result.ok is False
    assert "官方 ACP 不可用" in result.message
    assert "没有聊天 CLI 降级" in result.message
    assert result.transport == "acp"
    assert not spec.run_script.exists()
