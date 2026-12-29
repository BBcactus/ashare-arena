/**
 * 调度任务列表（`?tab=tasks`）：任务状态 + 立即执行 / 暂停 / 恢复。
 *
 * - 写操作按钮按 `task:job:run` / `task:job:pause` 收敛（无权限不渲染），`running` / `busy` 时禁用并用 Tooltip 说明原因；
 * - 操作失败就近展示：任务列徽标下方 `role="alert"`（不再有页面级错误横幅）；
 * - 旧数据刷新失败保留旧表 + 内联「刷新失败」+ 顶部「非最新」。
 */
import { Pause, Play } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import {
  Card,
  CardContent,
  CardHeaderRow,
  CardTitle,
} from "@/components/ui/card";
import type { AdminTask, AdminTaskLastRun } from "@/lib/admin-api";
import { RUN_STATE_LABEL, TASK_KIND_LABEL, labelOf } from "@/lib/labels";
import { formatBeijingTime } from "@/lib/time";
import { asyncErrorRequestId } from "../../ui/async-content";
import { DataTable, type DataTableColumn } from "../../ui/data-table";
import { ErrorState } from "../../ui/states";
import { StatusBadge, statusToneOf } from "../../ui/status-badge";
import {
  TaskActionButton,
  TaskRowActionError,
  TaskTruncatedText,
} from "./TaskFeedback";
import {
  formatTaskDuration,
  formatTaskWhen,
  runDisabledReason,
  taskActionHint,
  taskLastRunDetail,
  taskRefreshFailureMessage,
  taskRowActionError,
  toggleDisabledReason,
  type TaskAction,
  type TaskActionError,
} from "./tasks-model";

export interface TasksTabProps {
  readonly tasks: readonly AdminTask[];
  readonly canRun: boolean;
  readonly canPause: boolean;
  readonly busy: boolean;
  readonly actionError: TaskActionError | null;
  readonly hasData: boolean;
  readonly isLoading: boolean;
  readonly tableError?: Error;
  readonly staleError: Error | null;
  readonly onRequest: (action: TaskAction, task: AdminTask) => void;
  readonly onRetry: () => void;
}

function TaskLastRunCell({ last }: { readonly last: AdminTaskLastRun | null }) {
  if (!last) {
    return <span className="text-muted-foreground">—</span>;
  }
  const state = last.state ?? "never";
  const detail = taskLastRunDetail(last);
  const when = formatBeijingTime(last.finished_at ?? last.started_at);
  return (
    <div className="flex flex-col gap-1">
      <div className="flex flex-wrap items-center gap-1.5">
        <StatusBadge tone={statusToneOf(state)}>
          {labelOf(RUN_STATE_LABEL, state)}
        </StatusBadge>
        <span className="text-[11px] tabular-nums text-muted-foreground">
          {formatTaskDuration(last.duration_ms)}
        </span>
        <span className="text-[11px] tabular-nums text-muted-foreground">
          {when}
        </span>
      </div>
      {detail ? (
        <TaskTruncatedText
          text={detail}
          className="max-w-[160px] text-muted-foreground"
        />
      ) : null}
    </div>
  );
}

export function TasksTab({
  tasks,
  canRun,
  canPause,
  busy,
  actionError,
  hasData,
  isLoading,
  tableError,
  staleError,
  onRequest,
  onRetry,
}: TasksTabProps) {
  const gate = { canRun, canPause, busy };
  const showActions = canRun || canPause;

  const columns: DataTableColumn<AdminTask>[] = [
    {
      id: "task",
      header: "任务",
      className: "px-2",
      cell: (task) => {
        const rowError = taskRowActionError(actionError, task.name);
        return (
          <div className="flex max-w-[170px] flex-col gap-1">
            <div className="flex flex-wrap items-center gap-1.5">
              <span className="break-all font-mono text-xs">{task.name}</span>
              <Badge variant="outline" className="text-[10px] font-normal">
                {labelOf(TASK_KIND_LABEL, task.kind)}
              </Badge>
              {!task.enabled ? (
                <StatusBadge tone="warning">已暂停</StatusBadge>
              ) : null}
              {task.running ? (
                <StatusBadge tone="running">运行中</StatusBadge>
              ) : null}
            </div>
            {rowError ? (
              <TaskRowActionError
                message={rowError.message}
                className="max-w-[280px]"
              />
            ) : null}
          </div>
        );
      },
    },
    {
      id: "schedule",
      header: "计划",
      className: "px-2",
      cell: (task) => (
        <span className="whitespace-nowrap text-xs tabular-nums text-muted-foreground">
          {task.schedule}
        </span>
      ),
    },
    {
      id: "next_run",
      header: "下次执行",
      className: "px-2",
      cell: (task) => (
        <span className="whitespace-nowrap text-xs tabular-nums text-muted-foreground">
          {formatTaskWhen(task.next_run)}
        </span>
      ),
    },
    {
      id: "last",
      header: "最近一次",
      className: "px-2",
      cell: (task) => <TaskLastRunCell last={task.last} />,
    },
  ];

  const rowActions = showActions
    ? (task: AdminTask) => {
        const runReason = runDisabledReason(task, gate);
        const toggleReason = toggleDisabledReason(gate);
        const toggleAction: TaskAction = task.enabled ? "pause" : "resume";
        return (
          <div className="flex items-center justify-end gap-1">
            {canRun ? (
              <TaskActionButton
                label="执行"
                ariaLabel={`执行 ${task.name}`}
                icon={<Play className="mr-1 size-3.5" aria-hidden="true" />}
                variant="outline"
                disabled={runReason !== null}
                hint={taskActionHint("run", task, gate)}
                onClick={() => onRequest("run", task)}
              />
            ) : null}
            {canPause ? (
              <TaskActionButton
                label={task.enabled ? "暂停" : "恢复"}
                ariaLabel={`${task.enabled ? "暂停" : "恢复"} ${task.name}`}
                icon={
                  task.enabled ? (
                    <Pause className="mr-1 size-3.5" aria-hidden="true" />
                  ) : (
                    <Play className="mr-1 size-3.5" aria-hidden="true" />
                  )
                }
                disabled={toggleReason !== null}
                hint={taskActionHint(toggleAction, task, gate)}
                onClick={() => onRequest(toggleAction, task)}
              />
            ) : null}
          </div>
        );
      }
    : undefined;

  return (
    <Card data-slot="tasks-card">
      <CardHeaderRow>
        <CardTitle>调度任务</CardTitle>
        {staleError ? <StatusBadge tone="warning">非最新</StatusBadge> : null}
      </CardHeaderRow>
      <CardContent className="space-y-3">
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
          rows={tasks}
          rowKey={(task) => task.name}
          rowClassName={(task) => (task.enabled ? undefined : "opacity-60")}
          isLoading={isLoading}
          error={hasData ? undefined : tableError}
          isEmpty={!isLoading && tasks.length === 0}
          empty={{ message: "还没有登记调度任务" }}
          onRetry={onRetry}
          rowActions={rowActions}
          actionsHeader="操作"
          getRowAriaLabel={(task) => `任务 ${task.name}`}
        />
      </CardContent>
    </Card>
  );
}
