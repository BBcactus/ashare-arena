/**
 * 「竞价过程」内容区（不含 Sheet 外壳）：图表 + summary 指标 + 逐帧明细。
 *
 * 单独拆出来是为了三态可独立渲染与核对：无帧走后端 gap 原文，有帧但缺帧/截断
 * 在内容顶部用黄色提示条列出，不当 0 补。
 */

import { TriangleAlert } from "lucide-react";

import { AuctionProcessChart } from "@/components/market/auction-process-chart";
import { EmptyState, ErrorState } from "@/components/market/data-state";
import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";import { Skeleton } from "@/components/ui/skeleton";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import {
  auctionEmptyMessage,
  auctionGapLines,
  auctionProcessMetrics,
  auctionProcessRows,
  type AuctionTone,
} from "@/lib/auction-process";
import type { AuctionProcessFact } from "@/lib/types";
import { cn } from "@/lib/utils";

function toneText(tone?: AuctionTone): string {
  if (tone === "up") return "text-up";
  if (tone === "down") return "text-down";
  if (tone === "muted") return "text-muted-foreground";
  return "";
}

export interface AuctionProcessViewProps {
  fact: AuctionProcessFact | null;
  gap?: string | null;
  isLoading?: boolean;
  isError?: boolean;
  errorMessage?: string;
  onRetry?: () => void;
}

export function AuctionProcessView({
  fact,
  gap,
  isLoading = false,
  isError = false,
  errorMessage,
  onRetry,
}: AuctionProcessViewProps) {
  const gapLines = auctionGapLines(gap);
  const rows = fact ? auctionProcessRows(fact.frames) : [];
  const metrics = fact ? auctionProcessMetrics(fact) : [];

  if (isLoading) return <Skeleton className="h-64 w-full" />;
  if (isError) {
    return <ErrorState message={errorMessage} onRetry={onRetry} />;
  }
  if (!fact) {
    return (
      <EmptyState
        message={auctionEmptyMessage(gap)}
        action={
          onRetry ? (
            <Button variant="outline" size="sm" onClick={onRetry}>
              刷新
            </Button>
          ) : undefined
        }
      />
    );
  }

  return (
    <div className="space-y-4">
      {gapLines.length > 0 ? (
        <div className="flex gap-2 rounded-md border border-amber-300/60 bg-amber-50 px-3 py-2 text-xs text-amber-900 dark:border-amber-700/50 dark:bg-amber-950/40 dark:text-amber-200">
          <TriangleAlert className="mt-0.5 size-4 shrink-0" />
          <ul className="space-y-0.5">
            {gapLines.map((line, index) => (
              <li key={`${index}-${line}`}>{line}</li>
            ))}
          </ul>
        </div>
      ) : null}

      <Card>
        <CardContent className="p-2">
          <AuctionProcessChart
            frames={fact.frames}
            expectedFrames={fact.expected_frames}
          />
        </CardContent>
      </Card>

      <dl className="grid grid-cols-2 gap-2 sm:grid-cols-4">
        {metrics.map((metric) => (
          <div
            key={metric.label}
            className={cn(
              "rounded-md border bg-muted/30 px-2.5 py-1.5",
              metric.label === "09:20 跳变" && "col-span-2"
            )}
          >
            <dt className="text-[11px] text-muted-foreground">{metric.label}</dt>
            <dd
              className={cn(
                "text-sm font-medium tabular-nums",
                toneText(metric.tone)
              )}
            >
              {metric.value}
            </dd>
          </div>
        ))}
      </dl>

      <div className="hidden sm:block">
        <div className="max-h-72 overflow-y-auto rounded-md border">
          <Table>
            <TableHeader className="sticky top-0 bg-card">
              <TableRow>
                <TableHead>时间</TableHead>
                <TableHead className="text-right">匹配价</TableHead>
                <TableHead className="text-right">涨跌</TableHead>
                <TableHead className="text-right">匹配量</TableHead>
                <TableHead className="text-right">匹配额</TableHead>
                <TableHead className="text-right">未匹配</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {rows.map((row, index) => (
                <TableRow key={`${row.t}-${index}`}>
                  <TableCell className="py-1.5 tabular-nums text-muted-foreground">
                    {row.t}
                  </TableCell>
                  <TableCell className="py-1.5 text-right tabular-nums">
                    {row.price}
                  </TableCell>
                  <TableCell
                    className={cn(
                      "py-1.5 text-right tabular-nums",
                      toneText(row.changeTone)
                    )}
                  >
                    {row.change}
                  </TableCell>
                  <TableCell className="py-1.5 text-right tabular-nums">
                    {row.volume}
                  </TableCell>
                  <TableCell className="py-1.5 text-right tabular-nums">
                    {row.amount}
                  </TableCell>
                  <TableCell className="py-1.5 text-right tabular-nums text-muted-foreground">
                    {row.unmatched}
                  </TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </div>
      </div>

      <div className="divide-y rounded-md border sm:hidden">
        {rows.map((row, index) => (
          <div
            key={`${row.t}-${index}`}
            className="flex items-center justify-between gap-2 px-2.5 py-1.5 text-xs"
          >
            <span className="tabular-nums text-muted-foreground">{row.t}</span>
            <span className="tabular-nums font-medium">{row.price}</span>
            <span
              className={cn(
                "w-14 text-right tabular-nums",
                toneText(row.changeTone)
              )}
            >
              {row.change}
            </span>
            <span className="w-16 text-right tabular-nums text-muted-foreground">
              {row.volume}
            </span>
          </div>
        ))}
      </div>
    </div>
  );
}
