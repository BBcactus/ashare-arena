import { PageHeader } from "@/components/layout/page-header";
import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Pause, Play, RefreshCw, RotateCcw } from "lucide-react";
import { toast } from "sonner";
import { adminErrorMessage } from "@/lib/admin-errors";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardTitle, CardHeaderRow, CardHeader } from "@/components/ui/card";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Pagination } from "@/components/ui/pagination";
import { Skeleton } from "@/components/ui/skeleton";
import { ErrorState } from "@/components/market/data-state";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import {
  adminMeQueryOptions,
  listAdminTaskHistory,
  listAdminTasks,
  pauseAdminTask,
  resumeAdminTask,
  runAdminTask,
  type AdminTask,
  type AdminTaskLastRun,
  type AdminTaskRunRow,
} from "@/lib/admin-api";
import { formatBeijingDate, formatBeijingTime } from "@/lib/time";
import {
  RUN_STATE_LABEL,
  TASK_KIND_LABEL,
  TASK_TRIGGER_LABEL,
  labelOf,
} from "@/lib/labels";

type Pending = { action: "run" | "pause" | "resume"; task: AdminTask };

function stateVariant(state: string) {
  if (state === "ok") return "secondary" as const;
  if (state === "error") return "destructive" as const;
  return "outline" as const;
}

function formatWhen(iso: string | null | undefined): string {
  if (!iso) return "—";
  const day = formatBeijingDate(iso);
  return day === "-" ? formatBeijingTime(iso) : `${day} ${formatBeijingTime(iso)}`;
}

function formatDuration(ms: number | null | undefined): string {
  if (ms === null || ms === undefined) return "—";
  if (ms < 1000) return `${Math.round(ms)}ms`;
  if (ms < 60_000) return `${Number((ms / 1000).toFixed(1))}s`;
  return `${Math.round(ms / 60_000)}min`;
}

function summarize(result: unknown): string {
  if (result === null || result === undefined) return "—";
  if (typeof result === "string") return result;
  try {
    const text = JSON.stringify(result);
    if (!text || text === "{}") return "—";
    return text.length > 90 ? `${text.slice(0, 90)}…` : text;
  } catch {
    return String(result);
  }
}

function lastRunCell(last: AdminTaskLastRun | null) {
  if (!last) return <span className="text-muted-foreground">—</span>;
  const state = last.state ?? "never";
  const detail =
    state === "error" && last.error
      ? last.error
      : last.result !== undefined && last.result !== null
        ? summarize(last.result)
        : last.error ?? "";
  return (
    <div className="flex flex-col gap-1">
      <div className="flex items-center gap-1.5">
        <Badge
          variant={stateVariant(state)}
          className="text-[10px] font-normal"
          title={state}
        >
          {labelOf(RUN_STATE_LABEL, state)}
        </Badge>
        <span className="text-[11px] tabular-nums text-muted-foreground">
          {formatDuration(last.duration_ms)}
        </span>
        <span className="text-[11px] text-muted-foreground">
          {formatBeijingTime(last.finished_at ?? last.started_at)}
        </span>
      </div>
      {detail ? (
        <span
          className="max-w-[280px] truncate text-[11px] text-muted-foreground"
          title={detail}
        >
          {detail}
        </span>
      ) : null}
    </div>
  );
}

const CONFIRM: Record<Pending["action"], { title: string; detail: string }> = {
  run: {
    title: "立即执行？",
    detail: "会马上跑一轮，原定计划不变。",
  },
  pause: {
    title: "暂停任务？",
    detail: "正在跑的一轮会跑完，之后不再触发；历史保留。",
  },
  resume: {
    title: "恢复任务？",
    detail: "恢复后按原计划继续触发。",
  },
};

export function AdminTasksPage() {
  const queryClient = useQueryClient();
  const [tab, setTab] = useState("tasks");
  const [pending, setPending] = useState<Pending | null>(null);
  const [error, setError] = useState<string | null>(null);

  const [nameDraft, setNameDraft] = useState("");
  const [nameFilter, setNameFilter] = useState("");
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(50);

  const me = useQuery(adminMeQueryOptions);
  const can = (permission: string) =>
    Boolean(
      me.data &&
        (me.data.permissions.includes("*") ||
          me.data.permissions.includes(permission))
    );
  const canRun = can("task:job:run");
  const canPause = can("task:job:pause");

  const tasks = useQuery({
    queryKey: ["admin", "tasks"],
    queryFn: listAdminTasks,
    refetchInterval: 15_000,
  });

  const history = useQuery({
    queryKey: ["admin", "tasks", "history", nameFilter, page, pageSize],
    queryFn: () =>
      listAdminTaskHistory({ name: nameFilter, page, pageSize }),
    refetchInterval: 30_000,
  });

  const invalidate = () => {
    void queryClient.invalidateQueries({ queryKey: ["admin", "tasks"] });
  };

  const run = useMutation({
    mutationFn: (task: AdminTask) => runAdminTask(task.name),
    onSuccess: (_data, task) => {
      setPending(null);
      toast.success(`已触发 ${task.name}：已经开始跑一轮，原定计划不变`);
      invalidate();
    },
    onError: (err) => {
      setError(`执行失败：${adminErrorMessage(err)}`);
      invalidate();
    },
  });

  const toggle = useMutation({
    mutationFn: (pending: Pending) => {
      const reason = `后台任务${pending.action === "pause" ? "暂停" : "恢复"}`;
      return pending.action === "pause"
        ? pauseAdminTask(pending.task.name, reason)
        : resumeAdminTask(pending.task.name, reason);
    },
    onSuccess: (_data, pending) => {
      setPending(null);
      toast.success(
        pending.action === "pause"
          ? `已暂停 ${pending.task.name}：正在跑的一轮会跑完，之后不再触发`
          : `已恢复 ${pending.task.name}：按原计划继续触发`
      );
      invalidate();
    },
    onError: (err) => setError(`操作失败：${adminErrorMessage(err)}`),
  });

  const confirm = () => {
    if (!pending) return;
    setError(null);
    if (pending.action === "run") run.mutate(pending.task);
    else toggle.mutate(pending);
  };

  const items = tasks.data?.items ?? [];
  const rows = history.data?.items ?? [];
  const busy = run.isPending || toggle.isPending;

  const request = (action: Pending["action"], task: AdminTask) => {
    setError(null);
    setPending({ action, task });
  };

  return (
    <Tabs value={tab} onValueChange={setTab} className="space-y-4">
      <PageHeader title="任务管理" />
      <div className="flex items-center justify-between gap-2">
        <TabsList>
          <TabsTrigger value="tasks">任务</TabsTrigger>
          <TabsTrigger value="history">执行历史</TabsTrigger>
        </TabsList>
        <Button
          size="sm"
          variant="outline"
          disabled={tasks.isFetching}
          onClick={() => {
            void tasks.refetch();
            if (tab === "history") void history.refetch();
          }}
        >
          <RefreshCw className="mr-1 h-3.5 w-3.5" />
          刷新
        </Button>
      </div>

      <TabsContent value="tasks">
        <Card>
          <CardHeader>
            <CardTitle className="text-sm">调度任务</CardTitle>
          </CardHeader>
          <CardContent><div className="-mx-4 -mb-4">
            {tasks.isLoading ? (
              <div className="p-4">
                <Skeleton className="h-56 w-full" />
              </div>
            ) : tasks.error ? (
              <div className="p-4">
                <ErrorState
                  message={adminErrorMessage(tasks.error)}
                  onRetry={() => void tasks.refetch()}
                />
              </div>
            ) : (
              <Table>
                <TableHeader>
                  <TableRow>
                    <TableHead>任务</TableHead>
                    <TableHead>计划</TableHead>
                    <TableHead>下次执行</TableHead>
                    <TableHead>最近一次</TableHead>
                    <TableHead className="text-right tabular-nums">操作</TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {items.map((task) => (
                    <TableRow
                      key={task.name}
                      className={task.enabled ? "" : "opacity-60"}
                    >
                      <TableCell>
                        <div className="flex items-center gap-1.5">
                          <span className="font-mono text-xs">{task.name}</span>
                          <Badge
                            variant="outline"
                            className="text-[10px] font-normal"
                            title={task.kind}
                          >
                            {labelOf(TASK_KIND_LABEL, task.kind)}
                          </Badge>
                          {task.enabled ? null : (
                            <Badge
                              variant="secondary"
                              className="text-[10px] font-normal"
                            >
                              已暂停
                            </Badge>
                          )}
                          {task.running ? (
                            <Badge
                              variant="outline"
                              className="text-[10px] font-normal"
                            >
                              运行中
                            </Badge>
                          ) : null}
                        </div>
                      </TableCell>
                      <TableCell className="text-xs tabular-nums text-muted-foreground">
                        {task.schedule}
                      </TableCell>
                      <TableCell className="text-xs tabular-nums text-muted-foreground">
                        {formatWhen(task.next_run)}
                      </TableCell>
                      <TableCell>{lastRunCell(task.last)}</TableCell>
                      <TableCell className="text-right tabular-nums">
                        <div className="flex justify-end gap-1">
                          <Button
                            size="sm"
                            variant="outline"
                            disabled={!canRun || task.running || busy}
                            onClick={() => request("run", task)}
                          >
                            <Play className="mr-1 h-3.5 w-3.5" />
                            执行
                          </Button>
                          <Button
                            size="sm"
                            variant="ghost"
                            disabled={!canPause || busy}
                            onClick={() =>
                              request(task.enabled ? "pause" : "resume", task)
                            }
                          >
                            {task.enabled ? (
                              <Pause className="mr-1 h-3.5 w-3.5" />
                            ) : (
                              <Play className="mr-1 h-3.5 w-3.5" />
                            )}
                            {task.enabled ? "暂停" : "恢复"}
                          </Button>
                        </div>
                      </TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
            )}
          </div></CardContent>
        </Card>
      </TabsContent>

      <TabsContent value="history">
        <Card>
          <CardHeaderRow>
            <CardTitle className="text-sm">执行历史</CardTitle>
            <div className="flex items-center gap-1.5">
              <Input
                className="h-8 w-44"
                placeholder="任务名"
                value={nameDraft}
                onChange={(event) => setNameDraft(event.target.value)}
                onKeyDown={(event) => {
                  if (event.key !== "Enter") return;
                  setNameFilter(nameDraft.trim());
                  setPage(1);
                }}
              />
              <Button
                size="sm"
                variant="outline"
                onClick={() => {
                  setNameFilter(nameDraft.trim());
                  setPage(1);
                }}
              >
                筛选
              </Button>
              {nameFilter ? (
                <Button
                  size="sm"
                  variant="ghost"
                  onClick={() => {
                    setNameDraft("");
                    setNameFilter("");
                    setPage(1);
                  }}
                >
                  全部
                </Button>
              ) : null}
            </div>
          </CardHeaderRow>
          <CardContent><div className="-mx-4 -mb-4">
            {history.isLoading ? (
              <div className="p-4">
                <Skeleton className="h-56 w-full" />
              </div>
            ) : history.error ? (
              <div className="p-4">
                <ErrorState
                  message={adminErrorMessage(history.error)}
                  onRetry={() => void history.refetch()}
                />
              </div>
            ) : (
              <Table>
                <TableHeader>
                  <TableRow>
                    <TableHead>开始</TableHead>
                    <TableHead>任务</TableHead>
                    <TableHead>触发</TableHead>
                    <TableHead>状态</TableHead>
                    <TableHead>耗时</TableHead>
                    <TableHead>结果</TableHead>
                    <TableHead className="text-right tabular-nums">操作</TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {rows.map((row: AdminTaskRunRow) => {
                    const task = items.find((item) => item.name === row.task_name);
                    return (
                      <TableRow
                        key={row.id}
                        className={
                          row.status === "error" ? "bg-destructive/5" : ""
                        }
                      >
                        <TableCell className="whitespace-nowrap text-xs tabular-nums text-muted-foreground">
                          {formatWhen(row.started_at)}
                        </TableCell>
                        <TableCell className="font-mono text-xs">
                          {row.task_name}
                        </TableCell>
                        <TableCell
                          className="text-xs text-muted-foreground"
                          title={row.trigger}
                        >
                          {labelOf(TASK_TRIGGER_LABEL, row.trigger)}
                        </TableCell>
                        <TableCell>
                          <Badge
                            variant={stateVariant(row.status)}
                            className="text-[10px] font-normal"
                            title={row.status}
                          >
                            {labelOf(RUN_STATE_LABEL, row.status)}
                          </Badge>
                        </TableCell>
                        <TableCell className="text-xs tabular-nums text-muted-foreground">
                          {formatDuration(row.duration_ms)}
                        </TableCell>
                        <TableCell>
                          <span
                            className={
                              row.status === "error"
                                ? "block max-w-[320px] truncate text-[11px] text-destructive"
                                : "block max-w-[320px] truncate text-[11px] text-muted-foreground"
                            }
                            title={row.error ?? summarize(row.result)}
                          >
                            {row.error ?? summarize(row.result)}
                          </span>
                        </TableCell>
                        <TableCell className="text-right tabular-nums">
                          {row.status === "error" && task && canRun ? (
                            <Button
                              size="sm"
                              variant="ghost"
                              disabled={busy}
                              onClick={() => request("run", task)}
                            >
                              <RotateCcw className="mr-1 h-3.5 w-3.5" />
                              重跑
                            </Button>
                          ) : null}
                        </TableCell>
                      </TableRow>
                    );
                  })}
                </TableBody>
              </Table>
            )}
            <Pagination
              pagination={history.data?.pagination}
              onChange={setPage}
              onPageSizeChange={(size) => {
                setPageSize(size);
                setPage(1);
              }}
              pageSizeOptions={[20, 50, 100]}
            />
          </div></CardContent>
        </Card>
      </TabsContent>

      <Dialog
        open={pending !== null}
        onOpenChange={(open) => {
          if (!open) {
            setPending(null);
            setError(null);
          }
        }}
      >
        <DialogContent>
          <DialogHeader>
            <DialogTitle>
              {pending ? CONFIRM[pending.action].title : ""}
            </DialogTitle>
            <DialogDescription>
              {pending ? `${pending.task.name} · ${CONFIRM[pending.action].detail}` : ""}
            </DialogDescription>
          </DialogHeader>
          {error ? (
            <p role="alert" className="text-sm text-destructive">
              {error}
            </p>
          ) : null}
          <DialogFooter>
            <Button variant="outline" onClick={() => setPending(null)}>
              取消
            </Button>
            <Button disabled={busy} onClick={confirm}>
              {busy ? "执行中…" : "确认"}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </Tabs>
  );
}
