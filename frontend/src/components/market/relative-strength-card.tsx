import { useState } from "react";

import { Badge } from "@/components/ui/badge";
import {
  Card,
  CardContent,
  CardHeaderRow,
  CardTitle,
} from "@/components/ui/card";
import { SegmentedControl } from "@/components/ui/segmented-control";
import { Skeleton } from "@/components/ui/skeleton";
import {
  changeClass,
  formatRatioPct,
  toNumber,
} from "@/lib/format";
import { useRelativeStrength } from "@/lib/queries";
import { marketGapMessage, marketLoadErrorMessage } from "@/lib/market-messages";
import { formatBeijingTime } from "@/lib/time";
import type { RelativeStrengthBenchmark } from "@/lib/types";
import { cn } from "@/lib/utils";

import { EmptyState, ErrorState } from "./data-state";

export const RS_WINDOWS = [
  { value: "20", label: "20日" },
  { value: "60", label: "60日" },
] as const;

/** 与后端 `BENCHMARKS` 一一对应；榜单页与个股卡共用这一份，标签只写中文名。 */
export const RS_BENCHMARKS: ReadonlyArray<{
  value: RelativeStrengthBenchmark;
  label: string;
}> = [
  { value: "hs300", label: "沪深300" },
  { value: "sector", label: "行业" },
  { value: "sh", label: "上证" },
  { value: "sz", label: "深证" },
  { value: "cyb", label: "创业板" },
  { value: "kc50", label: "科创50" },
  { value: "bj50", label: "北证50" },
];

/**
 * RS 是百分点差（0.098 = 跑赢 9.80 个百分点），不是涨幅比例。
 * 写成 `%` 会被读成「涨了 9.8%」，所以用 `pp` 收尾。
 */
export function formatRelativeStrength(
  value: string | number | null | undefined
): string {
  const num = toNumber(value);
  if (num === null) return "—";
  const points = num * 100;
  return `${points > 0 ? "+" : ""}${points.toFixed(2)}pp`;
}

function Metric({ label, value }: { label: string; value: string }) {
  return (
    <div className="min-w-0">
      <div className="text-xs text-muted-foreground">{label}</div>
      <div className="truncate text-sm tabular-nums">{value}</div>
    </div>
  );
}

/**
 * 个股详情里的相对强度区：窗口/基准可切，读数相对当次响应里的全市场有效样本。
 * 停牌股后端按自己最后交易日算（stale=true），不参与分位/位次，这里如实显示「不参与」。
 */
export function RelativeStrengthCard({ code }: { code: string }) {
  const [window, setWindow] = useState<"20" | "60">("20");
  const [benchmark, setBenchmark] =
    useState<RelativeStrengthBenchmark>("hs300");
  const query = useRelativeStrength(code, Number(window), benchmark);
  const data = query.data;
  const fact = data?.fact ?? null;

  return (
    <Card>
      <CardHeaderRow>
        <CardTitle className="text-sm">相对强度</CardTitle>
        <SegmentedControl
          options={RS_WINDOWS}
          value={window}
          onValueChange={setWindow}
        />
      </CardHeaderRow>
      <CardContent className="space-y-3">
        <SegmentedControl
          options={RS_BENCHMARKS}
          value={benchmark}
          onValueChange={setBenchmark}
        />
        {query.isPending ? (
          <Skeleton className="h-[92px] w-full" />
        ) : query.isError ? (
          <ErrorState
            message={marketLoadErrorMessage("relative-strength")}
            onRetry={() => void query.refetch()}
            inline
          />
        ) : !fact || fact.rs === null ? (
          <EmptyState
            message={marketGapMessage("relative-strength", data?.gap, "窗口内数据不足，算不出相对强度")}
            inline
          />
        ) : (
          <>
            <div className="flex flex-wrap items-end justify-between gap-3">
              <div>
                <div
                  className={cn(
                    "text-2xl font-semibold tabular-nums",
                    changeClass(fact.rs)
                  )}
                >
                  {formatRelativeStrength(fact.rs)}
                </div>
                <div className="mt-1 flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
                  <span>{fact.benchmark_label}</span>
                  <span>{fact.window} 个交易日</span>
                  {fact.realtime ? (
                    <Badge
                      variant="outline"
                      title={`连续竞价内按实时价重算，报价时点 ${formatBeijingTime(data?.as_of)}`}
                    >
                      盘中实时
                    </Badge>
                  ) : null}
                  {fact.stale ? (
                    <Badge variant="outline" title={`按 ${fact.trade_date} 收盘`}>
                      停牌
                    </Badge>
                  ) : null}
                </div>
              </div>
              <div className="text-right text-xs text-muted-foreground">
                <div>
                  位次{" "}
                  <span className="tabular-nums text-foreground">
                    {fact.rank === null
                      ? "不参与"
                      : `${fact.rank} / ${fact.population}`}
                  </span>
                </div>
                <div>
                  分位{" "}
                  <span className="tabular-nums text-foreground">
                    {fact.rs_percentile === null
                      ? "—"
                      : formatRatioPct(fact.rs_percentile, 2, false)}
                  </span>
                </div>
              </div>
            </div>
            <div className="grid grid-cols-3 gap-2 border-t pt-3">
              <Metric
                label="个股收益"
                value={formatRatioPct(fact.stock_return)}
              />
              <Metric
                label={`${fact.benchmark_label}收益`}
                value={formatRatioPct(fact.benchmark_return)}
              />
              <Metric label="所属行业" value={fact.sector_name ?? "—"} />
            </div>
            <p className="text-[11px] text-muted-foreground">
              {fact.realtime
                ? `盘中实时（截至 ${formatBeijingTime(data?.as_of)}）`
                : `截至 ${fact.trade_date} 收盘`}
              {" · "}分位/位次相对全市场 {fact.population} 只有效样本
            </p>
          </>
        )}
      </CardContent>
    </Card>
  );
}
