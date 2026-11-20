/**
 * 竞技查询/变更（TanStack Query）：赛事列表 / 详情 / 排行榜 / 报名 / 建赛。
 * queryKey 约定：['contest', resource, ...params]。
 */
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { apiGet, apiPost } from "@/lib/api";
import type {
  Contest,
  ContestDuration,
  ContestEligibility,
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

export interface CreateContestInput {
  name: string;
  start_date: string;
  duration: ContestDuration;
  end_date?: string;
  entry_fee?: number;
  eligibility?: ContestEligibility;
  initial_capital?: number;
}

export function useCreateContest() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (input: CreateContestInput) =>
      apiPost<Contest>("/contests", input),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ["contest", "list"] });
    },
  });
}
