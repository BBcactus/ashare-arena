/**
 * 渠道连接 · 外部身份 tab（`?tab=identities`）。
 *
 * 旧页 7 列 + 操作列（信任/取消信任、解除）。写权限 `notification:notification:write`：
 * - 无权限时隐藏写操作并给出可见只读原因；
 * - 信任/取消信任失败在表上方内联 `adminErrorMessage`；
 * - 解除走 `ConfirmDialog`，写清影响面（解除后消息被拒收直到重新配对；会话绑定不受影响），
 *   失败保留弹窗并展示 `adminErrorMessage`。
 */
import { useState } from "react";
import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
  CardHeaderRow,
  CardTitle,
} from "@/components/ui/card";
import {
  deleteAdminChannelIdentity,
  updateAdminChannelIdentity,
  type AdminChannelIdentity,
} from "@/lib/admin-api";
import { adminErrorMessage } from "@/lib/admin-errors";
import { formatBeijingTime } from "@/lib/time";
import { adminInvalidationKeys } from "../../api/invalidate";
import { useAdminMutation } from "../../api/use-admin-mutation";
import { asyncErrorRequestId } from "../../ui/async-content";
import { ConfirmDialog } from "../../ui/confirm-dialog";
import { DataTable, type DataTableColumn } from "../../ui/data-table";
import { ErrorState, UpdatingNotice } from "../../ui/states";
import { StatusBadge } from "../../ui/status-badge";
import {
  CHANNEL_IDENTITY_READONLY_HINT,
  IDENTITY_SOURCE_LABEL,
  identityExternalLabel,
  shortId,
  unlinkIdentityImpact,
  type ChannelPaged,
} from "./channels-model";

export interface IdentitiesTabProps {
  readonly data: ChannelPaged<AdminChannelIdentity> | undefined;
  readonly isLoading: boolean;
  readonly isFetching: boolean;
  readonly error: Error | null;
  readonly staleError: Error | null;
  readonly page: number;
  readonly pageSize: number;
  readonly canWrite: boolean;
  readonly onPageChange: (page: number) => void;
  readonly onRetry: () => void;
  /** 解除确认框打开时通知页面暂停轮询。 */
  readonly onModalOpenChange?: (open: boolean) => void;
}

const COLUMNS: DataTableColumn<AdminChannelIdentity>[] = [
  {
    id: "external",
    header: "外部用户",
    cell: (row) => (
      <span className="break-all text-xs">{identityExternalLabel(row)}</span>
    ),
  },
  {
    id: "provider",
    header: "渠道",
    cell: (row) => (
      <span className="text-xs text-muted-foreground">{row.provider}</span>
    ),
  },
  {
    id: "platform_user",
    header: "平台账号",
    cell: (row) => (
      <span className="text-xs">{row.username ?? shortId(row.user_id)}</span>
    ),
  },
  {
    id: "source",
    header: "来源",
    cell: (row) => (
      <span className="text-xs text-muted-foreground">
        {IDENTITY_SOURCE_LABEL[row.source] ?? row.source}
      </span>
    ),
  },
  {
    id: "trusted",
    header: "信任",
    cell: (row) => (
      <StatusBadge tone={row.trusted ? "success" : "warning"}>
        {row.trusted ? "可信" : "未信任"}
      </StatusBadge>
    ),
  },
  {
    id: "created_at",
    header: "绑定时间",
    cell: (row) => (
      <span className="whitespace-nowrap text-xs tabular-nums text-muted-foreground">
        {formatBeijingTime(row.created_at, { date: true })}
      </span>
    ),
  },
];

export function IdentitiesTab({
  data,
  isLoading,
  isFetching,
  error,
  staleError,
  page,
  pageSize,
  canWrite,
  onPageChange,
  onRetry,
  onModalOpenChange,
}: IdentitiesTabProps) {
  const [pendingUnlink, setPendingUnlink] = useState<AdminChannelIdentity | null>(
    null,
  );

  const trust = useAdminMutation({
    mutationFn: (row: AdminChannelIdentity) =>
      updateAdminChannelIdentity(row.id, { trusted: !row.trusted }),
    invalidates: () => adminInvalidationKeys("channels.updateIdentity"),
    toastOnError: false,
  });

  const unlink = useAdminMutation({
    mutationFn: (row: AdminChannelIdentity) =>
      deleteAdminChannelIdentity(row.id),
    invalidates: () => adminInvalidationKeys("channels.deleteIdentity"),
    toastOnError: false,
    onSuccess: () => {
      setPendingUnlink(null);
      onModalOpenChange?.(false);
    },
  });

  const rows = data?.items ?? [];
  const total = data?.pagination?.total ?? rows.length;
  const trustError = trust.error ? adminErrorMessage(trust.error) : null;

  const openUnlink = (row: AdminChannelIdentity) => {
    unlink.reset();
    setPendingUnlink(row);
    onModalOpenChange?.(true);
  };

  const closeUnlink = () => {
    if (unlink.isPending) return;
    setPendingUnlink(null);
    onModalOpenChange?.(false);
  };

  const rowActions = canWrite
    ? (row: AdminChannelIdentity) => {
        const label = identityExternalLabel(row);
        return (
          <div className="flex justify-end gap-1">
            <Button
              size="sm"
              variant="ghost"
              disabled={trust.isPending}
              aria-label={`${row.trusted ? "取消信任" : "信任"} ${label}`}
              onClick={() => {
                trust.reset();
                trust.mutate(row);
              }}
            >
              {row.trusted ? "取消信任" : "信任"}
            </Button>
            <Button
              size="sm"
              variant="ghost"
              className="text-destructive hover:text-destructive"
              disabled={unlink.isPending}
              aria-label={`解除 ${label}`}
              onClick={() => openUnlink(row)}
            >
              解除
            </Button>
          </div>
        );
      }
    : undefined;

  return (
    <Card data-slot="channels-identities-card">
      <CardHeaderRow>
        <CardTitle>外部身份</CardTitle>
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
            data-slot="channel-identities-readonly"
            className="text-xs text-muted-foreground"
          >
            {CHANNEL_IDENTITY_READONLY_HINT}
          </p>
        ) : null}
        {trustError ? (
          <p
            data-slot="channel-identity-action-error"
            role="alert"
            className="text-xs text-destructive"
          >
            {trustError}
          </p>
        ) : null}
        <DataTable
          columns={COLUMNS}
          rows={rows}
          rowKey={(row) => row.id}
          isLoading={isLoading}
          error={data ? undefined : (error ?? undefined)}
          empty={{ message: "还没有外部身份" }}
          page={page}
          pageSize={pageSize}
          total={total}
          onPageChange={onPageChange}
          onRetry={onRetry}
          mobileLayout="cards"
          getRowAriaLabel={(row) => `外部身份 ${identityExternalLabel(row)}`}
          rowActions={rowActions}
          actionsHeader="操作"
        />
      </CardContent>

      <ConfirmDialog
        open={pendingUnlink !== null}
        onOpenChange={(open) => {
          if (!open) closeUnlink();
        }}
        title="解除身份映射"
        impact={
          pendingUnlink ? unlinkIdentityImpact(pendingUnlink) : ""
        }
        confirmLabel="解除"
        tone="danger"
        pendingLabel="解除中…"
        isPending={unlink.isPending}
        error={unlink.error ? adminErrorMessage(unlink.error) : null}
        onConfirm={() => {
          if (pendingUnlink) unlink.mutate(pendingUnlink);
        }}
      />
    </Card>
  );
}
