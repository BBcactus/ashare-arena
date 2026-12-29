import { useQueries } from "@tanstack/react-query";
import {
  fetchHealth,
  getAdminDataHealth,
  getAdminRiskStatus,
  listAdminAgentPage,
  listAdminContestEntries,
  listAdminContests,
  listAdminCostOverview,
  listAdminDeadLetters,
  listAdminEvents,
  listAdminTasks,
  type AdminContestEntry,
} from "@/lib/admin-api";
import type { AdminPermissionPrincipal } from "../../api/permissions";
import { qk } from "../../api/query-keys";
import type { AdminBadgeCounts } from "../../shell/AdminSidebar";
import type { AsyncQuerySnapshot } from "../../ui/async-content";
import {
  OVERVIEW_DATA_HEALTH_POLL_INTERVAL_MS,
  OVERVIEW_POLL_INTERVAL_MS,
  buildOverviewBadgeCounts,
  visibleOverviewSources,
  type ContestsOverviewData,
  type OverviewSource,
  type OverviewSourceData,
  type OverviewSourceDataMap,
} from "./overview-model";

/**
 * 运行总览数据层：`useQueries` 并行拉现有接口，每个来源一条独立缓存 + 10s 轮询。
 *
 * - 只查询当前管理员有权限的来源（无权限来源不进 queries 数组，不发请求）；
 * - 页面与侧栏徽标共用同一组 key（`qk.overviewSources.source(source)`），同页只发一轮请求；
 * - 来源失败不影响其它来源：每个 query 的 data/error 原样交给卡片自己的 `AsyncContent`。
 */

async function fetchContestsOverview(): Promise<ContestsOverviewData> {
  const page = await listAdminContests();
  const applying = page.items.filter((contest) => contest.status === "applying");
  const entriesByContest: Record<number, AdminContestEntry[]> = {};
  const snapshots = await Promise.all(
    applying.map(async (contest) => ({
      contestId: contest.id,
      entries: (await listAdminContestEntries(contest.id)).items,
    })),
  );
  for (const snapshot of snapshots) {
    entriesByContest[snapshot.contestId] = snapshot.entries;
  }
  return { contests: page.items, entriesByContest };
}

export async function fetchOverviewSource(
  source: OverviewSource,
): Promise<OverviewSourceDataMap[OverviewSource]> {
  switch (source) {
    case "health":
      return fetchHealth();
    case "agents":
      return listAdminAgentPage({ page: 1, page_size: 200 });
    case "costs":
      return listAdminCostOverview(1, 50);
    case "contests":
      return fetchContestsOverview();
    case "risk":
      return getAdminRiskStatus("active");
    case "dataHealth":
      return getAdminDataHealth();
    case "events":
      return listAdminEvents({ page: 1, page_size: 8 });
    case "deadLetters":
      return listAdminDeadLetters(1, 10);
    case "tasks":
      return listAdminTasks();
  }
}

export type OverviewQueryResults = Readonly<
  Partial<Record<OverviewSource, AsyncQuerySnapshot<unknown>>>
>;

export interface OverviewQueriesState {
  readonly sources: readonly OverviewSource[];
  readonly results: OverviewQueryResults;
  /** 已取到数据的来源（按来源类型收窄，未加载/失败的来源缺键）。 */
  readonly data: OverviewSourceData;
  /** 各来源 `dataUpdatedAt` 的最大值（毫秒；都没有成功过为 0）。 */
  readonly dataUpdatedAt: number;
  readonly isFetching: boolean;
  readonly refetchAll: () => void;
}

export function useOverviewQueries(
  principal: AdminPermissionPrincipal | null | undefined,
): OverviewQueriesState {
  const sources = visibleOverviewSources(principal);
  const rawResults = useQueries({
    queries: sources.map((source) => ({
      queryKey: qk.overviewSources.source(source),
      queryFn: () => fetchOverviewSource(source),
      refetchInterval:
        source === "dataHealth"
          ? OVERVIEW_DATA_HEALTH_POLL_INTERVAL_MS
          : OVERVIEW_POLL_INTERVAL_MS,
      refetchOnWindowFocus: true,
    })),
  });

  const results: Partial<Record<OverviewSource, AsyncQuerySnapshot<unknown>>> = {};
  const data: OverviewSourceData = {};
  let dataUpdatedAt = 0;
  let isFetching = false;
  const refetchers: Array<() => unknown> = [];

  sources.forEach((source, index) => {
    const raw = rawResults[index] as
      | (AsyncQuerySnapshot<unknown> & { readonly dataUpdatedAt?: number })
      | undefined;
    if (!raw) return;
    results[source] = raw;
    if (raw.data !== undefined && raw.data !== null) {
      (data as Record<string, unknown>)[source] = raw.data;
      if (typeof raw.dataUpdatedAt === "number" && raw.dataUpdatedAt > dataUpdatedAt) {
        dataUpdatedAt = raw.dataUpdatedAt;
      }
    }
    if (raw.isFetching === true) isFetching = true;
    if (typeof raw.refetch === "function") {
      const query = raw;
      refetchers.push(() => query.refetch());
    }
  });

  return {
    sources,
    results,
    data,
    dataUpdatedAt,
    isFetching,
    refetchAll: () => {
      for (const refetch of refetchers) void refetch();
    },
  };
}

/** 按来源收窄的查询结果读取（来源未可见/未配置时为 undefined）。 */
export function sourceQuery<K extends OverviewSource>(
  results: OverviewQueryResults,
  source: K,
): AsyncQuerySnapshot<OverviewSourceDataMap[K]> | undefined {
  return results[source] as AsyncQuerySnapshot<OverviewSourceDataMap[K]> | undefined;
}

/**
 * 侧栏徽标数据源（AdminShell 用）：与页面共用同一组总览查询，React Query 去重。
 * 无权限/未取到数的来源不产生徽标键（不显示 0 假装）。
 */
export function useAdminOverviewBadgeCounts(
  principal: AdminPermissionPrincipal | null | undefined,
): AdminBadgeCounts {
  const { data } = useOverviewQueries(principal);
  return buildOverviewBadgeCounts(principal, data);
}
