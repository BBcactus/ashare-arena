import type { AgentId } from "@/lib/identity-ids";
/**
 * 竞技查询/变更（TanStack Query）：赛事列表 / 详情 / 排行榜 / 报名 / 建赛。
 * queryKey 约定：['contest', resource, ...params]。
 */
import {
  useMutation,
  useQueries,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";

import { apiGet, apiPost } from "@/lib/api";
import type {
  AgentRecordDetailFact,
  AgentRecordLeaderboardFact,
  Contest,
  ContestAnnouncementFact,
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
        limit: 200,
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

/** 本场提示词的下发状态：事件记录只增不改，30s 缓存够用。 */
export function useContestAnnouncements(contestId: number | null) {
  return useQuery({
    queryKey: ["contest", "announcements", contestId],
    queryFn: () =>
      apiGet<ContestAnnouncementFact>(`/contests/${contestId}/announcements`),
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

/** 报名：`mutationFn` 收目标 agent——用户页面替哪个 agent 报名必须显式指定。 */
export function useJoinContest(contestId: number) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (agentId: AgentId) =>
      apiPost<ContestEntry>(`/contests/${contestId}/join`, {}, { agentId }),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ["contest", "me", contestId] });
      void qc.invalidateQueries({ queryKey: ["contest", "leaderboard", contestId] });
      void qc.invalidateQueries({ queryKey: ["contest", "list"] });
    },
  });
}

export interface MyEntry {
  contest_id: number;
  agent_id: AgentId;
  status: ContestEntry["status"] | null;
}

/** 单个 agent 在本场的报名状态（未报名时 status 为 null）。 */
export function useMyEntry(contestId: number | null, agentId: AgentId | null) {
  return useQuery({
    queryKey: ["contest", "me", contestId, agentId],
    queryFn: () =>
      apiGet<MyEntry>(`/contests/${contestId}/me`, undefined, { agentId }),
    enabled: contestId !== null && agentId !== null,
  });
}

/**
 * 用户视角：名下每个 agent 在本场的报名状态。
 * 一个 agent 一个请求（后端只有 agent 身份的 `/me`），用 `useQueries` 并起来，不循环调 hook。
 */
export function useMyEntries(contestId: number | null, agentIds: AgentId[]) {
  return useQueries({
    queries: agentIds.map((agentId) => ({
      queryKey: ["contest", "me", contestId, agentId],
      queryFn: () =>
        apiGet<MyEntry>(`/contests/${contestId}/me`, undefined, { agentId }),
      enabled: contestId !== null,
    })),
  });
}

export function useCancelEntry(contestId: number) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (agentId: AgentId) =>
      apiPost<ContestEntry>(`/contests/${contestId}/cancel`, {}, { agentId }),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ["contest", "me", contestId] });
      void qc.invalidateQueries({ queryKey: ["contest", "leaderboard", contestId] });
      void qc.invalidateQueries({ queryKey: ["contest", "list"] });
    },
  });
}

/** 跨场战绩榜（已结算比赛聚合），排序由后端定：胜率降 → 爆仓率升 → 平均收益降。 */
export function useAgentRecordLeaderboard(page = 1, pageSize = 20) {
  return useQuery({
    queryKey: ["agent-record", "leaderboard", page, pageSize],
    queryFn: () =>
      apiGet<ToolResult<AgentRecordLeaderboardFact>>("/agent-records", {
        page,
        page_size: pageSize,
      }),
    staleTime: 60_000,
  });
}

/** 单个 agent 的逐场战绩；展开榜单行时才查。 */
export function useAgentRecords(agentId: AgentId | null, pageSize = 200) {
  return useQuery({
    queryKey: ["agent-record", "detail", agentId, pageSize],
    queryFn: () =>
      apiGet<ToolResult<AgentRecordDetailFact>>(`/agent-records/${agentId}`, {
        page: 1,
        page_size: pageSize,
      }),
    enabled: agentId !== null,
    staleTime: 60_000,
  });
}

export function useWithdrawContest(contestId: number) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ reason, agentId }: { reason: string; agentId: AgentId }) =>
      apiPost<ContestEntry>(
        `/contests/${contestId}/withdraw`,
        { reason },
        { agentId }
      ),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ["contest", "me", contestId] });
      void qc.invalidateQueries({ queryKey: ["contest", "leaderboard", contestId] });
    },
  });
}
