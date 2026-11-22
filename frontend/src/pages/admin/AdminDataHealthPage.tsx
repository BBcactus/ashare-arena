import { useQuery, useQueryClient } from "@tanstack/react-query";
import { AlertTriangle, CheckCircle2, Loader2, RefreshCw, XCircle } from "lucide-react";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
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
  type AdminDataHealthStatus,
  type AdminDataHealthTable,
} from "@/lib/admin-api";
import { DATA_HEALTH_LABEL, labelOf } from "@/lib/labels";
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

export function AdminDataHealthPage() {
  const queryClient = useQueryClient();
  const report = useQuery({
    queryKey: ["admin", "data-health"],
    queryFn: getAdminDataHealth,
    // 看板是点开才看的东西，切回来时数据已经过时了，直接重取。
    refetchOnWindowFocus: true,
  });
  const refresh = () =>
    queryClient.invalidateQueries({ queryKey: ["admin", "data-health"] });

  const data = report.data;
  const tables = sortTables(data?.tables ?? []);
  const anomalies = data?.anomalies ?? [];
  const summary = data?.summary ?? { ok: 0, warn: 0, fail: 0 };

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
                </TableRow>
              </TableHeader>
              <TableBody>
                {tables.map((table) => (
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
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          )}
        </CardContent>
      </Card>

      {report.isFetching && !report.isLoading ? (
        <div className="flex items-center justify-end gap-1 text-[11px] text-muted-foreground">
          <Loader2 className="size-3 animate-spin" />
          检查中
        </div>
      ) : null}
    </div>
  );
}
