/**
 * agent 查询/变更定义（TanStack Query）：身份 / 对话 / 自选。
 * queryKey 约定：['agent', resource, ...params]、['watch', resource, ...params]。
 */
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { apiDelete, apiGet, apiPost } from "@/lib/api";
import type {
  ActivityFact,
  AgentMe,
  ChatMessagesResult,
  QuotesResult,
  SendDirectiveResult,
  WatchItem,
  WatchSource,
  WatchlistResult,
} from "@/lib/agent-types";
import type { ToolResult } from "@/lib/types";

/** 当前 agent 身份（dev 模式下后端退化为第一个 agent）。 */
export function useAgentMe() {
  return useQuery({
    queryKey: ["agent", "me"],
    queryFn: () => apiGet<AgentMe>("/agent/me"),
    retry: false,
    staleTime: 30_000,
  });
}

/** 首次接入：创建 agent（dev 模式免 owner key；线上需 `X-ZT-Key`）。 */
export function useCreateAgent() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (input: { name: string; role?: string; capital?: number }) =>
      apiPost<{ agent_id: number; name: string }>("/agents", input),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ["agent", "me"] });
    },
  });
}

/** 对话消息：3s 轮询（agent 回复由本地 listener 回灌，前端无推送通道）。 */
export function useChatMessages(limit = 100) {
  return useQuery({
    queryKey: ["agent", "messages", limit],
    queryFn: () =>
      apiGet<ChatMessagesResult>("/chat/messages", { limit }),
    refetchInterval: 3000,
  });
}

/** 发一条用户指令（落库 + 唤醒 agent）。 */
export function useSendDirective() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (content: string) =>
      apiPost<ToolResult<SendDirectiveResult>>("/chat/messages", { content }),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ["agent", "messages"] });
    },
  });
}

/** 自选清单（source 省略 = 用户 + agent 全部）。 */
export function useWatchlist(source?: WatchSource) {
  return useQuery({
    queryKey: ["watch", "list", source ?? "all"],
    queryFn: () => apiGet<WatchlistResult>("/watchlist", { source }),
    refetchInterval: 15_000,
  });
}

/** 批量补行情（自选表用，最多 50 只）。5s 刷新。 */
export function useWatchQuotes(codes: string[]) {
  return useQuery({
    queryKey: ["watch", "quotes", codes.join(",")],
    queryFn: () =>
      apiGet<QuotesResult>("/market/quotes", { codes: codes.join(",") }),
    enabled: codes.length > 0,
    refetchInterval: 5000,
  });
}

export interface AddWatchInput {
  code: string;
  name?: string;
  source?: WatchSource;
  note?: string;
}

export function useAddWatch() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (input: AddWatchInput) =>
      apiPost<ToolResult<WatchItem>>("/watchlist", input),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ["watch"] });
    },
  });
}

export function useRemoveWatch() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ code, source }: { code: string; source?: WatchSource }) =>
      apiDelete<ToolResult<{ code: string; removed: number }>>(
        `/watchlist/${code}`,
        { source }
      ),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ["watch"] });
    },
  });
}

/** agent 活动流：唤醒 / 笔记 / 计划 / 议程（15s 轮询，比对话松一档）。 */
export function useAgentActivity(limit = 50) {
  return useQuery({
    queryKey: ["agent", "activity", limit],
    queryFn: () => apiGet<ToolResult<ActivityFact>>("/activity", { limit }),
    refetchInterval: 15_000,
  });
}

