import { adminErrorMessage } from "@/lib/admin-errors";
import { useMemo } from "react";
import { useQuery } from "@tanstack/react-query";
import { Activity, Zap } from "lucide-react";

import { Badge } from "@/components/ui/badge";
import { ScrollArea } from "@/components/ui/scroll-area";
import {
  Sheet,
  SheetContent,
  SheetDescription,
  SheetHeader,
  SheetTitle,
} from "@/components/ui/sheet";
import { Skeleton } from "@/components/ui/skeleton";
import {
  getAdminAuditTrace,
  type AdminAuditRow,
  type AdminAuditTraceEvent,
  type AdminAuditTraceSummary,
} from "@/lib/admin-api";
import {
  AUDIT_ACTOR_LABEL,
  AUDIT_RESULT_LABEL,
  AUDIT_SUBJECT_LABEL,
  EVENT_SUBJECT_LABEL,
  SEVERITY_LABEL,
  labelOf,
} from "@/lib/labels";
import { formatBeijingClockMs } from "@/lib/time";
import { cn } from "@/lib/utils";

type TimelineEntry =
  | { kind: "audit"; id: number; at: string | null; row: AdminAuditRow }
  | { kind: "event"; id: number; at: string | null; event: AdminAuditTraceEvent };

/**
 * 一条 trace 的时间线：审计与事件按时间交错，一条竖线串起来。
 *
 * 不做独立路由页——抽屉保留了检索条件与页码，关掉就回到刚才那一行。
 */
export function AdminAuditTraceSheet({
  traceId,
  onClose,
}: {
  traceId: string | null;
  onClose: () => void;
}) {
  const trace = useQuery({
    queryKey: ["admin", "audit", "trace", traceId],
    queryFn: () => getAdminAuditTrace(traceId as string),
    enabled: traceId !== null,
  });

  const entries = useMemo<TimelineEntry[]>(() => {
    if (!trace.data) return [];
    const merged: TimelineEntry[] = [
      ...trace.data.audit.map((row) => ({
        kind: "audit" as const,
        id: row.id,
        at: row.created_at,
        row,
      })),
      ...trace.data.events.map((event) => ({
        kind: "event" as const,
        id: event.id,
        at: event.created_at,
        event,
      })),
    ];
    // 同一毫秒内审计先于事件：审计是动作本身，事件是动作的副作用
    return merged.sort((left, right) => {
      const delta = timeOf(left.at) - timeOf(right.at);
      if (delta !== 0) return delta;
      if (left.kind !== right.kind) return left.kind === "audit" ? -1 : 1;
      return left.id - right.id;
    });
  }, [trace.data]);

  return (
    <Sheet
      open={traceId !== null}
      onOpenChange={(open) => {
        if (!open) onClose();
      }}
    >
      <SheetContent
        side="right"
        className="flex w-full flex-col gap-0 p-0 sm:max-w-xl"
      >
        <SheetHeader className="border-b px-5 py-4 text-left">
          <SheetTitle className="break-all font-mono text-sm font-normal">
            {traceId}
          </SheetTitle>
          <SheetDescription asChild>
            <div className="flex flex-wrap items-baseline gap-x-2 gap-y-1">
              {trace.data ? (
                <>
                  <span>{summaryLine(trace.data.summary)}</span>
                  {trace.data.summary.truncated ? (
                    <Badge variant="outline" className="text-[10px]">
                      已截断
                    </Badge>
                  ) : null}
                </>
              ) : (
                <span>{trace.isLoading ? "加载中" : "这条 trace 没有审计记录"}</span>
              )}
            </div>
          </SheetDescription>
        </SheetHeader>

        <ScrollArea className="flex-1">
          <div className="px-5 py-4">
            {trace.isLoading ? (
              <Skeleton className="h-40 w-full" />
            ) : trace.error ? (
              <p className="text-sm text-destructive">
                {adminErrorMessage(trace.error)}
              </p>
            ) : entries.length === 0 ? null : (
              <div className="border-l border-border pl-4">
                {entries.map((entry) => (
                  <TimelineRow
                    key={`${entry.kind}-${entry.id}`}
                    entry={entry}
                  />
                ))}
              </div>
            )}
          </div>
        </ScrollArea>
      </SheetContent>
    </Sheet>
  );
}

function TimelineRow({ entry }: { entry: TimelineEntry }) {
  const audit = entry.kind === "audit";
  return (
    <div className="relative pb-4 last:pb-0">
      <span
        className={cn(
          "absolute -left-[21px] top-1.5 size-2 rounded-full ring-4 ring-background",
          audit ? "bg-muted-foreground" : "bg-primary"
        )}
      />
      <div className="flex flex-wrap items-baseline gap-x-2 gap-y-1">
        <span className="font-mono text-[11px] tabular-nums text-muted-foreground">
          {formatBeijingClockMs(entry.at)}
        </span>
        {entry.kind === "audit" ? (
          <>
            <Activity className="size-3 self-center text-muted-foreground" />
            <span className="text-sm font-medium" title={entry.row.action}>
              {entry.row.action_label ?? entry.row.action}
            </span>
            <span className="text-xs text-muted-foreground" title={entry.row.actor_type}>
              {labelOf(AUDIT_ACTOR_LABEL, entry.row.actor_type)} · {entry.row.actor_id}
            </span>
            <ResultBadge result={entry.row.result} />
          </>
        ) : (
          <>
            <Zap className="size-3 self-center text-primary" />
            <span className="text-sm font-medium" title={entry.event.type}>
              {entry.event.type_label ?? entry.event.type}
            </span>
            <span
              className="text-xs text-muted-foreground"
              title={`${entry.event.subject_type} #${entry.event.subject_id}`}
            >
              {eventSubjectOf(entry.event.subject_type, entry.event.subject_id)}
            </span>
            <Badge variant="outline" className="text-[10px]">
              {labelOf(SEVERITY_LABEL, String(entry.event.severity))}
            </Badge>
          </>
        )}
      </div>
      {entry.kind === "audit" ? (
        <div className="mt-0.5 flex flex-wrap items-baseline gap-x-2 text-[11px] text-muted-foreground">
          <span title={`${entry.row.subject_type} #${entry.row.subject_id}`}>
            {auditSubjectOf(entry.row.subject_type, entry.row.subject_id)}
          </span>
          {entry.row.client_ip || entry.row.user_agent ? (
            <span
              className="max-w-full truncate"
              title={entry.row.user_agent ?? undefined}
            >
              {entry.row.client_ip ?? "—"} · {entry.row.user_agent ?? "—"}
            </span>
          ) : null}
        </div>
      ) : Object.keys(entry.event.payload).length > 0 ? (
        <p
          className="mt-0.5 truncate font-mono text-[11px] text-muted-foreground"
          title={JSON.stringify(entry.event.payload, null, 2)}
        >
          {JSON.stringify(entry.event.payload)}
        </p>
      ) : null}
    </div>
  );
}

function ResultBadge({ result }: { result: string }) {
  return (
    <Badge
      variant={result === "success" ? "secondary" : "outline"}
      className={cn(
        "text-[10px] font-normal",
        result !== "success" && "text-destructive"
      )}
    >
      {labelOf(AUDIT_RESULT_LABEL, result)}
    </Badge>
  );
}

/**
 * 审计与事件的对象类型是**两套值域**（`audit_log.subject_type` vs `event.subject_type`），
 * 各查各的表，别合成一个函数——事件侧的「个股/板块/大盘」在审计抄本里不存在。
 */
function auditSubjectOf(type: string | null, id: string | null): string {
  if (!type) return "—";
  const label = labelOf(AUDIT_SUBJECT_LABEL, type);
  return id ? `${label} #${id}` : label;
}

function eventSubjectOf(type: string | null, id: string | null): string {
  if (!type) return "—";
  const label = labelOf(EVENT_SUBJECT_LABEL, type);
  return id ? `${label} #${id}` : label;
}

function timeOf(iso: string | null): number {
  if (!iso) return 0;
  const value = new Date(iso).getTime();
  return Number.isNaN(value) ? 0 : value;
}

function summaryLine(summary: AdminAuditTraceSummary): string {
  const span =
    summary.duration_ms >= 1000
      ? `${(summary.duration_ms / 1000).toFixed(2)} s`
      : `${summary.duration_ms} ms`;
  return `${summary.audit_count} 审计 · ${summary.event_count} 事件 · ${span}`;
}
