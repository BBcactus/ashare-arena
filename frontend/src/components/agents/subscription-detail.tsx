import type { AgentId } from "@/lib/identity-ids";
import { useState } from "react";
import { ChevronRight, RefreshCw } from "lucide-react";

import { JsonBlock } from "@/components/agents/agent-record-sheet";
import { EmptyState, ErrorState } from "@/components/market/data-state";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Sheet, SheetContent, SheetDescription, SheetHeader, SheetTitle } from "@/components/ui/sheet";
import { Skeleton } from "@/components/ui/skeleton";
import { Switch } from "@/components/ui/switch";
import { labelOf, WAKE_STATUS_LABEL } from "@/lib/labels";
import { gateReasonLabel } from "@/lib/wake-labels";
import { formatBeijingTime } from "@/lib/time";
import {
  useSubscriptionDeliveries, useUpdateSubscriptionType,
  type AgentSubscription, type DeliveryFilter, type SubscriptionDelivery, type SubscriptionEventType,
} from "@/lib/user-queries";

const FEED_MODULES = [
  ["indexes", "大盘指数"], ["pools", "涨停／跌停／炸板池"], ["breadth", "上涨／下跌／平盘家数"],
  ["overseas", "外盘指数（日线）"], ["news", "资讯快讯"],
] as const;
const OUTCOME: Record<string, string> = { acted: "有动作", noop: "无动作", blocked: "受阻", partial: "部分完成", expired: "行情已过期" };

function intervalLabel(seconds: number) {
  if (seconds === 0) return "无冷却";
  return seconds % 60 === 0 ? `${seconds / 60} 分钟` : `${seconds} 秒`;
}

function timestamp(value: string) {
  return formatBeijingTime(value, { date: true, seconds: true });
}

function DeliveryRow({ item }: { item: SubscriptionDelivery }) {
  const status = item.wake_status
    ? labelOf(WAKE_STATUS_LABEL, item.wake_status)
    : item.skip_reason
      ? gateReasonLabel(item.skip_reason)
      : "未单独唤醒";
  return (
    <details className="group border-b last:border-0">
      <summary className="flex cursor-pointer list-none items-start gap-2 rounded-sm py-3">
        <ChevronRight className="mt-1 size-3.5 shrink-0 text-muted-foreground group-open:rotate-90" />
        <span className="min-w-0 flex-1">
          <span className="block text-sm leading-snug">{item.title}</span>
          <time dateTime={item.as_of} className="mt-1 block text-xs tabular-nums text-muted-foreground">{timestamp(item.as_of)}</time>
        </span>
        <Badge variant={item.wake_id ? "secondary" : "outline"} className="shrink-0 text-[10px]">{status}</Badge>
      </summary>
      <div className="space-y-2 pb-3 pl-5 text-xs text-muted-foreground">
        {item.summary && <p className="whitespace-pre-wrap break-words text-sm text-foreground">{item.summary}</p>}
        <p>事件 #{item.event_id} · 入库 {timestamp(item.created_at)}</p>
        {item.wake_id && item.queued_at && <p>唤醒 #{item.wake_id} · 入队 {timestamp(item.queued_at)}</p>}
        {item.news_batch_size > 0 && <p>同批事件 {item.news_batch_size} 条{item.wake_status === "queued" && item.run_after && ` · 最早投递 ${timestamp(item.run_after)}`}</p>}
        {item.event_receipt && <p>本条结果 · {labelOf(OUTCOME, item.event_receipt.outcome)} {item.event_receipt.summary}</p>}
        {item.claimed_at && <p>认领 {timestamp(item.claimed_at)}</p>}
        {item.skip_reason && item.skip_reason === "quiet_hours" ? (
          <p>
            静默期未读 · {item.backlog_delivered_at
              ? `已在 ${timestamp(item.backlog_delivered_at)} 随唤醒补看`
              : "待静默结束后的下一次普通唤醒补看"}
          </p>
        ) : (
          item.skip_reason && <p>发布时未单独唤醒 · {gateReasonLabel(item.skip_reason)}</p>
        )}
        <JsonBlock value={item.payload} />
      </div>
    </details>
  );
}

function DeliveryHistory({ agentId, type }: { agentId: AgentId; type: string }) {
  const [filter, setFilter] = useState<DeliveryFilter>("all");
  const query = useSubscriptionDeliveries(agentId, type, filter);
  const items = query.data?.pages.flatMap((page) => page.items) ?? [];
  return (
    <section className="space-y-3 border-t pt-4">
      <div className="flex items-center justify-between">
        <h3 className="text-sm font-semibold">投递记录</h3>
        <Button variant="ghost" size="sm" disabled={query.isFetching} onClick={() => void query.refetch()}>
          <RefreshCw />刷新
        </Button>
      </div>
      <div role="group" aria-label="投递状态" className="flex flex-wrap gap-1">
        {([["all", "全部"], ["queued", "已入队"], ["skipped", "未单独唤醒"]] as const).map(([key, label]) => (
          <Button key={key} size="sm" variant={filter === key ? "secondary" : "ghost"}
            aria-pressed={filter === key} onClick={() => setFilter(key)}>{label}</Button>
        ))}
      </div>
      <p className="text-xs text-muted-foreground">旧版可回查入队记录，跳过原因自本次更新起留存。</p>
      {query.isLoading && <Skeleton className="h-24 w-full" />}
      {query.isError && <ErrorState message={query.error.message} onRetry={() => void (query.isFetchNextPageError ? query.fetchNextPage() : query.refetch())} />}
      {query.isSuccess && !items.length && <EmptyState inline message="此类型暂无符合条件的记录" action={<></>} />}
      <div>{items.map((item) => <DeliveryRow key={item.event_id} item={item} />)}</div>
      {query.hasNextPage && <Button className="w-full" variant="outline" size="sm"
        disabled={query.isFetching} onClick={() => void query.fetchNextPage()}>加载更早记录</Button>}
    </section>
  );
}

export function SubscriptionDetail({ agentId, item, data, coverage, onClose }: {
  agentId: AgentId; item: SubscriptionEventType; data: AgentSubscription; coverage: string[]; onClose: () => void;
}) {
  const update = useUpdateSubscriptionType(agentId, item.type);
  const saved = data.budget.cooldown_seconds_by_type?.[item.type] ?? null;
  const [unit] = useState(saved !== null && saved % 60 !== 0 ? 1 : 60);
  const savedInput = saved === null ? "" : String(saved / unit);
  const [input, setInput] = useState(savedInput);
  const [subscribed, setSubscribed] = useState(coverage.length > 0);
  const isFeed = item.type === "market.minute";
  const savedFeed = data.budget.market_feed ?? { minutes: 1, modules: ["indexes", "pools", "breadth"] };
  const [minutes, setMinutes] = useState(String(savedFeed.minutes));
  const [modules, setModules] = useState(savedFeed.modules);
  const feedValid = Number.isInteger(Number(minutes)) && Number(minutes) >= 1 && Number(minutes) <= 120 && modules.length > 0;
  const seconds = input === "" ? null : Number(input) * unit;
  const valid = isFeed ? feedValid : seconds === null || (Number.isInteger(seconds) && seconds >= 0 && seconds <= 2147483647);
  const dirty = seconds !== saved || subscribed !== (coverage.length > 0) || (isFeed && (
    Number(minutes) !== savedFeed.minutes || [...modules].sort().join() !== [...savedFeed.modules].sort().join()
  ));
  const wildcard = coverage.find((pattern) => pattern.endsWith("*"));
  const defaultSeconds = data.default_cooldown_seconds?.[item.type] ?? 0;
  const quiet = data.budget.quiet_hours;
  const rules = [];
  if (item.severity !== 0) rules.push(`每日唤醒上限 ${data.effective_max_wakes_per_day} 次`);
  if (item.severity !== 0 && quiet && quiet[0] !== quiet[1]) {
    rules.push(`静默时段 ${quiet.map((hour) => String(hour).padStart(2, "0") + ":00").join("–")}`);
  }
  return (
    <Sheet open onOpenChange={(open) => { if (!open) onClose(); }}>
      <SheetContent className="flex w-full flex-col gap-0 p-0 sm:max-w-xl">
        <SheetHeader className="shrink-0 border-b px-5 py-4 pr-12 text-left">
          <SheetTitle>{item.label}</SheetTitle>
          <SheetDescription>{item.description}</SheetDescription>
        </SheetHeader>
        <div className="min-h-0 flex-1 space-y-5 overflow-y-auto px-5 py-4">
          <div className="flex flex-wrap items-center gap-2">
            <Badge variant="secondary">{item.group} · P{item.severity}</Badge>
            <code className="text-xs text-muted-foreground">{item.type}</code>
          </div>
          <form className="space-y-3" onSubmit={(e) => {
            e.preventDefault();
            if (valid && dirty) update.mutate(isFeed
              ? { subscribed, cooldown_seconds: null, market_feed: { minutes: Number(minutes), modules } }
              : { subscribed, cooldown_seconds: seconds });
          }}>
            <div className="flex items-center justify-between gap-3">
              <Label htmlFor="event-subscribed">{item.required ? "平台必订" : "订阅此事件"}</Label>
              <Switch id="event-subscribed" checked={subscribed} disabled={update.isPending || (item.required && subscribed)}
                onCheckedChange={setSubscribed} />
            </div>
            {wildcard && <p className="text-xs text-muted-foreground">{subscribed ? `当前由 ${wildcard} 覆盖` : `保存后将 ${wildcard} 展开，保留此分类中其余现有事件。`}</p>}
            {isFeed ? <fieldset className="space-y-3" disabled={update.isPending}>
              <div className="space-y-1.5">
                <Label htmlFor="market-minutes">投递间隔（分钟）</Label>
                <Input id="market-minutes" type="number" min={1} max={120} value={minutes}
                  onChange={(e) => setMinutes(e.target.value)} />
                <p className="text-xs text-muted-foreground">交易日 09:15–09:25、09:30–11:30、13:00–15:00，按时段对齐。</p>
              </div>
              <div className="grid gap-2 sm:grid-cols-2">{FEED_MODULES.map(([key, name]) =>
                <label key={key} className="flex items-center gap-2 rounded-md border px-3 py-2 text-sm">
                  <Checkbox checked={modules.includes(key)} onChange={(e) =>
                    setModules(e.target.checked ? [...modules, key] : modules.filter((k) => k !== key))} />
                  {name}
                </label>)}</div>
              {modules.includes("news") && <p className="text-xs text-muted-foreground">资讯沿用快讯汇总周期，默认 15 分钟。与独立快讯订阅自动去重。</p>}
              {!feedValid && <p className="text-xs text-destructive">请选择至少一个模块，间隔为 1–120 的整数。</p>}
            </fieldset> : item.severity !== 0 ? (
              <div className="space-y-1.5">
                <Label htmlFor="event-cooldown">{item.type === "market.news_flash" ? "资讯汇总周期" : "最短唤醒间隔"}（{unit === 60 ? "分钟" : "秒"}）</Label>
                <Input id="event-cooldown" type="number" min={0} step="any" value={input}
                  disabled={update.isPending || !subscribed} placeholder={`跟随默认 · ${intervalLabel(defaultSeconds)}`}
                  onChange={(e) => setInput(e.target.value)} />
                <p className="text-xs leading-relaxed text-muted-foreground">
                  {item.type === "market.news_flash"
                    ? `每 ${intervalLabel(data.news_interval_seconds)}采集一次。到期后将本周期匹配的资讯合成一批投递。填 0 按采集轮次投递，留空跟随默认。`
                    : "间隔内的新事件会留下记录。填 0 关闭冷却，留空跟随默认。"}
                </p>
                {!valid && <p className="text-xs text-destructive">请输入可换算为整数秒的有效间隔。</p>}
              </div>
            ) : <p className="text-xs text-muted-foreground">P0 事件优先唤醒，跳过冷却检查。</p>}
            <div className="flex items-center gap-2">
              <Button type="submit" size="sm" disabled={!dirty || !valid || update.isPending}>{update.isPending ? "保存中…" : "保存设置"}</Button>
              {update.isSuccess && !dirty && <span role="status" className="text-xs text-muted-foreground">已保存</span>}
              {update.isError && <span role="alert" className="text-xs text-destructive">{update.error.message}</span>}
            </div>
          </form>
          {rules.length > 0 && <p className="text-xs text-muted-foreground">{rules.join(" · ")}</p>}
          {Object.keys(data.where).length > 0 && <details className="text-xs text-muted-foreground">
            <summary className="cursor-pointer pb-1">订阅匹配条件</summary>
            <JsonBlock value={data.where} />
          </details>}
          <DeliveryHistory agentId={agentId} type={item.type} />
        </div>
      </SheetContent>
    </Sheet>
  );
}
