/**
 * 事件详情抽屉（设计文档 §5.4）：摘要 / 投递明细 / 原始 JSON 三段。
 *
 * 重放走二次确认（`ConfirmDialog`）；确认框里写明「复位已有唤醒、新建缺失唤醒、不改事件本身」，
 * 失败时在确认框内保留错误，不关抽屉。
 */
import * as React from "react";
import { RotateCcw } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  getAdminEvent,
  getAdminEventDelivery,
  replayAdminEvent,
  type AdminEventDelivery,
  type AdminEventDeliveryRow,
  type AdminEventRow,
  type AdminReplayResult,
} from "@/lib/admin-api";
import { adminErrorMessage } from "@/lib/admin-errors";
import {
  AGENT_DELETED_LABEL,
  AGENT_STATUS_LABEL,
  EVENT_SUBJECT_LABEL,
  OUTPUT_KIND_LABEL,
  SEVERITY_LABEL,
  WAKE_OUTCOME_LABEL,
  WAKE_STATUS_LABEL,
  RUN_STATE_LABEL,
  formatOrigin,
  labelOf,
} from "@/lib/labels";
import { eventTypeLabel } from "@/lib/event-catalog";
import { formatBeijingTime } from "@/lib/time";
import { DELIVERY_BUCKET_LABEL, gateReasonLabel, type DeliveryBucket } from "@/lib/wake-labels";
import { adminInvalidationKeys } from "../../api/invalidate";
import { qk } from "../../api/query-keys";
import { useAdminMutation } from "../../api/use-admin-mutation";
import { useLiveQuery } from "../../api/use-live-query";
import { AsyncContent, asyncErrorRequestId } from "../../ui/async-content";
import { ConfirmDialog } from "../../ui/confirm-dialog";
import { DetailSheet } from "../../ui/detail-sheet";
import { KeyValueList } from "../../ui/key-value-list";
import { StatusBadge } from "../../ui/status-badge";
import { EmptyState, ErrorState, TableSkeleton } from "../../ui/states";

/** 后端事件筛选被拒（`event.invalid_filter`，HTTP 400）——页面据此切 `InvalidFilterState`。 */
export function isInvalidEventFilterError(error: unknown): boolean {
  if (typeof error !== "object" || error === null) return false;
  const record = error as Record<string, unknown>;
  if (record.status === 400) return true;
  if (record.code === "event.invalid_filter") return true;
  const detail = record.detail;
  if (typeof detail === "object" && detail !== null) {
    return (detail as Record<string, unknown>).code === "event.invalid_filter";
  }
  return false;
}

/** 事件类型显示名：优先后端下发的 `type_label`，缺了回退目录中文名，再回退原始 code。 */
export function displayEventType(event: Pick<AdminEventRow, "type" | "type_label">): string {
  return event.type_label || eventTypeLabel(event.type);
}

export function SeverityBadge({ severity }: { severity: number }) {
  const variant =
    severity === 0 ? "destructive" : severity === 1 ? "secondary" : "outline";
  return (
    <Badge variant={variant} className="text-[10px] font-normal">
      {labelOf(SEVERITY_LABEL, String(severity))}
    </Badge>
  );
}

export function DeliveryBadges({
  delivery,
  showEmpty = false,
}: {
  delivery: AdminEventDelivery;
  showEmpty?: boolean;
}) {
  if (delivery.total === 0) {
    return (
      <span className="text-xs text-muted-foreground">
        {showEmpty ? "未订阅" : "—"}
      </span>
    );
  }
  const buckets = (Object.keys(DELIVERY_BUCKET_LABEL) as DeliveryBucket[])
    .map((key) => ({ key, count: delivery[key] }))
    .filter((bucket) => bucket.count > 0);
  return (
    <span className="flex flex-wrap items-center gap-1">
      {buckets.map(({ key, count }) => (
        <Badge
          key={key}
          variant={
            key === "failed" || key === "unknown"
              ? "destructive"
              : key === "pending"
                ? "secondary"
                : "outline"
          }
          className={
            key === "discarded"
              ? "text-[10px] font-normal tabular-nums text-muted-foreground"
              : "text-[10px] font-normal tabular-nums"
          }
        >
          {DELIVERY_BUCKET_LABEL[key]} {count}
        </Badge>
      ))}
    </span>
  );
}

export function formatDurationMs(ms: number): string {
  if (ms < 1000) return `${ms}ms`;
  const seconds = ms / 1000;
  if (seconds < 60) return `${Math.round(seconds)}s`;
  return `${Math.floor(seconds / 60)}m${Math.round(seconds % 60)}s`;
}

function gateText(row: AdminEventDeliveryRow): string {
  const reason = gateReasonLabel(row.gate.reason);
  if (!reason) return "—";
  const seconds =
    row.gate.detail && typeof row.gate.detail.seconds === "number"
      ? row.gate.detail.seconds
      : null;
  return seconds === null ? reason : `${reason} · ${seconds}s`;
}

function deliveryText(row: AdminEventDeliveryRow): string {
  const delivery = row.delivery;
  if (!delivery) return "无唤醒记录";
  const parts: string[] = [labelOf(WAKE_STATUS_LABEL, delivery.status)];
  if (delivery.via === "ledger") {
    parts.push("账本记录");
  } else if (delivery.wake_id !== null) {
    parts.push(`唤醒 #${delivery.wake_id}`);
  }
  if (delivery.attempts > 0) parts.push(`尝试 ${delivery.attempts} 次`);
  return parts.join(" · ");
}

function runText(row: AdminEventDeliveryRow): string {
  const run = row.run;
  if (!run) return "—";
  const parts: string[] = [`#${run.run_id}`, labelOf(RUN_STATE_LABEL, run.state)];
  if (run.outcome) parts.push(labelOf(WAKE_OUTCOME_LABEL, run.outcome));
  if (run.duration_ms !== null) parts.push(formatDurationMs(run.duration_ms));
  parts.push(`${run.token_used} tk`);
  return parts.join(" · ");
}

function receiptText(row: AdminEventDeliveryRow): string {
  if (row.receipt) {
    const outcome = labelOf(WAKE_OUTCOME_LABEL, row.receipt.outcome);
    return row.receipt.summary ? `${outcome} · ${row.receipt.summary}` : outcome;
  }
  if (row.run && row.run.outcome) {
    return labelOf(WAKE_OUTCOME_LABEL, row.run.outcome);
  }
  return "—";
}

function DeliveryRowItem({ row }: { row: AdminEventDeliveryRow }) {
  const agentName = row.agent.name || `#${row.agent.id}`;
  const outputs = row.run?.outputs ?? [];
  return (
    <li className="space-y-2 rounded-md border p-3">
      <div className="flex flex-wrap items-center gap-2">
        <span className="font-medium">{agentName}</span>
        {row.agent.name ? (
          <span className="font-mono text-[11px] text-muted-foreground">{row.agent.id}</span>
        ) : null}
        {row.agent.status ? (
          <StatusBadge>{labelOf(AGENT_STATUS_LABEL, row.agent.status)}</StatusBadge>
        ) : (
          <StatusBadge>{AGENT_DELETED_LABEL}</StatusBadge>
        )}
        {row.matched.covered ? (
          <Badge variant="secondary" className="text-[10px] font-normal">
            {row.matched.pattern ? `命中 ${row.matched.pattern}` : "命中订阅"}
          </Badge>
        ) : (
          <Badge variant="outline" className="text-[10px] font-normal">
            未命中订阅
          </Badge>
        )}
      </div>
      <dl className="grid grid-cols-[3.5rem_1fr] gap-x-3 gap-y-1 text-xs">
        <dt className="text-muted-foreground">闸门</dt>
        <dd>{gateText(row)}</dd>
        <dt className="text-muted-foreground">投递</dt>
        <dd>{deliveryText(row)}</dd>
        <dt className="text-muted-foreground">处理</dt>
        <dd>{runText(row)}</dd>
        <dt className="text-muted-foreground">回执</dt>
        <dd>{receiptText(row)}</dd>
      </dl>
      {outputs.length > 0 ? (
        <div className="space-y-1 text-xs">
          <p className="text-muted-foreground">产出</p>
          <ul className="space-y-0.5">
            {outputs.map((output) => (
              <li key={`${output.kind}:${output.id}`}>
                {labelOf(OUTPUT_KIND_LABEL, output.kind)} · {output.title}
              </li>
            ))}
          </ul>
        </div>
      ) : null}
    </li>
  );
}

export interface EventDetailSheetProps {
  readonly eventId: number;
  readonly onOpenChange: (open: boolean) => void;
  /** 跳到订阅页并按该事件类型反查订阅者（由 EventsPage 切 tab + 传 filter）。 */
  readonly onInspectSubscribers: (eventType: string) => void;
  /** 是否显示「重放事件」（需 `event:stream:replay`）；默认 true 供单测直渲染。 */
  readonly canReplay?: boolean;
}

export function EventDetailSheet({
  eventId,
  onOpenChange,
  onInspectSubscribers,
  canReplay = true,
}: EventDetailSheetProps) {
  const [confirmOpen, setConfirmOpen] = React.useState(false);

  const detailQuery = useLiveQuery({
    queryKey: qk.events.detail(eventId),
    queryFn: () => getAdminEvent(eventId),
  });
  const deliveryQuery = useLiveQuery({
    queryKey: qk.events.deliveries(eventId),
    queryFn: () => getAdminEventDelivery(eventId),
  });

  const detail = detailQuery.data;
  const event = detail?.event;

  const replay = useAdminMutation<AdminReplayResult, void>({
    mutationFn: () => replayAdminEvent(eventId),
    invalidates: () => adminInvalidationKeys("events.replay", { eventId }),
    successToast: (_, data) =>
      `已重放事件 #${eventId}：新建 ${data.enqueued.length} · 复位 ${data.reset.length} · 跳过 ${data.skipped.length}`,
    onSuccess: () => setConfirmOpen(false),
  });

  const replayImpact = (
    <>
      按当前订阅重新投递：已有唤醒项复位为排队（含已完成、死信），没有的新建。不会新建事件，也不会改
      payload。
      {event?.type === "market.news_flash"
        ? " 资讯快讯会对全部在册 agent 重新广播。"
        : null}
    </>
  );

  return (
    <DetailSheet
      open
      onOpenChange={(next) => {
        if (!next && replay.isPending) return;
        if (!next) setConfirmOpen(false);
        onOpenChange(next);
      }}
      title={event ? `事件 #${event.id}` : `事件 #${eventId}`}
      description={event ? `${displayEventType(event)} · ${event.type}` : undefined}
      width="lg"
      footer={
        canReplay ? (
          <Button
            type="button"
            variant="outline"
            size="sm"
            disabled={!event || replay.isPending}
            onClick={() => setConfirmOpen(true)}
          >
            <RotateCcw className="size-3.5" aria-hidden="true" />
            重放事件
          </Button>
        ) : undefined
      }
    >
      <DetailSheet.Body>
        {detailQuery.isLoading && !detail ? (
          <TableSkeleton rows={6} />
        ) : detailQuery.error && !detail ? (
          <ErrorState
            message={adminErrorMessage(detailQuery.error)}
            requestId={asyncErrorRequestId(detailQuery.error)}
            onRetry={() => void detailQuery.refetch()}
          />
        ) : detail && event ? (
          <>
            <DetailSheet.Section title="摘要">
              {event.type_description ? (
                <p className="text-xs text-muted-foreground">{event.type_description}</p>
              ) : null}
              <KeyValueList
                items={[
                  { label: "事件", value: `#${event.id}`, mono: true },
                  { label: "类型", value: event.type, mono: true },
                  { label: "级别", value: <SeverityBadge severity={event.severity} /> },
                  {
                    label: "对象",
                    value: `${labelOf(EVENT_SUBJECT_LABEL, event.subject_type)} #${event.subject_id}`,
                  },
                  { label: "来源", value: formatOrigin(event.origin) },
                  {
                    label: "事实时点",
                    value: formatBeijingTime(event.as_of, { date: true, seconds: true }),
                  },
                  {
                    label: "入库时间",
                    value: formatBeijingTime(event.created_at, { date: true, seconds: true }),
                  },
                  { label: "trace_id", value: event.trace_id || "—", mono: true },
                  { label: "去重键", value: event.dedupe_key || "—", mono: true },
                ]}
              />
            </DetailSheet.Section>

            <DetailSheet.Section title="投递明细">
              <AsyncContent
                query={deliveryQuery}
                skeleton={<TableSkeleton rows={4} />}
              >
                {(delivery) => (
                  <div className="space-y-3">
                    <p className="text-xs text-muted-foreground tabular-nums">
                      候选 {delivery.summary.candidates} · 已收尾 {delivery.summary.delivered} ·
                      跳过 {delivery.summary.skipped} · 死信 {delivery.summary.failed} · 无记录{" "}
                      {delivery.summary.no_wake}
                    </p>
                    {delivery.rows.length === 0 ? (
                      <EmptyState
                        inline
                        message="这条事件没有叫醒任何 agent"
                        action={
                          <Button
                            type="button"
                            variant="outline"
                            size="sm"
                            onClick={() => onInspectSubscribers(delivery.event.type)}
                          >
                            看谁订阅了这个类型
                          </Button>
                        }
                      />
                    ) : (
                      <>
                        <ul className="space-y-2">
                          {delivery.rows.map((row) => (
                            <DeliveryRowItem key={row.agent.id} row={row} />
                          ))}
                        </ul>
                        <Button
                          type="button"
                          variant="ghost"
                          size="sm"
                          onClick={() => onInspectSubscribers(delivery.event.type)}
                        >
                          看谁订阅了这个类型
                        </Button>
                      </>
                    )}
                  </div>
                )}
              </AsyncContent>
            </DetailSheet.Section>

            <DetailSheet.Section title="原始 JSON">
              <pre className="max-h-72 overflow-auto rounded-md border bg-muted/40 p-3 font-mono text-[11px] leading-relaxed">
                {JSON.stringify(event, null, 2)}
              </pre>
            </DetailSheet.Section>
          </>
        ) : detailQuery.error ? (
          <ErrorState
            message={adminErrorMessage(detailQuery.error)}
            requestId={asyncErrorRequestId(detailQuery.error)}
            onRetry={() => void detailQuery.refetch()}
          />
        ) : null}
      </DetailSheet.Body>

      <ConfirmDialog
        open={confirmOpen}
        onOpenChange={(next) => {
          if (!next && replay.isPending) return;
          setConfirmOpen(next);
        }}
        title={`重放事件 #${eventId}`}
        impact={replayImpact}
        confirmLabel="重放"
        isPending={replay.isPending}
        error={replay.error ? adminErrorMessage(replay.error) : null}
        onConfirm={() => replay.mutate(undefined)}
      />
    </DetailSheet>
  );
}
