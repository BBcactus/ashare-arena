/**
 * 竞技查询/变更（TanStack Query）：赛事列表 / 详情 / 排行榜 / 报名 / 建赛。
 * queryKey 约定：['contest', resource, ...params]。
 */
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { apiGet, apiPost } from "@/lib/api";
import type {
  Contest,
  ContestEntry,
  ContestStatus,
  LeaderboardFact,
} from "@/lib/competition-types";
import type { ToolResult } from "@/lib/types";

export function useContests(status?: ContestStatus) {
  return useQuery({
    queryKey: ["contest", "list", status ?? "all"],
    queryFn: () =>
      apiGet<{ items: Contest[]; count: number }>("/contests", {
        status,
        limit: 50,
      }),
    staleTime: 30_000,
  });
}

export function useContest(contestId: number | null) {
  return useQuery({
    queryKey: ["contest", "detail", contestId],
    queryFn: () => apiGet<Contest>(`/contests/${contestId}`),
    enabled: contestId !== null,
    staleTime: 30_000,
  });
}

/** 排行榜：净值按实时行情重估，10s 刷新一次。 */
export function useLeaderboard(contestId: number | null) {
  return useQuery({
    queryKey: ["contest", "leaderboard", contestId],
    queryFn: () =>
      apiGet<ToolResult<LeaderboardFact>>(`/contests/${contestId}/leaderboard`),
    enabled: contestId !== null,
    refetchInterval: 10_000,
  });
}

export function useJoinContest(contestId: number) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: () => apiPost<ContestEntry>(`/contests/${contestId}/join`, {}),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ["contest", "leaderboard", contestId] });
      void qc.invalidateQueries({ queryKey: ["contest", "list"] });
    },
  });
}

export interface MyEntry {
  contest_id: number;
  agent_id: number;
  status: ContestEntry["status"] | null;
}

/** 当前 agent 在本场的报名状态（未报名时 status 为 null）。 */
export function useMyEntry(contestId: number | null, agentId: number | null) {
  return useQuery({
    queryKey: ["contest", "me", contestId, agentId],
    queryFn: () => apiGet<MyEntry>(`/contests/${contestId}/me`),
    enabled: contestId !== null && agentId !== null,
  });
}

export function useCancelEntry(contestId: number) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: () => apiPost<ContestEntry>(`/contests/${contestId}/cancel`, {}),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ["contest", "me", contestId] });
      void qc.invalidateQueries({ queryKey: ["contest", "leaderboard", contestId] });
      void qc.invalidateQueries({ queryKey: ["contest", "list"] });
    },
  });
}

export function useWithdrawContest(contestId: number) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (reason: string) =>
      apiPost<ContestEntry>(`/contests/${contestId}/withdraw`, { reason }),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ["contest", "me", contestId] });
      void qc.invalidateQueries({ queryKey: ["contest", "leaderboard", contestId] });
    },
  });
}
