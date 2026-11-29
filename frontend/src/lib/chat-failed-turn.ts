/**
 * 失败行（`TurnFailureRow`）该挂在哪一轮（纯函数，`chat-failed-turn.test.ts` 覆盖）。
 *
 * 现场反馈（2026-11-26，/chat 页 design feedback）：失败行「每次有失败会卡在对话最下面」。
 * 修复前它渲染在 `items` + `pending` 之后、`bottomRef` 之前，是一条**不属于任何一轮**
 * 的尾巴——只要 `activeBatchId` 不变、`stream.status` 还是 `error`，它就钉在列表末尾：
 *
 * - 失败后新消息还停在 `pending`（请求没回来、`activeBatchId` 还没换）时，它会掉到
 *   新消息**下面**，读起来像是新消息的回复；
 * - 它和失败那一轮的 user 消息之间隔着后续消息，看不出是哪一轮失败了。
 *
 * 修复后按 `batch_id` 认领：失败行插在**该轮最后一条已落库消息**（正常就是那条 user
 * 消息）之后，也就是 agent 气泡本该出现的位置。`activeBatchId` 一换（下一轮开始），
 * `stream.batchId === activeBatchId` 不再成立，上一轮的失败行自动退场。
 *
 * 规则唤醒（`GET /chat/active-turn` 派生的 batch）没有 user 消息可挂，`afterIndex`
 * 回 -1，由调用方退回列表末尾——那种轮次本来就在最下面，位置是对的。
 */
import type { ChatMessage } from "./agent-types.ts";
import type { TurnStreamStatus } from "./turn-events.ts";

export interface FailedTurnPlacement {
  /** 这一轮要不要渲染失败行：轮次已结束（error）+ 归属当前 batch + agent 气泡还没落库 */
  visible: boolean;
  /** 失败行插在 `items` 第几条之后；-1 = 这一轮没有可挂的消息（规则唤醒），退回列表末尾 */
  afterIndex: number;
}

export interface FailedTurnInput {
  items: ReadonlyArray<Pick<ChatMessage, "role" | "batch_id">>;
  /** 当前轮 batch（`deriveChatTurns` 派生） */
  activeBatchId: string | null;
  /** 事件流状态属于哪个 batch（换 batch 的瞬间 effect 还没重跑，靠它挡住上一轮的终态） */
  streamBatchId: string | null;
  streamStatus: TurnStreamStatus;
  /** 本轮的 agent 气泡已落库（不再需要流式/失败状态顶上） */
  materialized: boolean;
}

export function placeFailedTurn({
  items,
  activeBatchId,
  streamBatchId,
  streamStatus,
  materialized,
}: FailedTurnInput): FailedTurnPlacement {
  const visible =
    activeBatchId !== null &&
    streamBatchId === activeBatchId &&
    !materialized &&
    streamStatus === "error";
  if (!visible) return { visible: false, afterIndex: -1 };

  // 同一轮可能有多条消息（user + 已落库的 agent）：挂在最后一条之后，等价于「agent 回复位」
  for (let index = items.length - 1; index >= 0; index -= 1) {
    if (items[index]!.batch_id === activeBatchId) {
      return { visible: true, afterIndex: index };
    }
  }
  return { visible: true, afterIndex: -1 };
}
