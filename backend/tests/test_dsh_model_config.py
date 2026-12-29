"""DSH 自定义模型/profile 继承（acp 下使用用户自己的 provider，不被官方默认模型顶掉）。"""

from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path
from typing import Any

import pytest
import yaml

from app.agent.listener.acp import dsh_config
from app.agent.listener.acp.dsh_config import (
    DSH_HOME_ENV,
    DSH_INHERIT_ENV,
    PROVIDER_ROW_NAME,
    DshOverlay,
    DshOverlayError,
    resolve_dsh_home,
    resolve_dsh_overlay,
)

_DESKTOP_PATCH = """\
# 模拟 desktop profile：含 !!js 的无关 UI 行 + 自定义网关 provider 字典 + 默认模型
- id: ui-chat
  disabled: !!js process.platform === 'win32'
- id: llm-pi-ai
  config:
    providers:
      local:
        apiKeyEnv: LOCAL_API_KEY
        displayName: Local Gateway
        api: openai-completions
        baseURL: http://127.0.0.1:8317/v1
        models:
          - id: deepseek-v4.1-flash-1017
            name: local-1017
            contextWindow: 1000000
            maxTokens: 256000
            reasoningEfforts:
              off: null
              low: low
              high: high
      tencent-extra:
        apiKeyEnv: TENCENT_API_KEY
        api: openai-completions
        baseURL: http://127.0.0.1:8317/v1
        models:
          - id: deepseek-v4.1-flash-1214
            name: tencent-1214
- id: agent-default-model
  config:
    provider: local
    model: deepseek-v4.1-flash-1017
    reasoningEffort: high
"""

_HEADLESS_PATCH = """\
- id: llm-pi-ai
  config:
    providers:
      tencent-extra:
        apiKeyEnv: OTHER_KEY
        api: openai-completions
        baseURL: http://127.0.0.1:9999/v1
        models:
          - id: old-headless-model
            name: old
"""


def _write_patch(root: Path, profile: str | None, content: str) -> Path:
    if profile is None:
        path = root / "cordis.patch.yml"
    else:
        path = root / "profiles" / profile / "cordis.patch.yml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def _overlay_yaml(path: str) -> list[dict[str, Any]]:
    return yaml.safe_load(Path(path).read_text(encoding="utf-8"))


def test_resolve_dsh_home_prefers_explicit_then_nonblank_env_then_default(
    tmp_path: Path,
) -> None:
    default_home = tmp_path / "home"
    assert resolve_dsh_home(env={}, home=None) == Path.home() / ".dsh"
    assert resolve_dsh_home(env={DSH_HOME_ENV: "  "}, home=default_home) == default_home
    assert resolve_dsh_home(env={DSH_HOME_ENV: str(default_home)}, home=None) == default_home
    assert resolve_dsh_home(env={DSH_HOME_ENV: "~/x"}, home=None) == Path.home() / "x"
    assert resolve_dsh_home(env={}, home=tmp_path / "override") == tmp_path / "override"


def test_inherits_desktop_custom_provider_and_default_model_without_secret(
    tmp_path: Path,
) -> None:
    dsh_home = tmp_path / "dsh"
    overlay_dir = tmp_path / "overlays"
    _write_patch(dsh_home, "acp", "[]\n")
    _write_patch(dsh_home, "headless", _HEADLESS_PATCH)
    _write_patch(dsh_home, "desktop", _DESKTOP_PATCH)

    overlay = resolve_dsh_overlay(env={}, home=dsh_home, overlay_dir=overlay_dir)
    assert overlay is not None
    assert overlay.error == ""
    assert overlay.providers == ("tencent-extra", "local")
    assert overlay.default_model == "local/deepseek-v4.1-flash-1017"
    assert overlay.sources == (
        "profiles/acp/cordis.patch.yml",
        "profiles/headless/cordis.patch.yml",
        "profiles/desktop/cordis.patch.yml",
    )
    assert Path(overlay.patch_path).is_file()
    assert Path(overlay.patch_path).parent == overlay_dir

    entries = _overlay_yaml(overlay.patch_path)
    rows = [e["insert"][0] for e in entries if "insert" in e]
    assert {row["config"]["provider"] for row in rows} == {"tencent-extra", "local"}
    for row in rows:
        assert row["name"] == PROVIDER_ROW_NAME
        assert row["id"].startswith("llm-pi-ai-arena-inherit-")
        assert "apiKey" not in row["config"]  # 只保留凭据引用 apiKeyEnv，不复制密钥
    local_row = next(r for r in rows if r["config"]["provider"] == "local")
    assert local_row["config"]["apiKeyEnv"] == "LOCAL_API_KEY"
    assert local_row["config"]["baseURL"] == "http://127.0.0.1:8317/v1"
    model = local_row["config"]["models"][0]
    assert model["id"] == "deepseek-v4.1-flash-1017"
    # YAML 1.2 语义：reasoningEfforts 的 off 是字符串键，不能变成 False
    assert "off" in model["reasoningEfforts"]
    assert False not in model["reasoningEfforts"]
    assert model["reasoningEfforts"]["off"] is None

    # desktop 覆盖 headless 的同名路由，不同路由并集继承
    tencent_row = next(r for r in rows if r["config"]["provider"] == "tencent-extra")
    assert tencent_row["config"]["apiKeyEnv"] == "TENCENT_API_KEY"
    assert [m["id"] for m in tencent_row["config"]["models"]] == ["deepseek-v4.1-flash-1214"]

    acp_entries = [e for e in entries if e.get("id") == "acp"]
    assert acp_entries == [
        {"id": "acp", "config": {"provider": "local", "model": "deepseek-v4.1-flash-1017"}}
    ]


def test_overlay_is_content_addressed_and_private(tmp_path: Path) -> None:
    dsh_home = tmp_path / "dsh"
    overlay_dir = tmp_path / "overlays"
    _write_patch(dsh_home, "desktop", _DESKTOP_PATCH)

    first = resolve_dsh_overlay(env={}, home=dsh_home, overlay_dir=overlay_dir)
    second = resolve_dsh_overlay(env={}, home=dsh_home, overlay_dir=overlay_dir)
    assert first is not None and second is not None
    assert first.patch_path == second.patch_path
    assert len(list(overlay_dir.glob("dsh-models-*.yml"))) == 1
    if os.name != "nt":
        assert Path(first.patch_path).stat().st_mode & 0o777 == 0o600
        assert overlay_dir.stat().st_mode & 0o777 == 0o700


def test_default_overlay_dir_is_ephemeral_temp_not_arena_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """默认不写入 Arena 持久目录（~/.arena-runs）：只做进程级临时翻译输入。"""
    dsh_home = tmp_path / "dsh"
    _write_patch(dsh_home, "desktop", _DESKTOP_PATCH)
    monkeypatch.setattr(dsh_config, "_EPHEMERAL_OVERLAY_DIR", None)
    first = resolve_dsh_overlay(env={}, home=dsh_home)
    second = resolve_dsh_overlay(env={}, home=dsh_home)
    assert first is not None and second is not None
    path = Path(first.patch_path)
    try:
        assert path.parent.name.startswith("arena-dsh-overlays-")
        assert path.parent.resolve().parent == Path(tempfile.gettempdir()).resolve()
        assert ".arena-runs" not in path.as_posix()
        assert first.patch_path == second.patch_path
        assert path.is_file()
    finally:
        shutil.rmtree(path.parent, ignore_errors=True)
        dsh_config._EPHEMERAL_OVERLAY_DIR = None


def test_no_custom_config_returns_none(tmp_path: Path) -> None:
    dsh_home = tmp_path / "dsh"
    _write_patch(dsh_home, "acp", "[]\n")
    _write_patch(dsh_home, "desktop", "- id: ui-chat\n  config: {}\n")
    assert resolve_dsh_overlay(env={}, home=dsh_home, overlay_dir=tmp_path / "o") is None
    assert (
        resolve_dsh_overlay(env={}, home=tmp_path / "missing", overlay_dir=tmp_path / "o") is None
    )


def test_disable_env_skips_inheritance(tmp_path: Path) -> None:
    dsh_home = tmp_path / "dsh"
    _write_patch(dsh_home, "desktop", _DESKTOP_PATCH)
    for value in ("0", "false", "OFF", "no", "disabled"):
        assert (
            resolve_dsh_overlay(
                env={DSH_INHERIT_ENV: value}, home=dsh_home, overlay_dir=tmp_path / "o"
            )
            is None
        )
    enabled = resolve_dsh_overlay(
        env={DSH_INHERIT_ENV: "1"}, home=dsh_home, overlay_dir=tmp_path / "o"
    )
    assert enabled is not None and enabled.patch_path


def test_provider_without_default_model_emits_rows_only(tmp_path: Path) -> None:
    dsh_home = tmp_path / "dsh"
    desktop = """\
- insert:
    - id: llm-pi-ai-team
      name: '@deepseek-ai/dsh-llm-pi-ai/provider'
      config:
        provider: team-gateway
        apiKeyEnv: TEAM_GATEWAY_API_KEY
        api: openai-completions
        baseURL: http://127.0.0.1:9000/v1
        models:
          - id: team-large
"""
    _write_patch(dsh_home, "desktop", desktop)
    overlay = resolve_dsh_overlay(env={}, home=dsh_home, overlay_dir=tmp_path / "o")
    assert overlay is not None
    assert overlay.providers == ("team-gateway",)
    assert overlay.default_model == ""
    entries = _overlay_yaml(overlay.patch_path)
    assert [e["insert"][0]["config"]["provider"] for e in entries if "insert" in e] == [
        "team-gateway"
    ]
    assert not [e for e in entries if e.get("id") == "acp"]


def test_active_acp_profile_provider_is_not_redeclared_and_active_default_wins(
    tmp_path: Path,
) -> None:
    dsh_home = tmp_path / "dsh"
    acp_patch = """\
- id: llm-pi-ai
  config:
    providers:
      local:
        apiKeyEnv: ACP_LOCAL_KEY
        api: openai-completions
        baseURL: http://127.0.0.1:7000/v1
        models:
          - id: acp-model
- id: agent-default-model
  config:
    provider: local
    model: acp-model
"""
    _write_patch(dsh_home, "acp", acp_patch)
    _write_patch(dsh_home, "desktop", _DESKTOP_PATCH)
    overlay = resolve_dsh_overlay(env={}, home=dsh_home, overlay_dir=tmp_path / "o")
    assert overlay is not None
    # local 在 acp 层已生效，不重复写；desktop 的 tencent-extra 仍继承
    assert overlay.providers == ("tencent-extra",)
    assert overlay.default_model == "local/acp-model"
    entries = _overlay_yaml(overlay.patch_path)
    assert [e["insert"][0]["config"]["provider"] for e in entries if "insert" in e] == [
        "tencent-extra"
    ]
    assert [e for e in entries if e.get("id") == "acp"] == [
        {"id": "acp", "config": {"provider": "local", "model": "acp-model"}}
    ]


def test_explicit_active_acp_config_wins_and_other_config_fields_are_preserved(
    tmp_path: Path,
) -> None:
    dsh_home = tmp_path / "dsh"
    acp_patch = """\
- id: acp
  config:
    provider: deepseek-account
    model: deepseek-flash
    sessionListPageSize: 25
    unknownField: should-not-pass
"""
    _write_patch(dsh_home, "acp", acp_patch)
    _write_patch(dsh_home, "desktop", _DESKTOP_PATCH)
    overlay = resolve_dsh_overlay(env={}, home=dsh_home, overlay_dir=tmp_path / "o")
    assert overlay is not None
    assert overlay.providers == ("local", "tencent-extra")
    assert overlay.default_model == ""  # 显式 acp 行优先，不覆盖
    entries = _overlay_yaml(overlay.patch_path)
    assert not [e for e in entries if e.get("id") == "acp"]

    # 只在 active acp 行里配置了其它字段（没有 provider/model）→ 合并默认模型并保留字段
    _write_patch(
        dsh_home,
        "acp",
        "- id: acp\n  config:\n    sessionListPageSize: 50\n    unknownField: drop\n",
    )
    overlay2 = resolve_dsh_overlay(env={}, home=dsh_home, overlay_dir=tmp_path / "o2")
    assert overlay2 is not None
    entries2 = _overlay_yaml(overlay2.patch_path)
    assert [e for e in entries2 if e.get("id") == "acp"] == [
        {
            "id": "acp",
            "config": {
                "sessionListPageSize": 50,
                "provider": "local",
                "model": "deepseek-v4.1-flash-1017",
            },
        }
    ]


def test_home_patch_is_active_and_env_dsh_home_selects_custom_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dsh_home = tmp_path / "custom-home"
    home_patch = """\
- id: llm-pi-ai
  config:
    providers:
      home-gw:
        apiKeyEnv: HOME_KEY
        api: openai-completions
        baseURL: http://127.0.0.1:8123/v1
        models:
          - id: home-model
- id: agent-default-model
  config:
    provider: home-gw
    model: home-model
"""
    _write_patch(dsh_home, None, home_patch)
    _write_patch(dsh_home, "desktop", _DESKTOP_PATCH)
    monkeypatch.setenv(DSH_HOME_ENV, str(dsh_home))
    overlay = resolve_dsh_overlay(env=None, home=None, overlay_dir=tmp_path / "o")
    assert overlay is not None
    # home patch 已生效，不重复写；desktop 路由作为继承候选仍合并
    assert overlay.providers == ("local", "tencent-extra")
    assert overlay.default_model == "home-gw/home-model"
    assert overlay.sources[0] == "cordis.patch.yml"
    entries = _overlay_yaml(overlay.patch_path)
    assert [e for e in entries if e.get("id") == "acp"] == [
        {"id": "acp", "config": {"provider": "home-gw", "model": "home-model"}}
    ]


def test_malformed_or_dynamic_model_config_fails_loudly(tmp_path: Path) -> None:
    dsh_home = tmp_path / "dsh"
    _write_patch(dsh_home, "desktop", "- id: llm-pi-ai\n  config:\n    providers: [unterminated\n")
    with pytest.raises(DshOverlayError, match=r"profiles/desktop/cordis\.patch\.yml"):
        resolve_dsh_overlay(env={}, home=dsh_home, overlay_dir=tmp_path / "o")

    dynamic = """\
- id: llm-pi-ai
  config:
    providers:
      local:
        apiKeyEnv: LOCAL_API_KEY
        baseURL: !!js "'http://' + process.env.HOST"
        models:
          - id: m
"""
    _write_patch(dsh_home, "desktop", dynamic)
    with pytest.raises(DshOverlayError, match=r"!!js"):
        resolve_dsh_overlay(env={}, home=dsh_home, overlay_dir=tmp_path / "o")


def test_select_transport_appends_dsh_overlay_to_official_acp_argv() -> None:
    from app.agent.listener.runner import PRESETS
    from app.agent.listener.transport import AcpTransport, FailedTransport, select_transport

    def detect(cli: str, *, configured: str = ""):
        return {"available": True, "path": "/fake/dsh", "reason": "", "source": "PATH"}

    overlay = DshOverlay(
        patch_path="/tmp/dsh-models-abc.yml",
        providers=("local",),
        default_model="local/m",
    )
    calls: list[int] = []

    def resolver() -> DshOverlay:
        calls.append(1)
        return overlay

    for configured, profile_name in (
        ("auto", "acp"),
        ("acp", "acp"),
        ("native", "native"),
    ):
        selected = select_transport(
            "dsh",
            PRESETS["dsh"],
            configured=configured,
            detect=detect,
            dsh_overlay_resolver=resolver,
        )
        assert isinstance(selected.transport, AcpTransport)
        assert selected.transport.profile.name == profile_name
        assert selected.acp_command == "/fake/dsh --profile acp --patch /tmp/dsh-models-abc.yml"
        assert selected.transport._command == (
            "/fake/dsh",
            "--profile",
            "acp",
            "--patch",
            "/tmp/dsh-models-abc.yml",
        )
        assert selected.error == ""
    assert len(calls) == 3

    # 解析失败必须显式报错，不能静默回落到 DSH 官方默认模型
    failed = select_transport(
        "dsh",
        PRESETS["dsh"],
        configured="auto",
        detect=detect,
        dsh_overlay_resolver=lambda: DshOverlay(error="DSH 模型配置坏掉了"),
    )
    assert isinstance(failed.transport, FailedTransport)
    assert failed.error == "DSH 模型配置坏掉了"
    assert failed.fallback_reason == ""
    assert failed._cli_fallback is None

    def boom() -> DshOverlay:
        raise DshOverlayError("解析 DSH 配置失败")

    raised = select_transport(
        "dsh",
        PRESETS["dsh"],
        configured="auto",
        detect=detect,
        dsh_overlay_resolver=boom,
    )
    assert isinstance(raised.transport, FailedTransport)
    assert raised.error == "解析 DSH 配置失败"

    # 非 DSH CLI 不调用 DSH overlay resolver
    claude_calls: list[int] = []
    from app.agent.listener.runner import PRESETS as P

    claude_selected = select_transport(
        "claude",
        P["claude"],
        configured="acp",
        detect=lambda cli, *, configured="": {
            "available": True,
            "path": "/fake/claude-agent-acp",
            "reason": "",
            "source": "PATH",
        },
        dsh_overlay_resolver=lambda: claude_calls.append(1) or overlay,
    )
    assert isinstance(claude_selected.transport, AcpTransport)
    assert claude_selected.acp_command == "/fake/claude-agent-acp"
    assert claude_calls == []
