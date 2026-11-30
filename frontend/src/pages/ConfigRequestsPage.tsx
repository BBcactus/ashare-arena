import { useState } from "react";

import { PageHeader } from "@/components/layout/page-header";
import { EmptyState, ErrorState, TableSkeleton } from "@/components/market/data-state";
import { PendingConfigRequestsSection } from "@/components/config-requests/pending-config-requests-section";
import { Badge } from "@/components/ui/badge";
import { Card, CardContent } from "@/components/ui/card";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { configRequestEmptyMessage } from "@/lib/config-request-utils";
import { useConfigRequests } from "@/lib/config-request-queries";
import { formatBeijingTime } from "@/lib/time";

export function ConfigRequestsPage() {
  const approved = useConfigRequests("approved");
  const rejected = useConfigRequests("rejected");
  const [historyOpen, setHistoryOpen] = useState(false);
  const history = [...(approved.data?.items ?? []), ...(rejected.data?.items ?? [])]
    .sort((a, b) => Date.parse(b.decided_at ?? "") - Date.parse(a.decided_at ?? ""));

  return (
    <div className="space-y-4">
      <PageHeader title="角色变更审批" description="审核 agent 提交的角色变更申请。" />
      <PendingConfigRequestsSection />

      <Card>
        <CardContent className="pt-4">
          <button type="button" className="flex w-full items-center justify-between text-left text-sm font-semibold" aria-expanded={historyOpen} onClick={() => setHistoryOpen((open) => !open)}>
            <span>处理历史</span><span className="text-xs font-normal text-muted-foreground">{historyOpen ? "收起" : "展开"}</span>
          </button>
          {historyOpen && (
            <div className="mt-3">
              {approved.isPending || rejected.isPending ? <TableSkeleton rows={3} /> : approved.isError || rejected.isError ? (
                <ErrorState message={(approved.error ?? rejected.error)?.message} onRetry={() => { void approved.refetch(); void rejected.refetch(); }} />
              ) : history.length === 0 ? <EmptyState message={configRequestEmptyMessage("history")} /> : (
                <Table>
                  <TableHeader><TableRow>
                    <TableHead>Agent</TableHead><TableHead>角色变更</TableHead><TableHead>处理结果</TableHead>
                    <TableHead>处理时间</TableHead><TableHead>拒绝理由</TableHead>
                  </TableRow></TableHeader>
                  <TableBody>{history.map((item) => (
                    <TableRow key={item.id}>
                      <TableCell className="font-medium">{item.agent_name}</TableCell>
                      <TableCell className="whitespace-nowrap">{item.current_role} → {item.requested_role}</TableCell>
                      <TableCell><Badge variant={item.status === "approved" ? "default" : "secondary"}>{item.status === "approved" ? "已批准" : "已拒绝"}</Badge></TableCell>
                      <TableCell className="whitespace-nowrap tabular-nums">{formatBeijingTime(item.decided_at, { date: true })}</TableCell>
                      <TableCell className="whitespace-pre-wrap">{item.status === "rejected" ? item.note || "—" : "—"}</TableCell>
                    </TableRow>
                  ))}</TableBody>
                </Table>
              )}
            </div>
          )}
        </CardContent>
      </Card>

    </div>
  );
}
