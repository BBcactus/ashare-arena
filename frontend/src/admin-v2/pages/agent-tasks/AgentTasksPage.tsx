/**
 * 管理后台 v2 · Agent 任务（T2.11，parity #20）。
 *
 * - 更名「Agent 任务」（旧「任务板」，术语同步 `docs/glossary.md`）：agent 之间的派活与回执，只读；
 * - 状态分段 `?status=`、搜索 `?q=`、分页 `?page=` 全走 `useUrlListState`（默认值不进 URL，筛选变更重置 page=1）；
 * - 不轮询：与配置中心同口径，`refetchOnWindowFocus` + `LastUpdated` / 刷新按钮；
 * - 六态：首载 `DataTable` 骨架、错误 `ErrorState`（含 request_id 与重试）、刷新失败保留旧行 +
 *   等价文案 + 「非最新」、空态区分筛选排空、刷新中 `UpdatingNotice`；
 * - 后端只有列表接口（无详情接口）→ 无详情页、无行操作。
 */
import { useQuery } from "@tanstack/react-query";
import { ArrowRight } from "lucide-react";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { SegmentedControl } from "@/components/ui/segmented-control";
import { listAdminAgentTasks } from "@/lib/admin-api";
import { AGENT_TASK_STATUS_LABEL, labelOf } from "@/lib/labels";
import { formatBeijingTime } from "@/lib/time";
import type { AgentTaskItem } from "@/lib/user-queries";
import { qk } from "../../api/query-keys";
import { useUrlListState } from "../../api/use-url-list-state";
import { asyncErrorRequestId } from "../../ui/async-content";
import { DataTable, type DataTableColumn } from "../../ui/data-table";
import { FilterBar } from "../../ui/filter-bar";
import { LastUpdated } from "../../ui/last-updated";
import { PageHeader } from "../../ui/page-header";
import { ErrorState, UpdatingNotice } from "../../ui/states";
import { StatusBadge } from "../../ui/status-badge";
import {
  AGENT_TASK_PAGE_SIZE,
  AGENT_TASK_STATUS_OPTIONS,
  agentDisplayName,
  agentTaskEmptyMessage,
  agentTaskReceipt,
  agentTaskRefreshFailureMessage,
  agentTaskStatusTone,
  agentTaskSubtaskNote,
  parseAgentTaskStatusFilter,
} from "./agent-tasks-model";

const AGENT_TASK_COLUMNS: readonly DataTableColumn<AgentTaskItem>[] = [
  {
    id: "task",
    header: "任务",
    // 长标题/简报截断：不给上限会让整张表横向撑爆、其余列滚出视口（旧页同口径 max-w-[20rem]）；
    // 1024 宽度下内容区只剩约 687px，任务列收窄到 12rem 才放得下五列，xl（≥1280）恢复 20rem。
    className: "max-w-[12rem] xl:max-w-[20rem]",
    cell: (task) => (
      <div className="min-w-0 space-y-1">
        <div className="truncate font-medium text-foreground" title={task.title}>
          {task.title}
        </div>
        {task.brief ? (
          <div
            className="truncate text-xs text-muted-foreground"
            title={task.brief}
          >
            {task.brief}
          </div>
        ) : null}
        <div className="text-xs text-muted-foreground">
          #{task.id}
          {agentTaskSubtaskNote(task.depth)}
        </div>
      </div>
    ),
  },
  {
    id: "assignment",
    header: "派活",
    cell: (task) => (
      <span className="inline-flex items-center gap-1 whitespace-nowrap text-xs">
        <span title={`agent #${task.from_agent_id}`}>
          {agentDisplayName(task.from_agent_id, task.from_agent_name)}
        </span>
        <ArrowRight className="size-3 text-muted-foreground" aria-hidden="true" />
        <span title={`agent #${task.to_agent_id}`}>
          {agentDisplayName(task.to_agent_id, task.to_agent_name)}
        </span>
      </span>
    ),
  },
  {
    id: "receipt",
    header: "回执",
    // 回执最长两行截断；与任务列同样限宽，避免长回执把状态/更新列挤出桌面视口。
    className: "max-w-[16rem]",
    cell: (task) => {
      const receipt = agentTaskReceipt(task);
      if (receipt.kind === "none") {
        return <span className="text-xs text-muted-foreground">—</span>;
      }
      return (
        <span
          className={
            receipt.kind === "declined"
              ? "line-clamp-2 break-words text-xs text-destructive"
              : "line-clamp-2 break-words text-xs"
          }
        >
          {receipt.text}
        </span>
      );
    },
  },
  {
    id: "status",
    header: "状态",
    cell: (task) => (
      <StatusBadge tone={agentTaskStatusTone(task.status)}>
        {labelOf(AGENT_TASK_STATUS_LABEL, task.status)}
      </StatusBadge>
    ),
  },
  {
    id: "updatedAt",
    header: "更新",
    align: "right",
    cell: (task) => (
      <span className="whitespace-nowrap text-xs text-muted-foreground">
        {task.updated_at
          ? formatBeijingTime(task.updated_at, { date: true })
          : "—"}
      </span>
    ),
  },
];

export function AgentTasksPage() {
  const {
    page,
    setPage,
    keyword,
    setKeyword,
    filters,
    hasActiveFilters,
    setFilter,
    reset,
  } = useUrlListState({ filterKeys: ["status"] });
  const status = parseAgentTaskStatusFilter(filters.status);
  const keywordTrimmed = keyword.trim();
  const statusParam = status === "all" ? undefined : status;

  const query = useQuery({
    queryKey: qk.agentTasks.list({
      status: statusParam,
      keyword: keywordTrimmed || undefined,
      page,
      pageSize: AGENT_TASK_PAGE_SIZE,
    }),
    queryFn: () =>
      listAdminAgentTasks({
        status: statusParam,
        q: keywordTrimmed || undefined,
        page,
        page_size: AGENT_TASK_PAGE_SIZE,
      }),
    retry: false,
    refetchOnWindowFocus: true,
  });

  const board = query.data?.fact ?? null;
  const items = board?.items ?? [];
  const hasData = query.data !== undefined;
  const isFirstLoading = query.isLoading && !hasData;
  const isUpdating = query.isFetching && hasData;
  const staleError = hasData && query.error ? query.error : null;

  const refresh = () => {
    void query.refetch();
  };

  return (
    <div className="space-y-6" data-slot="agent-tasks-page">
      <PageHeader
        title="Agent 任务"
        purpose="agent 之间的派活与回执，按创建时间倒序。"
        lastUpdated={
          <LastUpdated
            dataUpdatedAt={query.dataUpdatedAt ?? 0}
            isFetching={query.isFetching}
            onRefresh={refresh}
          />
        }
      />

      <FilterBar
        keyword={keyword}
        onKeywordChange={setKeyword}
        keywordPlaceholder="搜索标题或简报"
        searchLabel="搜索任务"
        facets={
          <SegmentedControl
            value={status}
            onValueChange={(value) =>
              setFilter("status", value === "all" ? undefined : value)
            }
            options={AGENT_TASK_STATUS_OPTIONS}
          />
        }
        active={hasActiveFilters}
        onReset={reset}
        resetLabel="重置"
        onRefresh={refresh}
        isRefreshing={query.isFetching}
      />

      <Card>
        <CardHeader>
          <CardTitle as="h2">
            派活
            {board ? (
              <span className="ml-1.5 text-xs font-normal text-muted-foreground tabular-nums">
                {board.total}
              </span>
            ) : null}
          </CardTitle>
        </CardHeader>
        <CardContent className="space-y-3">
          {staleError ? (
            <ErrorState
              inline
              message={agentTaskRefreshFailureMessage(staleError)}
              requestId={asyncErrorRequestId(staleError)}
              onRetry={refresh}
            />
          ) : null}
          {isUpdating ? <UpdatingNotice /> : null}
          {staleError ? (
            <StatusBadge tone="warning">非最新</StatusBadge>
          ) : null}
          <DataTable<AgentTaskItem>
            columns={AGENT_TASK_COLUMNS}
            rows={items}
            rowKey={(task) => task.id}
            isLoading={isFirstLoading}
            error={hasData ? undefined : (query.error ?? undefined)}
            isEmpty={items.length === 0}
            empty={{
              message: agentTaskEmptyMessage(status, keywordTrimmed),
              actionLabel: "清除筛选",
              onClear: hasActiveFilters ? reset : undefined,
            }}
            page={page}
            pageSize={AGENT_TASK_PAGE_SIZE}
            total={board?.total ?? items.length}
            onPageChange={setPage}
            onRetry={refresh}
            mobileLayout="cards"
            caption="Agent 任务"
            unit="条"
          />
        </CardContent>
      </Card>
    </div>
  );
}

export default AgentTasksPage;
