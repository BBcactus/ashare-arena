import { useQuery } from "@tanstack/react-query";

import { adminErrorMessage } from "@/lib/admin-errors";
import { EmptyState, ErrorState, TableSkeleton } from "@/components/market/data-state";
import { Badge } from "@/components/ui/badge";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { listAdminAgentCommitments } from "@/lib/admin-api";
import type { CommitmentOccurrence, CommitmentView } from "@/lib/commitment-api";
import { formatBeijingTime } from "@/lib/time";

const CADENCE_LABEL: Record<string, string> = {
  once: "一次",
  every_trading_day: "每个交易日",
};

function occurrenceVariant(status: string) {
  if (status === "fulfilled") return "default" as const;
  if (status === "missed" || status === "failed") return "destructive" as const;
  if (status === "partial" || status === "due" || status === "due_soon")
    return "secondary" as const;
  return "outline" as const;
}

function evidenceText(occurrence: CommitmentOccurrence) {
  const parts = [
    occurrence.run_ids.length ? `run ${occurrence.run_ids.join(",")}` : "",
    occurrence.tool_call_ids.length
      ? `工具 ${occurrence.tool_call_ids.join(",")}`
      : "",
    occurrence.artifact_ids.length
      ? `产物 ${occurrence.artifact_ids.join(",")}`
      : "",
  ].filter(Boolean);
  return parts.length ? parts.join(" · ") : "—";
}

function CommitmentBlock({ view }: { view: CommitmentView }) {
  const latest = view.occurrences[view.occurrences.length - 1];
  return (
    <Card>
      <CardHeader>
        <div className="flex min-w-0 flex-wrap items-start justify-between gap-2">
          <div className="min-w-0">
            <CardTitle className="break-words text-sm">
              {view.commitment.title}
            </CardTitle>
            <div className="mt-1 flex flex-wrap items-center gap-1.5 text-[11px] text-muted-foreground">
              <span>{CADENCE_LABEL[view.commitment.cadence]}</span>
              <span>·</span>
              <span>
                {view.commitment.canceled_at
                  ? "已取消"
                  : view.scheduled && view.next_trigger_at
                    ? `下次 ${formatBeijingTime(view.next_trigger_at, { date: true })}`
                    : "未排程"}
              </span>
              {view.commitment.superseded_by ? (
                <>
                  <span>·</span>
                  <span>已被改期替代</span>
                </>
              ) : null}
            </div>
          </div>
          {latest ? (
            <Badge variant={occurrenceVariant(latest.status)}>
              {latest.status_text}
            </Badge>
          ) : (
            <Badge variant="outline">尚无执行时点</Badge>
          )}
        </div>
      </CardHeader>
      <CardContent className="space-y-3">
        {view.source_message ? (
          <blockquote className="border-l-2 pl-2 text-xs text-muted-foreground">
            {view.source_message.recalled ? "原话（已撤回）：" : "原话："}
            <span className="line-clamp-3 whitespace-pre-wrap">
              {view.source_message.content}
            </span>
          </blockquote>
        ) : null}
        {view.occurrences.length === 0 ? (
          <EmptyState message="还没到过执行时点" />
        ) : (
          <div className="overflow-x-auto">
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead>时点</TableHead>
                  <TableHead>结果</TableHead>
                  <TableHead>原因</TableHead>
                  <TableHead>证据</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {view.occurrences.map((occurrence) => (
                  <TableRow key={occurrence.agenda_id}>
                    <TableCell className="whitespace-nowrap text-xs tabular-nums">
                      {formatBeijingTime(occurrence.occurrence_at, { date: true })}
                    </TableCell>
                    <TableCell>
                      <Badge variant={occurrenceVariant(occurrence.status)}>
                        {occurrence.status_text}
                      </Badge>
                    </TableCell>
                    <TableCell className="max-w-64 whitespace-normal text-xs">
                      {occurrence.reason_text.length
                        ? occurrence.reason_text.join("；")
                        : "—"}
                    </TableCell>
                    <TableCell className="max-w-64 break-all font-mono text-[10px] text-muted-foreground">
                      {evidenceText(occurrence)}
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          </div>
        )}
      </CardContent>
    </Card>
  );
}

/** 管理后台：承诺排程与逐次履约证据（只读，与用户端同一份 verdict）。 */
export function AdminAgentCommitmentsTab({ agentId }: { agentId: string }) {
  const query = useQuery({
    queryKey: ["admin", "agent", agentId, "commitments"],
    queryFn: () => listAdminAgentCommitments(agentId),
    staleTime: 15_000,
  });

  if (query.isLoading) return <TableSkeleton rows={4} />;
  if (query.isError) {
    return (
      <ErrorState
        message={adminErrorMessage(query.error)}
        onRetry={() => void query.refetch()}
      />
    );
  }
  const items = query.data?.items ?? [];
  if (items.length === 0) return <EmptyState message="这个 agent 还没有跨轮承诺" />;
  return (
    <div className="min-w-0 space-y-3">
      {items.map((view) => (
        <CommitmentBlock
          key={view.commitment.commitment_id}
          view={view}
        />
      ))}
    </div>
  );
}
