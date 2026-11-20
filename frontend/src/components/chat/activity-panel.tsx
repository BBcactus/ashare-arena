/**
 * agent 活动流：一眼看到它被什么唤醒、记了什么、计划怎么变。
 *
 * 对话是「我说它答」，活动流是「它自己干了什么」——盘中脉冲（pulse）投的市场异动都在这里。
 */
import { BellRing, CalendarClock, ListTodo, StickyNote } from "lucide-react";

import { Skeleton } from "@/components/ui/skeleton";
import type { ActivityItem, ActivityKind } from "@/lib/agent-types";
import { cn } from "@/lib/utils";

const KIND_META: Record<
  ActivityKind,
  { label: string; icon: typeof BellRing; className: string }
> = {
  wake: { label: "唤醒", icon: BellRing, className: "text-primary" },
  note: { label: "笔记", icon: StickyNote, className: "text-up" },
  plan: { label: "计划", icon: ListTodo, className: "text-foreground" },
  agenda: { label: "议程", icon: CalendarClock, className: "text-muted-foreground" },
};

function formatTime(iso: string): string {
  const at = new Date(iso);
  if (Number.isNaN(at.getTime())) return iso;
  return at.toLocaleString("zh-CN", {
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
  });
}

/** 把 detail 里最有信息量的一行挑出来展示，不铺全量 JSON。 */
function summarize(item: ActivityItem): string {
  const detail = item.detail ?? {};
  if (item.kind === "wake") {
    const parts = [
      typeof detail.state === "string" ? detail.state : null,
      typeof detail.outcome === "string" ? detail.outcome : null,
      typeof detail.origin === "string" && detail.origin ? `来源 ${detail.origin}` : null,
      detail.access === "held" ? "held（只读）" : null,
    ].filter(Boolean);
    return parts.join(" · ");
  }
  if (item.kind === "note") {
    return typeof detail.claim === "string" ? detail.claim : "";
  }
  if (item.kind === "plan") {
    return typeof detail.thesis === "string" ? detail.thesis : "";
  }
  if (item.kind === "agenda") {
    return typeof detail.status === "string" ? `状态 ${detail.status}` : "";
  }
  return "";
}

export function ActivityPanelSkeleton() {
  return (
    <div className="space-y-3 p-4">
      {Array.from({ length: 5 }).map((_, index) => (
        <Skeleton key={index} className="h-12 w-full" />
      ))}
    </div>
  );
}

export function ActivityPanel({
  items,
  emptyHint = "还没有活动。发一条指令，或等盘中脉冲（涨停/炸板/止损）把它叫醒。",
}: {
  items: ActivityItem[];
  emptyHint?: string;
}) {
  if (items.length === 0) {
    return (
      <p className="p-6 text-center text-xs text-muted-foreground">{emptyHint}</p>
    );
  }

  return (
    <ol className="space-y-1 p-3">
      {items.map((item, index) => {
        const meta = KIND_META[item.kind];
        const Icon = meta.icon;
        const summary = summarize(item);
        return (
          <li
            key={`${item.kind}-${item.at}-${index}`}
            className="flex gap-3 rounded-md px-2 py-2 hover:bg-muted/60"
          >
            <Icon className={cn("mt-0.5 size-4 shrink-0", meta.className)} />
            <div className="min-w-0 flex-1">
              <div className="flex items-baseline gap-2">
                <span className="truncate text-sm">{item.title}</span>
                <span className="ml-auto shrink-0 text-[11px] tabular-nums text-muted-foreground">
                  {formatTime(item.at)}
                </span>
              </div>
              {summary ? (
                <p className="mt-0.5 line-clamp-2 text-xs text-muted-foreground">
                  {summary}
                </p>
              ) : null}
            </div>
          </li>
        );
      })}
    </ol>
  );
}
