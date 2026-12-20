/**
 * 通知通道页（T3.1 / parity #17，路由 `/admin-v2/notifications`）。
 *
 * 结构（从旧 `pages/admin/AdminNotificationsPage.tsx` 迁移，严格按设计文档 §5.4）：
 * 1. `PageHeader`：标题 + 数据新鲜度 + 主操作「发送测试通知」（需 `notification:notification:write`）；
 * 2. `NotificationsStats`：总数/未读 KPI + 按类型/级别/通道 BarList；卡头写明统计口径
 *    （后端 `/stats` 只按 since/until 统计全站，不随收件人/类型/级别/已读/通道筛选变化）；
 * 3. `ChannelsCard`：只读展示通道启用/配置状态；
 * 4. `FilterBar`：可见筛选（类型/级别/已读）+「更多筛选」（收件人 UUID/通道/时间范围）；
 *    筛选全部进 URL；收件人 UUID 填一半即时 `role="alert"` 且暂停列表请求；
 * 5. 列表卡：服务端分页 `DataTable`，行点击打开 `DetailSheet`；刷新失败保留旧行并标「非最新」。
 */
import * as React from "react";
import { keepPreviousData, useQuery } from "@tanstack/react-query";
import { Send } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Select } from "@/components/ui/select";
import {
  adminMeQueryOptions,
  fetchAdminNotificationChannels,
  fetchAdminNotificationStats,
  listAdminNotifications,
  type AdminNotification,
  type AdminNotificationChannel,
  type AdminNotificationPage,
  type AdminNotificationStats,
} from "@/lib/admin-api";
import { qk } from "../../api/query-keys";
import { can } from "../../api/permissions";
import { useLiveQuery } from "../../api/use-live-query";
import { useUrlListState } from "../../api/use-url-list-state";
import { AsyncContent } from "../../ui/async-content";
import { DataTable, type DataTableColumn } from "../../ui/data-table";
import { Field } from "../../ui/field";
import { FilterBar } from "../../ui/filter-bar";
import { LastUpdated } from "../../ui/last-updated";
import { PageHeader } from "../../ui/page-header";
import { InvalidFilterState, TableSkeleton } from "../../ui/states";
import { StatusBadge } from "../../ui/status-badge";
import { ChannelsCard } from "./ChannelsCard";
import { NotificationDetailSheet } from "./NotificationDetailSheet";
import { NotificationsStats } from "./NotificationsStats";
import { TestNotificationDialog } from "./TestNotificationDialog";
import {
  NOTIFICATIONS_FILTER_KEYS,
  NOTIFICATIONS_PAGE_SIZE,
  NOTIFICATIONS_REFRESH_MS,
  READ_FILTER_ALL,
  READ_FILTER_OPTIONS,
  RECIPIENT_HEADER_ERROR,
  SEVERITY_FILTER_ALL,
  SEVERITY_FILTER_OPTIONS,
  buildNotificationsRequest,
  formatNotificationTime,
  invalidFilterCopy,
  listEmptyMessage,
  readFilterValue,
  severityFilterValue,
  severityLabel,
  severityTone,
  statsScopeNote,
} from "./notifications-model";

const LIST_COLUMNS: DataTableColumn<AdminNotification>[] = [
  {
    id: "id",
    header: "ID",
    hideOnMobile: true,
    className: "hidden xl:table-cell",
    cell: (row) => <span className="font-mono text-xs tabular-nums">#{row.id}</span>,
  },
  {
    id: "recipient",
    header: "收件人",
    className: "px-2 xl:px-3",
    cell: (row) => (
      <span
        className="block max-w-[8rem] truncate font-mono text-xs xl:max-w-[12rem]"
        title={`user #${row.recipient_user_id}`}
      >
        {row.recipient_username ?? `#${row.recipient_user_id}`}
      </span>
    ),
  },
  {
    id: "kind",
    header: "类型",
    className: "px-2 xl:px-3",
    cell: (row) => <span title={row.kind}>{row.kind_label}</span>,
  },
  {
    id: "severity",
    header: "级别",
    className: "px-2 xl:px-3",
    cell: (row) => (
      <StatusBadge tone={severityTone(row.severity)} title={`severity ${row.severity}`}>
        {severityLabel(row.severity)}
      </StatusBadge>
    ),
  },
  {
    id: "channel",
    header: "通道",
    hideOnMobile: true,
    className: "hidden xl:table-cell",
    cell: (row) => <span className="font-mono text-xs">{row.channel}</span>,
  },
  {
    id: "title",
    header: "标题",
    className: "px-2 xl:px-3",
    cell: (row) => (
      <span className="block max-w-[11rem] truncate xl:max-w-[320px]" title={row.title}>
        {row.title}
      </span>
    ),
  },
  {
    id: "status",
    header: "状态",
    className: "px-2 xl:px-3",
    cell: (row) => (
      <StatusBadge tone={row.read_at ? "neutral" : "info"}>
        {row.read_at ? "已读" : "未读"}
      </StatusBadge>
    ),
  },
  {
    id: "created_at",
    header: "时间",
    className: "px-2 xl:px-3",
    cell: (row) => (
      <span className="whitespace-nowrap text-xs text-muted-foreground tabular-nums">
        {formatNotificationTime(row.created_at)}
      </span>
    ),
  },
];

function channelFilterOptions(
  channels: readonly AdminNotificationChannel[],
  byChannel: Readonly<Record<string, number>>,
  selected: string | undefined,
): string[] {
  const names: string[] = [];
  for (const channel of channels) {
    if (!names.includes(channel.name)) names.push(channel.name);
  }
  for (const name of Object.keys(byChannel)) {
    if (!names.includes(name)) names.push(name);
  }
  if (selected && !names.includes(selected)) names.push(selected);
  return names;
}

export function NotificationsPage() {
  const { page, filters, hasActiveFilters, setPage, setFilter, reset } =
    useUrlListState({ filterKeys: NOTIFICATIONS_FILTER_KEYS });
  const [selected, setSelected] = React.useState<AdminNotification | null>(null);
  const [testOpen, setTestOpen] = React.useState(false);

  const me = useQuery(adminMeQueryOptions);
  const canWrite = can(me.data ?? null, "notification:notification:write");

  const request = buildNotificationsRequest(filters, page);
  const invalidFilter = invalidFilterCopy(request);

  const stats = useLiveQuery<AdminNotificationStats>({
    queryKey: qk.notifications.stats(request.statsFilter),
    queryFn: () => fetchAdminNotificationStats(request.statsFilter),
    intervalMs: NOTIFICATIONS_REFRESH_MS,
    // 时间范围倒挂时统计也暂停；收件人 UUID 非法不影响统计（统计不按收件人筛）。
    enabled: !request.timeRangeInvalid,
  });

  const channels = useLiveQuery<{ channels: AdminNotificationChannel[] }>({
    queryKey: qk.notifications.channels(),
    queryFn: () => fetchAdminNotificationChannels(),
    intervalMs: NOTIFICATIONS_REFRESH_MS,
  });

  const list = useLiveQuery<AdminNotificationPage>({
    queryKey: qk.notifications.list(request.listKey),
    queryFn: () => listAdminNotifications(request.apiQuery),
    intervalMs: NOTIFICATIONS_REFRESH_MS,
    paused: testOpen,
    enabled: request.enabled,
    placeholderData: keepPreviousData,
  });

  const statsScope = statsScopeNote(request.statsFilter);
  const kindOptions = Object.entries(stats.data?.kind_labels ?? {});
  if (filters.kind && !kindOptions.some(([value]) => value === filters.kind)) {
    kindOptions.push([filters.kind, filters.kind]);
  }
  const channelOptions = channelFilterOptions(
    channels.data?.channels ?? [],
    stats.data?.by_channel ?? {},
    filters.channel,
  );

  return (
    <div className="space-y-4" data-slot="notifications-page">
      <PageHeader
        title="通知通道"
        purpose="站内通知记录、各通道配置与测试通知发送。"
        lastUpdated={
          <LastUpdated
            dataUpdatedAt={list.dataUpdatedAt ?? 0}
            isFetching={list.isFetching}
            intervalMs={NOTIFICATIONS_REFRESH_MS}
            onRefresh={() => {
              void list.refetch();
            }}
          />
        }
        actions={
          canWrite ? (
            <Button type="button" onClick={() => setTestOpen(true)}>
              <Send aria-hidden="true" />
              发送测试通知
            </Button>
          ) : null
        }
      />

      {!canWrite && me.data ? (
        <p
          data-slot="notifications-readonly-notice"
          className="text-sm text-muted-foreground"
        >
          当前管理员缺少写权限（notification:notification:write），只能查看通知与通道配置。
        </p>
      ) : null}

      <NotificationsStats query={stats} scopeNote={statsScope} />

      <ChannelsCard query={channels} />

      <FilterBar
        facets={
          <>
            <Select
              aria-label="按类型筛选"
              value={filters.kind ?? ""}
              onChange={(event) => setFilter("kind", event.target.value || undefined)}
              className="h-8 w-full text-xs sm:w-[132px]"
            >
              <option value="">全部类型</option>
              {kindOptions.map(([value, label]) => (
                <option key={value} value={value}>
                  {label}
                </option>
              ))}
            </Select>
            <Select
              aria-label="按级别筛选"
              value={severityFilterValue(filters.severity)}
              onChange={(event) =>
                setFilter(
                  "severity",
                  event.target.value === SEVERITY_FILTER_ALL ? undefined : event.target.value,
                )
              }
              className="h-8 w-full text-xs sm:w-[120px]"
            >
              {SEVERITY_FILTER_OPTIONS.map((option) => (
                <option key={option.value} value={option.value}>
                  {option.label}
                </option>
              ))}
            </Select>
            <Select
              aria-label="按已读状态筛选"
              value={readFilterValue(filters.read)}
              onChange={(event) =>
                setFilter(
                  "read",
                  event.target.value === READ_FILTER_ALL ? undefined : event.target.value,
                )
              }
              className="h-8 w-full text-xs sm:w-[104px]"
            >
              {READ_FILTER_OPTIONS.map((option) => (
                <option key={option.value} value={option.value}>
                  {option.label}
                </option>
              ))}
            </Select>
          </>
        }
        moreFilters={
          <>
            <Field
              label="收件人 UUID"
              htmlFor="notifications-filter-recipient"
              error={request.recipientInvalid ? RECIPIENT_HEADER_ERROR : undefined}
            >
              <Input
                value={filters.recipient ?? ""}
                onChange={(event) => setFilter("recipient", event.target.value || undefined)}
                placeholder="xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx"
                autoComplete="off"
                spellCheck={false}
                className="h-8 font-mono text-xs md:text-xs"
              />
            </Field>
            <Field label="通道" htmlFor="notifications-filter-channel">
              <Select
                id="notifications-filter-channel"
                value={filters.channel ?? ""}
                onChange={(event) => setFilter("channel", event.target.value || undefined)}
                className="h-8 text-xs"
              >
                <option value="">全部通道</option>
                {channelOptions.map((name) => (
                  <option key={name} value={name}>
                    {name}
                  </option>
                ))}
              </Select>
            </Field>
            <div className="grid grid-cols-2 gap-2">
              <Field label="起始时间" htmlFor="notifications-filter-since">
                <Input
                  type="datetime-local"
                  value={filters.since ?? ""}
                  onChange={(event) => setFilter("since", event.target.value || undefined)}
                  className="h-8 min-w-0 text-xs md:text-xs"
                />
              </Field>
              <Field label="截止时间" htmlFor="notifications-filter-until">
                <Input
                  type="datetime-local"
                  value={filters.until ?? ""}
                  onChange={(event) => setFilter("until", event.target.value || undefined)}
                  className="h-8 min-w-0 text-xs md:text-xs"
                />
              </Field>
            </div>
          </>
        }
        active={hasActiveFilters}
        onReset={reset}
        onRefresh={() => {
          void list.refetch();
        }}
        isRefreshing={list.isFetching}
      />

      <Card data-slot="notifications-list-card">
        <CardHeader>
          <CardTitle as="h2" className="flex flex-wrap items-baseline gap-x-1.5">
            <span>通知列表</span>
            {list.data ? (
              <span
                data-slot="notifications-list-total"
                className="text-xs font-normal text-muted-foreground tabular-nums"
              >
                共 {list.data.total} 条
              </span>
            ) : null}
          </CardTitle>
        </CardHeader>
        <CardContent>
          {invalidFilter ? (
            <InvalidFilterState
              message={invalidFilter.message}
              hint={invalidFilter.hint}
            />
          ) : (
            <AsyncContent
              query={list}
              empty={{
                predicate: (pageData) => pageData.items.length === 0,
                message: listEmptyMessage(hasActiveFilters),
                actionLabel: "清除筛选",
                onClear: hasActiveFilters ? reset : undefined,
              }}
              skeleton={<TableSkeleton rows={8} />}
            >
              {(pageData) => (
                <DataTable<AdminNotification>
                  columns={LIST_COLUMNS}
                  rows={pageData.items}
                  rowKey={(row) => row.id}
                  caption="通知列表"
                  page={page}
                  pageSize={NOTIFICATIONS_PAGE_SIZE}
                  total={pageData.total}
                  unit="条"
                  onPageChange={setPage}
                  onRowClick={(row) => setSelected(row)}
                  getRowAriaLabel={(row) => `查看通知 #${row.id} ${row.title}`}
                  getRowAriaHasPopup={() => "dialog"}
                />
              )}
            </AsyncContent>
          )}
        </CardContent>
      </Card>

      <NotificationDetailSheet
        notification={selected}
        onOpenChange={(open) => {
          if (!open) setSelected(null);
        }}
      />
      <TestNotificationDialog open={testOpen} onOpenChange={setTestOpen} />
    </div>
  );
}

export default NotificationsPage;
