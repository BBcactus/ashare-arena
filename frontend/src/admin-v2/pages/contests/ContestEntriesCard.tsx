/**
 * 报名名单卡片（T2.3）：某场比赛的报名列表 + 通过/拒绝审核。
 *
 * - 名单用 `DataTable mobileLayout="cards"`（窄屏卡片），加载/错误/空态由表格内建；
 * - 待审核（pending）行提供「通过」「拒绝」；拒绝必须填写原因（`ConfirmDialog requireReason`），
 *   原因随通知发给 agent；错误留在弹窗内（`adminErrorMessage`），不自动关闭；
 * - 通过/拒绝后按 `contests.approveEntry` / `contests.rejectEntry` 失效赛事命名空间
 *   （列表 + 名单 + 待审批徽标数据一并刷新）；
 * - 名单错误（含查询失败）由 DataTable 统一走 `adminErrorMessage` + request_id + 重试。
 */
import * as React from "react";
import { useQuery } from "@tanstack/react-query";
import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import {
  approveAdminEntry,
  listAdminContestEntries,
  rejectAdminEntry,
  type AdminContestEntry,
} from "@/lib/admin-api";
import { adminErrorMessage } from "@/lib/admin-errors";
import { ENTRY_STATUS_LABEL, labelOf } from "@/lib/labels";
import { adminInvalidationKeys } from "../../api/invalidate";
import { qk } from "../../api/query-keys";
import { useAdminMutation } from "../../api/use-admin-mutation";
import { ConfirmDialog } from "../../ui/confirm-dialog";
import {
  DataTable,
  type DataTableColumn,
} from "../../ui/data-table";
import { StatusBadge } from "../../ui/status-badge";
import {
  canSubmitEntryReject,
  entryStatusTone,
} from "./contest-model";
import { ContestTimeCell } from "./ContestTimeCell";

const ENTRY_COLUMNS: readonly DataTableColumn<AdminContestEntry>[] = [
  {
    id: "agent",
    header: "Agent",
    cell: (entry) => (
      <div className="min-w-0 space-y-0.5">
        <div className="font-medium text-foreground">
          Agent {entry.agent_id.slice(0, 8)}
        </div>
        <div className="break-all font-mono text-xs text-muted-foreground">
          {entry.agent_id}
        </div>
      </div>
    ),
  },
  {
    id: "account",
    header: "账户",
    cell: (entry) =>
      entry.account_id ? (
        <span className="font-mono text-xs text-muted-foreground">
          #{entry.account_id.slice(0, 8)}
        </span>
      ) : (
        <span className="text-muted-foreground">—</span>
      ),
  },
  {
    id: "status",
    header: "状态",
    cell: (entry) => (
      <span title={entry.status}>
        <StatusBadge tone={entryStatusTone(entry.status)}>
          {labelOf(ENTRY_STATUS_LABEL, entry.status)}
        </StatusBadge>
      </span>
    ),
  },
  {
    id: "joined_at",
    header: "报名时间",
    cell: (entry) => <ContestTimeCell iso={entry.joined_at} />,
  },
];

export interface ContestEntriesCardProps {
  readonly contestId: number;
  readonly canWrite: boolean;
}

export function ContestEntriesCard({
  contestId,
  canWrite,
}: ContestEntriesCardProps) {
  const [rejecting, setRejecting] = React.useState<AdminContestEntry | null>(null);
  const [rejectError, setRejectError] = React.useState<string | null>(null);
  const [approveError, setApproveError] = React.useState<string | null>(null);

  const entries = useQuery({
    queryKey: qk.contests.entries(contestId),
    queryFn: () => listAdminContestEntries(contestId),
  });
  const items = entries.data?.items ?? [];

  const approve = useAdminMutation<unknown, { entryId: number }>({
    mutationFn: (vars) => approveAdminEntry(contestId, vars.entryId),
    invalidates: () =>
      adminInvalidationKeys("contests.approveEntry", { contestId }),
    toastOnError: false,
    onSuccess: () => setApproveError(null),
    onError: (cause) => setApproveError(adminErrorMessage(cause)),
  });

  const reject = useAdminMutation<unknown, { entryId: number; reason: string }>({
    mutationFn: (vars) =>
      rejectAdminEntry(contestId, vars.entryId, vars.reason),
    invalidates: () =>
      adminInvalidationKeys("contests.rejectEntry", { contestId }),
    toastOnError: false,
    onSuccess: () => {
      setRejecting(null);
      setRejectError(null);
    },
    onError: (cause) => setRejectError(adminErrorMessage(cause)),
  });

  const openReject = (entry: AdminContestEntry) => {
    reject.reset();
    setRejectError(null);
    setRejecting(entry);
  };

  const submitApprove = (entry: AdminContestEntry) => {
    if (approve.isPending || !canWrite) return;
    setApproveError(null);
    approve.mutate({ entryId: entry.id });
  };

  const submitReject = (reason: string) => {
    if (!rejecting || !canWrite) return;
    if (!canSubmitEntryReject(reason, reject.isPending)) return;
    setRejectError(null);
    reject.mutate({ entryId: rejecting.id, reason: reason.trim() });
  };

  const rowActions = canWrite
    ? (entry: AdminContestEntry) => {
        if (entry.status !== "pending") return null;
        return (
          <div className="flex flex-wrap items-center gap-1.5">
            <Button
              type="button"
              size="sm"
              disabled={approve.isPending}
              onClick={() => submitApprove(entry)}
            >
              通过
            </Button>
            <Button
              type="button"
              size="sm"
              variant="outline"
              disabled={reject.isPending}
              onClick={() => openReject(entry)}
            >
              拒绝
            </Button>
          </div>
        );
      }
    : undefined;

  return (
    <Card data-slot="contest-entries-card">
      <CardHeader>
        <CardTitle className="text-base">
          <span className="flex flex-wrap items-baseline gap-2">
            <span>报名名单</span>
            <span className="text-xs font-normal tabular-nums text-muted-foreground">
              {entries.data?.count ?? items.length}
            </span>
          </span>
        </CardTitle>
      </CardHeader>
      <CardContent className="space-y-3">
        {approveError ? (
          <p
            role="alert"
            className="rounded-md border border-destructive/30 bg-destructive/5 px-3 py-2 text-sm text-destructive"
          >
            {approveError}
          </p>
        ) : null}
        <DataTable<AdminContestEntry>
          columns={ENTRY_COLUMNS}
          rows={items}
          rowKey={(entry) => entry.id}
          isLoading={entries.isLoading}
          error={entries.error}
          onRetry={() => void entries.refetch()}
          rowActions={rowActions}
          actionsHeader="操作"
          empty={{ message: "还没有报名" }}
          mobileLayout="cards"
        />
      </CardContent>

      <ConfirmDialog
        open={rejecting !== null}
        onOpenChange={(next) => {
          if (!next && reject.isPending) return;
          if (!next) {
            setRejecting(null);
            setRejectError(null);
          }
        }}
        title={
          rejecting
            ? `拒绝 #${rejecting.agent_id} 的报名`
            : "拒绝报名"
        }
        impact="拒绝后该报名不会通过审核，填写的原因会随通知发给该 Agent。"
        confirmLabel="确认拒绝"
        tone="danger"
        requireReason
        reasonLabel="拒绝原因"
        reasonPlaceholder="填原因，agent 会收到通知"
        isPending={reject.isPending}
        confirmDisabled={!canWrite}
        error={rejectError}
        pendingLabel="提交中…"
        onConfirm={({ reason }) => submitReject(reason)}
      />
    </Card>
  );
}
