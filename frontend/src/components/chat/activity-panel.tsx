/**
 * agent 活动流：一眼看到它被什么唤醒、记了什么、计划怎么变。
 *
 * 对话是「我说它答」，活动流是「它自己干了什么」——盘中脉冲（pulse）投的市场异动都在这里。
 * 交互分两层（`docs/agent-lifecycle.md` §7.3）：
 * 1. 列表：按分类筛选（交易 / 行情 / 风控 / 计划 / 记忆 / 系统）；
 * 2. 详情：点开一条看 payload、关联对象（股票 / 订单 / 笔记…）、同 trace 的上下游链路。
 */
import { useState } from "react";
import {
  Activity,
  ArrowRight,
  BellRing,
  CalendarClock,
  CircleDot,
  ListTodo,
  Radio,
  StickyNote,
} from "lucide-react";

import { CopyButton } from "@/components/ui/copy-button";
import { Sheet, SheetContent, SheetHeader, SheetTitle } from "@/components/ui/sheet";
import { Skeleton } from "@/components/ui/skeleton";
import { useEventTrace } from "@/lib/agent-queries";
import type {
  ActivityCategory,
  ActivityItem,
  ActivityKind,
} from "@/lib/agent-types";
import { cn } from "@/lib/utils";

const KIND_META: Record<
  ActivityKind,
  { label: string; icon: typeof BellRing; className: string }
> = {
  wake: { label: "唤醒", icon: BellRing, className: "text-primary" },
  event: { label: "事件", icon: Radio, className: "text-amber-600" },
  note: { label: "笔记", icon: StickyNote, className: "text-up" },
  plan: { label: "计划", icon: ListTodo, className: "text-foreground" },
  agenda: { label: "议程", icon: CalendarClock, className: "text-muted-foreground" },
};

/** 分类筛选栏（`all` 是前端虚拟分类，不出现在后端的 categories 里）。 */
const CATEGORY_FILTERS: { value: ActivityCategory | "all"; label: string }[] = [
  { value: "all", label: "全部" },
  { value: "trade", label: "交易" },
  { value: "market", label: "行情" },
  { value: "risk", label: "风控" },
  { value: "plan", label: "计划" },
  { value: "memory", label: "记忆" },
  { value: "system", label: "系统" },
];

const SEVERITY_LABEL: Record<number, { text: string; className: string }> = {
  0: { text: "P0", className: "bg-destructive/10 text-destructive" },
  1: { text: "P1", className: "bg-amber-500/10 text-amber-600" },
  2: { text: "P2", className: "bg-muted text-muted-foreground" },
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

function formatFullTime(iso: string): string {
  const at = new Date(iso);
  if (Number.isNaN(at.getTime())) return iso;
  return at.toLocaleString("zh-CN", {
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  });
}

/** 把 detail 里最有信息量的一行挑出来展示，不铺全量 JSON。 */
function summarize(item: ActivityItem): string {
  const detail = item.detail ?? {};
  if (item.kind === "wake") {
    const parts = [
      typeof detail.status === "string" ? `队列 ${detail.status}` : null,
      typeof detail.state === "string" ? detail.state : null,
      typeof detail.outcome === "string" && detail.outcome ? detail.outcome : null,
      typeof detail.origin === "string" && detail.origin ? `来源 ${detail.origin}` : null,
      detail.access === "held" ? "held（只读）" : null,
    ].filter(Boolean);
    return parts.join(" · ");
  }
  if (item.kind === "event") {
    const payload = (detail.payload ?? {}) as Record<string, unknown>;
    const hint =
      (typeof payload.message === "string" && payload.message) ||
      (typeof payload.reason === "string" && payload.reason) ||
      (typeof payload.name === "string" && payload.name) ||
      "";
    return [item.subject ? `${item.subject.type} ${item.subject.id}` : "", hint]
      .filter(Boolean)
      .join(" · ");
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

function DetailField({ label, value }: { label: string; value: string }) {
  return (
    <div className="flex gap-3 text-xs">
      <span className="w-16 shrink-0 text-muted-foreground">{label}</span>
      <span className="min-w-0 break-all font-mono">{value}</span>
    </div>
  );
}

function ActivityDetail({
  item,
  agentId,
}: {
  item: ActivityItem;
  /** 这条活动属于哪个 agent（`/events/*` 是 agent 通道，必填） */
  agentId: number | null;
}) {
  // 有源事件才拉链路（笔记/计划/议程没有 trace）
  const trace = useEventTrace(item.event_id ?? null, agentId);
  const chain = trace.data?.chain ?? [];
  const payload = (item.detail?.payload ?? {}) as Record<string, unknown>;

  return (
    <div className="flex min-h-0 flex-1 flex-col gap-5 overflow-y-auto">
      <div className="flex flex-col gap-1.5">
        <div className="flex items-center gap-2">
          <span className="text-sm font-medium">{item.title}</span>
          {item.severity !== null && item.severity !== undefined ? (
            <span
              className={cn(
                "rounded px-1.5 py-0.5 text-[10px] font-medium",
                SEVERITY_LABEL[item.severity]?.className
              )}
            >
              {SEVERITY_LABEL[item.severity]?.text ?? item.severity}
            </span>
          ) : null}
        </div>
        <span className="text-xs tabular-nums text-muted-foreground">
          {formatFullTime(item.at)}
        </span>
      </div>

      <div className="flex flex-col gap-2">
        <h4 className="text-xs font-medium text-muted-foreground">基本信息</h4>
        {item.event_type ? <DetailField label="类型" value={item.event_type} /> : null}
        {item.subject ? (
          <DetailField
            label="主体"
            value={`${item.subject.type} · ${item.subject.id}`}
          />
        ) : null}
        {typeof item.detail?.origin === "string" && item.detail.origin ? (
          <DetailField label="来源" value={item.detail.origin} />
        ) : null}
        {item.trace_id ? (
          <div className="flex items-center gap-2 text-xs">
            <span className="w-16 shrink-0 text-muted-foreground">trace</span>
            <span className="min-w-0 break-all font-mono">{item.trace_id}</span>
            <CopyButton
              value={item.trace_id}
              label=""
              size="icon"
              variant="ghost"
              className="size-6 shrink-0"
            />
          </div>
        ) : null}
      </div>

      {(item.related ?? []).length > 0 ? (
        <div className="flex flex-col gap-2">
          <h4 className="text-xs font-medium text-muted-foreground">关联对象</h4>
          <div className="flex flex-wrap gap-1.5">
            {(item.related ?? []).map((related) => (
              <span
                key={`${related.type}-${related.value}`}
                className="rounded-full border px-2 py-0.5 text-[11px]"
              >
                <span className="text-muted-foreground">{related.label} </span>
                <span className="font-mono">{related.value}</span>
              </span>
            ))}
          </div>
        </div>
      ) : null}

      {Object.keys(payload).length > 0 ? (
        <div className="flex flex-col gap-2">
          <h4 className="text-xs font-medium text-muted-foreground">payload</h4>
          <pre className="max-h-72 overflow-auto rounded-md bg-muted/50 p-3 text-[11px] leading-relaxed">
            {JSON.stringify(payload, null, 2)}
          </pre>
        </div>
      ) : null}

      {item.event_id ? (
        <div className="flex flex-col gap-2">
          <h4 className="text-xs font-medium text-muted-foreground">
            同链路事件（{chain.length}）
          </h4>
          {trace.isLoading ? (
            <Skeleton className="h-16 w-full" />
          ) : chain.length === 0 ? (
            <p className="text-xs text-muted-foreground">无关联</p>
          ) : (
            <ol className="flex flex-col gap-1.5">
              {chain.map((event) => (
                <li
                  key={event.id}
                  className={cn(
                    "flex items-center gap-2 rounded-md border px-2 py-1.5 text-[11px]",
                    event.id === item.event_id && "border-primary/40 bg-primary/5"
                  )}
                >
                  <CircleDot
                    className={cn(
                      "size-3 shrink-0",
                      event.severity === 0
                        ? "text-destructive"
                        : event.severity === 1
                          ? "text-amber-600"
                          : "text-muted-foreground"
                    )}
                  />
                  <span className="font-mono">#{event.id}</span>
                  <span className="truncate">{event.type}</span>
                  <span className="ml-auto shrink-0 text-muted-foreground">
                    {formatTime(event.as_of)}
                  </span>
                </li>
              ))}
            </ol>
          )}
        </div>
      ) : null}
    </div>
  );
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
  agentId,
  emptyHint = "还没有活动",
}: {
  items: ActivityItem[];
  /** 活动流属于哪个 agent；`null` = 当前没有打开的单聊，事件详情不查（列表由调用方给空态） */
  agentId: number | null;
  emptyHint?: string;
}) {
  const [category, setCategory] = useState<ActivityCategory | "all">("all");
  const [selected, setSelected] = useState<ActivityItem | null>(null);

  const visible =
    category === "all"
      ? items
      : items.filter((item) => item.category === category);
  const counts = items.reduce<Record<string, number>>((acc, item) => {
    acc[item.category] = (acc[item.category] ?? 0) + 1;
    return acc;
  }, {});

  return (
    <div className="flex flex-col">
      <div className="flex flex-wrap gap-1 border-b px-3 py-2">
        {CATEGORY_FILTERS.map((filter) => {
          const active = category === filter.value;
          const count =
            filter.value === "all" ? items.length : (counts[filter.value] ?? 0);
          return (
            <button
              key={filter.value}
              type="button"
              onClick={() => setCategory(filter.value)}
              className={cn(
                "rounded-full border px-2.5 py-0.5 text-[11px] transition-colors",
                active
                  ? "border-primary bg-primary text-primary-foreground"
                  : "text-muted-foreground hover:bg-muted/60"
              )}
            >
              {filter.label}
              {count > 0 ? (
                <span className={cn("ml-1 tabular-nums", active ? "" : "opacity-60")}>
                  {count}
                </span>
              ) : null}
            </button>
          );
        })}
      </div>

      {visible.length === 0 ? (
        <div className="flex flex-col items-center gap-2 p-6 text-center text-xs text-muted-foreground">
          <Activity className="size-6 opacity-40" />
          <p>{emptyHint}</p>
        </div>
      ) : (
        <ol className="space-y-1 p-3">
          {visible.map((item, index) => {
            const meta = KIND_META[item.kind] ?? KIND_META.event;
            const Icon = meta.icon;
            const summary = summarize(item);
            return (
              <li key={`${item.kind}-${item.at}-${index}`}>
                <button
                  type="button"
                  onClick={() => setSelected(item)}
                  className="flex w-full gap-3 rounded-md px-2 py-2 text-left hover:bg-muted/60"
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
                  <ArrowRight className="mt-1 size-3 shrink-0 text-muted-foreground/50" />
                </button>
              </li>
            );
          })}
        </ol>
      )}

      <Sheet
        open={selected !== null}
        onOpenChange={(open) => {
          if (!open) setSelected(null);
        }}
      >
        <SheetContent side="right" className="flex w-full flex-col gap-4 sm:max-w-md">
          <SheetHeader>
            <SheetTitle>活动详情</SheetTitle>
          </SheetHeader>
          {selected ? <ActivityDetail item={selected} agentId={agentId} /> : null}
        </SheetContent>
      </Sheet>
    </div>
  );
}
