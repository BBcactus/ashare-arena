"""listener 本机只读状态摘要（item 621）：只列名字/大小/时间，不读正文、不执行。"""

from __future__ import annotations

import json
from pathlib import Path

from app.agent.listener.local_state import collect_local_state


def test_collect_local_state_reports_only_live_conflicts_and_tool_files(
    tmp_path: Path,
) -> None:
    (tmp_path / ".arena-meta.json").write_text(
        json.dumps({"conflicts": {"MEMORY.md": {}, "notes/old.md": {}}}), encoding="utf-8"
    )
    (tmp_path / "MEMORY.server.md").write_text("server copy", encoding="utf-8")
    tools = tmp_path / "tools"
    (tools / "nested").mkdir(parents=True)
    (tools / "__pycache__").mkdir()
    (tools / ".hidden").mkdir()
    (tools / "run.py").write_text("print('x')", encoding="utf-8")
    (tools / "nested" / "pull.sh").write_text("#!/bin/sh\necho hi\n", encoding="utf-8")
    (tools / "__pycache__" / "skip.pyc").write_bytes(b"x")
    (tools / ".hidden" / "skip.py").write_text("x", encoding="utf-8")
    (tools / ".secret").write_text("x", encoding="utf-8")

    state = collect_local_state(tmp_path)

    # notes/old.md 没有 .server.md 副本 = 冲突已解除，不再上报
    assert state["memory_conflicts"] == ["MEMORY.md"]
    local_tools = state["local_tools"]
    assert isinstance(local_tools, list)
    assert [tool["name"] for tool in local_tools] == ["nested/pull.sh", "run.py"]
    assert all(tool["size"] > 0 for tool in local_tools)
    assert all(isinstance(tool["updated_at"], str) for tool in local_tools)


def test_collect_local_state_tolerates_missing_dirs_and_caps_tools(tmp_path: Path) -> None:
    assert collect_local_state(tmp_path) == {"memory_conflicts": [], "local_tools": []}

    tools = tmp_path / "tools"
    tools.mkdir()
    for index in range(55):
        (tools / f"tool-{index:02d}.py").write_text("x", encoding="utf-8")
    local_tools = collect_local_state(tmp_path)["local_tools"]
    assert len(local_tools) == 50
    assert local_tools[0]["name"] == "tool-00.py"
