import type { AgentId } from "@/lib/identity-ids";
import { ArrowDownLeft, ArrowUpRight } from "lucide-react";

import { Badge } from "@/components/ui/badge";
import {
  Card,
  CardContent,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { formatDate, formatTime } from "@/lib/format";
import { AGENT_TASK_STATUS_LABEL } from "@/lib/labels";
import { useAgentTasks } from "@/lib/user-queries";
import type { AgentTaskItem, AgentTaskStatus } from "@/lib/user-queries";

function statusVariant(status: AgentTaskStatus) {
  if (status === "declined" || status === "failed") return "destructive" as const;
  if (status === "pending") return "outline" as const;
  return "secondary" as const;
}

function TaskTable({
  items,
  loading,
  error,
  empty,
  peerLabel,
  peerOf,
}: {
  items: AgentTaskItem[];
  loading: boolean;
  error: unknown;
  empty: string;
  peerLabel: string;
  peerOf: (task: AgentTaskItem) => string;
}) {
  if (loading) {
    return (
      <div className="space-y-2 p-1">
        <Skeleton className="h-9 w-full" />
        <Skeleton className="h-9 w-full" />
      </div>
    );
  }
  if (error) {
    return <p className="p-1 text-sm text-destructive">{(error as Error).message}</p>;
  }
  if (items.length === 0) {
    return <p className="p-1 text-sm text-muted-foreground">{empty}</p>;
  }
  return (
    <Table>
      <TableHeader>
        <TableRow>
          <TableHead>标题</TableHead>
          <TableHead>{peerLabel}</TableHead>
          <TableHead>状态</TableHead>
          <TableHead className="text-right tabular-nums">更新</TableHead>
        </TableRow>
      </TableHeader>
      <TableBody>
        {items.map((task) => (
          <TableRow key={task.id}>
            <TableCell className="max-w-[18rem]">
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
              {task.decline_reason ? (
                <div className="truncate text-xs text-destructive">
                  {task.decline_reason}
                </div>
              ) : null}
            </TableCell>
            <TableCell className="text-muted-foreground">
              {peerOf(task)}
            </TableCell>
            <TableCell>
              <Badge
                variant={statusVariant(task.status)}
                className="text-[10px] font-normal"
              >
                {AGENT_TASK_STATUS_LABEL[task.status]}
              </Badge>
            </TableCell>
            <TableCell className="text-right text-xs tabular-nums text-muted-foreground">
              {formatDate(task.updated_at)} {formatTime(task.updated_at)}
            </TableCell>
          </TableRow>
        ))}
      </TableBody>
    </Table>
  );
}

/** 任务板：这个 agent 收到的 / 发起的任务，状态一眼可见（只读）。 */
export function AgentTasks({ agentId }: { agentId: AgentId }) {
  const received = useAgentTasks(agentId, "received");
  const sent = useAgentTasks(agentId, "sent");

  return (
    <div className="grid gap-3 lg:grid-cols-2">
      <Card>
        <CardHeader>
          <CardTitle className="flex items-center gap-1.5 text-sm">
            <ArrowDownLeft className="size-4" />
            收到
          </CardTitle>
        </CardHeader>
        <CardContent>
          <TaskTable
            items={received.data?.items ?? []}
            loading={received.isLoading}
            error={received.error}
            empty="还没有收到任务"
            peerLabel="发起方"
            peerOf={(task) => task.from_agent_name ?? `#${task.from_agent_id}`}
          />
        </CardContent>
      </Card>

      <Card>
        <CardHeader>
          <CardTitle className="flex items-center gap-1.5 text-sm">
            <ArrowUpRight className="size-4" />
            发起
          </CardTitle>
        </CardHeader>
        <CardContent>
          <TaskTable
            items={sent.data?.items ?? []}
            loading={sent.isLoading}
            error={sent.error}
            empty="还没有发起任务"
            peerLabel="目标"
            peerOf={(task) => task.to_agent_name ?? `#${task.to_agent_id}`}
          />
        </CardContent>
      </Card>
    </div>
  );
}
