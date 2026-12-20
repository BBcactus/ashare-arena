/**
 * 渠道连接 · 投递 tab（`?tab=deliveries`）。
 *
 * 旧页 7 列 + 操作列（仅 `retryable` 行给「重投」）与两个筛选（渠道 / 状态，走 URL `?provider=&status=`，
 * 变筛选重置 `page=1`）。写权限 `notification:notification:write`：
 * - 无权限时不给操作列并展示可见只读原因；
 * - 重投失败在表上方内联 `adminErrorMessage`，提交中该行按钮「重投中…」并锁定。
 */
import { useState } from "react";
import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
  CardHeaderRow,
  CardTitle,
} from "@/components/ui/card";
import { SegmentedControl } from "@/components/ui/segmented-control";
import {
  retryAdminChannelDelivery,
  type AdminChannelDelivery,
} from "@/lib/admin-api";
import { adminErrorMessage } from "@/lib/admin-errors";
import { formatBeijingTime } from "@/lib/time";
import { adminInvalidationKeys } from "../../api/invalidate";
import { useAdminMutation } from "../../api/use-admin-mutation";
import { asyncErrorRequestId } from "../../ui/async-content";
import { DataTable, type DataTableColumn } from "../../ui/data-table";
import { ErrorState, UpdatingNotice } from "../../ui/states";
import { StatusBadge } from "../../ui/status-badge";
import {
  CHANNEL_DELIVERY_READONLY_HINT,
  DELIVERY_PROVIDER_OPTIONS,
  DELIVERY_STATUS_LABEL,
  DELIVERY_STATUS_OPTIONS,
  deliveryReason,
  deliveryStatusTone,
  type ChannelPaged,
  type DeliveryProviderFilter,
  type DeliveryStatusFilter,
} from "./channels-model";

export interface DeliveriesTabProps {
  readonly data: ChannelPaged<AdminChannelDelivery> | undefined;
  readonly isLoading: boolean;
  readonly isFetching: boolean;
  readonly error: Error | null;
  readonly staleError: Error | null;
  readonly page: number;
  readonly pageSize: number;
  readonly provider: DeliveryProviderFilter;
  readonly status: DeliveryStatusFilter;
  readonly hasActiveFilters: boolean;
  readonly canWrite: boolean;
  readonly onProviderChange: (value: DeliveryProviderFilter) => void;
  readonly onStatusChange: (value: DeliveryStatusFilter) => void;
  readonly onClearFilters: () => void;
  readonly onPageChange: (page: number) => void;
  readonly onRetry: () => void;
}

const COLUMNS: DataTableColumn<AdminChannelDelivery>[] = [
  {
    id: "event",
    header: "事件",
    cell: (row) => (
      <span className="inline-flex flex-wrap items-center gap-1 text-xs">
        <span>{row.event_type ?? "—"}</span>
        <span className="font-mono text-muted-foreground">
          #{row.event_id}
        </span>
      </span>
    ),
  },
  {
    id: "consumer",
    header: "消费者",
    cell: (row) => (
      <span className="inline-flex flex-wrap items-center gap-1 text-xs">
        <span className="text-muted-foreground">{row.provider}</span>
        <span className="break-all font-mono text-muted-foreground">
          {row.consumer_id}
        </span>
      </span>
    ),
  },
  {
    id: "status",
    header: "状态",
    cell: (row) => (
      <StatusBadge tone={deliveryStatusTone(row.status)}>
        {DELIVERY_STATUS_LABEL[row.status] ?? row.status}
      </StatusBadge>
    ),
  },
  {
    id: "reason",
    header: "原因",
    cell: (row) => (
      <span className="break-all text-xs text-muted-foreground">
        {deliveryReason(row) ?? "—"}
      </span>
    ),
  },
  {
    id: "attempts",
    header: "尝试",
    cell: (row) => (
      <span className="whitespace-nowrap text-xs tabular-nums text-muted-foreground">
        {`${row.attempts}/${row.max_attempts}`}
      </span>
    ),
  },
  {
    id: "created_at",
    header: "时间",
    cell: (row) => (
      <span className="whitespace-nowrap text-xs tabular-nums text-muted-foreground">
        {formatBeijingTime(row.created_at, { date: true, seconds: true })}
      </span>
    ),
  },
];

export function DeliveriesTab({
  data,
  isLoading,
  isFetching,
  error,
  staleError,
  page,
  pageSize,
  provider,
  status,
  hasActiveFilters,
  canWrite,
  onProviderChange,
  onStatusChange,
  onClearFilters,
  onPageChange,
  onRetry,
}: DeliveriesTabProps) {
  const [pendingId, setPendingId] = useState<number | null>(null);

  const retry = useAdminMutation({
    mutationFn: (row: AdminChannelDelivery) =>
      retryAdminChannelDelivery(row.id),
    invalidates: () => adminInvalidationKeys("channels.retryDelivery"),
    toastOnError: false,
    onSuccess: () => setPendingId(null),
    onError: () => setPendingId(null),
  });

  const rows = data?.items ?? [];
  const total = data?.pagination?.total ?? rows.length;
  const retryError = retry.error ? adminErrorMessage(retry.error) : null;

  const handleRetry = (row: AdminChannelDelivery) => {
    retry.reset();
    setPendingId(row.id);
    retry.mutate(row);
  };

  const toolbar = (
    <>
      <div role="group" aria-label="按渠道筛选">
        <SegmentedControl
          options={DELIVERY_PROVIDER_OPTIONS}
          value={provider}
          onValueChange={onProviderChange}
        />
      </div>
      <div role="group" aria-label="按状态筛选">
        <SegmentedControl
          options={DELIVERY_STATUS_OPTIONS}
          value={status}
          onValueChange={onStatusChange}
        />
      </div>
    </>
  );

  const rowActions = canWrite
    ? (row: AdminChannelDelivery) =>
        row.retryable ? (
          <Button
            size="sm"
            variant="outline"
            disabled={pendingId !== null}
            onClick={() => handleRetry(row)}
          >
            {pendingId === row.id ? "重投中…" : "重投"}
          </Button>
        ) : null
    : undefined;

  return (
    <Card data-slot="channels-deliveries-card">
      <CardHeaderRow>
        <CardTitle>投递记录</CardTitle>
        {staleError ? <StatusBadge tone="warning">非最新</StatusBadge> : null}
      </CardHeaderRow>
      <CardContent className="space-y-3">
        {staleError ? (
          <ErrorState
            inline
            message={adminErrorMessage(staleError)}
            requestId={asyncErrorRequestId(staleError)}
            onRetry={onRetry}
          />
        ) : null}
        {isFetching && data && !staleError ? <UpdatingNotice /> : null}
        {!canWrite ? (
          <p
            data-slot="channel-deliveries-readonly"
            className="text-xs text-muted-foreground"
          >
            {CHANNEL_DELIVERY_READONLY_HINT}
          </p>
        ) : null}
        {retryError ? (
          <p
            data-slot="channel-delivery-action-error"
            role="alert"
            className="text-xs text-destructive"
          >
            {retryError}
          </p>
        ) : null}
        <DataTable
          columns={COLUMNS}
          rows={rows}
          rowKey={(row) => row.id}
          isLoading={isLoading}
          error={data ? undefined : (error ?? undefined)}
          empty={{
            message: hasActiveFilters
              ? "没有符合筛选的投递记录"
              : "还没有投递记录",
            onClear: hasActiveFilters ? onClearFilters : undefined,
          }}
          page={page}
          pageSize={pageSize}
          total={total}
          onPageChange={onPageChange}
          onRetry={onRetry}
          mobileLayout="cards"
          toolbar={toolbar}
          getRowAriaLabel={(row) => `投递 #${row.event_id} ${row.provider}`}
          rowActions={rowActions}
          actionsHeader="操作"
        />
      </CardContent>
    </Card>
  );
}
