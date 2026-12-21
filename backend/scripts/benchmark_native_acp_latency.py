"""隔离基准：native 常驻 ACP runtime vs 旧 per-turn ACP 传输（假 adapter，不含模型推理）。

只用本地隔离的假 ACP stdio adapter（无网络、无凭据、无真实 Claude/Codex/DSH 调用），
测量传输层开销：旧路径每轮 spawn 新进程 + initialize + session/new + prompt；
native 路径冷启动首轮同上（常驻进程），后续轮在同一进程/会话里只发 session/prompt。
因此数字**只代表传输/进程启动开销，不代表真实 provider 推理或端到端延迟**；
真实 provider 延迟需在有正式认证的隔离环境另测。

用法：`python -m scripts.benchmark_native_acp_latency`（backend 下，样本数可调）。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import statistics
import sys
import tempfile
import time
from pathlib import Path

from app.agent.listener.acp.native_runtime import (
    close_native_acp_runtimes,
    run_native_acp_streaming,
)
from app.agent.listener.acp.transport import run_acp_streaming

PROMPT = "只回复 OK"
_ADAPTER = r"""
import json, os, sys

sys.stdin.reconfigure(encoding="utf-8")
sys.stdout.reconfigure(encoding="utf-8")
SPAWN_LOG = sys.argv[1]

with open(SPAWN_LOG, "a", encoding="utf-8") as fh:
    fh.write(str(os.getpid()) + "\n")

def send(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()

sid = "bench-session"
for raw in sys.stdin:
    msg = json.loads(raw)
    method = msg.get("method")
    mid = msg.get("id")
    if method is None:
        continue
    if method == "initialize":
        send({"jsonrpc": "2.0", "id": mid, "result": {
            "protocolVersion": 1,
            "authMethods": [],
            "agentCapabilities": {"mcpCapabilities": {"http": True}},
            "agentInfo": {"name": "bench-fake-acp", "version": "0.1"},
        }})
    elif method in ("session/new", "session/load", "session/resume"):
        sid = str((msg.get("params") or {}).get("sessionId") or sid)
        send({"jsonrpc": "2.0", "id": mid, "result": {"sessionId": sid}})
    elif method == "session/prompt":
        send({"jsonrpc": "2.0", "method": "session/update", "params": {
            "sessionId": sid,
            "update": {"sessionUpdate": "agent_message_chunk",
                       "content": {"type": "text", "text": "OK"}},
        }})
        send({"jsonrpc": "2.0", "id": mid, "result": {
            "stopReason": "end_turn",
            "usage": {"inputTokens": 1, "outputTokens": 1, "totalTokens": 2},
        }})
    elif method in ("session/cancel", "session/close"):
        send({"jsonrpc": "2.0", "id": mid, "result": {}})
    else:
        send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": "no"}})
"""


def _pct(values: list[float], q: float) -> float:
    ordered = sorted(values)
    idx = max(0, min(len(ordered) - 1, math.ceil(q * len(ordered)) - 1))
    return ordered[idx]


def _summary(label: str, values: list[float], *, spawns: int) -> dict[str, object]:
    return {
        "label": label,
        "samples": len(values),
        "spawns": spawns,
        "p50_ms": round(_pct(values, 0.50), 3),
        "p95_ms": round(_pct(values, 0.95), 3),
        "mean_ms": round(statistics.fmean(values), 3),
        "min_ms": round(min(values), 3),
        "max_ms": round(max(values), 3),
    }


async def _measure(
    command: tuple[str, ...], cwd: Path, spawn_log: Path, samples: int
) -> dict[str, object]:
    command = (*command, str(spawn_log))

    async def one_legacy() -> float:
        started = time.perf_counter()
        result = await run_acp_streaming(
            cli="claude",
            command=command,
            prompt=PROMPT,
            cwd=cwd,
            timeout=30,
            allow_web=True,
        )
        elapsed = time.perf_counter() - started
        assert result.ok, result.stderr
        return elapsed * 1000

    legacy_times = [await one_legacy() for _ in range(samples)]
    legacy_spawns = len(spawn_log.read_text(encoding="utf-8").splitlines())

    spawn_log.write_text("", encoding="utf-8")
    # 暖连接：冷首轮建进程，后续轮复用同一进程/session（每轮显式给上一轮 session_id）。
    started = time.perf_counter()
    first = await run_native_acp_streaming(
        cli="claude", command=command, prompt=PROMPT, cwd=cwd, timeout=30, allow_web=True
    )
    assert first.ok, first.stderr
    cold_single_ms = (time.perf_counter() - started) * 1000
    native_warm: list[float] = []
    session_id = first.session_id
    for _ in range(samples):
        started = time.perf_counter()
        result = await run_native_acp_streaming(
            cli="claude",
            command=command,
            prompt=PROMPT,
            cwd=cwd,
            resume_session_id=session_id,
            timeout=30,
            allow_web=True,
        )
        native_warm.append((time.perf_counter() - started) * 1000)
        assert result.ok, result.stderr
        session_id = result.session_id or session_id
    warm_spawns = len(spawn_log.read_text(encoding="utf-8").splitlines())
    await close_native_acp_runtimes()

    # 冷连接：每个样本都新建 native runtime（进程 + initialize + session/new + prompt）。
    spawn_log.write_text("", encoding="utf-8")
    cold_times: list[float] = []
    for _ in range(max(1, min(samples, 10))):
        await close_native_acp_runtimes()
        started = time.perf_counter()
        result = await run_native_acp_streaming(
            cli="claude", command=command, prompt=PROMPT, cwd=cwd, timeout=30, allow_web=True
        )
        cold_times.append((time.perf_counter() - started) * 1000)
        assert result.ok, result.stderr
    cold_count = len(spawn_log.read_text(encoding="utf-8").splitlines())
    await close_native_acp_runtimes()

    return {
        "note": (
            "隔离假 ACP adapter、无模型推理、无网络凭据；仅测传输/进程启动开销，"
            "不代表真实 provider 端到端延迟，不声称真实模型更快。"
        ),
        "prompt": PROMPT,
        "legacy_acp_per_turn": _summary(
            "旧 per-turn ACP（每轮新进程 + initialize + session/new + prompt）",
            legacy_times,
            spawns=legacy_spawns,
        ),
        "native_cold": _summary(
            "native 冷连接（新 runtime 首轮 + 进程 + handshake + session/new）",
            cold_times,
            spawns=cold_count,
        ),
        "native_warm": _summary(
            "native 暖连接（同进程/同 session 复用，仅 session/prompt）",
            native_warm,
            spawns=warm_spawns,
        ),
        "native_cold_single_ms": round(cold_single_ms, 3),
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--samples", type=int, default=20)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="acp-bench-") as tmp:
        root = Path(tmp)
        adapter = root / "fake_acp.py"
        adapter.write_text(_ADAPTER, encoding="utf-8")
        spawn_log = root / "spawns.log"
        payload = asyncio.run(
            _measure(
                (sys.executable, str(adapter)),
                root,
                spawn_log,
                max(1, args.samples),
            )
        )
    print(json.dumps(payload, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
