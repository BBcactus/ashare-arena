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
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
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
  getAdminDataHealth,
  repairDataHealth,
  type AdminDataHealthStatus,
  type AdminDataHealthTable,
  type AdminRepairOutcome,
} from "@/lib/admin-api";
import { DATA_HEALTH_LABEL, REPAIR_KIND_LABEL, labelOf } from "@/lib/labels";
import { formatBeijingTime } from "@/lib/time";
import { cn } from "@/lib/utils";

/** 状态严重度：越靠前越该先看。`ok` 永远垫底。 */
const STATUS_RANK: Record<AdminDataHealthStatus, number> = {
  empty: 0,
  dirty: 0,
  incomplete: 1,
  stale: 2,
  ok: 3,
};

const STATUS_BADGE: Record<AdminDataHealthStatus, string> = {
  ok: "text-muted-foreground",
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
 * 两种情况要灰掉：本来就没有回补入口（竞价快照这类过了时点就没了），
 * 或者本机没配龙头战法库（点了只会失败，不如提前说清）。
 */
function repairBlocker(
  table: AdminDataHealthTable,
  longtouAvailable: boolean,
): string | null {
  if (!table.repair) {
    return table.unrepairable_reason ?? "该表没有可用的修复方式";
  }
  if (table.repair.kind === "longtou" && !longtouAvailable) {
    return "未配置龙头战法库（LONGTOU_DATABASE_URL）";
  }
  return null;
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

type RepairDialogState = {
  tables: string[];
  plan?: AdminRepairOutcome[];
  result?: AdminRepairOutcome[];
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

  const refresh = () =>
    queryClient.invalidateQueries({ queryKey: ["admin", "data-health"] });

  const data = report.data;
  const tables = sortTables(data?.tables ?? []);
  const anomalies = data?.anomalies ?? [];
  const summary = data?.summary ?? { ok: 0, warn: 0, fail: 0 };
  const longtouAvailable = data?.longtou_available ?? false;

  // 一键修复只收「有回补入口 + 当前不 ok + 现在真能跑」的行。
  const repairable = tables.filter(
    (table) =>
      table.status !== "ok" && repairBlocker(table, longtouAvailable) === null,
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

  return (
    <div className="space-y-4">
      <Card>
        <CardHeader className="flex flex-row items-center justify-between gap-2 space-y-0 pb-2">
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
                onClick={() =>
                  void runRepair(
                    repairable.map((table) => table.table),
                    "dry_run",
                  )
                }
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
        </CardHeader>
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
        <CardHeader className="pb-2">
          <CardTitle className="text-sm">
            异常
            {anomalies.length > 0 ? (
              <span className="ml-1.5 text-xs font-normal text-muted-foreground">
                {anomalies.length}
              </span>
            ) : null}
          </CardTitle>
        </CardHeader>
        <CardContent className="p-0">
          {report.isLoading ? (
            <div className="p-4">
              <Skeleton className="h-20 w-full" />
            </div>
          ) : anomalies.length === 0 ? (
            <p className="p-4 text-sm text-muted-foreground">没有发现异常</p>
          ) : (
            <ul className="divide-y">
              {anomalies.map((item, index) => {
                const fail = item.severity === "fail";
                const Icon = fail ? XCircle : AlertTriangle;
                return (
                  <li
                    key={`${item.severity}-${index}`}
                    className="flex items-start gap-2 px-4 py-2"
                  >
                    <Icon
                      className={cn(
                        "mt-0.5 size-4 shrink-0",
                        fail ? "text-destructive" : "text-amber-600",
                      )}
                    />
                    <span className="min-w-0 flex-1 text-sm">{item.message}</span>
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
              })}
            </ul>
          )}
        </CardContent>
      </Card>

      <Card>
        <CardHeader className="pb-2">
          <CardTitle className="text-sm">
            表新鲜度
            <span className="ml-1.5 text-xs font-normal text-muted-foreground">
              {tables.length}
            </span>
          </CardTitle>
        </CardHeader>
        <CardContent className="p-0">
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
                  <TableHead>日期列</TableHead>
                  <TableHead className="text-right">行数</TableHead>
                  <TableHead>最后数据日</TableHead>
                  <TableHead>最近交易日</TableHead>
                  <TableHead className="text-right">落后天数</TableHead>
                  <TableHead>状态</TableHead>
                  <TableHead className="text-right">修复</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {tables.map((table) => {
                  const blocker = repairBlocker(table, longtouAvailable);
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
                      </TableCell>
                      <TableCell className="text-right">
                        <span title={hint} className="inline-block">
                          <Button
                            size="sm"
                            variant="ghost"
                            className="h-7 gap-1 px-2 text-xs"
                            disabled={blocker !== null || pending}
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
        </CardContent>
      </Card>

      {repairError ? (
        <p className="text-right text-[11px] text-destructive">{repairError}</p>
      ) : null}

      {report.isFetching && !report.isLoading ? (
        <div className="flex items-center justify-end gap-1 text-[11px] text-muted-foreground">
          <Loader2 className="size-3 animate-spin" />
          检查中
        </div>
      ) : null}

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
          <OutcomeList outcomes={dialog?.result ?? dialog?.plan ?? []} />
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
                  onClick={() =>
                    dialog ? void runRepair(dialog.tables, "apply") : undefined
                  }
                >
                  {pending ? <Loader2 className="size-3.5 animate-spin" /> : null}
                  开始修复
                </Button>
              </>
            )}
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  );
}
