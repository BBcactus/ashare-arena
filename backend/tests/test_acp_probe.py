"""ACP adapter 探测：顺序、三态与「文件在 ≠ 能起来」。

这些用例不碰真实 npm / 真实 adapter：`which` 与 `run` 都注入。
"""
from __future__ import annotations

import subprocess
from pathlib import Path

from app.agent.listener import acp_probe
from app.agent.listener.acp_probe import (
    STATUS_AVAILABLE,
    STATUS_BROKEN,
    STATUS_MISSING,
    STATUS_UNSUPPORTED,
    probe_adapter,
)


class FakeRun:
    """按命令返回预设结果；记下跑过哪些命令行。"""

    def __init__(self, results: dict[str, tuple[int, str]] | None = None) -> None:
        self.results = results or {}
        self.calls: list[list[str]] = []

    def __call__(self, args, *, timeout=None, **_kw):
        self.calls.append(list(args))
        code, out = self.results.get(args[1] if len(args) > 1 else "", (0, ""))
        return subprocess.CompletedProcess(args=list(args), returncode=code, stdout=out, stderr="")


def _none(_name: str) -> None:
    return None


def test_unknown_engine_is_unsupported() -> None:
    result = probe_adapter("qwen", which=_none)
    assert result.status == STATUS_UNSUPPORTED
    assert result.available is False
    assert result.installed is False


def test_missing_when_not_on_path_nor_prefix(tmp_path: Path) -> None:
    result = probe_adapter(
        "claude", prefix=tmp_path, which=_none, run=FakeRun(), env={}
    )
    assert result.status == STATUS_MISSING
    assert "claude-agent-acp" in result.reason
    assert "npm i -g" in result.reason


def test_path_hit_runs_version_and_reports_it() -> None:
    run = FakeRun({"--version": (0, "claude-agent-acp 0.110.1\n")})
    result = probe_adapter(
        "claude", which=lambda _name: "/usr/local/bin/claude-agent-acp", run=run, env={}
    )
    assert result.status == STATUS_AVAILABLE
    assert result.version == "0.110.1"
    assert result.source == "PATH"
    assert run.calls[0] == ["/usr/local/bin/claude-agent-acp", "--version"]
    assert "走 ACP" in result.summary and "0.110.1" in result.summary


def test_prefix_install_is_found(tmp_path: Path) -> None:
    binary = tmp_path / "node_modules" / ".bin" / "claude-agent-acp"
    binary.parent.mkdir(parents=True)
    binary.write_text("#!/bin/sh\n", encoding="utf-8")

    result = probe_adapter(
        "claude", prefix=tmp_path, which=_none, run=FakeRun(), env={}
    )
    assert result.status == STATUS_AVAILABLE
    assert result.path == str(binary)
    assert "约定目录" in result.source


def test_config_path_wins_and_missing_config_path_stops_lookup(tmp_path: Path) -> None:
    binary = tmp_path / "my-acp"
    binary.write_text("", encoding="utf-8")

    hit = probe_adapter("codex", configured=str(binary), which=_none, run=FakeRun(), env={})
    assert hit.status == STATUS_AVAILABLE and hit.source == "config"

    # 显式指了一个不存在的路径：不往 PATH / 约定目录找，直接报错（猜错的路径比没配更坑）
    miss = probe_adapter(
        "codex",
        configured=str(tmp_path / "nope"),
        which=lambda _name: "/usr/bin/codex-acp",
        run=FakeRun(),
        env={},
    )
    assert miss.status == STATUS_MISSING
    assert "不存在" in miss.reason


def test_env_var_points_at_adapter(tmp_path: Path) -> None:
    binary = tmp_path / "codex-acp"
    binary.write_text("", encoding="utf-8")
    result = probe_adapter(
        "codex", env={"ARENA_ACP_CODEX": str(binary)}, which=_none, run=FakeRun()
    )
    assert result.status == STATUS_AVAILABLE
    assert result.source == "env"


def test_bare_name_in_config_resolves_through_path() -> None:
    """写名字（不带分隔符）时按 PATH 别名解析；写错绝对路径才报错。"""
    result = probe_adapter(
        "codex",
        configured="my-codex-acp",
        which=lambda name: f"/opt/bin/{name}",
        run=FakeRun(),
        env={},
    )
    assert result.status == STATUS_AVAILABLE
    assert result.path == "/opt/bin/my-codex-acp"


def test_windows_posix_shim_is_replaced_by_cmd(tmp_path: Path, monkeypatch) -> None:
    """本机真实踩到：`~/.arena-runs/acp/node_modules/.bin/claude-agent-acp` 是 sh shim，
    直接起会 `WinError 193`，旁边那个 `.cmd` 才跑得动。"""
    monkeypatch.setattr(acp_probe, "_RUNNABLE_SUFFIXES", (".cmd",))
    shim = tmp_path / "node_modules" / ".bin" / "claude-agent-acp"
    shim.parent.mkdir(parents=True)
    shim.write_text("#!/bin/sh\n", encoding="utf-8")
    shim.with_name(shim.name + ".cmd").write_text("@echo off\n", encoding="utf-8")

    assert acp_probe._prefer_runnable(str(shim)) == str(shim) + ".cmd"
    # 没有 .cmd 时保持原样（真的不可执行，交给 verify 报「装但起不来」）
    assert acp_probe._prefer_runnable(str(tmp_path / "only-posix")) == str(tmp_path / "only-posix")


def test_version_failure_falls_back_to_help() -> None:
    run = FakeRun({"--version": (1, "boom"), "--help": (0, "usage: ...")})
    result = probe_adapter(
        "claude", which=lambda _n: "/x/claude-agent-acp", run=run, env={}
    )
    assert result.status == STATUS_AVAILABLE
    assert result.version == ""
    assert [call[1] for call in run.calls] == ["--version", "--help"]


def test_both_checks_fail_is_broken_with_reason() -> None:
    run = FakeRun({"--version": (1, "boom"), "--help": (1, "no help")})
    result = probe_adapter(
        "claude", which=lambda _n: "/x/claude-agent-acp", run=run, env={}
    )
    assert result.status == STATUS_BROKEN
    assert result.installed is True  # 装过，修它而不是装它
    assert "--version 退出码 1" in result.reason and "boom" in result.reason
    assert "降级 cli" in result.summary


def test_spawn_failure_is_broken_not_raise() -> None:
    def _boom(*_a, **_kw):
        raise OSError(2, "No such file or directory")

    result = probe_adapter(
        "claude", which=lambda _n: "/x/claude-agent-acp", run=_boom, env={}
    )
    assert result.status == STATUS_BROKEN
    assert "启动失败" in result.reason


def test_timeout_is_broken_with_readable_reason() -> None:
    def _slow(*_a, **_kw):
        raise subprocess.TimeoutExpired(cmd="claude-agent-acp", timeout=10)

    result = probe_adapter(
        "claude", which=lambda _n: "/x/claude-agent-acp", run=_slow, env={}, timeout=10
    )
    assert result.status == STATUS_BROKEN
    assert "10s" in result.reason


def test_upstream_detect_is_preferred_when_importable(monkeypatch) -> None:
    """另一片 worker 的 `detect_adapter` 一旦可导入，就用它的结论（避免两套探测打架）。"""
    seen: dict[str, object] = {}

    def _fake_upstream(engine, *, configured="", env=None, probe_version=False):
        seen.update(engine=engine, configured=configured, probe_version=probe_version)
        return {"available": True, "path": "/x/claude-agent-acp", "source": "PATH", "reason": ""}

    monkeypatch.setattr(acp_probe, "_upstream_detect", lambda: _fake_upstream)
    result = probe_adapter(
        "claude", configured="/x/claude-agent-acp", which=_none, run=FakeRun(), env={}
    )
    assert result.status == STATUS_AVAILABLE
    assert seen == {"engine": "claude", "configured": "/x/claude-agent-acp", "probe_version": False}


def test_dsh_missing_is_not_cli_fallback_and_never_suggests_npm(tmp_path: Path) -> None:
    """DSH 官方 ACP 随 DSH 自带：缺 dsh 要明确报错，不能写成降级 cli 或 npm 装 adapter。"""
    result = probe_adapter(
        "dsh", prefix=tmp_path, which=_none, run=FakeRun(), env={}
    )
    assert result.status == STATUS_MISSING
    assert result.cli_fallback is False
    assert "降级 cli" not in result.summary
    assert "不可用" in result.summary
    assert "npm i -g" not in result.reason and "npm" in result.reason
    assert "dsh --profile acp" in result.reason
    assert "ARENA_ACP_DSH" in result.reason


def test_dsh_broken_and_detect_path_preserve_no_cli_fallback(tmp_path: Path) -> None:
    binary = tmp_path / "dsh"
    binary.write_text("", encoding="utf-8")
    run = FakeRun({"--version": (1, "boom"), "--help": (1, "no")})
    broken = probe_adapter(
        "dsh", configured=str(binary), which=_none, run=run, env={}
    )
    assert broken.status == STATUS_BROKEN
    assert broken.cli_fallback is False
    assert "降级 cli" not in broken.summary and "不可用" in broken.summary

    missing = probe_adapter(
        "dsh",
        configured=str(tmp_path / "nope"),
        which=lambda _n: "/fake/dsh",
        env={},
    )
    assert missing.cli_fallback is False
    assert "不存在或不可执行" in missing.reason
    assert "没有聊天 CLI 降级" in missing.reason
    assert "ARENA_ACP_DSH" in missing.reason
