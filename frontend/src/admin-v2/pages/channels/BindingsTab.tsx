/**
 * 渠道连接 · 会话绑定 tab（`?tab=bindings`，默认）。
 *
 * 旧页 9 列表格（含操作列）：列保持旧口径，`mobileLayout="cards"` 窄屏降级为卡片（9 列全带）。
 * 会话绑定无写操作；「去配置」是 v2 内链 `/admin-v2/agents/:id?tab=channels`（仅 Agent 目标）。
 */
import { Link } from "react-router";
import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
  CardHeaderRow,
  CardTitle,
} from "@/components/ui/card";
import type { AdminChannelBinding } from "@/lib/admin-api";
import { adminErrorMessage } from "@/lib/admin-errors";
import { formatBeijingTime } from "@/lib/time";
import { v2Path } from "../../paths";
import { asyncErrorRequestId } from "../../ui/async-content";
import { DataTable, type DataTableColumn } from "../../ui/data-table";
import { ErrorState, UpdatingNotice } from "../../ui/states";
import { StatusBadge } from "../../ui/status-badge";
import {
  DIRECTION_LABEL,
  REPLY_MODE_LABEL,
  TARGET_KIND_LABEL,
  bindingExternalLabel,
  shortId,
  type ChannelPaged,
} from "./channels-model";

export interface BindingsTabProps {
  readonly data: ChannelPaged<AdminChannelBinding> | undefined;
  readonly isLoading: boolean;
  readonly isFetching: boolean;
  readonly error: Error | null;
  readonly staleError: Error | null;
  readonly page: number;
  readonly pageSize: number;
  readonly onPageChange: (page: number) => void;
  readonly onRetry: () => void;
}

const COLUMNS: DataTableColumn<AdminChannelBinding>[] = [
  {
    id: "external",
    header: "外部会话",
    cell: (row) => (
      <span className="break-all text-xs">{bindingExternalLabel(row)}</span>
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
    id: "owner",
    header: "归属",
    cell: (row) => (
      <span className="text-xs">
        {row.owner_username ?? shortId(row.owner_user_id)}
      </span>
    ),
  },
  {
    id: "target",
    header: "目标",
    cell: (row) => (
      <span className="inline-flex flex-wrap items-center gap-1 text-xs">
        <span>{TARGET_KIND_LABEL[row.target_kind] ?? row.target_kind}</span>
        <span className="font-mono text-xs text-muted-foreground">
          {shortId(row.target_id)}
        </span>
      </span>
    ),
  },
  {
    id: "direction",
    header: "方向",
    cell: (row) => (
      <span className="text-xs text-muted-foreground">
        {DIRECTION_LABEL[row.direction] ?? row.direction}
      </span>
    ),
  },
  {
    id: "reply_mode",
    header: "回复",
    cell: (row) => (
      <span className="text-xs text-muted-foreground">
        {REPLY_MODE_LABEL[row.reply_mode] ?? row.reply_mode}
      </span>
    ),
  },
  {
    id: "enabled",
    header: "状态",
    cell: (row) => (
      <StatusBadge tone={row.enabled ? "success" : "neutral"}>
        {row.enabled ? "启用" : "停用"}
      </StatusBadge>
    ),
  },
  {
    id: "created_at",
    header: "创建时间",
    cell: (row) => (
      <span className="whitespace-nowrap text-xs tabular-nums text-muted-foreground">
        {formatBeijingTime(row.created_at, { date: true })}
      </span>
    ),
  },
];

export function BindingsTab({
  data,
  isLoading,
  isFetching,
  error,
  staleError,
  page,
  pageSize,
  onPageChange,
  onRetry,
}: BindingsTabProps) {
  const rows = data?.items ?? [];
  const total = data?.pagination?.total ?? rows.length;

  return (
    <Card data-slot="channels-bindings-card">
      <CardHeaderRow>
        <CardTitle>会话绑定</CardTitle>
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
        <DataTable
          columns={COLUMNS}
          rows={rows}
          rowKey={(row) => row.id}
          isLoading={isLoading}
          error={data ? undefined : (error ?? undefined)}
          empty={{ message: "还没有会话绑定" }}
          page={page}
          pageSize={pageSize}
          total={total}
          onPageChange={onPageChange}
          onRetry={onRetry}
          mobileLayout="cards"
          getRowAriaLabel={(row) => `会话绑定 ${bindingExternalLabel(row)}`}
          rowActions={(row) =>
            row.target_kind === "agent" ? (
              <Button size="sm" variant="ghost" asChild>
                <Link
                  to={v2Path(
                    "agent-detail",
                    { agentId: row.target_id },
                    { tab: "channels" },
                  )}
                >
                  去配置
                </Link>
              </Button>
            ) : null
          }
          actionsHeader="操作"
        />
      </CardContent>
    </Card>
  );
}
