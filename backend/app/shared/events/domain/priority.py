"""唤醒队列的优先级刻度（`wake_queue.priority`，`docs/agent-wake-flow.md` §5）。

项目里同时存在两个**方向相反**的刻度，混用一次就会把「人发的消息」排到「行情批」后面：

- **P 级**（`event.severity`、`wake_policy.priority`）：0=P0 最急 … 2=P2 最缓。
  它是「这件事有多重要」，越小越急。
- **队列刻度**（`wake_queue.priority`）：0 低 / 1 中 / 2 高，**越大越先被认领**。
  `SqlEventStore.claim_wakes` 按 `priority DESC` 取，所以它必须「越大越急」。

入队侧只做一次换算（`wake_priority`），认领侧只认队列刻度——中间不再有第二种解释。
"""
from __future__ import annotations

#: 队列刻度的最高档。人类指令（`human.directive`，P0）固定拿到它。
MAX_WAKE_PRIORITY = 2

#: 人在前端对话里给 agent 发的指令：交互链路，永远排最前。
HUMAN_DIRECTIVE = "human.directive"


def wake_priority(policy_priority: int, severity: int) -> int:
    """订阅档位 + 事件级别 → 队列优先级（越大越急）。

    `min()` 取两者中更急的 P 级：订阅档位是**上限**，把订阅设成 0 等于让这个 agent
    的所有事件都按 P0 排（与改造前的语义一致，只是最后换算到队列刻度，不再直接
    落库 P 级）。因此 `human.directive`（P0）永远拿到最高档 `MAX_WAKE_PRIORITY`。

    越界值（脏数据）夹到 `[0, MAX_WAKE_PRIORITY]`：负的 P 级换算出来会比最高档
    还高，把队列排序搅乱得不偿失。
    """
    level = min(policy_priority, severity)
    return max(0, min(MAX_WAKE_PRIORITY, MAX_WAKE_PRIORITY - level))
