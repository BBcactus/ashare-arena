import type { AccountId } from "@/lib/identity-ids";
import { PageHeader } from "@/components/layout/page-header";
import { EmptyState, ErrorState } from "@/components/market/data-state";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import {
  AlertTriangle,
  CheckCircle2,
  Loader2,
  RefreshCw,
  Wrench,
  XCircle,
} from "lucide-react";
import { useState } from "react";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardTitle, CardHeaderRow, CardHeader } from "@/components/ui/card";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Skeleton } from "@/components/ui/skeleton";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import {
  archiveOrphanAccount,
  getAdminDataHealth,
  getAdminDatasourceGaps,
  repairAllDataHealth,
  repairDataHealth,
  type AdminArchiveResult,
  type AdminDataHealthAnomaly,
  type AdminDataHealthStatus,
  type AdminDataHealthTable,
  type AdminRepairOutcome,
  type AdminSkippedRepair,
} from "@/lib/admin-api";
import {
  DATA_HEALTH_LABEL,
  REPAIR_KIND_LABEL,
  REPAIR_MODE_LABEL,
  labelOf,
} from "@/lib/labels";
import { formatBeijingTime } from "@/lib/time";
import { cn } from "@/lib/utils";

/** 状态严重度：越靠前越该先看。`ok` 永远垫底。 */
const STATUS_RANK: Record<AdminDataHealthStatus, number> = {
  empty: 0,
  dirty: 0,
  incomplete: 1,
  stale: 2,
  waiting: 3,
  ok: 3,
};

const STATUS_BADGE: Record<AdminDataHealthStatus, string> = {
  ok: "text-muted-foreground",
  waiting: "text-muted-foreground",
  stale: "border-amber-500/50 text-amber-600",
  incomplete: "border-amber-500/50 text-amber-600",
  empty: "border-destructive/50 text-destructive",
  dirty: "border-destructive/50 text-destructive",
};

const SUMMARY_COLOR = {
  ok: "text-down",
  warn: "text-amber-600",
  fail: "text-destructive",
} as const;

/** 状态严重度 → 落后天数（多的在前）→ 表名，保证每次刷新顺序一致。 */
function sortTables(tables: AdminDataHealthTable[]): AdminDataHealthTable[] {
  return [...tables].sort(
    (a, b) =>
      STATUS_RANK[a.status] - STATUS_RANK[b.status] ||
      (b.lag_days ?? -1) - (a.lag_days ?? -1) ||
      a.table.localeCompare(b.table),
  );
}

function formatDate(value: string | null): string {
  return value ?? "-";
}

/**
 * 这张表为什么现在修不了；`null` 表示能修。
 *
 * 没有回补入口的表直接灰掉并给出原因（竞价快照这类过了时点就没了）。
 */
function repairBlocker(table: AdminDataHealthTable): string | null {
  if (!table.repair) {
    return table.unrepairable_reason ?? "该表没有可用的修复方式";
  }
  return null;
}

function AnomalyRow({
  anomaly,
  busy,
  onArchive,
}: {
  anomaly: AdminDataHealthAnomaly;
  busy: boolean;
  onArchive: (accountId: AccountId) => void;
}) {
  const fail = anomaly.severity === "fail";
  const Icon = fail ? XCircle : AlertTriangle;
  const advice = anomaly.repair;
  const accountId =
    anomaly.subject?.type === "capital_account" && typeof anomaly.subject.id === "string" ? anomaly.subject.id : null;
  return (
    <li className="flex items-start gap-2 px-4 py-2">
      <Icon
        className={cn(
          "mt-0.5 size-4 shrink-0",
          fail ? "text-destructive" : "text-amber-600",
        )}
      />
      <div className="min-w-0 flex-1">
        <span className="text-sm">{anomaly.message}</span>
        {advice.mode === "manual" ? (
          <p className="text-[11px] text-muted-foreground">{advice.action}</p>
        ) : null}
      </div>
      {accountId !== null ? (
        <Button
          size="sm"
          variant="outline"
          className="h-7 shrink-0 px-2 text-xs"
          disabled={busy}
          onClick={() => onArchive(accountId)}
        >
          归档该账户
        </Button>
      ) : null}
      <Badge
        variant="outline"
        title={advice.reason ?? advice.action}
        className={cn(
          "shrink-0 text-[10px] font-normal",
          MODE_BADGE[advice.mode],
        )}
      >
        {labelOf(REPAIR_MODE_LABEL, advice.mode)}
      </Badge>
      <Badge
        variant="outline"
        className={cn(
          "shrink-0 text-[10px] font-normal",
          fail
            ? "border-destructive/50 text-destructive"
            : "border-amber-500/50 text-amber-600",
        )}
      >
        {fail ? "异常" : "告警"}
      </Badge>
    </li>
  );
}

function OutcomeList({ outcomes }: { outcomes: AdminRepairOutcome[] }) {
  if (outcomes.length === 0) {
    return <p className="text-sm text-muted-foreground">没有要修的表</p>;
  }
  return (
    <ul className="max-h-80 divide-y overflow-y-auto">
      {outcomes.map((outcome) => {
        const Icon = outcome.ok ? CheckCircle2 : AlertTriangle;
        return (
          <li key={outcome.table} className="flex items-start gap-2 py-2">
            <Icon
              className={cn(
                "mt-0.5 size-4 shrink-0",
                outcome.ok ? "text-down" : "text-amber-600",
              )}
            />
            <div className="min-w-0 flex-1">
              <div className="flex items-center gap-2">
                <span className="font-mono text-xs">{outcome.table}</span>
                <Badge variant="outline" className="text-[10px] font-normal">
                  {labelOf(REPAIR_KIND_LABEL, outcome.kind)}
                </Badge>
              </div>
              <p className="text-xs text-muted-foreground">{outcome.detail}</p>
            </div>
          </li>
        );
      })}
    </ul>
  );
}

const MODE_BADGE: Record<"auto" | "manual" | "none", string> = {
  auto: "border-down/40 text-down",
  manual: "border-amber-500/50 text-amber-600",
  none: "text-muted-foreground",
};

function SkippedList({ items }: { items: AdminSkippedRepair[] }) {
  if (items.length === 0) return null;
  return (
    <div className="space-y-1.5 border-t pt-2">
      <p className="text-xs text-muted-foreground tabular-nums">
        需要你决定 · {items.length}
      </p>
      <ul className="max-h-56 space-y-1.5 overflow-y-auto">
        {items.map((item, index) => (
          <li
            key={`${item.table ?? "row"}-${index}`}
            className="flex items-start gap-2 text-xs"
          >
            <span className="mt-1.5 size-1.5 shrink-0 rounded-full bg-amber-500" />
            <span className="min-w-0 flex-1">
              <span className="block">{item.anomaly}</span>
              <span className="block text-muted-foreground">{item.reason}</span>
            </span>
          </li>
        ))}
      </ul>
    </div>
  );
}

type RepairDialogState = {
  tables: string[];
  /** true = 走 /repair-all（服务端重新体检后挑表），false = 修这几张表。 */
  all?: boolean;
  plan?: AdminRepairOutcome[];
  result?: AdminRepairOutcome[];
  /** 一键修复时不动手的那些：需要人决定，列出来而不是静默跳过。 */
  skipped?: AdminSkippedRepair[];
};

type ArchiveDialogState = {
  accountId: AccountId;
  /** `dry_run` 的预览与 `apply` 的结果是同一结构，只有 `applied` 不同。 */
  result: AdminArchiveResult;
};

export function AdminDataHealthPage() {
  const queryClient = useQueryClient();
  const report = useQuery({
    queryKey: ["admin", "data-health"],
    queryFn: getAdminDataHealth,
    // 看板是点开才看的东西，切回来时数据已经过时了，直接重取。
    refetchOnWindowFocus: true,
  });

  const [dialog, setDialog] = useState<RepairDialogState | null>(null);
  const [pending, setPending] = useState(false);
  const [repairError, setRepairError] = useState<string | null>(null);
  const [archive, setArchive] = useState<ArchiveDialogState | null>(null);
  const [archivePending, setArchivePending] = useState(false);
  const [archiveError, setArchiveError] = useState<string | null>(null);

  const refresh = () =>
    queryClient.invalidateQueries({ queryKey: ["admin", "data-health"] });

  const data = report.data;
  const tables = sortTables(data?.tables ?? []);
  const anomalies = data?.anomalies ?? [];
  const summary = data?.summary ?? { ok: 0, warn: 0, fail: 0 };

  // 一键修复只算「有回补入口 + 当前不 ok」的行；`waiting` 是上游还没发货，修不了。
  const repairable = tables.filter(
    (table) =>
      table.status !== "ok" &&
      table.status !== "waiting" &&
      repairBlocker(table) === null,
  );

  async function runRepair(selected: string[], mode: "dry_run" | "apply") {
    setPending(true);
    setRepairError(null);
    try {
      const response = await repairDataHealth(selected, mode);
      if (mode === "dry_run") {
        setDialog({ tables: selected, plan: response.outcomes });
      } else {
        setDialog({ tables: selected, result: response.outcomes });
        await refresh();
      }
    } catch (error) {
      setRepairError((error as Error).message);
    } finally {
      setPending(false);
    }
  }

  /** 一键修复：表由服务端重新体检后挑，跳过的原样带回来给人决定。 */
  async function runRepairAll(mode: "dry_run" | "apply") {
    setPending(true);
    setRepairError(null);
    try {
      const response = await repairAllDataHealth(mode);
      setDialog({
        tables: repairable.map((table) => table.table),
        all: true,
        plan: mode === "dry_run" ? response.outcomes : undefined,
        result: mode === "apply" ? response.outcomes : undefined,
        skipped: response.skipped,
      });
      if (mode === "apply") await refresh();
    } catch (error) {
      setRepairError((error as Error).message);
    } finally {
      setPending(false);
    }
  }

  async function inspectAccount(accountId: AccountId) {
    setArchivePending(true);
    setArchiveError(null);
    try {
      const preview = await archiveOrphanAccount(accountId, true);
      setArchive({ accountId, result: preview });
    } catch (error) {
      setArchiveError((error as Error).message);
    } finally {
      setArchivePending(false);
    }
  }

  async function confirmArchive() {
    if (!archive) return;
    setArchivePending(true);
    setArchiveError(null);
    try {
      const response = await archiveOrphanAccount(archive.accountId, false);
      if (response.applied) {
        setArchive(null);
        await refresh();
      } else {
        setArchive({ accountId: archive.accountId, result: response });
      }
    } catch (error) {
      setArchiveError((error as Error).message);
    } finally {
      setArchivePending(false);
    }
  }

  return (
    <div className="space-y-4">
      <PageHeader title="数据健康" />
      <Card>
        <CardHeaderRow>
          <CardTitle className="text-sm">检查结果</CardTitle>
          <div className="flex items-center gap-2">
            <span className="text-[11px] tabular-nums text-muted-foreground">
              {data
                ? `${formatBeijingTime(data.as_of, { date: true, seconds: true })} · 最近交易日 ${data.latest_trade_date}`
                : ""}
            </span>
            {repairable.length > 0 ? (
              <Button
                size="sm"
                className="gap-1.5"
                disabled={pending}
                onClick={() => void runRepairAll("dry_run")}
              >
                <Wrench className="size-3.5" />
                修复全部
                <span className="tabular-nums">{repairable.length}</span>
              </Button>
            ) : null}
            <Button
              size="sm"
              variant="outline"
              className="gap-1.5"
              disabled={report.isFetching}
              onClick={() => void refresh()}
            >
              <RefreshCw className={cn("size-3.5", report.isFetching && "animate-spin")} />
              重新检查
            </Button>
          </div>
        </CardHeaderRow>
        <CardContent>
          {report.isLoading ? (
            <Skeleton className="h-16 w-full" />
          ) : report.isError ? (
            <p className="text-sm text-destructive">{(report.error as Error).message}</p>
          ) : (
            <div className="grid grid-cols-3 gap-2">
              {(["ok", "warn", "fail"] as const).map((key) => (
                <div key={key} className="flex items-baseline gap-2">
                  <span
                    className={cn(
                      "text-2xl font-semibold tabular-nums",
                      SUMMARY_COLOR[key],
                    )}
                  >
                    {summary[key]}
                  </span>
                  <span className="text-xs text-muted-foreground">
                    {key === "ok" ? "正常" : key === "warn" ? "告警" : "异常"}
                  </span>
                </div>
              ))}
            </div>
          )}
        </CardContent>
      </Card>

      <Card>
        <CardHeader>
          <CardTitle className="text-sm">
            异常
            {anomalies.length > 0 ? (
              <span className="ml-1.5 text-xs font-normal text-muted-foreground">
                {anomalies.length}
              </span>
            ) : null}
          </CardTitle>
        </CardHeader>
        <CardContent><div className="-mx-4 -mb-4">
          {report.isLoading ? (
            <div className="p-4">
              <Skeleton className="h-20 w-full" />
            </div>
          ) : anomalies.length === 0 ? (
            <p className="p-4 text-sm text-muted-foreground">没有发现异常</p>
          ) : (
            <ul className="divide-y">
              {anomalies.map((item, index) => (
                <AnomalyRow
                  key={`${item.severity}-${index}`}
                  anomaly={item}
                  busy={archivePending}
                  onArchive={inspectAccount}
                />
              ))}
            </ul>
          )}
        </div></CardContent>
      </Card>

      <Card>
        <CardHeader>
          <CardTitle className="text-sm">
            表新鲜度
            <span className="ml-1.5 text-xs font-normal text-muted-foreground">
              {tables.length}
            </span>
          </CardTitle>
        </CardHeader>
        <CardContent><div className="-mx-4 -mb-4">
          {report.isLoading ? (
            <div className="p-4">
              <Skeleton className="h-64 w-full" />
            </div>
          ) : tables.length === 0 ? (
            <p className="p-4 text-sm text-muted-foreground">没有可检查的表</p>
          ) : (
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead>表名</TableHead>
                  <TableHead>说明</TableHead>
                  <TableHead>日期列</TableHead>
                  <TableHead className="text-right tabular-nums">行数</TableHead>
                  <TableHead>最后数据日</TableHead>
                  <TableHead>最近交易日</TableHead>
                  <TableHead className="text-right tabular-nums">落后天数</TableHead>
                  <TableHead>状态</TableHead>
                  <TableHead className="text-right tabular-nums">修复</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {tables.map((table) => {
                  const blocker = repairBlocker(table);
                  const hint = blocker ?? table.repair?.description ?? "";
                  return (
                    <TableRow
                      key={table.table}
                      className={cn(table.status !== "ok" && "bg-muted/40")}
                    >
                      <TableCell
                        className={cn(
                          "font-mono text-xs",
                          table.status !== "ok" && "text-foreground",
                        )}
                      >
                        {table.table}
                      </TableCell>
                      <TableCell className="whitespace-nowrap text-xs text-muted-foreground">
                        {table.label ?? "—"}
                      </TableCell>
                      <TableCell className="font-mono text-[11px] text-muted-foreground">
                        {table.date_column}
                      </TableCell>
                      <TableCell className="text-right text-sm tabular-nums">
                        {table.rows.toLocaleString()}
                      </TableCell>
                      <TableCell className="text-sm tabular-nums">
                        {formatDate(table.latest)}
                      </TableCell>
                      <TableCell className="text-sm tabular-nums text-muted-foreground">
                        {formatDate(table.expected)}
                      </TableCell>
                      <TableCell
                        className={cn(
                          "text-right text-sm tabular-nums",
                          (table.lag_days ?? 0) > 0 && "text-amber-600",
                        )}
                      >
                        {table.lag_days ?? "-"}
                      </TableCell>
                      <TableCell>
                        <div className="flex items-center gap-1.5">
                          <Badge
                            variant="outline"
                            className={cn(
                              "text-[10px] font-normal",
                              STATUS_BADGE[table.status],
                            )}
                          >
                            {table.status === "ok" ? (
                              <CheckCircle2 className="mr-1 size-3" />
                            ) : null}
                            {labelOf(DATA_HEALTH_LABEL, table.status)}
                          </Badge>
                          {table.status === "waiting" && table.publish_after ? (
                            <span className="text-[11px] text-muted-foreground tabular-nums">
                              {table.publish_after} 后才有
                            </span>
                          ) : null}
                        </div>
                      </TableCell>
                      <TableCell className="text-right tabular-nums">
                        <span title={hint} className="inline-block">
                          <Button
                            size="sm"
                            variant="ghost"
                            className="h-7 gap-1 px-2 text-xs"
                            disabled={
                              blocker !== null ||
                              pending ||
                              table.status === "waiting"
                            }
                            onClick={() => void runRepair([table.table], "dry_run")}
                          >
                            <Wrench className="size-3" />
                            {table.repair
                              ? labelOf(REPAIR_KIND_LABEL, table.repair.kind)
                              : "不可回补"}
                          </Button>
                        </span>
                      </TableCell>
                    </TableRow>
                  );
                })}
              </TableBody>
            </Table>
          )}
        </div></CardContent>
      </Card>

      {repairError ? (
        <p className="text-right tabular-nums text-[11px] text-destructive">{repairError}</p>
      ) : null}

      {report.isFetching && !report.isLoading ? (
        <div className="flex items-center justify-end gap-1 text-[11px] text-muted-foreground">
          <Loader2 className="size-3 animate-spin" />
          检查中
        </div>
      ) : null}

      <SourceGapsCard />

      <Dialog
        open={dialog !== null}
        onOpenChange={(open) => {
          if (!open && !pending) setDialog(null);
        }}
      >
        <DialogContent className="max-w-xl">
          <DialogHeader>
            <DialogTitle>
              {dialog?.result ? "修复结果" : `修复计划（${dialog?.tables.length ?? 0} 张表）`}
            </DialogTitle>
            <DialogDescription>
              {dialog?.result
                ? "已执行的采集与重算结果，看板已刷新。"
                : "先看计划，确认后才真正采集。交易时段不会回补当日数据。"}
            </DialogDescription>
          </DialogHeader>
          <div className="space-y-2">
            <OutcomeList outcomes={dialog?.result ?? dialog?.plan ?? []} />
            <SkippedList items={dialog?.skipped ?? []} />
          </div>
          <DialogFooter>
            {dialog?.result ? (
              <Button size="sm" onClick={() => setDialog(null)}>
                关闭
              </Button>
            ) : (
              <>
                <Button
                  size="sm"
                  variant="outline"
                  disabled={pending}
                  onClick={() => setDialog(null)}
                >
                  取消
                </Button>
                <Button
                  size="sm"
                  className="gap-1.5"
                  disabled={pending}
                  onClick={() => {
                    if (!dialog) return;
                    if (dialog.all) void runRepairAll("apply");
                    else void runRepair(dialog.tables, "apply");
                  }}
                >
                  {pending ? <Loader2 className="size-3.5 animate-spin" /> : null}
                  开始修复
                </Button>
              </>
            )}
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <Dialog
        open={archive !== null}
        onOpenChange={(open) => {
          if (!open && !archivePending) setArchive(null);
        }}
      >
        <DialogContent className="max-w-md">
          <DialogHeader>
            <DialogTitle>归档账户 #{archive?.accountId}</DialogTitle>
            <DialogDescription>
              只写 archived_at，不删除任何一行；资金与流水都留着，可恢复。
            </DialogDescription>
          </DialogHeader>
          {archive ? (
            <div className="space-y-1 text-sm">
              <ArchiveRow
                label="归属"
                value={`${archive.result.preview.name || "未命名"} · principal ${archive.result.preview.principal_id ?? "缺失"}`}
              />
              <ArchiveRow
                label="现金"
                value={`¥${archive.result.preview.cash}`}
              />
              <ArchiveRow
                label="冻结"
                value={`¥${archive.result.preview.frozen_cash}`}
              />
              <ArchiveRow
                label="未平仓持仓"
                value={String(archive.result.preview.open_positions.length)}
              />
              <ArchiveRow
                label="有效账户"
                value={`${archive.result.preview.active_accounts_before} → ${archive.result.preview.active_accounts_after}`}
              />
              <ArchiveRow
                label="删除行数"
                value={`${archive.result.preview.deletes_rows ? "有" : "0"}`}
              />
            </div>
          ) : null}
          {archive && !archive.result.allowed ? (
            <p className="text-sm text-destructive">{archive.result.refusal}</p>
          ) : null}
          {archiveError ? (
            <p className="text-sm text-destructive">{archiveError}</p>
          ) : null}
          <DialogFooter>
            <Button
              size="sm"
              variant="outline"
              disabled={archivePending}
              onClick={() => setArchive(null)}
            >
              取消
            </Button>
            <Button
              size="sm"
              disabled={
                archivePending || (archive ? !archive.result.allowed : true)
              }
              onClick={() => void confirmArchive()}
            >
              {archivePending ? <Loader2 className="size-3.5 animate-spin" /> : null}
              归档该账户
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  );
}

function ArchiveRow({ label, value }: { label: string; value: string }) {
  return (
    <div className="flex items-baseline justify-between gap-4">
      <span className="text-xs text-muted-foreground">{label}</span>
      <span className="text-sm tabular-nums">{value}</span>
    </div>
  );
}

/**
 * 近 7 日未解决的采集缺口（`market_data_gap`）：哪个数据点、哪只、哪个源失败了几次。
 * 采集成功后后端把行置为已解决，这里自然消失，不需要人工清理。
 */
function SourceGapsCard() {
  const gaps = useQuery({
    queryKey: ["admin", "datasource-gaps"],
    queryFn: () => getAdminDatasourceGaps(),
  });
  const rows = gaps.data?.gaps ?? [];

  return (
    <Card>
      <CardHeaderRow>
        <CardTitle className="text-sm">采集缺口 · 近 7 日</CardTitle>
        <div className="flex items-center gap-2">
          <span className="text-[11px] tabular-nums text-muted-foreground">
            {gaps.data ? `${gaps.data.count} 条未解决` : ""}
          </span>
          <Button
            size="sm"
            variant="outline"
            className="gap-1.5"
            disabled={gaps.isFetching}
            onClick={() => void gaps.refetch()}
          >
            <RefreshCw className={cn("size-3.5", gaps.isFetching && "animate-spin")} />
            刷新
          </Button>
        </div>
      </CardHeaderRow>
      <CardContent>
        {gaps.isLoading ? (
          <Skeleton className="h-16 w-full" />
        ) : gaps.isError ? (
          <ErrorState
            message={(gaps.error as Error).message}
            onRetry={() => void gaps.refetch()}
          />
        ) : rows.length === 0 ? (
          <EmptyState message="近 7 日没有未解决的采集缺口" />
        ) : (
          <div className="max-h-80 overflow-y-auto">
            <Table>
              <TableHeader className="bg-muted/40 [&_th]:whitespace-nowrap">
                <TableRow>
                  <TableHead>交易日</TableHead>
                  <TableHead>数据点</TableHead>
                  <TableHead>来源</TableHead>
                  <TableHead>错误</TableHead>
                  <TableHead className="text-right tabular-nums">尝试</TableHead>
                  <TableHead className="whitespace-nowrap">最近一次</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {rows.map((gap) => {
                  const allFailed = gap.error_type === "all_sources_failed";
                  return (
                    <TableRow key={`${gap.trade_date}-${gap.data_point}-${gap.code}-${gap.source}`}>
                      <TableCell className="whitespace-nowrap text-xs tabular-nums">
                        {gap.trade_date}
                      </TableCell>
                      <TableCell className="text-xs">
                        <span className="font-mono">{gap.data_point}</span>
                        {gap.code ? (
                          <span className="text-muted-foreground"> · {gap.code}</span>
                        ) : null}
                      </TableCell>
                      <TableCell className="text-xs">
                        {gap.source || <span className="text-muted-foreground">全部候选源</span>}
                      </TableCell>
                      <TableCell className="text-xs">
                        <Badge
                          variant="outline"
                          className={cn(
                            "font-normal",
                            allFailed && "border-destructive/50 text-destructive"
                          )}
                        >
                          {gap.error_type}
                        </Badge>
                      </TableCell>
                      <TableCell className="text-right text-xs tabular-nums">
                        {gap.attempts}
                      </TableCell>
                      <TableCell className="whitespace-nowrap text-xs tabular-nums text-muted-foreground">
                        {formatBeijingTime(gap.last_seen_at, { date: true, seconds: true, fallback: "—" })}
                      </TableCell>
                    </TableRow>
                  );
                })}
              </TableBody>
            </Table>
          </div>
        )}
      </CardContent>
    </Card>
  );
}
