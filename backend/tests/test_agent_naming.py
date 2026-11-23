"""多 agent 隔离：同一台机器上的两个 agent 不能共用任何落盘位置或 MCP 标识。

owner 的原话是「如果两个 agent 连接同一个 claude code 或者 codex，将 apikey 给替换了」——
这里守的就是那件事：路径、server 名、env 名、任务/单元名都按 agent id 分开，
并且把两份配置合并进同一个文件时是追加而不是替换。
"""

from __future__ import annotations

import json

from app.identity.application.engines import mcp_config_for
from app.shared.kernel.agent_naming import (
    env_var_name,
    installer_home_for,
    key_path_for,
    mcp_server_name,
    task_name,
    unit_name,
    workdir_for,
)


def test_every_naming_surface_differs_between_agents(tmp_path) -> None:
    pairs = [
        (workdir_for(3, home=tmp_path), workdir_for(4, home=tmp_path)),
        (key_path_for(3, home=tmp_path), key_path_for(4, home=tmp_path)),
        (installer_home_for(3, home=tmp_path), installer_home_for(4, home=tmp_path)),
        (mcp_server_name(3), mcp_server_name(4)),
        (env_var_name(3), env_var_name(4)),
        (task_name(3), task_name(4)),
        (unit_name(3), unit_name(4)),
    ]
    for left, right in pairs:
        assert left != right


def test_key_file_sits_inside_its_own_workdir(tmp_path) -> None:
    path = key_path_for(3, home=tmp_path)
    assert path == workdir_for(3, home=tmp_path) / "api-key"
    assert "agent-3" in str(path)
    # 禁止 ~/.arena-runs/api-key 这类全机共享路径
    assert path.parent.parent.name == ".arena-runs"


def test_claude_configs_merge_instead_of_overwrite(tmp_path) -> None:
    path = tmp_path / ".mcp.json"
    first = mcp_config_for(
        "claude", "http://arena.local", apikey="zt_agent3", server_name=mcp_server_name(3)
    )
    path.write_text(json.dumps(first), encoding="utf-8")

    document = json.loads(path.read_text(encoding="utf-8"))
    second = mcp_config_for(
        "claude", "http://arena.local", apikey="zt_agent4", server_name=mcp_server_name(4)
    )
    document["mcpServers"].update(second["mcpServers"])
    path.write_text(json.dumps(document), encoding="utf-8")

    merged = json.loads(path.read_text(encoding="utf-8"))["mcpServers"]
    assert set(merged) == {"arena-agent-3", "arena-agent-4"}
    assert merged["arena-agent-3"]["headers"]["Authorization"] == "Bearer zt_agent3"
    assert merged["arena-agent-4"]["headers"]["Authorization"] == "Bearer zt_agent4"


def test_codex_configs_merge_under_their_own_server_tables() -> None:
    document: dict[str, dict] = {}
    for agent_id in (3, 4):
        piece = mcp_config_for(
            "codex",
            "http://arena.local",
            apikey=f"zt_agent{agent_id}",
            server_name=mcp_server_name(agent_id),
        )
        document.setdefault("mcp_servers", {}).update(piece["mcp_servers"])

    servers = document["mcp_servers"]
    assert set(servers) == {"arena-agent-3", "arena-agent-4"}
    assert servers["arena-agent-3"]["http_headers"]["Authorization"].endswith("zt_agent3")
    assert servers["arena-agent-4"]["http_headers"]["Authorization"].endswith("zt_agent4")
