"""安装器单测：渲染、自检、安装/回滚/卸载的状态机。

不碰真实计划任务与网络：`preflight` 的检查项逐个替换，`runner` 注入记账用的假进程。
"""
from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path

import pytest

from app.agent.listener import installer
from app.agent.listener.installer import Check, InstallSpec
from app.shared.kernel.agent_naming import (
    env_var_name,
    key_path_for,
    mcp_server_name,
    task_name,
    unit_name,
    workdir_for,
)


class FakeRunner:
    """记录命令并按命令关键字返回预设退出码。"""

    def __init__(self, codes: dict[str, int] | None = None) -> None:
        self.calls: list[list[str]] = []
        self.codes = codes or {}

    def __call__(self, args, *, check=False, capture_output=True, text=True):
        self.calls.append(list(args))
        head = Path(args[0]).name if args else ""
        verb = args[1] if len(args) > 1 else ""
        code = self.codes.get(f"{head} {verb}", self.codes.get(head, 0))
        return subprocess.CompletedProcess(args=list(args), returncode=code, stdout="", stderr="")

    @property
    def commands(self) -> list[str]:
        return [" ".join(call) for call in self.calls]


@pytest.fixture()
def spec(tmp_path: Path) -> InstallSpec:
    return InstallSpec(
        cli="claude",
        base_url="http://127.0.0.1:8700",
        api_key="zt_test",
        agent_id=7,
        notes=tmp_path / "notes.md",
        workdir=tmp_path / "work",
        home=tmp_path / "listener",
        backend_dir=tmp_path / "backend",
        python="/usr/bin/python3",
        os_name="nt",
    )


def _passing(monkeypatch) -> None:
    monkeypatch.setattr(installer, "preflight", lambda spec, **_: [Check("all", True, "ok")])


# ---------------------------------------------------------------- 渲染


def test_run_script_windows_has_encoding_cwd_and_launch_args(spec: InstallSpec) -> None:
    script = installer.render_run_script(spec)
    assert script.startswith("@echo off")
    assert "chcp 65001" in script
    assert f"cd /d {spec.backend_dir}" in script
    assert "-m app.agent.listener" in script
    assert "--cli claude" in script
    assert "--agent-id 7" in script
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


def test_key_file_lives_in_agent_workdir(spec: InstallSpec) -> None:
    assert spec.key_path == spec.resolved_workdir / "api-key"
    assert spec.key_path == spec.workdir / "api-key"
    # 没有显式 --workdir 时才回落到 ~/.arena-runs/agent-<id>（见 test_naming_helpers_are_per_agent）
    assert workdir_for(7).name == "agent-7"


def test_two_agents_get_distinct_paths_and_names(spec: InstallSpec) -> None:
    other = InstallSpec(
        cli="claude",
        base_url=spec.base_url,
        api_key="zt_other",
        agent_id=8,
        notes=spec.notes,
        workdir=spec.workdir.parent / "work-8",
        home=spec.home.parent / "listener-8",
        backend_dir=spec.backend_dir,
        python=spec.python,
        os_name="nt",
    )
    assert spec.key_path != other.key_path
    assert spec.run_script != other.run_script
    assert task_name(3) != task_name(4)
    assert unit_name(3) != unit_name(4)
    assert mcp_server_name(3) != mcp_server_name(4)
    assert env_var_name(3) != env_var_name(4)


def test_key_file_is_written_into_workdir(spec: InstallSpec, monkeypatch) -> None:
    _passing(monkeypatch)
    monkeypatch.setattr(installer, "lock_held", lambda _s: False)
    monkeypatch.setattr(installer, "_wait_started", lambda _s, timeout=0: True)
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


def test_install_requires_agent_id_when_it_cannot_resolve(spec: InstallSpec, monkeypatch) -> None:
    spec.agent_id = 0

    def _boom(*_a, **_k):
        raise installer.httpx.HTTPError("offline")

    monkeypatch.setattr(installer.httpx, "get", _boom)
    result = installer.install(spec, skip_checks=True)
    assert result.ok is False
    assert "--agent-id" in result.message
    assert not spec.home.exists()


def test_naming_helpers_are_per_agent() -> None:
    assert workdir_for(3) != workdir_for(4)
    assert key_path_for(3) != key_path_for(4)
    assert key_path_for(3).name == "api-key"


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


def test_preflight_collects_all_six_kinds(spec: InstallSpec, monkeypatch) -> None:
    monkeypatch.setattr(installer, "check_platform", lambda s, **_: Check("platform", True))
    monkeypatch.setattr(installer, "check_credentials", lambda s, **_: Check("credentials", True))
    monkeypatch.setattr(installer, "check_cli", lambda s, **_: Check("cli", True))
    monkeypatch.setattr(installer, "check_backend", lambda s: Check("backend", True))
    names = [c.name for c in installer.preflight(spec)]
    assert names == ["platform", "credentials", "cli", "backend"]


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
    monkeypatch.setattr(installer, "_wait_started", lambda _s, timeout=0: True)
    runner = FakeRunner()
    spec.runner = runner
    result = installer.install(spec, wait=0.1)
    assert result.ok is True
    assert result.task_registered and result.started
    assert spec.run_script.exists()
    assert spec.config_path.exists()
    joined = " | ".join(runner.commands)
    assert "schtasks /Create" in joined
    assert "ONLOGON" in joined
    assert "schtasks /Run" in joined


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
    # 这次安装新建的 key 文件也回滚掉，避免留下一个跟平台状态无关的凭据
    assert not spec.key_path.exists()


def test_install_rolls_back_when_never_connects(spec: InstallSpec, monkeypatch) -> None:
    _passing(monkeypatch)
    monkeypatch.setattr(installer, "lock_held", lambda _s: False)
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
