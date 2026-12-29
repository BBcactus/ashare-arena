import * as React from "react";
import { useQuery } from "@tanstack/react-query";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import {
  listAdminAgentAudit,
  type AdminAuditRow,
} from "@/lib/admin-api";
import { adminErrorMessage } from "@/lib/admin-errors";
import { AUDIT_RESULT_LABEL, labelOf } from "@/lib/labels";
import { formatBeijingTime } from "@/lib/time";
import { qk } from "../../../api/query-keys";
import { asyncErrorRequestId } from "../../../ui/async-content";
import { DataTable, type DataTableColumn } from "../../../ui/data-table";
import { ErrorState } from "../../../ui/states";
import { StatusBadge, type StatusTone } from "../../../ui/status-badge";

const AUDIT_PAGE_SIZE = 20;

function auditResultTone(result: string): StatusTone {
  if (result === "success") return "success";
  if (result === "rejected") return "warning";
  if (result === "failed") return "danger";
  return "neutral";
}

function auditActionText(row: AdminAuditRow): string {
  const label = row.action_label?.trim();
  if (label) return label;
  return row.action || "—";
}

const AUDIT_COLUMNS: readonly DataTableColumn<AdminAuditRow>[] = [
  {
    id: "time",
    header: "时间",
    cell: (row) => (
      <span className="whitespace-nowrap text-xs tabular-nums text-muted-foreground">
        {row.created_at
          ? formatBeijingTime(row.created_at, { date: true, fallback: "—" })
          : "—"}
      </span>
    ),
  },
  {
    id: "action",
    header: "动作",
    cell: (row) => (
      <span className="text-sm" title={row.action}>
        {auditActionText(row)}
      </span>
    ),
  },
  {
    id: "result",
    header: "结果",
    cell: (row) => (
      <StatusBadge tone={auditResultTone(row.result)}>
        {row.result ? labelOf(AUDIT_RESULT_LABEL, row.result) : "—"}
      </StatusBadge>
    ),
  },
  {
    id: "trace",
    header: "trace_id",
    cell: (row) => (
      <span
        className="font-mono text-xs text-muted-foreground"
        title={row.trace_id ?? undefined}
      >
        {row.trace_id ? row.trace_id.slice(0, 12) : "—"}
      </span>
    ),
  },
];

/**
 * 审计（parity #8）：该 Agent 的审计流水（append-only 只读），按页查看。
 * 不再轮询：靠 `refetchOnWindowFocus` + 切页刷新，符合设计文档 §5.2。
 */
export function AuditTab({ agentId }: { readonly agentId: string }) {
  const [page, setPage] = React.useState(1);

  const query = useQuery({
    queryKey: qk.agents.audit(agentId, { page, pageSize: AUDIT_PAGE_SIZE }),
    queryFn: () => listAdminAgentAudit(agentId, page, AUDIT_PAGE_SIZE),
    retry: false,
    refetchOnWindowFocus: true,
  });

  const payload = query.data;
  const items = payload?.items ?? [];
  const total = payload?.count ?? 0;
  const staleError = query.error && payload ? query.error : null;
  const loading = query.isLoading && !payload;

  return (
    <div className="space-y-4" data-slot="agent-audit-tab">
      <Card>
        <CardHeader>
          <CardTitle>
            审计记录
            {payload ? (
              <span className="ml-1.5 text-xs font-normal tabular-nums text-muted-foreground">
                {total}
              </span>
            ) : null}
          </CardTitle>
        </CardHeader>
        <CardContent className="space-y-3">
          {staleError ? (
            <>
              <ErrorState
                inline
                message={`刷新失败，下面仍是上次的结果：${adminErrorMessage(staleError)}`}
                requestId={asyncErrorRequestId(staleError)}
                onRetry={() => {
                  void query.refetch();
                }}
              />
              <StatusBadge tone="warning">非最新</StatusBadge>
            </>
          ) : null}
          <DataTable<AdminAuditRow>
            columns={AUDIT_COLUMNS}
            rows={items}
            rowKey={(row) => row.id}
            isLoading={loading}
            error={payload ? undefined : (query.error ?? undefined)}
            isEmpty={Boolean(payload) && items.length === 0}
            empty={{ message: "还没有审计记录" }}
            page={page}
            pageSize={AUDIT_PAGE_SIZE}
            total={total}
            onPageChange={setPage}
            onRetry={() => {
              void query.refetch();
            }}
            caption="Agent 审计记录"
            unit="条"
          />
        </CardContent>
      </Card>
    </div>
  );
}
