/**
 * 轮次终态后的查询失效清单（私聊 `useTurnStream` 与群聊 `useRoomTurnStreams` 共用）。
 *
 * 为什么必须带上 `model-selection`（item 561）：DSH 从旧污染会话升级后的首轮真实 DM
 * 会在轮内换新会话并恢复本地默认模型；`/agent/model-selection` 的
 * `observed_current` / `selected_value` 直到这一轮结束才反映新值。只刷消息列表的话，
 * 头部模型按钮要等 15s staleTime / 30s 轮询甚至重开会话才更新。
 *
 * 私聊与群聊（群聊每个 agent 一条 batch 流）终态都按同一份 key 失效，避免漏一边。
 */
import type { QueryClient } from "@tanstack/react-query";
import type { AgentId } from "@/lib/identity-ids";

export type TurnFinishedQueryKey = ReadonlyArray<string>;

export function turnFinishedQueryKeys(
  agentId: AgentId | null | undefined,
): TurnFinishedQueryKey[] {
  const keys: TurnFinishedQueryKey[] = [
    ["agent", "messages"],
    ["agent", "active-turn"],
  ];
  const id = (agentId ?? "").trim();
  if (id) keys.push(["agent", "model-selection", id]);
  return keys;
}

/** 失效轮次相关的服务端事实；只发 invalidate，具体 refetch 由 Query 决定。 */
export function invalidateTurnFinishedQueries(
  qc: Pick<QueryClient, "invalidateQueries">,
  agentId: AgentId | null | undefined,
): void {
  for (const queryKey of turnFinishedQueryKeys(agentId)) {
    void qc.invalidateQueries({ queryKey });
  }
}
