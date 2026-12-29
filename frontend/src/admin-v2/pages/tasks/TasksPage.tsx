/**
 * 任务管理（`/admin-v2/tasks`，T2.10 / item 607，parity #19）。
 *
 * 旧 `AdminTasksPage.tsx` 的 v2 对齐页：
 * - `?tab=tasks|runs`（旧 `tasks|history`；总览失败任务深链 `?tab=runs&task=<slug>` 命中筛选）；
 * - 调度任务：立即执行 / 暂停 / 恢复，确认框文案与成功 toast 逐字保留旧语义；
 * - 执行历史：任务名筛选 + 分页进 URL（`task` / `page`）；
 * - 轮询：任务 15s、历史 30s（确认框打开时暂停），Header 统一 `LastUpdated`；
 * - 失败提示从页面级横幅改为确认框内 + 行/按钮就近（`role="alert"`）。
 */
import { useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useSearchParams } from "react-router";
import {
  adminMeQueryOptions,
  listAdminTaskHistory,
  listAdminTasks,
  pauseAdminTask,
  resumeAdminTask,
  runAdminTask,
  type AdminTask,
  type AdminTaskHistoryPage,
  type AdminTaskList,
  type AdminTaskRunResult,
  type AdminTaskToggleResult,
} from "@/lib/admin-api";
import { useAdminMutation } from "../../api/use-admin-mutation";
import { adminInvalidationKeys } from "../../api/invalidate";
import { useLiveQuery } from "../../api/use-live-query";
import { can } from "../../api/permissions";
import { qk } from "../../api/query-keys";
import { useUrlListState } from "../../api/use-url-list-state";
import { LastUpdated } from "../../ui/last-updated";
import { PageHeader } from "../../ui/page-header";
import { PageTabs, tabFromSearch } from "../../ui/page-tabs";
import { TooltipProvider } from "@/components/ui/tooltip";
import { RunsTab } from "./RunsTab";
import { TaskActionConfirmDialog } from "./TaskFeedback";
import { TasksTab } from "./TasksTab";
import {
  TASK_HISTORY_POLL_INTERVAL_MS,
  TASK_HISTORY_SCHEMA,
  TASK_PERMISSIONS,
  TASK_TABS,
  TASKS_POLL_INTERVAL_MS,
  buildTaskHistoryQuery,
  resolveTaskTab,
  taskActionFailureMessage,
  taskActionSuccessToast,
  taskConfirmDialogError,
  taskHistoryParams,
  taskPollIntervalMs,
  taskToggleReason,
  type TaskAction,
  type TaskActionError,
  type TaskConfirmRequest,
} from "./tasks-model";

export function TasksPage() {
  const [searchParams] = useSearchParams();
  const activeTab = resolveTaskTab(tabFromSearch(searchParams));

  const meQuery = useQuery(adminMeQueryOptions);
  const canRun = can(meQuery.data, TASK_PERMISSIONS.run);
  const canPause = can(meQuery.data, TASK_PERMISSIONS.pause);

  const history = useUrlListState(TASK_HISTORY_SCHEMA);
  const historyFilter = buildTaskHistoryQuery(history.keyword, history.page);

  const [pending, setPending] = useState<TaskConfirmRequest | null>(null);
  const [actionError, setActionError] = useState<TaskActionError | null>(null);
  const queryClient = useQueryClient();

  const tasksQuery = useLiveQuery<AdminTaskList>({
    queryKey: qk.tasks.list(),
    queryFn: listAdminTasks,
    intervalMs: TASKS_POLL_INTERVAL_MS,
    paused: pending !== null,
  });
  const historyQuery = useLiveQuery<AdminTaskHistoryPage>({
    queryKey: qk.tasks.history(historyFilter),
    queryFn: () => listAdminTaskHistory(taskHistoryParams(historyFilter)),
    intervalMs: TASK_HISTORY_POLL_INTERVAL_MS,
    paused: pending !== null,
  });

  const runMutation = useAdminMutation<AdminTaskRunResult, TaskConfirmRequest>({
    mutationFn: (request) => runAdminTask(request.task.name),
    invalidates: (request) =>
      adminInvalidationKeys("tasks.run", { taskName: request.task.name }),
    successToast: (request) => taskActionSuccessToast("run", request.task.name),
    toastOnError: false,
    onSuccess: () => {
      setPending(null);
      setActionError(null);
    },
    onError: (error, request) => {
      setActionError({
        action: "run",
        taskName: request.task.name,
        rowId: request.rowId,
        message: taskActionFailureMessage("run", error),
      });
      // 旧页：立即执行失败也刷新一次任务列表（任务可能已经跑过/状态已变）。
      void queryClient.invalidateQueries({ queryKey: qk.tasks.all() });
    },
  });

  const toggleMutation = useAdminMutation<
    AdminTaskToggleResult,
    TaskConfirmRequest
  >({
    mutationFn: (request) =>
      request.action === "pause"
        ? pauseAdminTask(request.task.name, taskToggleReason("pause"))
        : resumeAdminTask(request.task.name, taskToggleReason("resume")),
    invalidates: (request) =>
      adminInvalidationKeys(
        request.action === "pause" ? "tasks.pause" : "tasks.resume",
        { taskName: request.task.name },
      ),
    successToast: (request) =>
      taskActionSuccessToast(request.action, request.task.name),
    toastOnError: false,
    onSuccess: () => {
      setPending(null);
      setActionError(null);
    },
    onError: (error, request) => {
      setActionError({
        action: request.action,
        taskName: request.task.name,
        message: taskActionFailureMessage(request.action, error),
      });
    },
  });

  const busy = runMutation.isPending || toggleMutation.isPending;

  const requestAction = (
    action: TaskAction,
    task: AdminTask,
    rowId?: number,
  ) => {
    setActionError(null);
    setPending(
      rowId === undefined ? { action, task } : { action, task, rowId },
    );
  };

  const confirmPending = () => {
    if (!pending || busy) return;
    const request = pending;
    setActionError(null);
    if (request.action === "run") {
      runMutation.mutate(request);
    } else {
      toggleMutation.mutate(request);
    }
  };

  const cancelPending = () => {
    if (busy) return;
    setPending(null);
  };

  const tasksData = tasksQuery.data;
  const tasksHasData = tasksData !== undefined;
  const tasksFirstLoading = tasksQuery.isLoading && !tasksHasData;
  const tasksStaleError = tasksHasData ? (tasksQuery.error ?? null) : null;
  const tasksTableError = tasksHasData
    ? undefined
    : (tasksQuery.error ?? undefined);

  const historyData = historyQuery.data;
  const historyHasData = historyData !== undefined;
  const historyFirstLoading = historyQuery.isLoading && !historyHasData;
  const historyStaleError = historyHasData
    ? (historyQuery.error ?? null)
    : null;
  const historyTableError = historyHasData
    ? undefined
    : (historyQuery.error ?? undefined);

  const refresh = () => {
    void tasksQuery.refetch();
    if (activeTab === "runs") void historyQuery.refetch();
  };

  const activeLastUpdatedAt =
    activeTab === "runs"
      ? historyQuery.lastUpdatedAt
      : tasksQuery.lastUpdatedAt;
  const refreshing =
    activeTab === "runs"
      ? tasksQuery.isFetching || historyQuery.isFetching
      : tasksQuery.isFetching;
  const activeInterval = taskPollIntervalMs(activeTab);
  const taskItems = tasksData?.items ?? [];

  return (
    <TooltipProvider delayDuration={200}>
      <div data-slot="tasks-page" className="space-y-4">
        <PageHeader
          title="任务管理"
          lastUpdated={
            <LastUpdated
              dataUpdatedAt={activeLastUpdatedAt}
              isFetching={refreshing}
              onRefresh={refresh}
              intervalMs={activeInterval}
            />
          }
          tabs={<PageTabs tabs={TASK_TABS} />}
        />

        {activeTab === "runs" ? (
          <RunsTab
            history={historyData}
            tasks={taskItems}
            keyword={history.keyword}
            page={history.page}
            hasActiveFilters={history.hasActiveFilters}
            canRun={canRun}
            busy={busy}
            actionError={actionError}
            hasData={historyHasData}
            isLoading={historyFirstLoading}
            isFetching={historyQuery.isFetching}
            tableError={historyTableError}
            staleError={historyStaleError}
            onKeywordChange={history.setKeyword}
            onPageChange={history.setPage}
            onReset={history.reset}
            onRefresh={() => void historyQuery.refetch()}
            onRequest={requestAction}
            onRetry={() => void historyQuery.refetch()}
          />
        ) : (
          <TasksTab
            tasks={taskItems}
            canRun={canRun}
            canPause={canPause}
            busy={busy}
            actionError={actionError}
            hasData={tasksHasData}
            isLoading={tasksFirstLoading}
            tableError={tasksTableError}
            staleError={tasksStaleError}
            onRequest={requestAction}
            onRetry={() => void tasksQuery.refetch()}
          />
        )}

        <TaskActionConfirmDialog
          pending={pending}
          error={taskConfirmDialogError(actionError, pending)}
          isPending={busy}
          onCancel={cancelPending}
          onConfirm={confirmPending}
        />
      </div>
    </TooltipProvider>
  );
}

export default TasksPage;
