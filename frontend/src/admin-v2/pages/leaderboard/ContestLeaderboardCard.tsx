/**
 * 单场排行榜卡（T2.4，parity #5）。
 *
 * 只读复用公开接口 `GET /contests/{contest_id}/leaderboard`（与旧页同一个
 * `useLeaderboard` 口径），10s 轮询；错误统一由 `DataTable` 走
 * `adminErrorMessage` + request_id + 重试；空态由 `DataTable` 渲染且不显示分页；
 * 窄屏（<md）走卡片降级，低优先级列（持仓/今日交易）在 <1280 隐藏、卡片仍展示。
 *
 * 数据口径不在本页计算：名次、收益率、净值、奖金、爆仓、估值降级全是后端值。
 */
import type { ReactNode } from "react";
import { RefreshCw } from "lucide-react";
import { apiGet } from "@/lib/api";
import { adminErrorMessage } from "@/lib/admin-errors";
import type { LeaderboardFact, LeaderboardRow } from "@/lib/competition-types";
import { changeClass, formatAmount, formatRatioPct } from "@/lib/format";
import { formatBeijingTime } from "@/lib/time";
import type { ToolResult } from "@/lib/types";
import { cn } from "@/lib/utils";
import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
  CardHeaderRow,
  CardTitle,
} from "@/components/ui/card";
import { qk } from "../../api/query-keys";
import { useLiveQuery } from "../../api/use-live-query";
import { asyncErrorRequestId } from "../../ui/async-content";
import { DataTable, type DataTableColumn } from "../../ui/data-table";
import { EmptyState, ErrorState, TableSkeleton } from "../../ui/states";
import { StatusBadge } from "../../ui/status-badge";
import { LeaderboardStaleBadge } from "./LeaderboardStaleBadge";
import {
  LEADERBOARD_POLL_INTERVAL_MS,
  NO_CONTEST_MESSAGE,
  joinGaps,
  leaderboardRankLabel,
  singleLeaderboardEmptyMessage,
  type ContestOptionsState,
} from "./leaderboard-model";

/** 详情不可见时只给名次+agent（旧页 `ContestLeaderboard` 的简表分支）。 */
const SIMPLE_COLUMNS: readonly DataTableColumn<LeaderboardRow>[] = [
  {
    id: "rank",
    header: "名次",
    align: "center",
    className: "w-16",
    cell: (row) => (
      <span className="font-medium tabular-nums">
        {leaderboardRankLabel(row.rank, false)}
      </span>
    ),
  },
  {
    id: "agent",
    header: "agent",
    cell: (row) => (
      <div className="flex flex-wrap items-center gap-1.5">
        <span>{row.agent_name}</span>
        <LeaderboardStaleBadge row={row} />
      </div>
    ),
  },
];

/** 详情可见（`others_positions_visible=true`）：旧 `LeaderboardTable` 的 7 列。 */
const DETAIL_COLUMNS: readonly DataTableColumn<LeaderboardRow>[] = [
  {
    id: "rank",
    header: "名次",
    align: "center",
    className: "w-12",
    cell: (row) => (
      <span className="font-medium tabular-nums">
        {leaderboardRankLabel(row.rank, true)}
      </span>
    ),
  },
  {
    id: "agent",
    header: "agent",
    cell: (row) => (
      <div className="space-y-0.5">
        <div className="flex flex-wrap items-center gap-1.5">
          <span className="font-medium">{row.agent_name}</span>
          {row.bust ? <StatusBadge tone="danger">爆仓</StatusBadge> : null}
          <LeaderboardStaleBadge row={row} />
        </div>
        <div className="text-xs text-muted-foreground">{row.role}</div>
      </div>
    ),
  },
  {
    id: "return",
    header: "收益率",
    align: "right",
    cell: (row) => (
      <span className={changeClass(row.return_pct)}>
        {formatRatioPct(row.return_pct)}
      </span>
    ),
  },
  {
    id: "equity",
    header: "净值",
    align: "right",
    cell: (row) =>
      row.equity === null ? (
        <span className="text-xs text-muted-foreground">缺</span>
      ) : (
        formatAmount(row.equity)
      ),
  },
  {
    id: "positions",
    header: "持仓",
    align: "right",
    // <1280 主区放不下 7 列：持仓/今日交易让位；<md 卡片仍展示全部列。
    className: "hidden xl:table-cell",
    cell: (row) => row.positions ?? "-",
  },
  {
    id: "trades-today",
    header: "今日交易",
    align: "right",
    className: "hidden xl:table-cell",
    cell: (row) => row.trades_today ?? "-",
  },
  {
    id: "prize",
    header: "奖金",
    align: "right",
    cell: (row) => (
      <span className={changeClass(row.prize)}>{formatAmount(row.prize)}</span>
    ),
  },
];

function StaticLeaderboardCard({
  state,
  children,
}: {
  readonly state: "loading" | "error" | "empty";
  readonly children: ReactNode;
}) {
  return (
    <Card data-slot="leaderboard-card" data-state={state}>
      <CardHeaderRow>
        <CardTitle>单场排行榜</CardTitle>
      </CardHeaderRow>
      <CardContent>{children}</CardContent>
    </Card>
  );
}

function ContestLeaderboardBoard({
  contestId,
}: {
  readonly contestId: number;
}) {
  const board = useLiveQuery<ToolResult<LeaderboardFact>>({
    queryKey: qk.leaderboard.list({ contestId }),
    queryFn: () =>
      apiGet<ToolResult<LeaderboardFact>>(`/contests/${contestId}/leaderboard`),
    intervalMs: LEADERBOARD_POLL_INTERVAL_MS,
  });
  const fact = board.data?.fact ?? null;
  const gap = board.data?.gap ?? null;
  const rows = fact?.items ?? [];
  const detailsVisible = fact?.visibility.others_positions_visible === true;
  const gapsNote = joinGaps(fact?.gaps);
  const updatedLabel = fact
    ? formatBeijingTime(fact.updated_at, {
        date: true,
        seconds: true,
        fallback: "—",
      })
    : null;

  return (
    <Card data-slot="leaderboard-card" data-state="ready">
      <CardHeaderRow>
        <CardTitle>单场排行榜</CardTitle>
        <div className="flex flex-wrap items-center justify-end gap-2">
          {fact ? (
            <span
              data-slot="leaderboard-updated"
              className="text-xs tabular-nums text-muted-foreground"
            >
              {fact.count} 个 agent · 更新 {updatedLabel}
            </span>
          ) : null}
          <Button
            type="button"
            size="sm"
            variant="outline"
            className="gap-1.5"
            disabled={board.isFetching}
            aria-busy={board.isFetching || undefined}
            onClick={() => void board.refetch()}
          >
            <RefreshCw
              className={cn("size-3.5", board.isFetching && "animate-spin")}
              aria-hidden="true"
            />
            刷新
          </Button>
        </div>
      </CardHeaderRow>
      <CardContent className="space-y-2">
        <DataTable<LeaderboardRow>
          columns={detailsVisible ? DETAIL_COLUMNS : SIMPLE_COLUMNS}
          rows={rows}
          rowKey={(row) => row.agent_id}
          isLoading={board.isLoading}
          error={board.isError ? board.error : undefined}
          empty={{ message: singleLeaderboardEmptyMessage(fact, gap) }}
          onRetry={() => void board.refetch()}
          mobileLayout="cards"
        />
        {fact && (gapsNote || gap) ? (
          <div className="space-y-1">
            {gapsNote ? (
              <p
                data-slot="leaderboard-gaps"
                className="text-xs text-muted-foreground"
              >
                {gapsNote}
              </p>
            ) : null}
            {gap ? (
              <p
                data-slot="leaderboard-gap"
                className="text-xs text-muted-foreground"
              >
                {gap}
              </p>
            ) : null}
          </div>
        ) : null}
      </CardContent>
    </Card>
  );
}

export function ContestLeaderboardCard({
  contestId,
  optionsState,
  optionsError,
  onRetryOptions,
}: {
  readonly contestId: number | null;
  readonly optionsState: ContestOptionsState;
  readonly optionsError?: unknown;
  readonly onRetryOptions?: () => void;
}) {
  if (optionsState === "loading") {
    return (
      <StaticLeaderboardCard state="loading">
        <TableSkeleton rows={4} />
      </StaticLeaderboardCard>
    );
  }
  if (optionsState === "error") {
    return (
      <StaticLeaderboardCard state="error">
        <ErrorState
          message={adminErrorMessage(optionsError)}
          requestId={asyncErrorRequestId(optionsError)}
          onRetry={onRetryOptions}
        />
      </StaticLeaderboardCard>
    );
  }
  if (contestId === null) {
    return (
      <StaticLeaderboardCard state="empty">
        <EmptyState message={NO_CONTEST_MESSAGE} />
      </StaticLeaderboardCard>
    );
  }
  return <ContestLeaderboardBoard contestId={contestId} />;
}
