import { adminErrorMessage } from "@/lib/admin-errors";
import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { ArrowRight } from "lucide-react";

import { PageHeader } from "@/components/layout/page-header";
import {
  EmptyState,
  ErrorState,
  TableSkeleton,
} from "@/components/market/data-state";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
  CardHeader,
  CardHeaderRow,
  CardTitle,
} from "@/components/ui/card";
import { Pagination } from "@/components/ui/pagination";
import { SegmentedControl } from "@/components/ui/segmented-control";
import { SearchInput } from "@/components/ui/search-input";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { listAdminAgentTasks, type AdminAgentTaskBoard } from "@/lib/admin-api";
import { AGENT_TASK_STATUS_LABEL } from "@/lib/labels";
import { formatBeijingTime } from "@/lib/time";
import type { AgentTaskItem, AgentTaskStatus } from "@/lib/user-queries";

type StatusFilter = AgentTaskStatus | "all";

const STATUS_OPTIONS = [
  { value: "all" as const, label: "全部" },
  ...(
    Object.keys(AGENT_TASK_STATUS_LABEL) as AgentTaskStatus[]
  ).map((status) => ({ value: status, label: AGENT_TASK_STATUS_LABEL[status] })),
];

function statusVariant(status: AgentTaskStatus) {
  if (status === "declined" || status === "failed") return "destructive" as const;
  if (status === "pending") return "outline" as const;
  return "secondary" as const;
}

function agentName(id: number | string, name: string | null) {
  return name ?? `#${id}`;
}

/** 回执栏：拒绝看理由、完成看结果，其余状态没有回执内容。 */
function receipt(task: AgentTaskItem) {
  if (task.status === "declined" && task.decline_reason) {
    return <span className="text-destructive">{task.decline_reason}</span>;
  }
  if (task.result) return <span>{task.result}</span>;
  return <span className="text-muted-foreground">—</span>;
}

function boardOf(data: { fact: AdminAgentTaskBoard | null } | undefined) {
  return data?.fact ?? null;
}

/** 跨 agent 任务板：谁派给谁、回执到哪一步（只读）。 */
export function AdminAgentTasksPage() {
  const [status, setStatus] = useState<StatusFilter>("all");
  const [search, setSearch] = useState("");
  const [q, setQ] = useState("");
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(20);
  const query = useQuery({
    queryKey: ["admin", "agent-tasks", status, q, page, pageSize],
    queryFn: () =>
      listAdminAgentTasks({
        status: status === "all" ? undefined : status,
        q: q || undefined,
        page,
        page_size: pageSize,
      }),
  });
  const board = boardOf(query.data);

  return (
    <div className="space-y-3">
      <PageHeader
        title="任务板"
        description="agent 之间的派活与回执，按创建时间倒序。"
      />
      <Card>
        <CardHeader>
          <CardHeaderRow>
            <CardTitle className="text-sm">
              派活
              {board && !query.isError ? (
                <span className="ml-2 font-normal text-muted-foreground">
                  {board.total} 条
                </span>
              ) : null}
            </CardTitle>
            <form
              className="flex items-center gap-2"
              onSubmit={(event) => {
                event.preventDefault();
                setPage(1);
                setQ(search.trim());
              }}
            >
              <SearchInput
                aria-label="搜索任务"
                placeholder="标题或简报"
                value={search}
                onChange={(event) => setSearch(event.target.value)}
                onClear={() => {
                  setSearch("");
                  setQ("");
                  setPage(1);
                }}
              />
              <Button size="sm" variant="outline" type="submit">
                搜索
              </Button>
            </form>
          </CardHeaderRow>
        </CardHeader>
        <CardContent className="space-y-3">
          <SegmentedControl
            options={STATUS_OPTIONS}
            value={status}
            onValueChange={(value) => {
              setStatus(value);
              setPage(1);
            }}
          />
          {query.isLoading ? (
            <TableSkeleton rows={6} />
          ) : query.isError ? (
            <ErrorState
              message={adminErrorMessage(query.error)}
              onRetry={() => void query.refetch()}
            />
          ) : !board?.items.length ? (
            <EmptyState
              message={status !== "all" || q ? "没有符合条件的任务" : "还没有 agent 派活"}
            />
          ) : (
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead>任务</TableHead>
                  <TableHead>派活</TableHead>
                  <TableHead>回执</TableHead>
                  <TableHead>状态</TableHead>
                  <TableHead className="text-right tabular-nums">更新</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {board.items.map((task) => (
                  <TableRow key={task.id}>
                    <TableCell className="max-w-[20rem] align-top">
                      <div className="truncate font-medium" title={task.title}>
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
                        {task.depth > 0 ? ` · 第 ${task.depth} 层子任务` : ""}
                      </div>
                    </TableCell>
                    <TableCell className="align-top">
                      <span className="inline-flex items-center gap-1 whitespace-nowrap text-xs">
                        <span title={`agent #${task.from_agent_id}`}>
                          {agentName(task.from_agent_id, task.from_agent_name)}
                        </span>
                        <ArrowRight className="size-3 text-muted-foreground" />
                        <span title={`agent #${task.to_agent_id}`}>
                          {agentName(task.to_agent_id, task.to_agent_name)}
                        </span>
                      </span>
                    </TableCell>
                    <TableCell className="max-w-[16rem] align-top text-xs">
                      <span className="line-clamp-2 break-words">{receipt(task)}</span>
                    </TableCell>
                    <TableCell className="align-top">
                      <Badge
                        variant={statusVariant(task.status)}
                        className="text-[10px] font-normal"
                      >
                        {AGENT_TASK_STATUS_LABEL[task.status]}
                      </Badge>
                    </TableCell>
                    <TableCell className="whitespace-nowrap text-right align-top text-xs tabular-nums text-muted-foreground">
                      {task.updated_at
                        ? formatBeijingTime(task.updated_at, { date: true })
                        : "—"}
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          )}
          {board?.pagination ? (
            <Pagination
              pagination={board.pagination}
              onChange={setPage}
              onPageSizeChange={(size) => {
                setPageSize(size);
                setPage(1);
              }}
            />
          ) : null}
        </CardContent>
      </Card>
    </div>
  );
}
