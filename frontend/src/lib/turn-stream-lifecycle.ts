/**
 * `useTurnStream` 的订阅生命周期判定（纯函数，`turn-stream-lifecycle.test.ts` 覆盖）。
 *
 * 为什么单独拆出来：effect cleanup 里「batch 变空」有两种完全不同的含义——
 * - 同一 agent 的当前轮收尾（`/chat/active-turn` 回 `null`）：在途 SSE 仍可能
 *   要送 `text/done`，不能中断（DSH 先调 `wake_done` 收尾 run，active-turn 会
 *   早于 SSE 终态翻空，item 548）；
 * - 换到新的非空 batch、换 agent：旧流必须中断，免得串到下一轮/下一个会话。
 * 组件卸载的中断由 hook 单独的 unmount effect 负责，不走这里。
 */
export interface TurnStreamTarget {
  batchId: string | null;
  agentId: string | null;
}

/** effect cleanup 时：是否应 abort 旧 SSE。 */
export function shouldAbortTurnStreamOnCleanup(
  previous: TurnStreamTarget,
  next: TurnStreamTarget
): boolean {
  if (previous.agentId !== next.agentId) return true;
  return next.batchId !== null;
}
