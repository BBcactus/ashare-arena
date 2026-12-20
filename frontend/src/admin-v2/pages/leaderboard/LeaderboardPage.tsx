/**
 * 管理后台 v2 · 排行榜 / 战绩（T2.4，parity #5，只读）。
 *
 * 旧页 `pages/admin/AdminLeaderboardPage.tsx`（221 行）的 v2 重写：
 * - 顶部赛事选择（v2 自建 OptionPicker，Popover + cmdk）+「只读」徽标；
 * - 单场排行榜卡（10s 轮询，`GET /contests/{id}/leaderboard`）：
 *   详情可见性由 `fact.visibility.others_positions_visible` 决定；
 * - 跨场战绩卡（`GET /agent-records`，分页进 URL `?page=`）。
 *
 * 只读复用与用户端相同的公开接口，排行算法/口径不在这里计算也不改动。
 * 验收要点：错误统一 `adminErrorMessage`；空态不渲染分页；`mobileLayout="cards"`；
 * 低优先级列在 <1280 隐藏、<md 卡片仍展示。
 */
import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import type { Contest } from "@/lib/competition-types";
import { listAdminContests } from "@/lib/admin-api";
import { TooltipProvider } from "@/components/ui/tooltip";
import { qk } from "../../api/query-keys";
import { PageHeader } from "../../ui/page-header";
import { StatusBadge } from "../../ui/status-badge";
import { ContestLeaderboardCard } from "./ContestLeaderboardCard";
import { OptionPicker } from "./OptionPicker";
import { RecordsCard } from "./RecordsCard";
import {
  CONTEST_OPTIONS_PAGE_SIZE,
  CONTEST_OPTIONS_STALE_MS,
  contestOptions,
  contestOptionsStateOf,
  contestPickerPlaceholder,
  parseContestOptionValue,
  resolveSelectedContestId,
} from "./leaderboard-model";

export function LeaderboardPage() {
  const [pickedId, setPickedId] = useState<number | null>(null);
  const contests = useQuery<{ items: Contest[]; count: number }>({
    queryKey: qk.contests.list({ pageSize: CONTEST_OPTIONS_PAGE_SIZE }),
    queryFn: () => listAdminContests(),
    staleTime: CONTEST_OPTIONS_STALE_MS,
  });
  const items = contests.data?.items ?? [];
  const options = contestOptions(items);
  const current = resolveSelectedContestId(pickedId, items);
  const contestsState = contestOptionsStateOf(contests);
  const value = current === null ? "" : String(current);

  return (
    <TooltipProvider delayDuration={200}>
      <div data-slot="admin-leaderboard-page" className="space-y-6">
        <PageHeader
          title="排行榜 / 战绩"
          badges={<StatusBadge tone="neutral">只读</StatusBadge>}
          actions={
            <div className="w-full sm:w-72">
              <OptionPicker
                value={value}
                placeholder={contestPickerPlaceholder(contestsState)}
                searchPlaceholder="搜比赛名或编号"
                ariaLabel="选择比赛"
                options={options}
                disabled={contestsState !== "ready"}
                onSelect={(next) => {
                  const contestId = parseContestOptionValue(next);
                  if (contestId !== null) setPickedId(contestId);
                }}
              />
            </div>
          }
        />
        <ContestLeaderboardCard
          contestId={current}
          optionsState={contestsState}
          optionsError={contests.error}
          onRetryOptions={() => void contests.refetch()}
        />
        <RecordsCard />
      </div>
    </TooltipProvider>
  );
}

export default LeaderboardPage;
