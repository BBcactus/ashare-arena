"""唤醒轮的 turn batch 命名（平台与 listener 共用的唯一口径）。

一条人工指令自带 batch（`turn-{client_message_id}`）；平台规则唤醒没有用户消息，
也就没有现成的 batch——但它同样要有一条 turn 事件流，前端才能看到这一轮的
思考 / 工具调用。batch 由**这一次 run 的主键**决定：

- `run.id` 是 `run_record` 的主键：同一次 run 被重投（listener 重试、at-least-once
  投递）拿到的还是同一个 batch，事件走 `uq_conversation_event_source` 幂等去重；
- 重新认领会开一条新的 run（`open_run`），那本来就是「另一次执行」，不该复用旧
  batch 的终态（旧 batch 已 done/error 时 listener 会按「重投跳过」不跑）。

listener 从 `/wakes/claim` 的回执拿这个值（顶层 `batch_id`），无需平台把 batch
写进事件载荷——事件是事实，不该为传输层的需要改写。
"""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any


def wake_turn_batch(run_id: int) -> str:
    """规则唤醒这一轮的 batch id（同一个 run 恒定）。"""
    return f"turn-run-{run_id}"


def turn_batch_for_wake(run_id: int, payload: Mapping[str, Any] | None = None) -> str:
    """这一轮唤醒该用的 batch：载荷自带（人工指令）优先，否则按 run 主键派生。

    `/wakes/claim` 回执与 `GET /chat/active-turn` 都调这里，两边不会各算一套。
    """
    existing = str((payload or {}).get("batch_id") or "").strip()
    return existing or wake_turn_batch(run_id)
