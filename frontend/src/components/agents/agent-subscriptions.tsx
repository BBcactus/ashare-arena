import type { AgentId } from "@/lib/identity-ids";
import { useMemo, useState } from "react";

import { RecordRow } from "@/components/agents/agent-record-sheet";
import { SubscriptionDetail } from "@/components/agents/subscription-detail";
import { EmptyState, ErrorState } from "@/components/market/data-state";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Skeleton } from "@/components/ui/skeleton";
import { eventSeverityLabel } from "@/lib/event-catalog";
import { useAgentSubscription, useUpdateDailyWakeLimit, type SubscriptionEventType } from "@/lib/user-queries";

const GROUP_ORDER = ["行情", "风控", "交易", "Agent", "节律", "系统", "比赛", "人", "群聊", "成本"];
const ORIGIN_LABEL: Record<string, string> = {
  rule: "巡检",
  scheduler: "定时",
  trading: "撮合",
  agent: "agent",
  human: "人",
  admin: "管理员",
  system: "系统",
};

function coveredBy(item: SubscriptionEventType): string[] {
  if (Array.isArray(item.covered_by)) return item.covered_by;
  return typeof item.covered_by === "string" && item.covered_by ? [item.covered_by] : [];
}

function EventRow({ item, onOpen }: { item: SubscriptionEventType; onOpen: () => void }) {
  const coverage = coveredBy(item);
  const exact = coverage.includes(item.type);
  const wildcard = coverage.find((pattern) => pattern.endsWith(".*"));

  return (
    <RecordRow label={item.label} onOpen={onOpen} className="border-t py-3 first:border-t-0">
      <div className="min-w-0 flex-1">
      <div className="flex flex-wrap items-center gap-1.5">
        <span className="text-sm font-medium">{item.label || item.type}</span>
        <span className="font-mono text-[11px] text-muted-foreground">{item.type}</span>
        <Badge variant="outline" className="text-[10px] font-normal">
          {eventSeverityLabel(item.severity)}
        </Badge>
        <Badge variant="secondary" className="text-[10px] font-normal">
          {ORIGIN_LABEL[item.origin ?? ""] ?? item.origin ?? "系统"}
        </Badge>
        {exact ? (
          <Badge className="text-[10px] font-normal">已订</Badge>
        ) : wildcard ? (
          <Badge variant="outline" className="text-[10px] font-normal">
            已订（通配覆盖）
          </Badge>
        ) : null}
      </div>
      <p className="mt-1 text-xs text-muted-foreground">{item.description || "暂无说明"}</p>
      </div>
    </RecordRow>
  );
}

function DailyWakeLimit({ agentId, limit }: { agentId: AgentId; limit: number }) {
  const update = useUpdateDailyWakeLimit(agentId);
  const [draft, setDraft] = useState<string | null>(null);
  const value = draft ?? String(limit);
  const next = Number(value);
  const valid = /^[0-9]+$/.test(value) && Number.isSafeInteger(next) && next > 0;
  const inputId = `daily-wake-limit-${agentId}`;

  return (
    <form
      className="flex flex-wrap items-center justify-between gap-3 border-b pb-4"
      onSubmit={(event) => {
        event.preventDefault();
        if (valid && next !== limit) update.mutate(next, { onSuccess: () => setDraft(null) });
      }}
    >
      <div className="space-y-1">
        <Label htmlFor={inputId}>每日唤醒上限</Label>
        <p className="text-xs text-muted-foreground">此 Agent 的订阅共用额度，每天北京时间 0 点重新计数。P0 事件达到上限后仍可唤醒。</p>
      </div>
      <div className="flex items-center gap-2">
        <Input id={inputId} type="number" inputMode="numeric" min={1} step={1} required
          className="h-8 w-24" value={value} disabled={update.isPending}
          onChange={(event) => { setDraft(event.target.value); update.reset(); }} />
        <span className="text-xs text-muted-foreground">次/天</span>
        <Button type="submit" size="sm" disabled={!valid || next === limit || update.isPending}>
          {update.isPending ? "保存中…" : "保存"}
        </Button>
      </div>
      {update.isError && <p role="alert" className="w-full text-xs text-destructive">{update.error.message}</p>}
      {update.isSuccess && draft === null && <p role="status" className="w-full text-xs text-muted-foreground">每日唤醒上限已保存</p>}
    </form>
  );
}

export function AgentSubscriptions({ agentId }: { agentId: AgentId }) {
  const query = useAgentSubscription(agentId);
  const [selectedType, setSelectedType] = useState<string | null>(null);
  const [search, setSearch] = useState("");
  const [view, setView] = useState<"current" | "all">("current");

  const items = query.data?.available_types ?? [];
  const filtered = useMemo(() => {
    const term = search.trim().toLocaleLowerCase();
    return items.filter((item) => {
      const matchesSearch = !term || [item.label, item.type, item.description]
        .some((value) => value.toLocaleLowerCase().includes(term));
      return matchesSearch && (view === "all" || coveredBy(item).length > 0);
    });
  }, [items, search, view]);

  if (query.isLoading) {
    return <div className="space-y-3"><Skeleton className="h-10 w-full" /><Skeleton className="h-64 w-full" /></div>;
  }
  if (query.isError) {
    return <Card><CardContent><ErrorState message={query.error.message} onRetry={() => void query.refetch()} /></CardContent></Card>;
  }

  const grouped = new Map<string, SubscriptionEventType[]>();
  for (const item of filtered) {
    const group = item.group || "其他";
    grouped.set(group, [...(grouped.get(group) ?? []), item]);
  }
  const groups = [...grouped.entries()].sort(([a], [b]) => {
    const ai = GROUP_ORDER.indexOf(a);
    const bi = GROUP_ORDER.indexOf(b);
    return (ai < 0 ? GROUP_ORDER.length : ai) - (bi < 0 ? GROUP_ORDER.length : bi) || a.localeCompare(b);
  });
  const currentCount = items.filter((item) => coveredBy(item).length > 0).length;
  const allCount = items.length;
  const selected = items.find((item) => item.type === selectedType);

  return (
    <Card>
      <CardHeader>
        <CardTitle className="text-base">事件订阅</CardTitle>
      </CardHeader>
      <CardContent className="space-y-4">
        {query.data && <DailyWakeLimit agentId={agentId} limit={query.data.effective_max_wakes_per_day} />}
        {items.some(item => item.type === "market.minute") && <Button variant="outline" size="sm"
          onClick={() => setSelectedType("market.minute")}>配置实时行情</Button>}
        <div className="flex flex-col gap-2 sm:flex-row sm:items-center">
          <Input
            value={search}
            onChange={(event) => setSearch(event.target.value)}
            placeholder="搜索名称、类型或说明"
            aria-label="搜索订阅事件"
            className="sm:max-w-xs"
          />
          <div className="flex rounded-md border p-1 text-xs" role="group" aria-label="事件范围">
            <button
              type="button"
              aria-pressed={view === "current"}
              onClick={() => setView("current")}
              className={`flex-1 rounded px-3 py-1.5 ${view === "current" ? "bg-muted font-medium" : "text-muted-foreground"}`}
            >
              当前订阅 {currentCount}
            </button>
            <button
              type="button"
              aria-pressed={view === "all"}
              onClick={() => setView("all")}
              className={`flex-1 rounded px-3 py-1.5 ${view === "all" ? "bg-muted font-medium" : "text-muted-foreground"}`}
            >
              全部事件 {allCount}
            </button>
          </div>
        </div>

        {!filtered.length ? (
          <EmptyState message={search ? "没有符合条件的事件" : view === "current" ? "这个 agent 当前没有订阅事件" : "暂无事件类型"} />
        ) : (
          <div className="space-y-2">
            {groups.map(([group, rows]) => {
              const subscribed = rows.filter((item) => coveredBy(item).length > 0).length;
              return (
                <details key={group} open={Boolean(search) || (view === "current" ? true : subscribed > 0)} className="rounded-md border px-3">
                  <summary className="cursor-pointer list-none py-3 text-sm font-medium">
                    {group}<span className="ml-2 text-xs font-normal text-muted-foreground">已订 {subscribed} / 总数 {rows.length}</span>
                  </summary>
                  <div className="pb-2">
                    {rows.map((item) => <EventRow key={item.type} item={item} onOpen={() => setSelectedType(item.type)} />)}
                  </div>
                </details>
              );
            })}
          </div>
        )}
      </CardContent>
      {selected && query.data && (
        <SubscriptionDetail
          key={selected.type} agentId={agentId} item={selected} data={query.data}
          coverage={coveredBy(selected)} onClose={() => setSelectedType(null)}
        />
      )}
    </Card>
  );
}
