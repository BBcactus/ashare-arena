import * as React from "react";
import { Link } from "react-router";
import { formatBeijingTime } from "@/lib/time";
import { cn } from "@/lib/utils";
import { EmptyState } from "./states";

/**
 * 审计时间线（设计文档 §4.2）：管理写操作按时间倒序/顺序列出，
 * 每条给「谁 (actor)、做了什么 (action)、何时 (at)、摘要 (summary)」，有详情页挂 href。
 * 时间按北京时间显示到秒（审计场景分钟不够）。
 */

export interface AuditTrailEntry {
  readonly at: string;
  readonly actor: React.ReactNode;
  readonly action: React.ReactNode;
  readonly summary?: React.ReactNode;
  readonly href?: string;
}

export interface AuditTrailProps {
  readonly entries: readonly AuditTrailEntry[];
  readonly emptyMessage?: string;
  readonly className?: string;
}

function hasSummary(summary: React.ReactNode): boolean {
  return summary !== null && summary !== undefined && summary !== "";
}

export function AuditTrail({
  entries,
  emptyMessage,
  className,
}: AuditTrailProps) {
  if (entries.length === 0) {
    return <EmptyState className={className} message={emptyMessage ?? "暂无变更记录"} inline />;
  }
  return (
    <ol
      data-slot="audit-trail"
      className={cn("relative space-y-4 border-l border-border pl-5", className)}
    >
      {entries.map((entry, index) => (
        <li key={`${entry.at}-${index}`} data-slot="audit-trail-entry" className="relative space-y-1">
          <span
            aria-hidden="true"
            className="absolute left-[-25px] top-1.5 size-2 rounded-full border border-background bg-muted-foreground"
          />
          <div className="flex flex-wrap items-center gap-x-2 gap-y-1 text-sm">
            <span data-slot="audit-trail-action" className="font-medium text-foreground">
              {entry.action}
            </span>
            <span data-slot="audit-trail-actor" className="text-xs text-muted-foreground">
              {entry.actor}
            </span>
            <time
              data-slot="audit-trail-at"
              dateTime={entry.at}
              className="text-xs tabular-nums text-muted-foreground"
            >
              {formatBeijingTime(entry.at, { date: true, seconds: true })}
            </time>
            {entry.href ? (
              <Link
                to={entry.href}
                className="text-xs text-primary underline-offset-4 hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
              >
                查看详情
              </Link>
            ) : null}
          </div>
          {hasSummary(entry.summary) ? (
            <p data-slot="audit-trail-summary" className="text-sm text-muted-foreground">
              {entry.summary}
            </p>
          ) : null}
        </li>
      ))}
    </ol>
  );
}
