/**
 * 审计 trace 详情抽屉（T3.3，v2 重写；不 import 旧 `AdminAuditTraceSheet`）。
 *
 * 一条业务链路的 `audit_log` 与事件中枢事件按时间合并成一条时间线：
 * 同刻审计在前、事件在后，再按 id 升序。只读。
 */
import * as React from "react";
import { useQuery } from "@tanstack/react-query";
import { Activity, Zap } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import {
  getAdminAuditTrace,
  type AdminAuditRow,
  type AdminAuditTrace,
  type AdminAuditTraceEvent,
} from "@/lib/admin-api";
import { adminErrorMessage } from "@/lib/admin-errors";
import {
  AUDIT_ACTOR_LABEL,
  AUDIT_RESULT_LABEL,
  AUDIT_SUBJECT_LABEL,
  EVENT_SUBJECT_LABEL,
  SEVERITY_LABEL,
  labelOf,
} from "@/lib/labels";
import { formatBeijingClockMs } from "@/lib/time";
import { qk } from "../../api/query-keys";
import { asyncErrorRequestId } from "../../ui/async-content";
import { DetailSheet } from "../../ui/detail-sheet";
import { EmptyState, ErrorState, TableSkeleton } from "../../ui/states";

export function AuditResultBadge({ result }: { readonly result: string }) {
  const success = result === "success";
  return (
    <Badge
      variant={success ? "secondary" : "outline"}
      className={
        success
          ? "text-[10px] font-normal"
          : "text-[10px] font-normal text-destructive"
      }
    >
      {labelOf(AUDIT_RESULT_LABEL, result)}
    </Badge>
  );
}

/** 审计对象的可读文本：`类型 #id`；无对象写「—」。 */
export function auditSubjectText(
  subjectType: string | null | undefined,
  subjectId: string | null | undefined,
): string {
  if (!subjectType) return "—";
  const label = labelOf(AUDIT_SUBJECT_LABEL, subjectType);
  return subjectId ? `${label} #${subjectId}` : label;
}

/** 事件对象的可读文本（域与审计对象不同，用 `EVENT_SUBJECT_LABEL`）。 */
export function eventSubjectText(
  subjectType: string | null | undefined,
  subjectId: string | null | undefined,
): string {
  if (!subjectType) return "—";
  const label = labelOf(EVENT_SUBJECT_LABEL, subjectType);
  return subjectId ? `${label} #${subjectId}` : label;
}

export type AuditTimelineEntry =
  | { readonly kind: "audit"; readonly id: number; readonly at: number; readonly row: AdminAuditRow }
  | {
      readonly kind: "event";
      readonly id: number;
      readonly at: number;
      readonly event: AdminAuditTraceEvent;
    };

function traceTimeMs(iso: string | null | undefined): number {
  if (!iso) return 0;
  const ms = Date.parse(iso);
  return Number.isNaN(ms) ? 0 : ms;
}

/** 合并审计与事件并按时间排序；同刻审计在前，再按各自 id 升序。 */
export function buildAuditTimeline(
  trace: Pick<AdminAuditTrace, "audit" | "events">,
): AuditTimelineEntry[] {
  const entries: AuditTimelineEntry[] = [
    ...trace.audit.map(
      (row): AuditTimelineEntry => ({
        kind: "audit",
        id: row.id,
        at: traceTimeMs(row.created_at),
        row,
      }),
    ),
    ...trace.events.map(
      (event): AuditTimelineEntry => ({
        kind: "event",
        id: event.id,
        at: traceTimeMs(event.created_at ?? event.as_of),
        event,
      }),
    ),
  ];
  return entries.sort((a, b) => {
    if (a.at !== b.at) return a.at - b.at;
    if (a.kind !== b.kind) return a.kind === "audit" ? -1 : 1;
    return a.id - b.id;
  });
}

/** 抽屉头摘要：`N 审计 · M 事件 · 时长`。 */
export function auditTraceSummaryLine(summary: AdminAuditTrace["summary"]): string {
  const span =
    summary.duration_ms >= 1000
      ? `${(summary.duration_ms / 1000).toFixed(2)} s`
      : `${summary.duration_ms} ms`;
  return `${summary.audit_count} 审计 · ${summary.event_count} 事件 · ${span}`;
}

function displayAction(row: Pick<AdminAuditRow, "action" | "action_label">): string {
  return row.action_label?.trim() || row.action;
}

function displayEventType(event: Pick<AdminAuditTraceEvent, "type" | "type_label">): string {
  return event.type_label?.trim() || event.type;
}

function dotClassName(kind: AuditTimelineEntry["kind"]): string {
  return kind === "audit" ? "bg-muted-foreground" : "bg-primary";
}

function AuditTimelineItem({ row }: { readonly row: AdminAuditRow }) {
  const actionText = displayAction(row);
  const actorText = `${labelOf(AUDIT_ACTOR_LABEL, row.actor_type)} · ${row.actor_id}`;
  const hasSource = Boolean(row.client_ip || row.user_agent);
  return (
    <li className="relative space-y-1" data-slot="audit-trace-audit">
      <span
        aria-hidden="true"
        className={`absolute -left-[21px] top-1.5 size-2 rounded-full ring-4 ring-background ${dotClassName("audit")}`}
      />
      <div className="flex flex-wrap items-center gap-x-1.5 gap-y-1 text-xs">
        <span className="font-mono text-[11px] tabular-nums text-muted-foreground">
          {formatBeijingClockMs(row.created_at)}
        </span>
        <Activity className="size-3.5 shrink-0 text-muted-foreground" aria-hidden="true" />
        <span className="font-medium" title={row.action}>
          {actionText}
        </span>
        {actionText !== row.action ? (
          <span className="font-mono text-[11px] text-muted-foreground">{row.action}</span>
        ) : null}
        <span className="text-muted-foreground" title={row.actor_type}>
          {actorText}
        </span>
        <AuditResultBadge result={row.result} />
      </div>
      <p className="text-xs text-muted-foreground">
        {auditSubjectText(row.subject_type, row.subject_id)}
        {hasSource ? (
          <>
            {" · "}
            <span className="font-mono text-[11px]">{row.client_ip ?? "—"}</span>
            {" · "}
            <span
              className="inline-block max-w-[28rem] truncate align-bottom"
              title={row.user_agent ?? undefined}
            >
              {row.user_agent ?? "—"}
            </span>
          </>
        ) : null}
      </p>
    </li>
  );
}

function EventTimelineItem({ event }: { readonly event: AdminAuditTraceEvent }) {
  const typeText = displayEventType(event);
  const payloadKeys = event.payload ? Object.keys(event.payload) : [];
  const payloadTitle =
    payloadKeys.length > 0 ? JSON.stringify(event.payload, null, 2) : undefined;
  return (
    <li className="relative space-y-1" data-slot="audit-trace-event">
      <span
        aria-hidden="true"
        className={`absolute -left-[21px] top-1.5 size-2 rounded-full ring-4 ring-background ${dotClassName("event")}`}
      />
      <div className="flex flex-wrap items-center gap-x-1.5 gap-y-1 text-xs">
        <span className="font-mono text-[11px] tabular-nums text-muted-foreground">
          {formatBeijingClockMs(event.created_at ?? event.as_of)}
        </span>
        <Zap className="size-3.5 shrink-0 text-primary" aria-hidden="true" />
        <span className="font-medium" title={event.type}>
          {typeText}
        </span>
        {typeText !== event.type ? (
          <span className="font-mono text-[11px] text-muted-foreground">{event.type}</span>
        ) : null}
        <span className="text-muted-foreground">
          {eventSubjectText(event.subject_type, event.subject_id)}
        </span>
        <Badge variant="outline" className="text-[10px] font-normal">
          {labelOf(SEVERITY_LABEL, String(event.severity))}
        </Badge>
      </div>
      {payloadKeys.length > 0 ? (
        <p
          className="truncate font-mono text-[11px] text-muted-foreground"
          title={payloadTitle}
        >
          {JSON.stringify(event.payload)}
        </p>
      ) : null}
    </li>
  );
}

export interface AuditTraceSheetProps {
  readonly traceId: string;
  readonly onOpenChange: (open: boolean) => void;
}

export function AuditTraceSheet({ traceId, onOpenChange }: AuditTraceSheetProps) {
  const query = useQuery<AdminAuditTrace>({
    queryKey: qk.audit.trace(traceId),
    queryFn: () => getAdminAuditTrace(traceId),
  });
  const trace = query.data;
  const summary = trace?.summary;
  const timeline = React.useMemo(
    () => (trace ? buildAuditTimeline(trace) : []),
    [trace],
  );

  const description = summary ? (
    <span data-slot="audit-trace-summary">
      {auditTraceSummaryLine(summary)}
      {summary.truncated ? (
        <>
          {" "}
          <Badge variant="outline" className="text-[10px] font-normal">
            已截断
          </Badge>
        </>
      ) : null}
    </span>
  ) : undefined;

  return (
    <DetailSheet
      open
      onOpenChange={onOpenChange}
      title={traceId}
      description={description}
      width="lg"
    >
      <DetailSheet.Body>
        {query.isLoading ? (
          <TableSkeleton rows={6} />
        ) : query.error ? (
          <ErrorState
            message={adminErrorMessage(query.error)}
            requestId={asyncErrorRequestId(query.error)}
            onRetry={() => void query.refetch()}
          />
        ) : timeline.length === 0 ? (
          <EmptyState message="这条 trace 没有审计记录" />
        ) : (
          <DetailSheet.Section title="时间线">
            <ol
              className="relative ml-2 space-y-4 border-l border-border pl-4"
              data-slot="audit-trace-timeline"
            >
              {timeline.map((entry) =>
                entry.kind === "audit" ? (
                  <AuditTimelineItem key={`audit-${entry.id}`} row={entry.row} />
                ) : (
                  <EventTimelineItem key={`event-${entry.id}`} event={entry.event} />
                ),
              )}
            </ol>
          </DetailSheet.Section>
        )}
      </DetailSheet.Body>
    </DetailSheet>
  );
}
