"""隔离的 fake DSH ACP JSON-RPC peer（仅测试用，不接真实模型/凭据/数据库）。

按官方 DSH ACP 0.3.0-rc.4 契约实现可配置的会话生命周期：
- `initialize` 默认只公告 `sessionCapabilities: {close:{}, list:{}, resume:{}}`（无 loadSession）；
- 会话持久化在 `<store>/sessions/<id>.json`，跨进程重启后仍在；
- `session/list` 按绝对/物理 cwd 精确过滤、排除 active、newest-first、可按 page_size 分页；
- `session/resume` 只接受已存在、非 active、cwd 相同的会话，成功只返回 configOptions，
  **不重放**历史（也可配置 replay_on_resume=True 模拟异常 peer 回放旧 update）；
- `session/close` 标记退出 active 并冲刷持久化；
- 行为可通过 `<store>/behavior.json` 每次请求重读，便于测试 unsupported/not found/timeout/
  malformed 等分支；所有收到的 RPC 记到 `<store>/methods.jsonl`。
"""

from __future__ import annotations

import json
import os
import sys
import time
import uuid
from pathlib import Path
from typing import Any

STORE = Path(sys.argv[1]).resolve()
SESSIONS = STORE / "sessions"
ACTIVE = STORE / "active"
METHODS = STORE / "methods.jsonl"
BEHAVIOR = STORE / "behavior.json"
SESSIONS.mkdir(parents=True, exist_ok=True)
ACTIVE.mkdir(parents=True, exist_ok=True)

sys.stdin.reconfigure(encoding="utf-8")
sys.stdout.reconfigure(encoding="utf-8")

owned_active: set[str] = set()
current_session = ""

def behavior() -> dict[str, Any]:
    try:
        raw = json.loads(BEHAVIOR.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raw = {}
    return raw if isinstance(raw, dict) else {}


def send(obj: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def note(method: str, params: dict[str, Any]) -> None:
    with METHODS.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"method": method, "params": params}, ensure_ascii=False) + "\n")


def norm_dir(path: str) -> str:
    return os.path.normcase(os.path.realpath(os.path.abspath(path)))


def pid_alive(pid: int) -> bool:
    if pid == os.getpid():
        return True
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def is_active(sid: str) -> bool:
    marker = ACTIVE / sid
    if not marker.exists():
        return False
    try:
        pid = int(marker.read_text(encoding="utf-8").strip() or "0")
    except (OSError, ValueError):
        pid = 0
    if not pid or not pid_alive(pid):
        try:
            marker.unlink()
        except OSError:
            pass
        return False
    return True


def session_path(sid: str) -> Path:
    return SESSIONS / f"{sid}.json"


def load_session(sid: str) -> dict[str, Any] | None:
    try:
        data = json.loads(session_path(sid).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def save_session(data: dict[str, Any]) -> None:
    target = session_path(str(data["sessionId"]))
    temp = target.with_suffix(".tmp")
    temp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    temp.replace(target)


def mark_active(sid: str) -> None:
    (ACTIVE / sid).write_text(str(os.getpid()), encoding="utf-8")
    owned_active.add(sid)


def unmark_active(sid: str) -> None:
    owned_active.discard(sid)
    try:
        (ACTIVE / sid).unlink()
    except OSError:
        pass


def emit_update(sid: str, text: str) -> None:
    send(
        {
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": sid,
                "update": {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": text},
                },
            },
        }
    )


def prompt_text(params: dict[str, Any]) -> str:
    blocks = params.get("prompt") or []
    out = []
    for block in blocks:
        if isinstance(block, dict) and block.get("type") == "text":
            out.append(str(block.get("text") or ""))
    return "".join(out)


def capabilities(beh: dict[str, Any]) -> dict[str, Any]:
    caps: dict[str, Any] = beh.get("capabilities")
    if caps is None:
        caps = {"close": {}, "list": {}, "resume": {}}
    agent_caps: dict[str, Any] = {
        "mcpCapabilities": {"http": True},
        "sessionCapabilities": caps if isinstance(caps, dict) else {},
    }
    if beh.get("loadSession") is True:
        agent_caps["loadSession"] = True
    return agent_caps


def require_absolute(params: dict[str, Any]) -> str | None:
    cwd = params.get("cwd")
    if not isinstance(cwd, str) or not cwd or not os.path.isabs(cwd):
        return None
    return cwd


def replay_history(data: dict[str, Any]) -> None:
    sid = str(data["sessionId"])
    for text in data.get("history") or []:
        emit_update(sid, str(text))


def handle(msg: dict[str, Any]) -> None:
    global current_session
    method = msg.get("method")
    mid = msg.get("id")
    params = msg.get("params") or {}
    if not isinstance(params, dict):
        params = {}
    if mid is None:
        return
    note(str(method or ""), params)
    beh = behavior()
    list_mode = str(beh.get("list_mode") or "ok")
    resume_mode = str(beh.get("resume_mode") or "ok")
    load_mode = str(beh.get("load_mode") or "ok")
    new_mode = str(beh.get("new_mode") or "ok")

    if method == "initialize":
        if beh.get("init_mode") == "silent":
            return
        if beh.get("init_mode") == "error":
            send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32000, "message": "initialize failed"}})
            return
        send(
            {
                "jsonrpc": "2.0",
                "id": mid,
                "result": {"protocolVersion": 1, "agentCapabilities": capabilities(beh)},
            }
        )
        return

    if method == "session/new":
        if new_mode == "silent":
            return
        if new_mode == "error":
            send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32000, "message": "new failed"}})
            return
        cwd = require_absolute(params)
        if cwd is None:
            send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": "cwd must be absolute"}})
            return
        sid = f"sess-{uuid.uuid4().hex[:8]}"
        save_session(
            {
                "sessionId": sid,
                "cwd": os.path.realpath(cwd),
                "created": time.time_ns(),
                "history": [],
            }
        )
        mark_active(sid)
        current_session = sid
        send({"jsonrpc": "2.0", "id": mid, "result": {"sessionId": sid, "configOptions": []}})
        return

    if method == "session/list":
        if list_mode == "silent":
            return
        if list_mode == "error":
            send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32000, "message": "list failed"}})
            return
        if list_mode == "malformed":
            send({"jsonrpc": "2.0", "id": mid, "result": {"sessions": "not-a-list"}})
            return
        cwd = require_absolute(params)
        if cwd is None:
            send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": "cwd must be absolute"}})
            return
        wanted = norm_dir(cwd)
        found: list[dict[str, Any]] = []
        for path in SESSIONS.glob("*.json"):
            data = load_session(path.stem)
            if not isinstance(data, dict):
                continue
            if bool(data.get("subagent")):
                continue
            if is_active(str(data.get("sessionId") or "")):
                continue
            listed_cwd = str(data.get("cwd") or "")
            if not listed_cwd or norm_dir(listed_cwd) != wanted:
                continue
            if list_mode == "hide":
                continue
            found.append(data)
        found.sort(key=lambda item: int(item.get("created") or 0), reverse=True)
        page_size = int(beh.get("page_size") or 100)
        cursor = params.get("cursor") or ""
        offset = 0
        if cursor:
            if not isinstance(cursor, str) or not cursor.startswith("cursor:"):
                send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": "bad cursor"}})
                return
            try:
                offset = int(cursor.split(":", 1)[1])
            except ValueError:
                send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": "bad cursor"}})
                return
        page = found[offset : offset + page_size]
        result: dict[str, Any] = {
            "sessions": [
                {
                    "sessionId": str(item["sessionId"]),
                    "cwd": str(item.get("cwd") or ""),
                    "title": f"session {item['sessionId']}",
                    "updatedAt": int(item.get("created") or 0) // 1_000_000,
                }
                for item in page
            ]
        }
        if offset + page_size < len(found):
            result["nextCursor"] = f"cursor:{offset + page_size}"
        send({"jsonrpc": "2.0", "id": mid, "result": result})
        return

    if method == "session/resume":
        if resume_mode == "silent":
            return
        if resume_mode == "error":
            send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32000, "message": "resume failed"}})
            return
        sid = params.get("sessionId")
        cwd = require_absolute(params)
        if not isinstance(sid, str) or not sid or cwd is None:
            send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": "session/resume invalid params"}})
            return
        data = load_session(sid)
        if data is None or bool(data.get("subagent")):
            send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": "session not resumable"}})
            return
        if is_active(sid):
            send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": "session is already active"}})
            return
        if norm_dir(str(data.get("cwd") or "")) != norm_dir(cwd):
            send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": "session cwd mismatch"}})
            return
        mark_active(sid)
        current_session = sid
        if beh.get("replay_on_resume") is True:
            replay_history(data)
        # 官方 session/resume 成功回包可以只有 configOptions（不回显 sessionId），也不重放日志。
        send({"jsonrpc": "2.0", "id": mid, "result": {"configOptions": []}})
        return

    if method == "session/load":
        if load_mode == "silent":
            return
        if load_mode == "error":
            send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": "session not found"}})
            return
        sid = params.get("sessionId")
        cwd = require_absolute(params)
        if not isinstance(sid, str) or not sid or cwd is None:
            send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": "session/load invalid params"}})
            return
        data = load_session(sid)
        if data is None:
            send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": "session not found"}})
            return
        if norm_dir(str(data.get("cwd") or "")) != norm_dir(cwd):
            send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": "session cwd mismatch"}})
            return
        mark_active(sid)
        current_session = sid
        replay_history(data)
        send({"jsonrpc": "2.0", "id": mid, "result": {"sessionId": sid, "configOptions": []}})
        return

    if method == "session/prompt":
        sid = current_session or str(params.get("sessionId") or "")
        data = load_session(sid) if sid else None
        if data is None or not is_active(sid):
            send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": "no active session"}})
            return
        text = prompt_text(params)
        data.setdefault("history", []).append(f"reply:{text}")
        save_session(data)
        emit_update(sid, f"新内容:{text}")
        send({"jsonrpc": "2.0", "id": mid, "result": {"stopReason": "end_turn"}})
        return

    if method == "session/close":
        sid = params.get("sessionId")
        if not isinstance(sid, str) or not sid:
            send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": "sessionId required"}})
            return
        unmark_active(sid)
        send({"jsonrpc": "2.0", "id": mid, "result": {}})
        return

    send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"unsupported: {method}"}})


try:
    for raw_line in sys.stdin:
        raw_line = raw_line.strip()
        if not raw_line:
            continue
        try:
            message = json.loads(raw_line)
        except ValueError:
            continue
        if isinstance(message, dict):
            handle(message)
finally:
    for sid in list(owned_active):
        unmark_active(sid)
