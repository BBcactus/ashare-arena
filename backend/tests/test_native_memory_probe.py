"""原生记忆三态探测：只读事实、缺失即未知、不泄露配置/密钥、不按客户端名猜。"""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

from app.agent.application.session_settings import GetSessionPolicy
from app.agent.domain.native_memory import (
    UNKNOWN_NATIVE_MEMORY_REASON,
    normalize_native_memory,
    unknown_native_memory,
)
from app.agent.listener import native_memory_probe
from app.agent.listener.native_memory_probe import (
    clear_native_memory_cache,
    probe_native_memory,
)


def _write_claude_settings(home: Path, data: object) -> None:
    path = home / ".claude" / "settings.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


def test_normalize_native_memory_defaults_and_rejects_contradictions() -> None:
    assert normalize_native_memory(None) == unknown_native_memory()
    assert normalize_native_memory({})["supported"] == "unknown"
    assert normalize_native_memory({"supported": "bogus", "enabled": "on"}) == {
        "supported": "unknown",
        "enabled": "unknown",
        "reason": UNKNOWN_NATIVE_MEMORY_REASON,
    }
    # 不支持却「已启用」是自相矛盾的自述，不能进展示
    assert normalize_native_memory(
        {"supported": "unsupported", "enabled": "enabled", "reason": "x"}
    ) == {"supported": "unknown", "enabled": "unknown", "reason": "x"}
    assert normalize_native_memory(
        {"supported": "supported", "enabled": "disabled", "reason": " "}
    ) == {"supported": "supported", "enabled": "disabled", "reason": "适配器未提供原因"}
    assert len(normalize_native_memory({"reason": "x" * 500})["reason"]) == 160


def test_probe_claude_reads_explicit_settings_without_leaking_values(tmp_path: Path) -> None:
    _write_claude_settings(
        tmp_path,
        {"autoMemoryEnabled": True, "apiKey": "sk-super-secret-value"},
    )
    enabled = probe_native_memory("claude", env={}, home=tmp_path)
    assert enabled["supported"] == "supported"
    assert enabled["enabled"] == "enabled"
    assert "sk-super-secret-value" not in json.dumps(enabled, ensure_ascii=False)

    _write_claude_settings(tmp_path, {"autoMemoryEnabled": False})
    disabled = probe_native_memory("claude", env={}, home=tmp_path)
    assert disabled["supported"] == "supported"
    assert disabled["enabled"] == "disabled"

    # 关闭环境变量优先级最高；即使设置写 true 也如实报 disabled
    _write_claude_settings(tmp_path, {"autoMemoryEnabled": True})
    env_off = probe_native_memory(
        "claude", env={"CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1"}, home=tmp_path
    )
    assert env_off["supported"] == "supported"
    assert env_off["enabled"] == "disabled"

    _write_claude_settings(
        tmp_path,
        {"env": {"CLAUDE_CODE_DISABLE_AUTO_MEMORY": "true"}, "autoMemoryEnabled": True},
    )
    settings_env_off = probe_native_memory("claude", env={}, home=tmp_path)
    assert settings_env_off["enabled"] == "disabled"


def test_probe_claude_unknown_when_no_verifiable_setting(tmp_path: Path) -> None:
    missing = probe_native_memory("claude", env={}, home=tmp_path)
    assert missing == unknown_native_memory("未找到 Claude 用户设置文件，无法确认原生记忆开关")

    _write_claude_settings(tmp_path, {"theme": "dark"})
    unspecified = probe_native_memory("claude", env={}, home=tmp_path)
    assert unspecified["supported"] == "unknown"
    assert unspecified["enabled"] == "unknown"
    assert "未显式声明 autoMemoryEnabled" in unspecified["reason"]

    _write_claude_settings(tmp_path, {"autoMemoryDirectory": "/tmp/somewhere"})
    directory_only = probe_native_memory("claude", env={}, home=tmp_path)
    assert directory_only["supported"] == "unknown"
    assert directory_only["enabled"] == "unknown"
    assert "/tmp/somewhere" not in json.dumps(directory_only)

    path = tmp_path / ".claude" / "settings.json"
    path.write_text("{not json", encoding="utf-8")
    broken = probe_native_memory("claude", env={}, home=tmp_path)
    assert broken["supported"] == "unknown"
    assert "不可读或无法解析" in broken["reason"]


def test_probe_codex_parses_features_list_and_never_modifies(monkeypatch) -> None:
    calls: list[list[str]] = []

    def fake_which(name: str) -> str | None:
        return "/fake/codex" if name == "codex" else None

    def make_runner(stdout: str, returncode: int = 0):
        def runner(args, **kwargs):
            calls.append(list(args))
            assert kwargs["capture_output"] is True
            assert kwargs["check"] is False
            return SimpleNamespace(returncode=returncode, stdout=stdout, stderr="")

        return runner

    monkeypatch.setattr(native_memory_probe.shutil, "which", fake_which)
    monkeypatch.setattr(native_memory_probe, "_CACHE", {})

    disabled = probe_native_memory(
        "codex",
        runner=make_runner(
            "chronicle under development false\n"
            "external_agent_memory_import stable true\n"
            "memories stable false\n"
        ),
        use_cache=False,
    )
    assert disabled["supported"] == "supported"
    assert disabled["enabled"] == "disabled"
    assert calls[-1] == ["/fake/codex", "features", "list"]

    enabled = probe_native_memory(
        "codex", runner=make_runner("memories stable true\n"), use_cache=False
    )
    assert enabled["supported"] == "supported"
    assert enabled["enabled"] == "enabled"

    failed = probe_native_memory(
        "codex", runner=make_runner("", returncode=2), use_cache=False
    )
    assert failed["supported"] == "unknown"
    assert failed["enabled"] == "unknown"

    no_line = probe_native_memory(
        "codex",
        runner=make_runner("external_agent_memory_import stable true\n"),
        use_cache=False,
    )
    assert no_line["supported"] == "unknown"

    def raising_runner(args, **kwargs):
        raise OSError("boom")

    error = probe_native_memory("codex", runner=raising_runner, use_cache=False)
    assert error["supported"] == "unknown"


def test_probe_unknown_cli_and_cache(monkeypatch) -> None:
    assert probe_native_memory("dsh", use_cache=False)["supported"] == "unknown"
    assert probe_native_memory(None, use_cache=False)["enabled"] == "unknown"
    assert probe_native_memory("claude-code", use_cache=False)["supported"] == "unknown"

    calls = 0
    runs = 0

    def flaky_which(name: str) -> str | None:
        nonlocal calls
        calls += 1
        return "/fake/codex" if name == "codex" else None

    def fake_run(args, **kwargs):
        nonlocal runs
        runs += 1
        assert args == ["/fake/codex", "features", "list"]
        return SimpleNamespace(returncode=0, stdout="memories stable false\n", stderr="")

    monkeypatch.setattr(native_memory_probe.shutil, "which", flaky_which)
    monkeypatch.setattr(native_memory_probe.subprocess, "run", fake_run)
    clear_native_memory_cache()
    first = probe_native_memory("codex")
    monkeypatch.setattr(
        native_memory_probe.subprocess,
        "run",
        lambda args, **kwargs: SimpleNamespace(
            returncode=0, stdout="memories stable true\n", stderr=""
        ),
    )
    second = probe_native_memory("codex")
    assert first["enabled"] == "disabled"
    assert second == first
    assert calls == 1
    assert runs == 1
    clear_native_memory_cache()


class _FakeRepo:
    async def get_session_settings(self, *, agent_id):
        return {"policy": {}, "reuse_enabled": True, "last_switch": None}


async def test_session_policy_projects_observed_native_memory() -> None:
    repo = _FakeRepo()
    agent_id = uuid4()
    unknown = await GetSessionPolicy(repo).execute(agent_id=agent_id, cli="claude")
    assert unknown["capabilities"]["native_memory"]["supported"] == "unknown"

    reported = await GetSessionPolicy(repo).execute(
        agent_id=agent_id,
        cli="claude",
        observed={
            "transport": "cli",
            "native_memory": {
                "supported": "supported",
                "enabled": "disabled",
                "reason": "Claude 设置 autoMemoryEnabled=false",
            },
        },
    )
    assert reported["capabilities"]["native_memory"] == {
        "supported": "supported",
        "enabled": "disabled",
        "reason": "Claude 设置 autoMemoryEnabled=false",
    }
    bad = await GetSessionPolicy(repo).execute(
        agent_id=agent_id,
        cli="codex",
        observed={"native_memory": {"supported": "unsupported", "enabled": "enabled"}},
    )
    assert bad["capabilities"]["native_memory"]["supported"] == "unknown"
    assert bad["capabilities"]["native_memory"]["enabled"] == "unknown"
