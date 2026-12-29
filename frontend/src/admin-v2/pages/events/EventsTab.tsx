/**
 * 事件检索页签（设计文档 §5.4）：搜索 + 可见筛选（类型 / 级别）+「更多筛选」Popover
 * （trace_id / 去重键 / Agent UUID / 时间）。
 *
 * - 筛选与分页全部进 URL（`useUrlListState`），刷新/分享可还原；
 * - Agent UUID 填一半/非法：不发请求、保留旧数据，输入下给 role=alert 提示；
 * - 后端 `event.invalid_filter`（HTTP 400）：切 `InvalidFilterState`，不当作「没有数据」。
 */
import * as React from "react";
import { keepPreviousData } from "@tanstack/react-query";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import {
  listAdminEvents,
  type AdminEventPage,
  type AdminEventQuery,
  type AdminEventRow,
} from "@/lib/admin-api";
import { adminErrorMessage } from "@/lib/admin-errors";
import { EVENT_TYPES } from "@/lib/event-catalog";
import { identityFilterState } from "@/lib/identity-filter";
import {
  EVENT_SUBJECT_LABEL,
  SEVERITY_LABEL,
  formatOrigin,
  labelOf,
} from "@/lib/labels";
import { formatBeijingTime } from "@/lib/time";
import { qk } from "../../api/query-keys";
import type { EventsListFilter } from "../../api/query-keys";
import { useLiveQuery } from "../../api/use-live-query";
import { useUrlListState } from "../../api/use-url-list-state";
import { DataTable, type DataTableColumn } from "../../ui/data-table";
import { Field } from "../../ui/field";
import { FilterBar, MultiSelectFacet } from "../../ui/filter-bar";
import { InvalidFilterState } from "../../ui/states";
import {
  DeliveryBadges,
  EventDetailSheet,
  SeverityBadge,
  displayEventType,
  isInvalidEventFilterError,
} from "./EventDetailSheet";

const PAGE_SIZE = 50;

const FILTER_KEYS = [
  "type",
  "severity",
  "agent",
  "trace_id",
  "dedupe_key",
  "from",
  "to",
] as const;

const TYPE_OPTIONS = EVENT_TYPES.map((option) => ({
  value: option.type,
  label: `${option.group} · ${option.label}`,
}));

const SEVERITY_OPTIONS = [0, 1, 2].map((value) => ({
  value: String(value),
  label: labelOf(SEVERITY_LABEL, String(value)),
}));

function splitList(value: string | undefined): string[] {
  return (value ?? "")
    .split(",")
    .map((item) => item.trim())
    .filter(Boolean);
}

/** `datetime-local` 输入 → 后端接受的 ISO 时刻；空值/非法返回 undefined（不筛）。 */
function toIsoParam(value: string | undefined): string | undefined {
  const raw = (value ?? "").trim();
  if (!raw) return undefined;
  const date = new Date(raw);
  return Number.isNaN(date.getTime()) ? undefined : date.toISOString();
}

export type EventsFilterKey = (typeof FILTER_KEYS)[number];
export type EventsFilterInput = Partial<Record<EventsFilterKey, string>>;

export interface EventsRequest {
  readonly types: string[];
  readonly severities: string[];
  readonly agentRaw: string;
  readonly agentInvalid: boolean;
  /** 非法 UUID 时为 false：不用坏值发请求，保留上次结果。 */
  readonly enabled: boolean;
  /** 缓存 key（含合法 agent 与分页），换筛选/翻页不会命中上一份缓存。 */
  readonly listKey: EventsListFilter;
  readonly apiQuery: AdminEventQuery;
}

/**
 * 把 URL 筛选解析成列表请求（纯函数便于单测）。
 * 非法 Agent UUID：`enabled=false`，且 agent 不进入 listKey/apiQuery（不拿坏值发请求）。
 */
export function buildEventsRequest(
  filters: EventsFilterInput,
  page: number,
): EventsRequest {
  const types = splitList(filters.type);
  const severities = splitList(filters.severity).filter((value) => /^[0-2]$/.test(value));
  const agentRaw = filters.agent ?? "";
  const agentState = identityFilterState(agentRaw);
  const agentInvalid = agentState === "invalid";
  const agentValid = agentState === "valid" ? agentRaw.trim() : undefined;
  const traceId = filters.trace_id?.trim() || undefined;
  const dedupeKey = filters.dedupe_key?.trim() || undefined;
  const fromIso = toIsoParam(filters.from);
  const toIso = toIsoParam(filters.to);

  const listKey: EventsListFilter = {
    type: types.join(","),
    severity: severities.join(","),
    agent: agentValid,
    traceId,
    dedupeKey,
    from: fromIso,
    to: toIso,
    page,
    pageSize: PAGE_SIZE,
  };
  const apiQuery: AdminEventQuery = {
    types: types.length > 0 ? types : undefined,
    severities: severities.length > 0 ? severities.map(Number) : undefined,
    agent: agentValid,
    trace_id: traceId,
    dedupe_key: dedupeKey,
    from: fromIso,
    to: toIso,
    page,
    page_size: PAGE_SIZE,
  };
  return {
    types,
    severities,
    agentRaw,
    agentInvalid,
    enabled: !agentInvalid,
    listKey,
    apiQuery,
  };
}

const COLUMNS: DataTableColumn<AdminEventRow>[] = [
  {
    id: "created_at",
    header: "时间",
    cell: (row) => (
      <span className="whitespace-nowrap tabular-nums">
        {formatBeijingTime(row.created_at, { date: true, seconds: true })}
      </span>
    ),
  },
  {
    id: "type",
    header: "类型",
    cell: (row) => (
      <span className="flex flex-col">
        <span className="font-medium">{displayEventType(row)}</span>
        <span className="font-mono text-[11px] text-muted-foreground">{row.type}</span>
      </span>
    ),
  },
  {
    id: "severity",
    header: "级别",
    cell: (row) => <SeverityBadge severity={row.severity} />,
  },
  {
    id: "subject",
    header: "对象",
    hideOnMobile: true,
    cell: (row) => (
      <span>
        {labelOf(EVENT_SUBJECT_LABEL, row.subject_type)}{" "}
        <span className="whitespace-nowrap font-mono text-xs">#{row.subject_id}</span>
      </span>
    ),
  },
  {
    id: "origin",
    header: "来源",
    hideOnMobile: true,
    cell: (row) => <span className="text-xs text-muted-foreground">{formatOrigin(row.origin)}</span>,
  },
  {
    id: "delivery",
    header: "投递",
    cell: (row) => <DeliveryBadges delivery={row.delivery} />,
  },
];

export interface EventsTabProps {
  /** 从详情跳到「订阅」页签并按事件类型反查订阅者。 */
  readonly onInspectSubscribers: (eventType: string) => void;
  /** 详情抽屉是否显示「重放事件」（需 `event:stream:replay`）；默认 true 供单测直渲染。 */
  readonly canReplay?: boolean;
}

export function EventsTab({ onInspectSubscribers, canReplay = true }: EventsTabProps) {
  const { page, filters, hasActiveFilters, setPage, setFilter, reset } =
    useUrlListState({ filterKeys: FILTER_KEYS });
  const [selectedEventId, setSelectedEventId] = React.useState<number | null>(null);

  const { types, severities, agentRaw, agentInvalid, enabled, listKey, apiQuery } =
    buildEventsRequest(filters, page);

  const query = useLiveQuery<AdminEventPage>({
    queryKey: qk.events.list(listKey),
    queryFn: () => listAdminEvents(apiQuery),
    // 非法 UUID：不发请求；已渲染的旧结果原地保留。
    enabled,
    placeholderData: keepPreviousData,
  });

  const invalidFilter =
    query.error !== null && query.error !== undefined && isInvalidEventFilterError(query.error);

  return (
    <div className="space-y-4" data-slot="events-tab">
      <FilterBar
        keyword={filters.trace_id ?? ""}
        onKeywordChange={(value) => setFilter("trace_id", value || undefined)}
        keywordPlaceholder="搜索 trace_id"
        searchLabel="按 trace_id 搜索事件"
        active={hasActiveFilters}
        onReset={reset}
        onRefresh={() => void query.refetch()}
        isRefreshing={query.isFetching}
        facets={
          <>
            <MultiSelectFacet
              label="类型"
              options={TYPE_OPTIONS}
              selected={types}
              onChange={(next) => setFilter("type", next.length > 0 ? next.join(",") : undefined)}
            />
            <MultiSelectFacet
              label="级别"
              options={SEVERITY_OPTIONS}
              selected={severities}
              onChange={(next) =>
                setFilter("severity", next.length > 0 ? next.join(",") : undefined)
              }
            />
          </>
        }
        moreFilters={
          <>
            <Field label="去重键 dedupe_key" htmlFor="events-filter-dedupe-key">
              <Input
                value={filters.dedupe_key ?? ""}
                onChange={(event) => setFilter("dedupe_key", event.target.value || undefined)}
                placeholder="精确匹配"
                className="h-8 font-mono text-xs md:text-xs"
              />
            </Field>
            <Field
              label="Agent UUID"
              htmlFor="events-filter-agent"
              hint="填完整 UUID 才生效"
              error={agentInvalid ? "请填完整的 Agent UUID，或清空后继续。" : undefined}
            >
              <Input
                value={agentRaw}
                onChange={(event) => setFilter("agent", event.target.value || undefined)}
                placeholder="xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx"
                autoComplete="off"
                spellCheck={false}
                className="h-8 font-mono text-xs md:text-xs"
              />
            </Field>
            <div className="grid grid-cols-2 gap-2">
              <Field label="起始时间" htmlFor="events-filter-from">
                <Input
                  type="datetime-local"
                  value={filters.from ?? ""}
                  onChange={(event) => setFilter("from", event.target.value || undefined)}
                  className="h-8 text-xs md:text-xs"
                />
              </Field>
              <Field label="截止时间" htmlFor="events-filter-to">
                <Input
                  type="datetime-local"
                  value={filters.to ?? ""}
                  onChange={(event) => setFilter("to", event.target.value || undefined)}
                  className="h-8 text-xs md:text-xs"
                />
              </Field>
            </div>
          </>
        }
      />

      {invalidFilter && query.error ? (
        <InvalidFilterState
          message={adminErrorMessage(query.error)}
          hint="调整或清空筛选条件后会自动继续。"
        />
      ) : (
        <DataTable<AdminEventRow>
          columns={COLUMNS}
          rows={query.data?.items ?? []}
          rowKey={(row) => String(row.id)}
          isLoading={query.isLoading}
          error={query.error}
          onRetry={() => void query.refetch()}
          page={page}
          pageSize={PAGE_SIZE}
          total={query.data?.total ?? 0}
          onPageChange={setPage}
          onRowClick={(row) => setSelectedEventId(row.id)}
          getRowAriaLabel={(row) => `事件 #${row.id} ${displayEventType(row)}，查看详情`}
          rowActions={(row) => (
            <Button
              type="button"
              variant="ghost"
              size="sm"
              onClick={() => setSelectedEventId(row.id)}
              aria-label={`查看事件 #${row.id} 详情`}
            >
              详情
            </Button>
          )}
          empty={{
            message: hasActiveFilters ? "没有符合条件的事件" : "还没有事件",
            actionLabel: "清除筛选",
            onClear: hasActiveFilters ? reset : undefined,
          }}
          caption="事件列表"
          unit="条"
        />
      )}

      {selectedEventId !== null ? (
        <EventDetailSheet
          eventId={selectedEventId}
          canReplay={canReplay}
          onOpenChange={(open) => {
            if (!open) setSelectedEventId(null);
          }}
          onInspectSubscribers={(eventType) => {
            setSelectedEventId(null);
            onInspectSubscribers(eventType);
          }}
        />
      ) : null}
    </div>
  );
}

/** 导出给测试：类型筛选可选项与事件类型目录一致（不另造同义词）。 */
export { TYPE_OPTIONS as EVENT_TYPE_FILTER_OPTIONS };
