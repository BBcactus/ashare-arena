"""stdio 调试传输的配置只走显式参数。

历史口径是 `ARENA_API_KEY` / `ARENA_BASE_URL` / `ARENA_SESSION` 环境变量；这些都是全机
共享名，同机接两个 agent 时会读到别人的 key。owner 口径：不做兼容，stdio 只认命令行参数。
"""

from __future__ import annotations

import pytest

from app.agent.api import mcp_server


@pytest.fixture(autouse=True)
def _isolate_globals(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mcp_server, "API_KEY", "")
    monkeypatch.setattr(mcp_server, "SESSION_ID", "")
    monkeypatch.setattr(mcp_server, "BASE_URL", "http://127.0.0.1:8700")


def _capture_run(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, str]]:
    calls: list[dict[str, str]] = []
    monkeypatch.setattr(mcp_server.server, "run", lambda **kwargs: calls.append(kwargs))
    return calls


def test_api_key_file_wins_and_env_is_ignored(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key_file = tmp_path / "api-key.txt"
    key_file.write_text("zt_from_file\n", encoding="ascii")
    monkeypatch.setenv("ARENA_API_KEY", "zt_from_env")
    monkeypatch.setenv("ARENA_BASE_URL", "http://env.example.com")
    monkeypatch.setenv("ARENA_SESSION", "wake:env")
    calls = _capture_run(monkeypatch)

    mcp_server.main(
        [
            "--api-key-file",
            str(key_file),
            "--api-key",
            "zt_inline",
            "--base-url",
            "http://arena.local:8700/",
            "--session",
            "wake:1",
        ]
    )

    assert mcp_server.API_KEY == "zt_from_file"
    assert mcp_server.BASE_URL == "http://arena.local:8700"
    assert mcp_server.SESSION_ID == "wake:1"
    assert calls == [{"transport": "stdio"}]


def test_inline_api_key_is_used_when_no_file(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ARENA_API_KEY", "zt_from_env")
    monkeypatch.setenv("ARENA_BASE_URL", "http://env.example.com")
    _capture_run(monkeypatch)

    mcp_server.main(["--api-key", "zt_inline"])

    assert mcp_server.API_KEY == "zt_inline"
    assert mcp_server.SESSION_ID == ""
    # 默认后端地址来自配置，而不是 ARENA_BASE_URL
    assert mcp_server.BASE_URL != "http://env.example.com"


def test_missing_api_key_file_fails_fast(monkeypatch: pytest.MonkeyPatch) -> None:
    _capture_run(monkeypatch)
    with pytest.raises(SystemExit) as excinfo:
        mcp_server.main(["--api-key-file", "does-not-exist.txt"])
    assert excinfo.value.code == 2
    assert mcp_server.API_KEY == ""
