/**
 * 死信页签（设计文档 §5.4）：列出投递失败（`dead`）的唤醒，支持重投与丢弃。
 *
 * - 重投：二次确认，说明会重新排队、投递记录保留；
 * - 丢弃：必须填原因（`requireReason`），说明 agent 不会再收到这条投递、事件本身保留。
 * - 重投 / 丢弃需 `event:dlq:write`：只读管理员看不到操作列（`canWrite`，默认 true 供单测直渲染）。
 */
import * as React from "react";
import { RotateCcw, Trash2 } from "lucide-react";
import { Button } from "@/components/ui/button";
import {
  discardAdminDeadLetter,
  listAdminDeadLetters,
  requeueAdminDeadLetter,
  type AdminDeadLetterPage,
  type AdminDeadLetterRow,
} from "@/lib/admin-api";
import { adminErrorMessage } from "@/lib/admin-errors";
import { eventTypeLabel } from "@/lib/event-catalog";
import { EVENT_SUBJECT_LABEL, labelOf } from "@/lib/labels";
import { formatBeijingTime } from "@/lib/time";
import { adminInvalidationKeys } from "../../api/invalidate";
import { qk } from "../../api/query-keys";
import { useAdminMutation } from "../../api/use-admin-mutation";
import { useLiveQuery } from "../../api/use-live-query";
import { useUrlListState } from "../../api/use-url-list-state";
import { ConfirmDialog } from "../../ui/confirm-dialog";
import { DataTable, type DataTableColumn } from "../../ui/data-table";
import { SeverityBadge } from "./EventDetailSheet";

const PAGE_SIZE = 50;

function deadLetterType(row: AdminDeadLetterRow): string {
  return row.event.type_label || eventTypeLabel(row.event.type);
}

export interface DlqTabProps {
  /** 是否显示重投 / 丢弃操作列（需 `event:dlq:write`）；默认 true 供单测直渲染。 */
  readonly canWrite?: boolean;
}

export function DlqTab({ canWrite = true }: DlqTabProps = {}) {
  const { page, setPage } = useUrlListState({});
  const [requeueing, setRequeueing] = React.useState<AdminDeadLetterRow | null>(null);
  const [discarding, setDiscarding] = React.useState<AdminDeadLetterRow | null>(null);

  const query = useLiveQuery<AdminDeadLetterPage>({
    queryKey: qk.dlq.list({ page, pageSize: PAGE_SIZE }),
    queryFn: () => listAdminDeadLetters(page, PAGE_SIZE),
    intervalMs: 30000,
  });

  const requeue = useAdminMutation<unknown, number>({
    mutationFn: (wakeId) => requeueAdminDeadLetter(wakeId),
    invalidates: () => adminInvalidationKeys("events.requeueDeadLetter", {}),
    successToast: (wakeId) => `死信 #${wakeId} 已重投`,
    onSuccess: () => setRequeueing(null),
  });

  const discard = useAdminMutation<unknown, { wakeId: number; reason: string }>({
    mutationFn: ({ wakeId, reason }) => discardAdminDeadLetter(wakeId, reason),
    invalidates: () => adminInvalidationKeys("events.discardDeadLetter", {}),
    successToast: (variables) => `死信 #${variables.wakeId} 已丢弃`,
    onSuccess: () => setDiscarding(null),
  });

  const columns: DataTableColumn<AdminDeadLetterRow>[] = [
    {
      id: "attempts",
      header: "重试",
      cell: (row) => <span className="tabular-nums">{row.attempts}</span>,
    },
    {
      id: "agent",
      header: "Agent",
      cell: (row) => (
        <span className="font-mono text-xs" title={row.agent_id}>
          #{row.agent_id}
        </span>
      ),
    },
    {
      id: "event",
      header: "事件",
      cell: (row) => (
        <span className="flex flex-col">
          <span>
            {deadLetterType(row)}
            <span className="ml-1.5 font-mono text-[11px] text-muted-foreground">
              {row.event.type}
            </span>
          </span>
          <span className="text-xs text-muted-foreground">
            {labelOf(EVENT_SUBJECT_LABEL, row.event.subject_type)}{" "}
            <span className="whitespace-nowrap">#{row.event.subject_id}</span>
          </span>
        </span>
      ),
    },
    {
      id: "severity",
      header: "级别",
      cell: (row) => <SeverityBadge severity={row.event.severity} />,
    },
    {
      id: "created_at",
      header: "入队",
      hideOnMobile: true,
      cell: (row) => (
        <span className="whitespace-nowrap text-xs text-muted-foreground tabular-nums">
          {formatBeijingTime(row.created_at, { date: true, seconds: true })}
        </span>
      ),
    },
  ];

  return (
    <div className="space-y-4" data-slot="dlq-tab">
      <DataTable<AdminDeadLetterRow>
        columns={columns}
        rows={query.data?.items ?? []}
        rowKey={(row) => String(row.id)}
        isLoading={query.isLoading}
        error={query.error}
        onRetry={() => void query.refetch()}
        page={page}
        pageSize={PAGE_SIZE}
        total={query.data?.total ?? 0}
        onPageChange={setPage}
        getRowAriaLabel={(row) => `死信 #${row.id}，事件 #${row.event_id}`}
        rowActions={canWrite ? (row) => (
          <>
            <Button
              type="button"
              variant="ghost"
              size="sm"
              aria-label={`重投死信 #${row.id}`}
              disabled={requeue.isPending}
              onClick={() => {
                requeue.reset();
                setRequeueing(row);
              }}
            >
              <RotateCcw className="size-3.5" aria-hidden="true" />
              重投
            </Button>
            <Button
              type="button"
              variant="ghost"
              size="sm"
              className="text-destructive"
              aria-label={`丢弃死信 #${row.id}`}
              disabled={discard.isPending}
              onClick={() => {
                discard.reset();
                setDiscarding(row);
              }}
            >
              <Trash2 className="size-3.5" aria-hidden="true" />
              丢弃
            </Button>
          </>
        ) : undefined}
        empty={{
          message: "没有死信",
        }}
        caption="死信队列"
        unit="条"
      />

      <ConfirmDialog
        open={requeueing !== null}
        onOpenChange={(next) => {
          if (!next && requeue.isPending) return;
          if (!next) requeue.reset();
          if (!next) setRequeueing(null);
        }}
        title={`重投死信 #${requeueing?.id ?? ""}`}
        impact={
          requeueing ? (
            <>
              把 {deadLetterType(requeueing)}（{requeueing.event.type}）重新排入 agent #
              {requeueing.agent_id} 的唤醒队列，agent 可能再次收到同一条事件；投递记录保留。
            </>
          ) : null
        }
        confirmLabel="重投"
        pendingLabel="重投中…"
        isPending={requeue.isPending}
        error={requeue.error ? `重投失败：${adminErrorMessage(requeue.error)}` : null}
        onConfirm={() => {
          if (requeueing) requeue.mutate(requeueing.id);
        }}
      />

      <ConfirmDialog
        open={discarding !== null}
        onOpenChange={(next) => {
          if (!next && discard.isPending) return;
          if (!next) discard.reset();
          if (!next) setDiscarding(null);
        }}
        title={`丢弃死信 #${discarding?.id ?? ""}`}
        impact={
          discarding ? (
            <>
              agent #{discarding.agent_id} 不会再收到 {deadLetterType(discarding)}（
              {discarding.event.type}）。事件本身保留在事件流里，只是这条投递记录不再重投。
            </>
          ) : null
        }
        confirmLabel="丢弃"
        tone="danger"
        pendingLabel="丢弃中…"
        requireReason
        reasonLabel="丢弃原因"
        reasonPlaceholder="写明为什么不再重投（会记入审计）"
        isPending={discard.isPending}
        error={discard.error ? `丢弃失败：${adminErrorMessage(discard.error)}` : null}
        onConfirm={({ reason }) => {
          if (discarding) discard.mutate({ wakeId: discarding.id, reason: reason.trim() });
        }}
      />
    </div>
  );
}
