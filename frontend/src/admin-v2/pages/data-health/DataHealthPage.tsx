/**
 * 管理后台 v2 · 数据健康（T1.5，parity #14）。
 *
 * 旧页 `pages/admin/AdminDataHealthPage.tsx`（819 行）的 v2 重写，口径对齐：
 * - 报告头：as_of / 最近交易日 / 修复全部 / 重新检查 / LastUpdated（30s 轮询）；
 * - 摘要 3 数字（正常/告警/异常）带口径 hint，按表计数；
 * - 异常列表（可归档孤儿资金账户）、表新鲜度矩阵（缺省卡片降级）、采集缺口（近 7 日）；
 * - 修复先 dry_run 出计划，确认后才 apply；结果留存可回看；归档先预览再确认。
 *
 * 本页不新增/不改修复接口与巡检逻辑：只调用 `/admin/data-health*` 现有接口。
 * 权限：读 `config:param:read`（路由守卫），写/修复/归档 `config:param:write`（本页守卫）。
 */
import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Loader2, RefreshCw, Wrench } from "lucide-react";
import type { ReactNode } from "react";
import type {
  AdminArchiveResult,
  AdminDataHealthReport,
  AdminRepairAllResult,
  AdminRepairOutcome,
  AdminRepairResult,
  AdminSkippedRepair,
} from "@/lib/admin-api";
import {
  adminMeQueryOptions,
  archiveOrphanAccount,
  getAdminDataHealth,
  repairAllDataHealth,
  repairDataHealth,
} from "@/lib/admin-api";
import { adminErrorMessage } from "@/lib/admin-errors";
import type { AccountId } from "@/lib/identity-ids";
import { formatBeijingTime } from "@/lib/time";
import { cn } from "@/lib/utils";
import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import { adminInvalidationKeys } from "../../api/invalidate";
import { can } from "../../api/permissions";
import { qk } from "../../api/query-keys";
import { useAdminMutation } from "../../api/use-admin-mutation";
import { useLiveQuery } from "../../api/use-live-query";
import { AsyncContent } from "../../ui/async-content";
import { ConfirmDialog } from "../../ui/confirm-dialog";
import { LastUpdated } from "../../ui/last-updated";
import { PageHeader } from "../../ui/page-header";
import { CardSkeleton, ErrorState, TableSkeleton } from "../../ui/states";
import { StatusBadge } from "../../ui/status-badge";
import { AnomaliesCard } from "./anomalies-card";
import { ArchiveImpact } from "./archive-impact";
import { FreshnessCard } from "./freshness-card";
import { DATA_HEALTH_POLL_INTERVAL_MS, repairableTables } from "./model";
import { RepairOutcomeList, RepairSkippedList } from "./repair-outcome-list";
import { RepairResultCard } from "./repair-result-card";
import { SourceGapsCard } from "./source-gaps-card";
import { SummaryKpis } from "./summary-kpis";

type RepairMode = "dry_run" | "apply";

interface RepairPlanDialogState {
  readonly tables: readonly string[];
  readonly all: boolean;
  readonly outcomes: readonly AdminRepairOutcome[];
  readonly skipped: readonly AdminSkippedRepair[];
}

interface RepairResultState {
  readonly outcomes: readonly AdminRepairOutcome[];
  readonly skipped: readonly AdminSkippedRepair[];
}

interface ArchiveDialogState {
  readonly accountId: AccountId;
  readonly result: AdminArchiveResult;
}

interface ActionErrorState {
  readonly message: string;
  readonly retry: () => void;
}

function ReportSkeleton() {
  return (
    <div data-slot="data-health-report-skeleton" className="space-y-6">
      <CardSkeleton cards={3} />
      <Card>
        <CardContent className="space-y-2 p-4">
          <TableSkeleton rows={3} />
        </CardContent>
      </Card>
      <Card>
        <CardContent className="space-y-2 p-4">
          <TableSkeleton rows={6} />
        </CardContent>
      </Card>
    </div>
  );
}

export function DataHealthPage() {
  const [planDialog, setPlanDialog] = useState<RepairPlanDialogState | null>(
    null,
  );
  const [dialogError, setDialogError] = useState<string | null>(null);
  const [actionResult, setActionResult] = useState<RepairResultState | null>(
    null,
  );
  const [archiveDialog, setArchiveDialog] =
    useState<ArchiveDialogState | null>(null);
  const [archiveError, setArchiveError] = useState<string | null>(null);
  const [actionError, setActionError] = useState<ActionErrorState | null>(
    null,
  );

  const adminMe = useQuery(adminMeQueryOptions);
  const canWrite = can(adminMe.data, "config:param:write");
  const pollingPaused = planDialog !== null || archiveDialog !== null;

  const report = useLiveQuery<AdminDataHealthReport>({
    queryKey: qk.dataHealth.overview(),
    queryFn: getAdminDataHealth,
    intervalMs: DATA_HEALTH_POLL_INTERVAL_MS,
    paused: pollingPaused,
  });

  const repairMutation = useAdminMutation<
    AdminRepairResult,
    { tables: string[]; mode: RepairMode }
  >({
    mutationFn: ({ tables, mode }) => repairDataHealth(tables, mode),
    invalidates: (_variables, data) =>
      data.mode === "apply" ? adminInvalidationKeys("dataHealth.repair") : [],
    successToast: (_variables, data) =>
      data.mode === "apply" ? "修复已执行，看板已刷新" : "",
    toastOnError: false,
  });

  const repairAllMutation = useAdminMutation<
    AdminRepairAllResult,
    { mode: RepairMode }
  >({
    mutationFn: ({ mode }) => repairAllDataHealth(mode),
    invalidates: (_variables, data) =>
      data.mode === "apply"
        ? adminInvalidationKeys("dataHealth.repairAll")
        : [],
    successToast: (_variables, data) =>
      data.mode === "apply" ? "修复已执行，看板已刷新" : "",
    toastOnError: false,
  });

  const archivePreviewMutation = useAdminMutation<
    AdminArchiveResult,
    { accountId: AccountId }
  >({
    mutationFn: ({ accountId }) => archiveOrphanAccount(accountId, true),
    invalidates: () => [],
    toastOnError: false,
  });

  const archiveApplyMutation = useAdminMutation<
    AdminArchiveResult,
    { accountId: AccountId }
  >({
    mutationFn: ({ accountId }) => archiveOrphanAccount(accountId, false),
    invalidates: (variables, data) =>
      data.applied
        ? adminInvalidationKeys("dataHealth.archiveOrphanAccount", {
            accountId: variables.accountId,
          })
        : [],
    successToast: (_variables, data) =>
      data.applied ? "已归档该账户，看板已刷新" : "",
    toastOnError: false,
  });

  const repairBusy = repairMutation.isPending || repairAllMutation.isPending;
  const planLoading =
    (repairMutation.isPending && repairMutation.variables?.mode === "dry_run") ||
    (repairAllMutation.isPending &&
      repairAllMutation.variables?.mode === "dry_run");
  const applyPending =
    (repairMutation.isPending && repairMutation.variables?.mode === "apply") ||
    (repairAllMutation.isPending && repairAllMutation.variables?.mode === "apply");
  const archivePreviewPending = archivePreviewMutation.isPending;
  const archiveApplyPending = archiveApplyMutation.isPending;
  const archiveBusy = archivePreviewPending || archiveApplyPending;

  const repairable = report.data ? repairableTables(report.data.tables) : [];

  const startRepair = (tables: readonly string[], all: boolean) => {
    if (tables.length === 0) return;
    setActionError(null);
    const onPlan = (
      outcomes: readonly AdminRepairOutcome[],
      skipped: readonly AdminSkippedRepair[],
    ) => {
      setDialogError(null);
      setPlanDialog({ tables, all, outcomes, skipped });
    };
    const onPlanError = (error: unknown) => {
      setActionError({
        message: adminErrorMessage(error),
        retry: () => startRepair(tables, all),
      });
    };
    if (all) {
      repairAllMutation.mutate(
        { mode: "dry_run" },
        {
          onSuccess: (data) => onPlan(data.outcomes, data.skipped),
          onError: onPlanError,
        },
      );
      return;
    }
    repairMutation.mutate(
      { tables: [...tables], mode: "dry_run" },
      {
        onSuccess: (data) => onPlan(data.outcomes, []),
        onError: onPlanError,
      },
    );
  };

  const applyRepair = () => {
    if (!planDialog) return;
    const current = planDialog;
    setDialogError(null);
    const onApplyError = (error: unknown) => {
      setDialogError(adminErrorMessage(error));
    };
    if (current.all) {
      repairAllMutation.mutate(
        { mode: "apply" },
        {
          onSuccess: (data) => {
            setActionResult({ outcomes: data.outcomes, skipped: data.skipped });
            setPlanDialog(null);
          },
          onError: onApplyError,
        },
      );
      return;
    }
    repairMutation.mutate(
      { tables: [...current.tables], mode: "apply" },
      {
        onSuccess: (data) => {
          setActionResult({ outcomes: data.outcomes, skipped: [] });
          setPlanDialog(null);
        },
        onError: onApplyError,
      },
    );
  };

  const inspectAccount = (accountId: AccountId) => {
    setActionError(null);
    setArchiveError(null);
    archivePreviewMutation.mutate(
      { accountId },
      {
        onSuccess: (result) => {
          setArchiveDialog({ accountId, result });
        },
        onError: (error) => {
          setActionError({
            message: adminErrorMessage(error),
            retry: () => inspectAccount(accountId),
          });
        },
      },
    );
  };

  const confirmArchive = () => {
    if (!archiveDialog) return;
    const { accountId } = archiveDialog;
    setArchiveError(null);
    archiveApplyMutation.mutate(
      { accountId },
      {
        onSuccess: (result) => {
          if (result.applied) {
            setArchiveDialog(null);
          } else {
            setArchiveDialog({ accountId, result });
          }
        },
        onError: (error) => {
          setArchiveError(adminErrorMessage(error));
        },
      },
    );
  };

  const readOnlyBadge = canWrite ? undefined : (
    <StatusBadge tone="neutral">
      {adminMe.isError
        ? "只读 · 管理员权限加载失败"
        : adminMe.isLoading
          ? "只读 · 权限校验中"
          : "只读 · 缺 config:param:write 权限"}
    </StatusBadge>
  );

  // 重新检查是只读刷新（GET），只读管理员也要能用；写操作才按 config:param:write 收口。
  const headerActions: ReactNode = (
    <>
      {canWrite && repairable.length > 0 ? (
        <Button
          type="button"
          disabled={repairBusy}
          aria-busy={repairBusy || undefined}
          onClick={() =>
            startRepair(
              repairable.map((table) => table.table),
              true,
            )
          }
        >
          {repairBusy ? (
            <Loader2 className="size-4 animate-spin" aria-hidden="true" />
          ) : (
            <Wrench className="size-4" aria-hidden="true" />
          )}
          修复全部
          <span className="tabular-nums">{repairable.length}</span>
        </Button>
      ) : null}
      <Button
        type="button"
        variant="outline"
        disabled={report.isFetching}
        aria-busy={report.isFetching || undefined}
        onClick={() => void report.refetch()}
      >
        <RefreshCw
          className={cn("size-4", report.isFetching && "animate-spin")}
          aria-hidden="true"
        />
        重新检查
      </Button>
    </>
  );

  const reportMeta = report.data ? (
    <span
      data-slot="data-health-report-meta"
      className="text-xs tabular-nums text-muted-foreground"
    >
      {formatBeijingTime(report.data.as_of, { date: true, seconds: true })} ·
      最近交易日 {report.data.latest_trade_date}
    </span>
  ) : null;

  return (
    <div data-slot="admin-data-health-page" className="space-y-6">
      <PageHeader
        title="数据健康"
        badges={readOnlyBadge}
        actions={headerActions}
        lastUpdated={
          <>
            {reportMeta}
            <LastUpdated
              dataUpdatedAt={report.lastUpdatedAt}
              isFetching={report.isFetching}
              onRefresh={() => void report.refetch()}
              intervalMs={DATA_HEALTH_POLL_INTERVAL_MS}
            />
          </>
        }
      />

      {planLoading ? (
        <p
          data-slot="data-health-action-status"
          role="status"
          aria-live="polite"
          className="flex items-center gap-1.5 text-xs text-muted-foreground"
        >
          <Loader2 className="size-3.5 animate-spin" aria-hidden="true" />
          正在读取修复计划…
        </p>
      ) : null}

      {actionError ? (
        <ErrorState
          message={actionError.message}
          onRetry={actionError.retry}
          inline
          className="rounded-md border px-3 py-2"
        />
      ) : null}

      {actionResult ? (
        <RepairResultCard
          result={actionResult}
          onDismiss={() => setActionResult(null)}
        />
      ) : null}

      <AsyncContent
        query={report}
        skeleton={<ReportSkeleton />}
        className="space-y-6"
      >
        {(data) => (
          <>
            <SummaryKpis summary={data.summary} />
            <AnomaliesCard
              anomalies={data.anomalies}
              canWrite={canWrite}
              archiveBusy={archiveBusy}
              onArchive={inspectAccount}
            />
            <FreshnessCard
              tables={data.tables}
              canWrite={canWrite}
              repairBusy={repairBusy}
              onRepairTable={(table) => startRepair([table], false)}
            />
          </>
        )}
      </AsyncContent>

      <SourceGapsCard paused={pollingPaused} />

      <ConfirmDialog
        open={planDialog !== null}
        onOpenChange={(open) => {
          if (open || applyPending) return;
          setPlanDialog(null);
          setDialogError(null);
        }}
        title={
          planDialog
            ? `修复计划（${planDialog.tables.length} 张表）`
            : "修复计划"
        }
        impact={
          planDialog ? (
            <div className="space-y-3">
              <p>先看计划，确认后才真正采集。交易时段不会回补当日数据。</p>
              <RepairOutcomeList outcomes={planDialog.outcomes} />
              <RepairSkippedList items={planDialog.skipped} />
            </div>
          ) : null
        }
        confirmLabel="开始修复"
        pendingLabel="修复中…"
        isPending={applyPending}
        error={dialogError}
        onConfirm={() => applyRepair()}
      />

      <ConfirmDialog
        open={archiveDialog !== null}
        onOpenChange={(open) => {
          if (open || archiveApplyPending) return;
          setArchiveDialog(null);
          setArchiveError(null);
        }}
        title={
          archiveDialog ? `归档账户 #${archiveDialog.accountId}` : "归档账户"
        }
        tone="danger"
        confirmLabel="归档该账户"
        pendingLabel="归档中…"
        isPending={archiveApplyPending}
        confirmDisabled={archiveDialog ? !archiveDialog.result.allowed : true}
        error={archiveError}
        onConfirm={() => confirmArchive()}
        impact={
          archiveDialog ? <ArchiveImpact result={archiveDialog.result} /> : null
        }
      />
    </div>
  );
}

export default DataHealthPage;
