/**
 * 执行历史（`?tab=runs`）：任务名筛选 + 分页进 URL；错误行可重跑。
 *
 * - 筛选用 `task` 参数（总览失败任务深链 `?tab=runs&task=<slug>` 直接命中），页码用 `page`；
 * - 空态区分「没有符合条件的执行记录」与「还没有执行记录」；
 * - 重跑失败的行内错误落在结果列下方（`role="alert"`）。
 */
import { RotateCcw } from "lucide-react";
import {
  Card,
  CardContent,
  CardHeaderRow,
  CardTitle,
} from "@/components/ui/card";
import type {
  AdminTask,
  AdminTaskHistoryPage,
  AdminTaskRunRow,
} from "@/lib/admin-api";
import { RUN_STATE_LABEL, TASK_TRIGGER_LABEL, labelOf } from "@/lib/labels";
import { asyncErrorRequestId } from "../../ui/async-content";
import { DataTable, type DataTableColumn } from "../../ui/data-table";
import { FilterBar } from "../../ui/filter-bar";
import { ErrorState } from "../../ui/states";
import { StatusBadge, statusToneOf } from "../../ui/status-badge";
import {
  TaskActionButton,
  TaskRowActionError,
  TaskTruncatedText,
} from "./TaskFeedback";
import {
  TASK_HISTORY_PAGE_SIZE,
  formatTaskDuration,
  formatTaskWhen,
  runDisabledReason,
  taskHistoryEmptyMessage,
  taskRefreshFailureMessage,
  taskRunActionError,
  taskRunResultText,
  type TaskAction,
  type TaskActionError,
} from "./tasks-model";

export interface RunsTabProps {
  readonly history: AdminTaskHistoryPage | undefined;
  readonly tasks: readonly AdminTask[];
  readonly keyword: string;
  readonly page: number;
  readonly hasActiveFilters: boolean;
  readonly canRun: boolean;
  readonly busy: boolean;
  readonly actionError: TaskActionError | null;
  readonly hasData: boolean;
  readonly isLoading: boolean;
  readonly isFetching: boolean;
  readonly tableError?: Error;
  readonly staleError: Error | null;
  readonly onKeywordChange: (value: string) => void;
  readonly onPageChange: (page: number) => void;
  readonly onReset: () => void;
  readonly onRefresh: () => void;
  readonly onRequest: (
    action: TaskAction,
    task: AdminTask,
    rowId?: number,
  ) => void;
  readonly onRetry: () => void;
}

export function RunsTab({
  history,
  tasks,
  keyword,
  page,
  hasActiveFilters,
  canRun,
  busy,
  actionError,
  hasData,
  isLoading,
  isFetching,
  tableError,
  staleError,
  onKeywordChange,
  onPageChange,
  onReset,
  onRefresh,
  onRequest,
  onRetry,
}: RunsTabProps) {
  const rows = history?.items ?? [];
  const total = history?.pagination.total ?? 0;
  const taskByName = new Map(tasks.map((task) => [task.name, task]));

  const columns: DataTableColumn<AdminTaskRunRow>[] = [
    {
      id: "started_at",
      header: "开始",
      cell: (row) => (
        <span className="whitespace-nowrap text-xs tabular-nums text-muted-foreground">
          {formatTaskWhen(row.started_at)}
        </span>
      ),
    },
    {
      id: "task_name",
      header: "任务",
      cell: (row) => <span className="font-mono text-xs">{row.task_name}</span>,
    },
    {
      id: "trigger",
      header: "触发",
      hideOnMobile: true,
      cell: (row) => (
        <span className="text-xs text-muted-foreground">
          {labelOf(TASK_TRIGGER_LABEL, row.trigger)}
        </span>
      ),
    },
    {
      id: "status",
      header: "状态",
      cell: (row) => (
        <StatusBadge tone={statusToneOf(row.status)}>
          {labelOf(RUN_STATE_LABEL, row.status)}
        </StatusBadge>
      ),
    },
    {
      id: "duration",
      header: "耗时",
      cell: (row) => (
        <span className="whitespace-nowrap text-xs tabular-nums text-muted-foreground">
          {formatTaskDuration(row.duration_ms)}
        </span>
      ),
    },
    {
      id: "result",
      header: "结果",
      className: "px-2",
      cell: (row) => {
        const rowError = taskRunActionError(actionError, row);
        const text = taskRunResultText(row) || "—";
        return (
          <div className="flex flex-col gap-1">
            <TaskTruncatedText
              text={text}
              className={
                row.status === "error"
                  ? "max-w-[200px] text-destructive xl:max-w-[320px]"
                  : "max-w-[200px] text-muted-foreground xl:max-w-[320px]"
              }
            />
            {rowError ? (
              <TaskRowActionError
                message={rowError.message}
                className="max-w-[200px] xl:max-w-[320px]"
              />
            ) : null}
          </div>
        );
      },
    },
  ];

  const rowActions = canRun
    ? (row: AdminTaskRunRow) => {
        if (row.status !== "error") return null;
        const task = taskByName.get(row.task_name);
        if (!task) return null;
        const reason = runDisabledReason(task, { canRun, busy });
        return (
          <TaskActionButton
            label="重跑"
            ariaLabel={`重跑 ${task.name}`}
            icon={<RotateCcw className="mr-1 size-3.5" aria-hidden="true" />}
            disabled={reason !== null}
            hint={reason ?? "按当前任务再执行一轮"}
            onClick={() => onRequest("run", task, row.id)}
          />
        );
      }
    : undefined;

  const emptyFilter = keyword.trim() !== "";

  return (
    <Card data-slot="runs-card">
      <CardHeaderRow>
        <CardTitle>执行历史</CardTitle>
        {staleError ? <StatusBadge tone="warning">非最新</StatusBadge> : null}
      </CardHeaderRow>
      <CardContent className="space-y-3">
        <FilterBar
          keyword={keyword}
          onKeywordChange={onKeywordChange}
          keywordPlaceholder="任务名"
          searchLabel="按任务名筛选"
          active={hasActiveFilters}
          onReset={onReset}
          onRefresh={onRefresh}
          isRefreshing={isFetching}
        />
        {staleError ? (
          <ErrorState
            inline
            message={taskRefreshFailureMessage(staleError)}
            requestId={asyncErrorRequestId(staleError)}
            onRetry={onRetry}
          />
        ) : null}
        <DataTable
          columns={columns}
          rows={rows}
          rowKey={(row) => String(row.id)}
          rowClassName={(row) =>
            row.status === "error" ? "bg-destructive/5" : undefined
          }
          isLoading={isLoading}
          error={hasData ? undefined : tableError}
          isEmpty={!isLoading && rows.length === 0}
          empty={{
            message: taskHistoryEmptyMessage(keyword),
            actionLabel: "清除筛选",
            onClear: emptyFilter ? onReset : undefined,
          }}
          onRetry={onRetry}
          page={page}
          pageSize={TASK_HISTORY_PAGE_SIZE}
          total={total}
          onPageChange={onPageChange}
          rowActions={rowActions}
          actionsHeader="操作"
          getRowAriaLabel={(row) => `执行记录 ${row.task_name} #${row.id}`}
        />
      </CardContent>
    </Card>
  );
}
