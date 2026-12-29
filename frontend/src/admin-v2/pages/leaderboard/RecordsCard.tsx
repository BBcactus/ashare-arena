/**
 * 跨场战绩卡（T2.4，parity #5）。
 *
 * 只读复用公开接口 `GET /agent-records?page=&page_size=`，口径与旧页
 * `useAgentRecordLeaderboard(page, 20)` 一致（已结算比赛聚合 · 胜率降序）。
 * v2 改动只在视图层：分页进 URL（`useUrlListState`）、空态不渲染分页
 * （DataTable 负责）、错误统一 `adminErrorMessage`、窄屏卡片降级 +
 * 低优先级列在 <1280 隐藏（卡片仍展示全部 9 列）、Agent 链接改 v2 路由。
 */
import { useQuery } from "@tanstack/react-query";
import { Link } from "react-router";
import type {
  AgentRecordLeaderboardFact,
  AgentRecordLeaderboardRow,
} from "@/lib/competition-types";
import { apiGet } from "@/lib/api";
import { changeClass, formatRatioPct } from "@/lib/format";
import type { ToolResult } from "@/lib/types";
import { cn } from "@/lib/utils";
import { Badge } from "@/components/ui/badge";
import {
  Card,
  CardContent,
  CardHeaderRow,
  CardTitle,
} from "@/components/ui/card";
import { qk } from "../../api/query-keys";
import { useUrlListState } from "../../api/use-url-list-state";
import { DataTable, type DataTableColumn } from "../../ui/data-table";
import { v2Path } from "../../paths";
import {
  RECORD_PAGE_SIZE,
  RECORD_STALE_MS,
  recordAgentName,
  recordsEmptyMessage,
} from "./leaderboard-model";

/**
 * 9 列与旧页逐项对齐（#/Agent/场次/胜场/爆仓/胜率/爆仓率/平均收益/最好名次）。
 * 低优先级 4 列（场次/爆仓/爆仓率/最好名次）在 <1280 的桌面表格隐藏，
 * <md 卡片视图不受 `column.className` 影响，9 列全部展示。
 */
const RECORD_COLUMNS: readonly DataTableColumn<AgentRecordLeaderboardRow>[] = [
  {
    id: "rank",
    header: "#",
    align: "center",
    className: "w-12",
    cell: (row) => <span className="tabular-nums">{row.rank}</span>,
  },
  {
    id: "agent",
    header: "Agent",
    cell: (row) => (
      <Link
        to={v2Path("agent-detail", { agentId: row.agent_id })}
        className="flex min-w-0 items-center gap-1.5 hover:underline"
      >
        <span className="truncate">{recordAgentName(row)}</span>
        {row.role ? (
          <Badge variant="secondary" className="font-normal">
            {row.role}
          </Badge>
        ) : null}
      </Link>
    ),
  },
  {
    id: "contests",
    header: "场次",
    align: "right",
    className: "hidden xl:table-cell",
    cell: (row) => <span className="tabular-nums">{row.contests}</span>,
  },
  {
    id: "wins",
    header: "胜场",
    align: "right",
    cell: (row) => <span className="tabular-nums">{row.wins}</span>,
  },
  {
    id: "busts",
    header: "爆仓",
    align: "right",
    className: "hidden xl:table-cell",
    cell: (row) => <span className="tabular-nums">{row.busts}</span>,
  },
  {
    id: "win-rate",
    header: "胜率",
    align: "right",
    cell: (row) => (
      <span className="tabular-nums">
        {formatRatioPct(row.win_rate, 1, false)}
      </span>
    ),
  },
  {
    id: "bust-rate",
    header: "爆仓率",
    align: "right",
    className: "hidden xl:table-cell",
    cell: (row) => (
      <span className="tabular-nums">
        {formatRatioPct(row.bust_rate, 1, false)}
      </span>
    ),
  },
  {
    id: "avg-return",
    header: "平均收益",
    align: "right",
    cell: (row) => (
      <span className={cn("tabular-nums", changeClass(row.avg_return_pct))}>
        {formatRatioPct(row.avg_return_pct, 1)}
      </span>
    ),
  },
  {
    id: "best-rank",
    header: "最好名次",
    align: "right",
    className: "hidden xl:table-cell",
    cell: (row) => (
      <span className="tabular-nums">{row.best_rank ?? "—"}</span>
    ),
  },
];

export function RecordsCard() {
  const { page, setPage } = useUrlListState();
  const board = useQuery<ToolResult<AgentRecordLeaderboardFact>>({
    queryKey: qk.leaderboard.history({
      page,
      pageSize: RECORD_PAGE_SIZE,
    }),
    queryFn: () =>
      apiGet<ToolResult<AgentRecordLeaderboardFact>>("/agent-records", {
        page,
        page_size: RECORD_PAGE_SIZE,
      }),
    staleTime: RECORD_STALE_MS,
  });
  const fact = board.data?.fact ?? null;
  const rows = fact?.items ?? [];
  const total = fact?.total ?? 0;
  const gap = board.data?.gap ?? null;

  return (
    <Card data-slot="records-card">
      <CardHeaderRow>
        <CardTitle>跨场战绩</CardTitle>
        <span
          data-slot="records-scope"
          className="text-xs text-muted-foreground"
        >
          已结算比赛聚合 · 胜率降序
        </span>
      </CardHeaderRow>
      <CardContent>
        <DataTable<AgentRecordLeaderboardRow>
          columns={RECORD_COLUMNS}
          rows={rows}
          rowKey={(row) => row.agent_id}
          isLoading={board.isLoading}
          error={board.isError ? board.error : undefined}
          empty={{ message: recordsEmptyMessage(gap) }}
          page={page}
          pageSize={RECORD_PAGE_SIZE}
          total={total}
          onPageChange={setPage}
          onRetry={() => void board.refetch()}
          mobileLayout="cards"
          unit="个 agent"
        />
      </CardContent>
    </Card>
  );
}
