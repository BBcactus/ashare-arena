import { isIdentityId } from "@/lib/identity-ids";
import type { AgentId } from "@/lib/identity-ids";
import { identityFilterState } from "@/lib/identity-filter";
import { PageHeader } from "@/components/layout/page-header";
import {
  EmptyState,
  ErrorState,
  InvalidFilterState,
  UpdatingNotice,
} from "@/components/market/data-state";
import { Fragment, useMemo, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Check, ChevronDown, RotateCcw, Send, Trash2 } from "lucide-react";
import { toast } from "sonner";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import {
  Command,
  CommandEmpty,
  CommandGroup,
  CommandInput,
  CommandItem,
  CommandList,
} from "@/components/ui/command";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Pagination } from "@/components/ui/pagination";
import {
  Popover,
  PopoverContent,
  PopoverTrigger,
} from "@/components/ui/popover";
import { Skeleton } from "@/components/ui/skeleton";
import {
  Sheet,
  SheetContent,
  SheetDescription,
  SheetHeader,
  SheetTitle,
} from "@/components/ui/sheet";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { Textarea } from "@/components/ui/textarea";
import {
  discardAdminDeadLetter,
  getAdminEventDelivery,
  getAdminEventSubscription,
  listAdminDeadLetters,
  listAdminEventSubscriptions,
  listAdminEvents,
  publishAdminEvent,
  replayAdminEvent,
  requeueAdminDeadLetter,
  type AdminDeadLetterRow,
  type AdminEventDelivery,
  type AdminEventDeliveryRow,
  type AdminEventQuery,
  type AdminEventSubscriptionQuery,
  type AdminPublishEventInput,
  type AdminWake,
} from "@/lib/admin-api";
import {
  EVENT_TYPES,
  MANUAL_PUBLISH_SEVERITIES,
  eventTypeDescription,
  eventTypeLabel,
  eventTypeSearchKeywords,
} from "@/lib/event-catalog";
import {
  AGENT_STATUS_LABEL,
  EVENT_SUBJECT_LABEL,
  SEVERITY_LABEL,
  WAKE_STATUS_LABEL,
  formatOrigin,
  labelOf,
} from "@/lib/labels";
import {
  DELIVERY_BUCKET_LABEL,
  RUN_STATE_LABEL,
  WAKE_OUTCOME_LABEL,
  gateReasonLabel,
  type DeliveryBucket,
} from "@/lib/wake-labels";
import { formatBeijingTime } from "@/lib/time";
import { adminErrorMessage } from "@/lib/admin-errors";
import { activatableRowClass, rowActivationKeyDown } from "@/lib/table-row-activation";
import { cn } from "@/lib/utils";

interface EventFilters {
  types: string[];
  severities: number[];
  agent: string;
  trace_id: string;
  dedupe_key: string;
  from: string;
  to: string;
}

const EMPTY_FILTERS: EventFilters = {
  types: [],
  severities: [],
  agent: "",
  trace_id: "",
  dedupe_key: "",
  from: "",
  to: "",
};

/** `datetime-local` 给的是本地墙上时间，转成后端要的 UTC ISO。 */
function toIso(value: string): string | undefined {
  return value ? new Date(value).toISOString() : undefined;
}

type EventsTabKey = "events" | "dlq" | "subscriptions";

export function AdminEventsPage() {
  const [tab, setTab] = useState<EventsTabKey>("events");
  const [publishing, setPublishing] = useState(false);
  // 从事件详情跳过来时带上的类型过滤（「谁订阅了 market.limit_up」）
  const [subscriptionType, setSubscriptionType] = useState<string | null>(null);

  const inspectSubscribers = (eventType: string) => {
    setSubscriptionType(eventType);
    setTab("subscriptions");
  };

  return (
    <div className="space-y-4">
      <PageHeader title="事件管理" />
      <Tabs value={tab} onValueChange={(value) => setTab(value as EventsTabKey)}>
        <div className="flex flex-wrap items-center justify-between gap-2">
          <TabsList>
            <TabsTrigger value="events">事件</TabsTrigger>
            <TabsTrigger value="dlq">死信</TabsTrigger>
            <TabsTrigger value="subscriptions">订阅</TabsTrigger>
          </TabsList>
          <Button size="sm" onClick={() => setPublishing(true)}>
            <Send className="mr-1.5 h-3.5 w-3.5" />
            手动发事件
          </Button>
        </div>

        <TabsContent value="events">
          <EventsTab onInspectSubscribers={inspectSubscribers} />
        </TabsContent>
        <TabsContent value="dlq">
          <DeadLettersTab />
        </TabsContent>
        <TabsContent value="subscriptions">
          <SubscriptionsTab
            eventType={subscriptionType}
            onEventTypeChange={setSubscriptionType}
          />
        </TabsContent>
      </Tabs>
      <PublishDialog open={publishing} onOpenChange={setPublishing} />
    </div>
  );
}

/* ---------------------------------- 事件检索 --------------------------------- */

function EventsTab({
  onInspectSubscribers,
}: {
  onInspectSubscribers: (eventType: string) => void;
}) {
  const [filters, setFilters] = useState<EventFilters>(EMPTY_FILTERS);
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(50);
  const [expanded, setExpanded] = useState<number | null>(null);

  const update = (patch: Partial<EventFilters>) => {
    setFilters((prev) => ({ ...prev, ...patch }));
    setPage(1);
  };

  const query: AdminEventQuery = {
    types: filters.types.length > 0 ? filters.types : undefined,
    severities: filters.severities.length > 0 ? filters.severities : undefined,
    agent: filters.agent.trim() ? filters.agent.trim() : undefined,
    trace_id: filters.trace_id.trim() || undefined,
    dedupe_key: filters.dedupe_key.trim() || undefined,
    from: toIso(filters.from),
    to: toIso(filters.to),
    page,
    page_size: pageSize,
  };

  // 非法 UUID 不请求：既不给后端白跑一次 422，也不把参数错误伪装成「没有事件」。
  const agentFilter = identityFilterState(filters.agent);
  const events = useQuery({
    queryKey: ["admin", "events", query],
    queryFn: () => listAdminEvents(query),
    enabled: agentFilter !== "invalid",
    placeholderData: agentFilter !== "invalid" ? (prev) => prev : undefined,
  });

  const filtered =
    filters.types.length > 0 ||
    filters.severities.length > 0 ||
    filters.agent !== "" ||
    filters.trace_id !== "" ||
    filters.dedupe_key !== "" ||
    filters.from !== "" ||
    filters.to !== "";

  const items = events.data?.items ?? [];
  const resetFilters = () => {
    setFilters(EMPTY_FILTERS);
    setPage(1);
  };

  return (
    <div className="space-y-3">
      <div className="flex flex-wrap items-center gap-2">
        <TypeFilter
          value={filters.types}
          onChange={(types) => update({ types })}
        />
        <SeverityFilter
          value={filters.severities}
          onChange={(severities) => update({ severities })}
        />
        <div className="flex flex-col gap-1">
          <Input
            className="h-8 w-80 font-mono text-xs tabular-nums"
            autoCapitalize="none"
            value={filters.agent}
            title={filters.agent || undefined}
            placeholder="Agent UUID"
            aria-invalid={agentFilter === "invalid"}
            aria-describedby={
              agentFilter === "invalid" ? "admin-events-agent-hint" : undefined
            }
            aria-label="agent id"
            onChange={(event) => update({ agent: event.target.value })}
          />
          {agentFilter === "invalid" ? (
            <p
              id="admin-events-agent-hint"
              role="alert"
              className="max-w-48 text-[11px] text-destructive"
            >
              请填完整的 Agent UUID，或清空后继续。
            </p>
          ) : null}
        </div>
        <Input
          className="h-8 w-44"
          value={filters.trace_id}
          placeholder="trace_id"
          aria-label="trace_id"
          onChange={(event) => update({ trace_id: event.target.value })}
        />
        <Input
          className="h-8 w-44"
          value={filters.dedupe_key}
          placeholder="dedupe_key"
          aria-label="dedupe_key"
          onChange={(event) => update({ dedupe_key: event.target.value })}
        />
        <Input
          className="h-8 w-44"
          type="datetime-local"
          value={filters.from}
          aria-label="起始时间"
          onChange={(event) => update({ from: event.target.value })}
        />
        <span className="text-xs text-muted-foreground">—</span>
        <Input
          className="h-8 w-44"
          type="datetime-local"
          value={filters.to}
          aria-label="截止时间"
          onChange={(event) => update({ to: event.target.value })}
        />
        {filtered ? (
          <Button size="sm" variant="ghost" onClick={resetFilters}>
            清除筛选
          </Button>
        ) : null}
      </div>

      <Card>
        <CardHeader>
          <CardTitle className="text-sm">
            事件
            {events.data ? (
              <span className="ml-1.5 font-normal text-muted-foreground tabular-nums">
                {events.data.total}
              </span>
            ) : null}
          </CardTitle>
        </CardHeader>
        <CardContent><div className="-mx-4 -mb-4">
          {agentFilter === "invalid" ? (
            <InvalidFilterState
              message="筛选条件不合法，已暂停加载"
              hint="补全或清空 Agent UUID 后会自动继续。"
            />
          ) : events.isLoading ? (
            <div className="p-4">
              <Skeleton className="h-40 w-full" />
            </div>
          ) : events.error && items.length === 0 ? (
            <ErrorState
              message={adminErrorMessage(events.error)}
              onRetry={() => void events.refetch()}
            />
          ) : items.length === 0 ? (
            <EmptyState
              message={filtered ? "这组条件下没有事件" : "事件流还是空的"}
              onClear={filtered ? resetFilters : undefined}
            />
          ) : (
            <>
            {events.error ? (
              <div className="px-4 pt-3">
                <ErrorState
                  inline
                  message={`刷新失败，下面仍是上次的结果：${adminErrorMessage(events.error)}`}
                  onRetry={() => void events.refetch()}
                />
              </div>
            ) : events.isFetching ? (
              <UpdatingNotice className="px-4 pt-2" />
            ) : null}
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead>时间</TableHead>
                  <TableHead>类型</TableHead>
                  <TableHead>级别</TableHead>
                  <TableHead>对象</TableHead>
                  <TableHead>来源</TableHead>
                  <TableHead>投递</TableHead>
                  <TableHead className="w-8" />
                </TableRow>
              </TableHeader>
              <TableBody>
                {items.map((row) => (
                  <Fragment key={row.id}>
                    <TableRow
                      className={activatableRowClass}
                      tabIndex={0}
                      aria-expanded={expanded === row.id}
                      onClick={() =>
                        setExpanded(expanded === row.id ? null : row.id)
                      }
                      onKeyDown={rowActivationKeyDown(() =>
                        setExpanded(expanded === row.id ? null : row.id)
                      )}
                    >
                      <TableCell className="whitespace-nowrap text-muted-foreground">
                        {formatBeijingTime(row.created_at)}
                      </TableCell>
                      <TableCell className="text-sm">
                        {row.type_label ?? eventTypeLabel(row.type)}
                        <span
                          className="ml-1.5 font-mono text-[11px] text-muted-foreground"
                          title={row.type_description ?? undefined}
                        >
                          {row.type}
                        </span>
                      </TableCell>
                      <TableCell>
                        <SeverityBadge severity={row.severity} />
                      </TableCell>
                      <TableCell
                        className="text-sm text-muted-foreground"
                        title={`${row.subject_type} #${row.subject_id}`}
                      >
                        {labelOf(EVENT_SUBJECT_LABEL, row.subject_type)} #{row.subject_id}
                      </TableCell>
                      <TableCell className="text-xs text-muted-foreground" title={row.origin}>
                        {formatOrigin(row.origin)}
                      </TableCell>
                      <TableCell>
                        <DeliveryBadges delivery={row.delivery} />
                      </TableCell>
                      <TableCell className="text-muted-foreground">
                        <ChevronDown
                          className={cn(
                            "h-4 w-4 transition-transform",
                            expanded === row.id && "rotate-180"
                          )}
                        />
                      </TableCell>
                    </TableRow>
                    {expanded === row.id ? (
                      <TableRow>
                        <TableCell colSpan={7} className="bg-muted/40">
                          <EventDetail
                            eventId={row.id}
                            onInspectSubscribers={onInspectSubscribers}
                          />
                        </TableCell>
                      </TableRow>
                    ) : null}
                  </Fragment>
                ))}
              </TableBody>
            </Table>
            </>
          )}
          {events.data ? (
            <div className="px-4 pb-3 pt-1">
              <Pagination
                pagination={{
                  page: events.data.page,
                  page_size: events.data.page_size,
                  total: events.data.total,
                  total_pages: events.data.total_pages,
                }}
                onChange={setPage}
                onPageSizeChange={(size) => {
                  setPageSize(size);
                  setPage(1);
                }}
              />
            </div>
          ) : null}
        </div></CardContent>
      </Card>
    </div>
  );
}

function EventDetail({
  eventId,
  onInspectSubscribers,
}: {
  eventId: number;
  onInspectSubscribers: (eventType: string) => void;
}) {
  const queryClient = useQueryClient();
  const [confirming, setConfirming] = useState(false);
  const detail = useQuery({
    queryKey: ["admin", "event", eventId, "delivery"],
    queryFn: () => getAdminEventDelivery(eventId),
  });
  const replay = useMutation({
    mutationFn: () => replayAdminEvent(eventId),
    onSuccess: (result) => {
      setConfirming(false);
      toast.success(
        `已重放事件 #${eventId}：新建 ${result.enqueued.length} · 复位 ${result.reset.length} · 跳过 ${result.skipped.length}`,
      );
      void queryClient.invalidateQueries({
        queryKey: ["admin", "event", eventId, "delivery"],
      });
      void queryClient.invalidateQueries({ queryKey: ["admin", "events"] });
      void queryClient.invalidateQueries({ queryKey: ["admin", "dead-letters"] });
    },
  });

  if (detail.isLoading) {
    return <Skeleton className="h-24 w-full" />;
  }
  if (detail.error) {
    return (
      <ErrorState
        message={adminErrorMessage(detail.error)}
        onRetry={() => void detail.refetch()}
      />
    );
  }
  if (!detail.data) {
    return <EmptyState message="这条事件没有投递明细" />;
  }

  const { event, rows, summary } = detail.data;
  const handled = rows.filter((row) => row.run || row.receipt);
  const agentName = (row: AdminEventDeliveryRow) =>
    row.agent.name ?? `#${row.agent.id}`;

  return (
    <div className="space-y-4 p-3">
      {/* 一、事实：这条事件本身 */}
      <div className="flex flex-wrap items-center gap-2">
        <Badge variant="outline" className="text-[10px] font-normal tabular-nums">
          #{event.id}
        </Badge>
        <SeverityBadge severity={event.severity} />
        <span className="text-sm">{event.type_label ?? event.type}</span>
        <span className="text-xs text-muted-foreground">
          {labelOf(EVENT_SUBJECT_LABEL, event.subject_type)} · {event.subject_id}
        </span>
        <span className="text-xs tabular-nums text-muted-foreground">
          {formatBeijingTime(event.as_of)}
        </span>
        <span className="text-xs text-muted-foreground">
          trace {event.trace_id || "—"}
        </span>
        <span className="font-mono text-[11px] text-muted-foreground">
          {event.dedupe_key}
        </span>
        <Button
          size="sm"
          variant="outline"
          className="ml-auto"
          onClick={() => setConfirming(true)}
        >
          <RotateCcw className="mr-1.5 h-3.5 w-3.5" />
          重放
        </Button>
      </div>

      <pre className="max-h-48 overflow-auto rounded-md bg-background/60 p-2 text-[11px] leading-relaxed">
        {JSON.stringify(event.payload ?? {}, null, 2)}
      </pre>

      {/* 二、投递：这条事件对每个候选 agent 的命中与闸门 */}
      <section className="space-y-2">
        <div className="flex flex-wrap items-center gap-2">
          <h4 className="text-xs font-medium text-muted-foreground">投递</h4>
          <span className="text-[11px] tabular-nums text-muted-foreground">
            候选 {summary.candidates} · 已收尾 {summary.delivered} · 跳过{" "}
            {summary.skipped} · 死信 {summary.failed}
            {summary.no_wake > 0 ? ` · 无记录 ${summary.no_wake}` : ""}
          </span>
          <Button
            size="sm"
            variant="ghost"
            className="ml-auto"
            onClick={() => onInspectSubscribers(event.type)}
          >
            查看订阅者
          </Button>
        </div>

        {rows.length === 0 ? (
          <div className="flex flex-wrap items-center gap-2 rounded-md border border-dashed px-3 py-4">
            <span className="text-xs text-muted-foreground">
              这条事件没有叫醒任何 agent
            </span>
            <Button
              size="sm"
              variant="outline"
              onClick={() => onInspectSubscribers(event.type)}
            >
              看谁订阅了这个类型
            </Button>
          </div>
        ) : (
          <Table>
            <TableHeader>
              <TableRow>
                <TableHead>agent</TableHead>
                <TableHead title="按当前订阅重算，不是发布当时的历史真相">
                  命中（按当前订阅重算）
                </TableHead>
                <TableHead>闸门</TableHead>
                <TableHead>投递</TableHead>
                <TableHead>处理</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {rows.map((row) => (
                <TableRow key={String(row.agent.id)}>
                  <TableCell className="text-sm">
                    <span className="block">{agentName(row)}</span>
                    {row.agent.owner_username ? (
                      <span className="block text-[11px] text-muted-foreground">
                        {row.agent.owner_username}
                      </span>
                    ) : null}
                  </TableCell>
                  <TableCell>
                    {row.matched.covered ? (
                      <Badge
                        variant="secondary"
                        className="font-mono text-[10px] font-normal"
                      >
                        {row.matched.pattern ?? "订阅"}
                      </Badge>
                    ) : (
                      <span className="text-[11px] text-muted-foreground">
                        未命中
                      </span>
                    )}
                  </TableCell>
                  <TableCell className="text-xs">
                    {row.gate.reason ? (
                      <GateCell
                        reason={row.gate.reason}
                        detail={row.gate.detail}
                      />
                    ) : row.matched.covered && !row.delivery ? (
                      <span className="text-muted-foreground">无投递记录</span>
                    ) : (
                      <span className="text-muted-foreground">—</span>
                    )}
                  </TableCell>
                  <TableCell>
                    {row.delivery ? (
                      <span className="flex items-center gap-1.5">
                        <StatusBadge status={row.delivery.status} />
                        {row.delivery.via === "ledger" ? (
                          <Badge
                            variant="outline"
                            className="text-[10px] font-normal text-muted-foreground"
                            title="唤醒项已被合并或清理，这一行来自投递账本"
                          >
                            账本
                          </Badge>
                        ) : null}
                        {row.delivery.attempts > 0 ? (
                          <span className="text-[11px] tabular-nums text-muted-foreground">
                            重试 {row.delivery.attempts}
                          </span>
                        ) : null}
                      </span>
                    ) : (
                      <span className="text-[11px] text-muted-foreground">—</span>
                    )}
                  </TableCell>
                  <TableCell className="text-xs">
                    <RunCell row={row} />
                  </TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        )}
      </section>

      {/* 三、处理：这一轮留下了什么 */}
      {handled.length > 0 ? (
        <section className="space-y-2">
          <h4 className="text-xs font-medium text-muted-foreground">处理</h4>
          <div className="space-y-1.5">
            {handled.map((row) => (
              <div
                key={String(row.agent.id)}
                className="flex flex-wrap items-baseline gap-x-2 gap-y-0.5 text-[11px]"
              >
                <span className="font-medium text-foreground">
                  {agentName(row)}
                </span>
                {row.run ? (
                  <span className="text-muted-foreground">
                    该轮时间窗内
                    {row.run.outputs.length > 0
                      ? ` ${row.run.outputs
                          .map((output) => output.title)
                          .join(" · ")}`
                      : "没有落库产出"}
                  </span>
                ) : null}
                {row.receipt ? (
                  <span className="text-muted-foreground">
                    回执 {labelOf(WAKE_OUTCOME_LABEL, row.receipt.outcome)}
                    {row.receipt.summary ? ` · ${row.receipt.summary}` : ""}
                  </span>
                ) : null}
              </div>
            ))}
          </div>
        </section>
      ) : null}

      <Dialog open={confirming} onOpenChange={setConfirming}>
        <DialogContent className="max-w-md">
          <DialogHeader>
            <DialogTitle>重放事件 #{eventId}</DialogTitle>
            <DialogDescription>
              按当前订阅重新投递：已有唤醒项复位为排队（含已完成、死信），没有的新建。
              不会新建事件，也不会改 payload。
              {event.type === "market.news_flash" &&
                "资讯按原批次重放；排队中或执行中的批次继续原投递。"}
            </DialogDescription>
          </DialogHeader>
          {replay.error ? (
            <p role="alert" className="text-sm text-destructive">
              {`重放失败：${adminErrorMessage(replay.error)}`}
            </p>
          ) : null}
          <DialogFooter>
            <Button variant="outline" onClick={() => setConfirming(false)}>
              取消
            </Button>
            <Button disabled={replay.isPending} onClick={() => replay.mutate()}>
              重放
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  );
}

function GateCell({
  reason,
  detail,
}: {
  reason: string;
  detail: Record<string, unknown> | null;
}) {
  const seconds = typeof detail?.seconds === "number" ? detail.seconds : null;
  return (
    <span className="text-muted-foreground">
      {gateReasonLabel(reason)}
      {seconds !== null ? ` · ${seconds}s` : ""}
    </span>
  );
}

function RunCell({ row }: { row: AdminEventDeliveryRow }) {
  if (row.run) {
    const outcome = row.run.outcome;
    const duration =
      row.run.duration_ms !== null ? formatDuration(row.run.duration_ms) : null;
    return (
      <span className="flex flex-wrap items-baseline gap-x-1.5">
        <span>
          {outcome
            ? labelOf(WAKE_OUTCOME_LABEL, outcome)
            : labelOf(RUN_STATE_LABEL, row.run.state)}
        </span>
        {duration ? (
          <span className="tabular-nums text-muted-foreground">{duration}</span>
        ) : null}
        {row.run.token_used > 0 ? (
          <span className="tabular-nums text-muted-foreground">
            {row.run.token_used} tk
          </span>
        ) : null}
      </span>
    );
  }
  if (row.receipt) {
    return <span>{labelOf(WAKE_OUTCOME_LABEL, row.receipt.outcome)}</span>;
  }
  return <span className="text-muted-foreground">—</span>;
}

function formatDuration(ms: number): string {
  if (ms < 1000) return `${ms}ms`;
  const seconds = ms / 1000;
  if (seconds < 60) return `${Math.round(seconds)}s`;
  return `${Math.floor(seconds / 60)}m${Math.round(seconds % 60)}s`;
}

function DeadLettersTab() {
  const queryClient = useQueryClient();
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(50);
  const [discarding, setDiscarding] = useState<AdminDeadLetterRow | null>(null);
  const [requeueing, setRequeueing] = useState<AdminDeadLetterRow | null>(null);
  const [reason, setReason] = useState("");

  const deadLetters = useQuery({
    queryKey: ["admin", "dead-letters", page, pageSize],
    queryFn: () => listAdminDeadLetters(page, pageSize),
    placeholderData: (prev) => prev,
  });

  const refresh = () => {
    void queryClient.invalidateQueries({ queryKey: ["admin", "dead-letters"] });
    void queryClient.invalidateQueries({ queryKey: ["admin", "events"] });
  };

  const requeue = useMutation({
    mutationFn: (wakeId: number) => requeueAdminDeadLetter(wakeId),
    onSuccess: (_data, wakeId) => {
      setRequeueing(null);
      toast.success(`死信 #${wakeId} 已重投`);
      refresh();
    },
  });
  const discard = useMutation({
    mutationFn: (wakeId: number) => discardAdminDeadLetter(wakeId, reason.trim()),
    onSuccess: (_data, wakeId) => {
      setDiscarding(null);
      setReason("");
      toast.success(`死信 #${wakeId} 已丢弃`);
      refresh();
    },
  });

  const items = deadLetters.data?.items ?? [];

  return (
    <Card>
      <CardHeader>
        <CardTitle className="text-sm">
          死信
          {deadLetters.data ? (
            <span className="ml-1.5 font-normal text-muted-foreground tabular-nums">
              {deadLetters.data.total}
            </span>
          ) : null}
        </CardTitle>
      </CardHeader>
      <CardContent><div className="-mx-4 -mb-4">
        {deadLetters.isLoading ? (
          <div className="p-4">
            <Skeleton className="h-40 w-full" />
          </div>
        ) : deadLetters.error && items.length === 0 ? (
          <ErrorState
            message={adminErrorMessage(deadLetters.error)}
            onRetry={() => void deadLetters.refetch()}
          />
        ) : items.length === 0 ? (
          <p className="p-4 text-sm text-muted-foreground">没有死信</p>
        ) : (
          <>
          {deadLetters.error ? (
            <div className="px-4 pt-3">
              <ErrorState
                inline
                message={`刷新失败，下面仍是上次的结果：${adminErrorMessage(deadLetters.error)}`}
                onRetry={() => void deadLetters.refetch()}
              />
            </div>
          ) : deadLetters.isFetching ? (
            <UpdatingNotice className="px-4 pt-2" />
          ) : null}
          <Table>
            <TableHeader>
              <TableRow>
                <TableHead>重试</TableHead>
                <TableHead>agent</TableHead>
                <TableHead>事件</TableHead>
                <TableHead>级别</TableHead>
                <TableHead>入队</TableHead>
                <TableHead className="w-40" />
              </TableRow>
            </TableHeader>
            <TableBody>
              {items.map((row) => (
                <TableRow key={row.id}>
                  <TableCell className="text-sm tabular-nums">{row.attempts}</TableCell>
                  <TableCell className="text-sm">#{row.agent_id}</TableCell>
                  <TableCell className="text-sm">
                    {row.event.type_label ?? eventTypeLabel(row.event.type)}
                    <span className="ml-1.5 font-mono text-[11px] text-muted-foreground">
                      {row.event.type}
                    </span>
                    <span
                      className="text-muted-foreground"
                      title={`${row.event.subject_type} #${row.event.subject_id}`}
                    >
                      {" "}
                      · {labelOf(EVENT_SUBJECT_LABEL, row.event.subject_type)} #
                      {row.event.subject_id}
                    </span>
                  </TableCell>
                  <TableCell>
                    <SeverityBadge severity={row.event.severity} />
                  </TableCell>
                  <TableCell className="whitespace-nowrap text-xs text-muted-foreground">
                    {formatBeijingTime(row.created_at)}
                  </TableCell>
                  <TableCell className="text-right tabular-nums">
                    <Button
                      size="sm"
                      variant="ghost"
                      disabled={requeue.isPending}
                      onClick={() => setRequeueing(row)}
                    >
                      <RotateCcw className="mr-1 h-3.5 w-3.5" />
                      重投
                    </Button>
                    <Button
                      size="sm"
                      variant="ghost"
                      className="text-destructive"
                      onClick={() => {
                        setDiscarding(row);
                        setReason("");
                      }}
                    >
                      <Trash2 className="mr-1 h-3.5 w-3.5" />
                      丢弃
                    </Button>
                  </TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
          </>
        )}
        {deadLetters.data ? (
          <div className="px-4 pb-3 pt-1">
            <Pagination
              pagination={{
                page: deadLetters.data.page,
                page_size: deadLetters.data.page_size,
                total: deadLetters.data.total,
                total_pages: deadLetters.data.total_pages,
              }}
              onChange={setPage}
              onPageSizeChange={(size) => {
                setPageSize(size);
                setPage(1);
              }}
            />
          </div>
        ) : null}
      </div></CardContent>

      <Dialog
        open={requeueing !== null}
        onOpenChange={(open) => {
          if (!open) setRequeueing(null);
        }}
      >
        <DialogContent className="max-w-md">
          <DialogHeader>
            <DialogTitle>重投死信 #{requeueing?.id}</DialogTitle>
            <DialogDescription>
              把{" "}
              {requeueing
                ? requeueing.event.type_label ?? eventTypeLabel(requeueing.event.type)
                : ""}
              （{requeueing?.event.type}）重新排入 agent #{requeueing?.agent_id}{" "}
              的唤醒队列，agent 可能再次收到同一条事件；投递记录保留。
            </DialogDescription>
          </DialogHeader>
          {requeue.error ? (
            <p role="alert" className="text-sm text-destructive">
              {`重投失败：${adminErrorMessage(requeue.error)}`}
            </p>
          ) : null}
          <DialogFooter>
            <Button variant="outline" onClick={() => setRequeueing(null)}>
              取消
            </Button>
            <Button
              disabled={requeue.isPending}
              onClick={() => requeueing && requeue.mutate(requeueing.id)}
            >
              {requeue.isPending ? "重投中…" : "重投"}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <Dialog
        open={discarding !== null}
        onOpenChange={(open) => {
          if (!open) setDiscarding(null);
        }}
      >
        <DialogContent className="max-w-md">
          <DialogHeader>
            <DialogTitle>丢弃死信 #{discarding?.id}</DialogTitle>
            <DialogDescription>
              agent #{discarding?.agent_id} 不会再收到{" "}
              {discarding
                ? discarding.event.type_label ?? eventTypeLabel(discarding.event.type)
                : ""}
              （{discarding?.event.type}）。
              事件本身保留在事件流里，只是这条投递记录不再重投。
            </DialogDescription>
          </DialogHeader>
          <div className="space-y-1.5">
            <Label htmlFor="discard-reason">原因</Label>
            <Textarea
              id="discard-reason"
              rows={3}
              value={reason}
              onChange={(event) => setReason(event.target.value)}
            />
          </div>
          {discard.error ? (
            <p role="alert" className="text-sm text-destructive">
              {`丢弃失败：${adminErrorMessage(discard.error)}`}
            </p>
          ) : null}
          <DialogFooter>
            <Button variant="outline" onClick={() => setDiscarding(null)}>
              取消
            </Button>
            <Button
              variant="destructive"
              disabled={discard.isPending || reason.trim() === ""}
              onClick={() => discarding && discard.mutate(discarding.id)}
            >
              丢弃
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </Card>
  );
}

/* ---------------------------------- 订阅 ---------------------------------- */

const SUBSCRIPTION_FIELD_LABEL: Record<string, string> = {
  coalesce_ms: "合并窗口",
  quiet_hours: "静默时段",
  max_wakes_per_day: "每日唤醒上限",
  max_tokens_per_day: "每日 Token 上限",
};

function subscriptionValue(key: string, value: unknown): string {
  if (key === "quiet_hours" && Array.isArray(value) && value.length === 2) {
    return `${String(value[0]).padStart(2, "0")}:00–${String(value[1]).padStart(2, "0")}:00`;
  }
  if (key === "coalesce_ms" && typeof value === "number") {
    return value >= 1000 ? `${value / 1000} 秒` : `${value} 毫秒`;
  }
  if (key === "max_tokens_per_day" && typeof value === "number" && value >= 10000) {
    return `${(value / 10000).toFixed(value % 10000 === 0 ? 0 : 1)} 万`;
  }
  if (value === null || value === undefined) return "—";
  return typeof value === "object" ? JSON.stringify(value) : String(value);
}

function subscriptionEntries(value: Record<string, unknown>) {
  return Object.entries(value ?? {}).map(([key, item]) => ({
    key,
    label: SUBSCRIPTION_FIELD_LABEL[key] ?? key,
    value: subscriptionValue(key, item),
  }));
}

/** `budget` / `where` 是自由 JSON；压成标签-值对，保留未知字段便于排查。 */
function formatConditions(value: Record<string, unknown>): string {
  const entries = subscriptionEntries(value);
  return entries.length ? entries.map(({ label, value: item }) => `${label} ${item}`).join(" · ") : "—";
}

/** 通配（`market.*`）用实心 badge 区分，精确类型用描边。 */
function SubscriptionBadge({ pattern }: { pattern: string }) {
  return (
    <Badge
      variant={pattern.includes("*") ? "secondary" : "outline"}
      className="gap-1 font-normal"
      title={eventTypeDescription(pattern) || pattern}
    >
      <span>{eventTypeLabel(pattern)}</span>
      <span className="font-mono text-[10px] text-muted-foreground">{pattern}</span>
    </Badge>
  );
}

function AgentStatusBadge({ status }: { status: string | null }) {
  if (!status) return <span className="text-xs text-muted-foreground">—</span>;
  return (
    <Badge
      variant={status === "active" ? "outline" : "secondary"}
      className={cn(
        "text-[10px] font-normal",
        status !== "active" && "text-muted-foreground"
      )}
    >
      {labelOf(AGENT_STATUS_LABEL, status)}
    </Badge>
  );
}

function SubscriptionsTab({
  eventType,
  onEventTypeChange,
}: {
  eventType: string | null;
  onEventTypeChange: (value: string | null) => void;
}) {
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(50);
  const [hasBudget, setHasBudget] = useState(false);
  const [includeOrphans, setIncludeOrphans] = useState(false);
  const [selected, setSelected] = useState<string | null>(null);

  const query: AdminEventSubscriptionQuery = {
    event_type: eventType ?? undefined,
    has_budget: hasBudget ? true : undefined,
    include_orphans: includeOrphans || undefined,
    page,
    page_size: pageSize,
  };

  const subscriptions = useQuery({
    queryKey: ["admin", "event-subscriptions", query],
    queryFn: () => listAdminEventSubscriptions(query),
    placeholderData: (prev) => prev,
  });

  const items = subscriptions.data?.items ?? [];

  return (
    <div className="space-y-3">
      <div className="flex flex-wrap items-center gap-2">
        <EventTypeSelect
          value={eventType}
          onChange={(value) => {
            onEventTypeChange(value);
            setPage(1);
          }}
        />
        <Button
          size="sm"
          variant={hasBudget ? "secondary" : "ghost"}
          onClick={() => {
            setHasBudget((prev) => !prev);
            setPage(1);
          }}
        >
          有预算
        </Button>
        <Button
          size="sm"
          variant={includeOrphans ? "secondary" : "ghost"}
          onClick={() => {
            setIncludeOrphans((prev) => !prev);
            setPage(1);
          }}
        >
          含已删除 agent
        </Button>
      </div>

      <Card>
        <CardHeader>
          <CardTitle className="text-sm">
            订阅
            {subscriptions.data ? (
              <span className="ml-1.5 font-normal text-muted-foreground tabular-nums">
                {subscriptions.data.total}
              </span>
            ) : null}
            {!includeOrphans && (subscriptions.data?.orphan_count ?? 0) > 0 ? (
              <span className="ml-1.5 font-normal text-muted-foreground tabular-nums">
                +{subscriptions.data?.orphan_count} 条已删除 agent
              </span>
            ) : null}
          </CardTitle>
        </CardHeader>
        <CardContent><div className="-mx-4 -mb-4">
          {subscriptions.isLoading ? (
            <div className="p-4">
              <Skeleton className="h-40 w-full" />
            </div>
          ) : subscriptions.error && items.length === 0 ? (
            <ErrorState
              message={adminErrorMessage(subscriptions.error)}
              onRetry={() => void subscriptions.refetch()}
            />
          ) : items.length === 0 ? (
            <p className="p-4 text-sm text-muted-foreground">
              {eventType || hasBudget
                ? "没有 agent 订阅这组条件"
                : "还没有任何 agent 配置订阅"}
            </p>
          ) : (
            <>
            {subscriptions.error ? (
              <div className="px-4 pt-3">
                <ErrorState
                  inline
                  message={`刷新失败，下面仍是上次的结果：${adminErrorMessage(subscriptions.error)}`}
                  onRetry={() => void subscriptions.refetch()}
                />
              </div>
            ) : subscriptions.isFetching ? (
              <UpdatingNotice className="px-4 pt-2" />
            ) : null}
            <div className="grid gap-2 p-3 md:grid-cols-2">
              {items.map((row) => {
                const orphan = row.agent_name === null;
                const visiblePatterns = row.on.slice(0, 8);
                const budget = subscriptionEntries(row.budget);
                const conditions = subscriptionEntries(row.where);
                return (
                  <Button
                    key={row.agent_id}
                    type="button"
                    variant="ghost"
                    className={cn(
                      "h-auto min-w-0 flex-col items-stretch gap-3 whitespace-normal rounded-md border px-3 py-3 text-left font-normal hover:bg-accent/40",
                      orphan && "opacity-60",
                    )}
                    aria-label={`查看 ${row.agent_name ?? `已删除 Agent ${row.agent_id}`} 的订阅详情`}
                    onClick={() => setSelected(row.agent_id)}
                  >
                    <span className="flex min-w-0 items-center gap-2">
                      <span className="min-w-0 flex-1 truncate text-sm font-medium text-foreground">
                        {row.agent_name ?? `#${row.agent_id}`}
                      </span>
                      {orphan ? <Badge variant="outline" className="shrink-0">已删除</Badge> : null}
                      <AgentStatusBadge status={row.agent_status} />
                      <Badge variant="secondary" className="shrink-0 whitespace-nowrap font-normal">
                        {labelOf(SEVERITY_LABEL, String(row.priority))}
                      </Badge>
                    </span>

                    <span className="flex w-full flex-wrap gap-1.5">
                      {visiblePatterns.map((pattern) => (
                        <SubscriptionBadge key={pattern} pattern={pattern} />
                      ))}
                      {row.on.length > visiblePatterns.length ? (
                        <Badge variant="outline" className="font-normal">+{row.on.length - visiblePatterns.length}</Badge>
                      ) : null}
                    </span>

                    <span className="grid w-full gap-x-3 gap-y-1 border-t pt-2 text-xs sm:grid-cols-2">
                      <span className="min-w-0">
                        <span className="mr-1 text-muted-foreground">预算</span>
                        {budget.length ? budget.slice(0, 2).map(({ key, label, value }) => (
                          <span key={key} className="mr-2 inline-block max-w-full truncate align-bottom text-foreground" title={`${label}: ${value}`}>{label} {value}</span>
                        )) : <span className="text-muted-foreground">—</span>}
                        {budget.length > 2 ? <span className="text-muted-foreground">+{budget.length - 2}</span> : null}
                      </span>
                      <span className="min-w-0 truncate" title={formatConditions(row.where)}>
                        <span className="mr-1 text-muted-foreground">条件</span>
                        <span className="text-foreground">{conditions.length ? formatConditions(row.where) : "—"}</span>
                      </span>
                    </span>
                  </Button>
                );
              })}
            </div>
            </>
          )}
          {subscriptions.data ? (
            <div className="px-4 pb-3 pt-1">
              <Pagination
                pagination={{
                  page: subscriptions.data.page,
                  page_size: subscriptions.data.page_size,
                  total: subscriptions.data.total,
                  total_pages: subscriptions.data.total_pages,
                }}
                onChange={setPage}
                onPageSizeChange={(size) => {
                  setPageSize(size);
                  setPage(1);
                }}
              />
            </div>
          ) : null}
        </div></CardContent>
      </Card>

      <Sheet
        open={selected !== null}
        onOpenChange={(open) => {
          if (!open) setSelected(null);
        }}
      >
        <SheetContent className="w-full overflow-y-auto sm:max-w-2xl">
          {selected !== null ? <SubscriptionDetail agentId={selected} /> : null}
        </SheetContent>
      </Sheet>
    </div>
  );
}

function SubscriptionDetail({ agentId }: { agentId: AgentId }) {
  const detail = useQuery({
    queryKey: ["admin", "event-subscription", agentId],
    queryFn: () => getAdminEventSubscription(agentId),
  });

  if (detail.isLoading) {
    return <Skeleton className="h-40 w-full" />;
  }
  if (detail.error) {
    return (
      <ErrorState
        message={adminErrorMessage(detail.error)}
        onRetry={() => void detail.refetch()}
      />
    );
  }
  if (!detail.data) {
    return <EmptyState message="这个 Agent 还没有订阅记录" />;
  }

  const subscription = detail.data;

  return (
    <div className="space-y-4">
      <SheetHeader>
        <SheetTitle className="flex items-center gap-2">
          {subscription.agent_name ?? `#${subscription.agent_id}`}
          <AgentStatusBadge status={subscription.agent_status} />
          <span className="text-xs font-normal text-muted-foreground">
            {labelOf(SEVERITY_LABEL, String(subscription.priority))}
          </span>
        </SheetTitle>
        <SheetDescription className="sr-only">
          该 agent 的订阅与最近唤醒
        </SheetDescription>
      </SheetHeader>

      <div className="space-y-2">
        <p className="text-xs text-muted-foreground">覆盖 {subscription.matched_event_types.length} 个事件类型</p>
        <div className="flex flex-wrap gap-1">
          {subscription.matched_event_types.map((eventType) => (
            <Badge
              key={eventType}
              variant="outline"
              className="text-[10px] font-normal"
              title={eventType}
            >
              {eventTypeLabel(eventType)}
            </Badge>
          ))}
        </div>
      </div>

      <div className="grid grid-cols-2 gap-3 text-xs">
        <div className="space-y-1">
          <p className="text-muted-foreground">预算</p>
          <p className="font-mono">{formatConditions(subscription.budget)}</p>
        </div>
        <div className="space-y-1">
          <p className="text-muted-foreground">条件</p>
          <p className="font-mono">{formatConditions(subscription.where)}</p>
        </div>
      </div>

      {subscription.recent_wakes.length === 0 ? (
        <EmptyState message="还没有唤醒记录" />
      ) : (
        <Table>
          <TableHeader>
            <TableRow>
              <TableHead>唤醒</TableHead>
              <TableHead>事件</TableHead>
              <TableHead>状态</TableHead>
              <TableHead>重试</TableHead>
              <TableHead>入队</TableHead>
              <TableHead>计划唤醒</TableHead>
            </TableRow>
          </TableHeader>
          <TableBody>
            {subscription.recent_wakes.map((wake) => (
              <TableRow key={wake.id}>
                <TableCell className="text-sm tabular-nums">#{wake.id}</TableCell>
                <TableCell className="text-sm tabular-nums">#{wake.event_id}</TableCell>
                <TableCell>
                  <StatusBadge status={wake.status} />
                </TableCell>
                <TableCell className="text-sm tabular-nums">{wake.attempts}</TableCell>
                <TableCell className="whitespace-nowrap text-xs text-muted-foreground">
                  {formatBeijingTime(wake.created_at)}
                </TableCell>
                <TableCell className="whitespace-nowrap text-xs text-muted-foreground">
                  {wake.run_after ? formatBeijingTime(wake.run_after) : "—"}
                </TableCell>
              </TableRow>
            ))}
          </TableBody>
        </Table>
      )}
    </div>
  );
}

/** 事件类型单选：选项来自 `event-catalog`，前端不硬编类型全集。 */
function EventTypeSelect({
  value,
  onChange,
}: {
  value: string | null;
  onChange: (value: string | null) => void;
}) {
  const [open, setOpen] = useState(false);
  const groups = useMemo(() => {
    const map = new Map<string, typeof EVENT_TYPES>();
    for (const item of EVENT_TYPES) {
      const bucket = map.get(item.group) ?? [];
      bucket.push(item);
      map.set(item.group, bucket);
    }
    return [...map.entries()];
  }, []);

  return (
    <Popover open={open} onOpenChange={setOpen}>
      <PopoverTrigger asChild>
        <Button size="sm" variant="outline" title={value ?? undefined}>
          {value ? eventTypeLabel(value) : "全部事件类型"}
          <ChevronDown className="ml-1 h-3.5 w-3.5" />
        </Button>
      </PopoverTrigger>
      <PopoverContent className="w-64 p-0" align="start">
        <Command>
          <CommandInput placeholder="按事件类型反查订阅者" />
          <CommandList>
            <CommandEmpty>没有匹配的类型</CommandEmpty>
            {groups.map(([group, options]) => (
              <CommandGroup key={group} heading={group}>
                {options.map((option) => (
                  <CommandItem
                    key={option.type}
                    value={option.type}
                    keywords={eventTypeSearchKeywords(option)}
                    onSelect={() => {
                      onChange(option.type);
                      setOpen(false);
                    }}
                  >
                    <Check
                      className={cn(
                        "mr-2 h-3.5 w-3.5",
                        value === option.type ? "opacity-100" : "opacity-0"
                      )}
                    />
                    <span className="flex-1 text-xs">{option.label}</span>
                    <span className="text-[10px] text-muted-foreground">
                      {option.type}
                    </span>
                  </CommandItem>
                ))}
              </CommandGroup>
            ))}
          </CommandList>
        </Command>
        {value ? (
          <div className="border-t p-2">
            <Button
              size="sm"
              variant="ghost"
              onClick={() => {
                onChange(null);
                setOpen(false);
              }}
            >
              全部
            </Button>
          </div>
        ) : null}
      </PopoverContent>
    </Popover>
  );
}

/* -------------------------------- 手动发事件 -------------------------------- */

function PublishDialog({
  open,
  onOpenChange,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
}) {
  const queryClient = useQueryClient();
  const [type, setType] = useState("human.directive");
  const [severity, setSeverity] = useState(0);
  const [subjectType, setSubjectType] = useState("agent");
  const [subjectId, setSubjectId] = useState("");
  const [payload, setPayload] = useState("{}");
  const [dedupeKey, setDedupeKey] = useState("");
  const [confirming, setConfirming] = useState(false);

  const payloadError = useMemo(() => {
    try {
      const parsed = JSON.parse(payload || "{}");
      if (parsed === null || typeof parsed !== "object" || Array.isArray(parsed)) {
        return "payload 必须是 JSON 对象";
      }
      return null;
    } catch {
      return "payload 不是合法 JSON";
    }
  }, [payload]);

  const publish = useMutation({
    mutationFn: (input: AdminPublishEventInput) => publishAdminEvent(input),
    onSuccess: (result) => {
      setConfirming(false);
      onOpenChange(false);
      setSubjectId("");
      setPayload("{}");
      setDedupeKey("");
      toast.success(
        `${result.created ? "已发布" : "事件已存在（dedupe_key 命中），未重复创建"} #${result.event.id}：` +
          `唤醒 ${result.woken_agents.length} 个 agent，跳过 ${result.skipped_agents.length} 个`
      );
      void queryClient.invalidateQueries({ queryKey: ["admin", "events"] });
      void queryClient.invalidateQueries({ queryKey: ["admin", "dead-letters"] });
    },
  });

  const input: AdminPublishEventInput = {
    type,
    severity,
    subject_type: subjectType.trim(),
    subject_id: subjectId.trim(),
    payload: payloadError ? {} : JSON.parse(payload || "{}"),
    dedupe_key: dedupeKey.trim() || undefined,
  };
  const uuidSubject = ["agent", "principal", "user", "account"].includes(input.subject_type);
  const subjectValid = uuidSubject ? isIdentityId(input.subject_id) : input.subject_id !== "";
  const ready = !payloadError && input.subject_type !== "" && subjectValid;

  return (
    <>
      <Dialog open={open} onOpenChange={onOpenChange}>
        <DialogContent className="max-w-lg">
          <DialogHeader>
            <DialogTitle>手动发事件</DialogTitle>
            <DialogDescription>
              以 admin 身份发布，来源记为 admin:&lt;你的 id&gt;；订阅命中与预算照常生效。
            </DialogDescription>
          </DialogHeader>
          <div className="grid grid-cols-2 gap-3">
            <div className="col-span-2 space-y-1.5">
              <Label htmlFor="publish-type">类型</Label>
              <Input
                id="publish-type"
                value={type}
                list="publish-event-types"
                onChange={(event) => setType(event.target.value.trim())}
              />
              <datalist id="publish-event-types">
                {EVENT_TYPES.map((item) => (
                  <option key={item.type} value={item.type} label={item.label} />
                ))}
              </datalist>
            </div>
            <div className="space-y-1.5">
              <Label>级别</Label>
              <div className="flex items-center gap-1">
                {MANUAL_PUBLISH_SEVERITIES.map((value) => (
                  <Button
                    key={value}
                    size="sm"
                    variant={severity === value ? "secondary" : "ghost"}
                    onClick={() => setSeverity(value)}
                  >
                    {labelOf(SEVERITY_LABEL, String(value))}
                  </Button>
                ))}
              </div>
            </div>
            <div className="space-y-1.5">
              <Label htmlFor="publish-dedupe">dedupe_key</Label>
              <Input
                id="publish-dedupe"
                value={dedupeKey}
                placeholder="留空自动生成"
                onChange={(event) => setDedupeKey(event.target.value)}
              />
            </div>
            <div className="space-y-1.5">
              <Label htmlFor="publish-subject-type">subject_type</Label>
              <Input
                id="publish-subject-type"
                value={subjectType}
                onChange={(event) => setSubjectType(event.target.value)}
              />
            </div>
            <div className="space-y-1.5">
              <Label htmlFor="publish-subject-id">subject_id</Label>
              <Input
                id="publish-subject-id"
                value={subjectId}
                aria-invalid={subjectId.trim() !== "" && !subjectValid}
                title={uuidSubject ? "请输入完整 UUID" : undefined}
                onChange={(event) => setSubjectId(event.target.value)}
              />
            </div>
            <div className="col-span-2 space-y-1.5">
              <Label htmlFor="publish-payload">payload</Label>
              <Textarea
                id="publish-payload"
                rows={5}
                className="font-mono text-xs"
                value={payload}
                onChange={(event) => setPayload(event.target.value)}
              />
              {payloadError ? (
                <p className="text-xs text-destructive">{payloadError}</p>
              ) : null}
            </div>
          </div>
          {publish.error ? (
            <p className="text-sm text-destructive">
              {`发布失败：${adminErrorMessage(publish.error)}`}
            </p>
          ) : null}
          <DialogFooter>
            <Button variant="ghost" onClick={() => onOpenChange(false)}>
              取消
            </Button>
            <Button disabled={!ready} onClick={() => setConfirming(true)}>
              发布
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <Dialog open={confirming} onOpenChange={setConfirming}>
        <DialogContent className="max-w-md">
          <DialogHeader>
            <DialogTitle>
              以 {labelOf(SEVERITY_LABEL, String(severity))} 发布{" "}
              {eventTypeLabel(type)}
              <span className="ml-1.5 font-mono text-xs font-normal text-muted-foreground">
                {type}
              </span>
            </DialogTitle>
            <DialogDescription>
              会立刻唤醒订阅该类型的 agent（P0 不受预算裁剪）。
            </DialogDescription>
          </DialogHeader>
          <pre className="max-h-48 overflow-auto rounded-md bg-muted/60 p-2 text-[11px] leading-relaxed">
            {JSON.stringify(
              {
                type,
                severity,
                subject: `${input.subject_type} #${input.subject_id}`,
                dedupe_key: input.dedupe_key ?? null,
                payload: input.payload,
              },
              null,
              2
            )}
          </pre>
          {publish.error ? (
            <p role="alert" className="text-sm text-destructive">
              {`发布失败：${adminErrorMessage(publish.error)}`}
            </p>
          ) : null}
          <DialogFooter>
            <Button variant="ghost" onClick={() => setConfirming(false)}>
              返回
            </Button>
            <Button
              disabled={publish.isPending}
              onClick={() => publish.mutate(input)}
            >
              确认发布
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </>
  );
}

/* ---------------------------------- 小组件 ---------------------------------- */

function SeverityBadge({ severity }: { severity: number }) {
  const variant =
    severity === 0 ? "destructive" : severity === 1 ? "secondary" : "outline";
  return (
    <Badge variant={variant} className="text-[10px] font-normal">
      {labelOf(SEVERITY_LABEL, String(severity))}
    </Badge>
  );
}

function StatusBadge({ status }: { status: string }) {
  const ok = status === "done" || status === "queued" || status === "running";
  return (
    <Badge
      variant={status === "dead" ? "destructive" : "outline"}
      className={cn("text-[10px] font-normal", !ok && "text-muted-foreground")}
    >
      {labelOf(WAKE_STATUS_LABEL, status)}
    </Badge>
  );
}

function DeliveryBadges({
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
          className={cn(
            "text-[10px] font-normal tabular-nums",
            key === "discarded" && "text-muted-foreground"
          )}
        >
          {DELIVERY_BUCKET_LABEL[key]} {count}
        </Badge>
      ))}
    </span>
  );
}

function TypeFilter({
  value,
  onChange,
}: {
  value: string[];
  onChange: (types: string[]) => void;
}) {
  const [open, setOpen] = useState(false);
  const groups = useMemo(() => {
    const map = new Map<string, typeof EVENT_TYPES>();
    for (const item of EVENT_TYPES) {
      const bucket = map.get(item.group) ?? [];
      bucket.push(item);
      map.set(item.group, bucket);
    }
    return [...map.entries()];
  }, []);

  const toggle = (type: string) => {
    onChange(
      value.includes(type) ? value.filter((item) => item !== type) : [...value, type]
    );
  };

  return (
    <Popover open={open} onOpenChange={setOpen}>
      <PopoverTrigger asChild>
        <Button size="sm" variant="outline">
          {value.length === 0 ? "全部类型" : `类型 · ${value.length}`}
          <ChevronDown className="ml-1 h-3.5 w-3.5" />
        </Button>
      </PopoverTrigger>
      <PopoverContent className="w-64 p-0" align="start">
        <Command>
          <CommandInput placeholder="搜索事件类型" />
          <CommandList>
            <CommandEmpty>没有匹配的类型</CommandEmpty>
            {groups.map(([group, options]) => (
              <CommandGroup key={group} heading={group}>
                {options.map((option) => (
                  <CommandItem
                    key={option.type}
                    value={option.type}
                    keywords={eventTypeSearchKeywords(option)}
                    onSelect={() => toggle(option.type)}
                  >
                    <Check
                      className={cn(
                        "mr-2 h-3.5 w-3.5",
                        value.includes(option.type) ? "opacity-100" : "opacity-0"
                      )}
                    />
                    <span className="flex-1 text-xs">{option.label}</span>
                    <span className="text-[10px] text-muted-foreground">
                      {labelOf(SEVERITY_LABEL, String(option.severity))}
                    </span>
                  </CommandItem>
                ))}
              </CommandGroup>
            ))}
          </CommandList>
        </Command>
        {value.length > 0 ? (
          <div className="border-t p-2">
            <Button size="sm" variant="ghost" onClick={() => onChange([])}>
              清空
            </Button>
          </div>
        ) : null}
      </PopoverContent>
    </Popover>
  );
}

function SeverityFilter({
  value,
  onChange,
}: {
  value: number[];
  onChange: (severities: number[]) => void;
}) {
  const toggle = (severity: number) => {
    onChange(
      value.includes(severity)
        ? value.filter((item) => item !== severity)
        : [...value, severity]
    );
  };
  return (
    <div className="flex items-center gap-1">
      {[0, 1, 2].map((severity) => (
        <Button
          key={severity}
          size="sm"
          variant={value.includes(severity) ? "secondary" : "ghost"}
          onClick={() => toggle(severity)}
        >
          {labelOf(SEVERITY_LABEL, String(severity))}
        </Button>
      ))}
    </div>
  );
}

/** 唤醒项状态直接显示中文；死信页复用它。 */
export function WakeStatusLabel({ wake }: { wake: AdminWake }) {
  return <StatusBadge status={wake.status} />;
}
