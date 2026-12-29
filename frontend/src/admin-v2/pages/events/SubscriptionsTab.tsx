/**
 * 订阅页签（设计文档 §5.4）：跨 agent 查看订阅策略、按事件类型反查订阅者、
 * 点开「唤醒记录」抽屉看最近 10 条唤醒。
 *
 * - 事件类型 / 有预算 / 含已删除 agent / 分页全部进 URL；
 * - 不提供订阅写操作（只读排查页）；
 * - 孤儿订阅（agent 行已不存在）默认排除，告知 `orphan_count`。
 */
import * as React from "react";
import { Check, ChevronDown } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Command,
  CommandEmpty,
  CommandGroup,
  CommandInput,
  CommandItem,
  CommandList,
} from "@/components/ui/command";
import {
  Popover,
  PopoverContent,
  PopoverTrigger,
} from "@/components/ui/popover";
import { keepPreviousData } from "@tanstack/react-query";
import {
  getAdminEventSubscription,
  listAdminEventSubscriptions,
  type AdminEventSubscriptionDetail,
  type AdminEventSubscriptionPage,
  type AdminEventSubscriptionRow,
  type AdminWake,
} from "@/lib/admin-api";
import {
  EVENT_TYPES,
  eventTypeDescription,
  eventTypeLabel,
  eventTypeSearchKeywords,
} from "@/lib/event-catalog";
import {
  AGENT_STATUS_LABEL,
  SEVERITY_LABEL,
  WAKE_STATUS_LABEL,
  labelOf,
} from "@/lib/labels";
import { formatBeijingTime } from "@/lib/time";
import { cn } from "@/lib/utils";
import { qk } from "../../api/query-keys";
import { useLiveQuery } from "../../api/use-live-query";
import { useUrlListState } from "../../api/use-url-list-state";
import { AsyncContent } from "../../ui/async-content";
import { DataTable, type DataTableColumn } from "../../ui/data-table";
import { DetailSheet } from "../../ui/detail-sheet";
import { FilterBar } from "../../ui/filter-bar";
import { KeyValueList } from "../../ui/key-value-list";
import { EmptyState, TableSkeleton } from "../../ui/states";
import { StatusBadge, statusToneOf } from "../../ui/status-badge";

const PAGE_SIZE = 50;

const FILTER_KEYS = ["event_type", "has_budget", "include_orphans"] as const;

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
  return entries.length
    ? entries.map(({ label, value: item }) => `${label} ${item}`).join(" · ")
    : "—";
}

/** 通配（`market.*`）用实心 badge 区分，精确类型用描边。 */
function SubscriptionBadge({ pattern }: { pattern: string }) {
  return (
    <Badge
      variant={pattern.includes("*") ? "secondary" : "outline"}
      className="max-w-full gap-1 font-normal"
      title={eventTypeDescription(pattern) || pattern}
    >
      <span className="truncate">{eventTypeLabel(pattern)}</span>
      <span className="font-mono text-[10px] text-muted-foreground">{pattern}</span>
    </Badge>
  );
}

function AgentStatusBadge({ status }: { status: string | null }) {
  if (!status) return null;
  return (
    <StatusBadge tone={statusToneOf(status)}>
      {labelOf(AGENT_STATUS_LABEL, status)}
    </StatusBadge>
  );
}

function AgentIdentity({
  agentId,
  agentName,
}: {
  readonly agentId: string;
  readonly agentName: string | null;
}) {
  return (
    <span className="flex min-w-0 flex-col">
      <span className={cn("truncate font-medium", agentName === null && "opacity-60")}>
        {agentName ?? `#${agentId}`}
      </span>
      {agentName !== null ? (
        <span className="truncate font-mono text-[11px] text-muted-foreground">#{agentId}</span>
      ) : null}
    </span>
  );
}

/** 事件类型单选：选项来自 `event-catalog`，前端不硬编类型全集。 */
function EventTypeLookup({
  value,
  onChange,
}: {
  readonly value: string | null;
  readonly onChange: (value: string | null) => void;
}) {
  const [open, setOpen] = React.useState(false);
  const groups = React.useMemo(() => {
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
        <Button
          type="button"
          size="sm"
          variant="outline"
          className="h-8 gap-1.5 px-2.5 text-xs font-normal"
          aria-label="按事件类型反查订阅者"
          title={value ?? undefined}
        >
          <span className="max-w-40 truncate">
            {value ? eventTypeLabel(value) : "全部事件类型"}
          </span>
          <ChevronDown className="size-3.5" aria-hidden="true" />
        </Button>
      </PopoverTrigger>
      <PopoverContent className="w-72 p-0" align="start">
        <Command>
          <CommandInput
            placeholder="输入类型或中文名筛选"
            aria-label="搜索事件类型"
          />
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
                        "mr-2 size-3.5",
                        value === option.type ? "opacity-100" : "opacity-0",
                      )}
                      aria-hidden="true"
                    />
                    <span className="flex-1 text-xs">{option.label}</span>
                    <span className="font-mono text-[10px] text-muted-foreground">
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
              type="button"
              size="sm"
              variant="ghost"
              aria-label="清除事件类型筛选"
              onClick={() => {
                onChange(null);
                setOpen(false);
              }}
            >
              全部事件类型
            </Button>
          </div>
        ) : null}
      </PopoverContent>
    </Popover>
  );
}

const WAKE_COLUMNS: DataTableColumn<AdminWake>[] = [
  {
    id: "id",
    header: "唤醒",
    cell: (wake) => <span className="tabular-nums">#{wake.id}</span>,
  },
  {
    id: "event",
    header: "事件",
    cell: (wake) => <span className="tabular-nums">#{wake.event_id}</span>,
  },
  {
    id: "status",
    header: "状态",
    cell: (wake) => (
      <StatusBadge tone={statusToneOf(wake.status)}>
        {labelOf(WAKE_STATUS_LABEL, wake.status)}
      </StatusBadge>
    ),
  },
  {
    id: "attempts",
    header: "重试",
    align: "right",
    cell: (wake) => <span className="tabular-nums">{wake.attempts}</span>,
  },
  {
    id: "created_at",
    header: "入队",
    hideOnMobile: true,
    cell: (wake) => (
      <span className="whitespace-nowrap text-xs text-muted-foreground tabular-nums">
        {formatBeijingTime(wake.created_at)}
      </span>
    ),
  },
  {
    id: "run_after",
    header: "计划唤醒",
    hideOnMobile: true,
    cell: (wake) => (
      <span className="whitespace-nowrap text-xs text-muted-foreground tabular-nums">
        {wake.run_after ? formatBeijingTime(wake.run_after) : "—"}
      </span>
    ),
  },
];

export function SubscriptionDetailSheet({
  agentId,
  onOpenChange,
}: {
  readonly agentId: string;
  readonly onOpenChange: (open: boolean) => void;
}) {
  const query = useLiveQuery<AdminEventSubscriptionDetail>({
    queryKey: qk.subscriptions.detail(agentId),
    queryFn: () => getAdminEventSubscription(agentId),
  });

  const detail = query.data;
  const title = detail ? (detail.agent_name ?? `#${detail.agent_id}`) : `Agent #${agentId}`;

  return (
    <DetailSheet
      open
      onOpenChange={onOpenChange}
      width="lg"
      title={title}
      description="订阅策略与最近唤醒"
    >
      <DetailSheet.Body>
        <AsyncContent<AdminEventSubscriptionDetail>
          query={query}
          skeleton={<TableSkeleton rows={5} />}
          empty={{ message: "这个 Agent 还没有订阅记录" }}
        >
          {(subscription) => (
            <>
              <div className="flex flex-wrap items-center gap-2">
                {subscription.agent_name !== null ? (
                  <span className="font-mono text-xs text-muted-foreground">
                    #{subscription.agent_id}
                  </span>
                ) : (
                  <Badge variant="outline" className="font-normal">
                    已删除
                  </Badge>
                )}
                <AgentStatusBadge status={subscription.agent_status} />
                <Badge variant="secondary" className="font-normal">
                  {labelOf(SEVERITY_LABEL, String(subscription.priority))}
                </Badge>
              </div>

              <DetailSheet.Section title={`覆盖 ${subscription.matched_event_types.length} 个事件类型`}>
                {subscription.matched_event_types.length > 0 ? (
                  <div className="flex flex-wrap gap-1.5">
                    {subscription.matched_event_types.map((eventType) => (
                      <Badge
                        key={eventType}
                        variant="outline"
                        className="gap-1 font-normal"
                        title={eventTypeDescription(eventType) || eventType}
                      >
                        <span>{eventTypeLabel(eventType)}</span>
                        <span className="font-mono text-[10px] text-muted-foreground">
                          {eventType}
                        </span>
                      </Badge>
                    ))}
                  </div>
                ) : (
                  <EmptyState inline message="没有覆盖任何事件类型" />
                )}
              </DetailSheet.Section>

              <DetailSheet.Section title="预算与条件">
                <KeyValueList
                  items={[
                    {
                      label: "预算",
                      value: formatConditions(subscription.budget),
                      mono: true,
                    },
                    {
                      label: "条件",
                      value: formatConditions(subscription.where),
                      mono: true,
                    },
                    {
                      label: "级别",
                      value: labelOf(SEVERITY_LABEL, String(subscription.priority)),
                    },
                  ]}
                />
              </DetailSheet.Section>

              <DetailSheet.Section title="最近唤醒">
                <DataTable<AdminWake>
                  columns={WAKE_COLUMNS}
                  rows={subscription.recent_wakes}
                  rowKey={(wake) => String(wake.id)}
                  mobileLayout="scroll"
                  empty={{ message: "还没有唤醒记录" }}
                  unit="条"
                />
              </DetailSheet.Section>
            </>
          )}
        </AsyncContent>
      </DetailSheet.Body>
    </DetailSheet>
  );
}

const COLUMNS: DataTableColumn<AdminEventSubscriptionRow>[] = [
  {
    id: "agent",
    header: "Agent",
    cell: (row) => (
      <span className="flex min-w-0 flex-wrap items-center gap-1.5">
        <AgentIdentity agentId={row.agent_id} agentName={row.agent_name} />
        {row.agent_name === null ? (
          <Badge variant="outline" className="shrink-0 text-[10px] font-normal">
            已删除
          </Badge>
        ) : null}
        <AgentStatusBadge status={row.agent_status} />
      </span>
    ),
  },
  {
    id: "on",
    header: "订阅",
    cell: (row) => {
      const visible = row.on.slice(0, 4);
      return (
        <span className="flex min-w-0 flex-wrap gap-1">
          {visible.map((pattern) => (
            <SubscriptionBadge key={pattern} pattern={pattern} />
          ))}
          {row.on.length > visible.length ? (
            <Badge variant="outline" className="font-normal tabular-nums">
              +{row.on.length - visible.length}
            </Badge>
          ) : null}
          {row.on.length === 0 ? (
            <span className="text-xs text-muted-foreground">—</span>
          ) : null}
        </span>
      );
    },
  },
  {
    id: "priority",
    header: "级别",
    cell: (row) => (
      <Badge variant="secondary" className="whitespace-nowrap font-normal">
        {labelOf(SEVERITY_LABEL, String(row.priority))}
      </Badge>
    ),
  },
  {
    id: "budget",
    header: "预算",
    hideOnMobile: true,
    cell: (row) => {
      const text = formatConditions(row.budget);
      return (
        <span className="block max-w-56 truncate text-xs" title={text}>
          {text}
        </span>
      );
    },
  },
  {
    id: "where",
    header: "条件",
    hideOnMobile: true,
    cell: (row) => {
      const text = formatConditions(row.where);
      return (
        <span className="block max-w-56 truncate text-xs" title={text}>
          {text}
        </span>
      );
    },
  },
];

export function SubscriptionsTab() {
  const { page, filters, hasActiveFilters, setPage, setFilter, reset } =
    useUrlListState({ filterKeys: FILTER_KEYS });
  const [selectedAgentId, setSelectedAgentId] = React.useState<string | null>(null);

  const eventType = filters.event_type?.trim() || undefined;
  const hasBudget = filters.has_budget === "1";
  const includeOrphans = filters.include_orphans === "1";
  const apiQuery = {
    event_type: eventType,
    has_budget: hasBudget ? true : undefined,
    include_orphans: includeOrphans ? true : undefined,
    page,
    page_size: PAGE_SIZE,
  };

  const query = useLiveQuery<AdminEventSubscriptionPage>({
    queryKey: qk.subscriptions.list(apiQuery),
    queryFn: () => listAdminEventSubscriptions(apiQuery),
    placeholderData: keepPreviousData,
    intervalMs: 30000,
  });

  const orphanCount = query.data?.orphan_count ?? 0;
  const active = hasActiveFilters || Boolean(eventType) || hasBudget || includeOrphans;

  return (
    <div className="space-y-4" data-slot="subscriptions-tab">
      <FilterBar
        active={active}
        onReset={reset}
        onRefresh={() => void query.refetch()}
        isRefreshing={query.isFetching}
        facets={
          <EventTypeLookup
            value={eventType ?? null}
            onChange={(next) => setFilter("event_type", next ?? undefined)}
          />
        }
      >
        <Button
          type="button"
          size="sm"
          variant={hasBudget ? "secondary" : "outline"}
          className="h-8 px-2.5 text-xs font-normal"
          aria-pressed={hasBudget}
          onClick={() => setFilter("has_budget", hasBudget ? undefined : "1")}
        >
          有预算
        </Button>
        <Button
          type="button"
          size="sm"
          variant={includeOrphans ? "secondary" : "outline"}
          className="h-8 px-2.5 text-xs font-normal"
          aria-pressed={includeOrphans}
          onClick={() => setFilter("include_orphans", includeOrphans ? undefined : "1")}
        >
          含已删除 agent
        </Button>
      </FilterBar>

      <DataTable<AdminEventSubscriptionRow>
        columns={COLUMNS}
        rows={query.data?.items ?? []}
        rowKey={(row) => row.agent_id}
        isLoading={query.isLoading}
        error={query.error}
        onRetry={() => void query.refetch()}
        page={page}
        pageSize={PAGE_SIZE}
        total={query.data?.total ?? 0}
        onPageChange={setPage}
        onRowClick={(row) => setSelectedAgentId(row.agent_id)}
        getRowAriaLabel={(row) =>
          `查看 ${row.agent_name ?? `已删除 Agent ${row.agent_id}`} 的订阅详情`
        }
        rowActions={(row) => (
          <Button
            type="button"
            variant="ghost"
            size="sm"
            aria-label={`查看 ${row.agent_name ?? `已删除 Agent ${row.agent_id}`} 的订阅详情`}
            onClick={() => setSelectedAgentId(row.agent_id)}
          >
            详情
          </Button>
        )}
        toolbar={
          query.data ? (
            <div className="flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
              <span className="tabular-nums">
                订阅 {query.data.total} 条
              </span>
              {!includeOrphans && orphanCount > 0 ? (
                <span className="tabular-nums">
                  另有 {orphanCount} 条已删除 agent 的订阅（默认排除）
                </span>
              ) : null}
            </div>
          ) : null
        }
        empty={{
          message: active ? "没有 agent 订阅这组条件" : "还没有任何 agent 配置订阅",
          actionLabel: "清除筛选",
          onClear: active ? reset : undefined,
        }}
        caption="订阅列表"
        unit="条"
      />

      {selectedAgentId !== null ? (
        <SubscriptionDetailSheet
          agentId={selectedAgentId}
          onOpenChange={(open) => {
            if (!open) setSelectedAgentId(null);
          }}
        />
      ) : null}
    </div>
  );
}
