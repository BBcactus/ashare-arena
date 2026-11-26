import { Badge } from "@/components/ui/badge";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import {
  changeClass,
  formatAmount,
  formatPrice,
  formatRatioPct,
  formatTime,
} from "@/lib/format";
import { useEffect, useState } from "react";

import { Pagination } from "@/components/ui/pagination";
import { useLimitUpPool } from "@/lib/queries";
import { cn } from "@/lib/utils";

import { EmptyState, ErrorState, TableSkeleton } from "./data-state";

/** 涨停池（trade_date / is_final / notes 来自用例，10s 刷新）。 */
export function LimitUpPoolTable() {
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(50);
  const query = useLimitUpPool(page, pageSize);
  useEffect(() => {
    setPage(1);
  }, [pageSize]);

  if (query.isPending) return <TableSkeleton rows={10} />;
  if (query.isError) {
    return (
      <ErrorState
        message={query.error.message}
        onRetry={() => void query.refetch()}
      />
    );
  }

  const result = query.data;
  const fact = result?.fact;
  if (!fact || fact.stocks.length === 0) {
    return <EmptyState message={result?.gap ?? "暂无涨停池数据"} />;
  }

  return (
    <div className="flex h-full min-h-0 flex-col gap-3">
      <div className="flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
        <span>{fact.trade_date}</span>
        <Badge variant={fact.is_final ? "secondary" : "outline"}>
          {fact.is_final ? "最终" : "盘中快照"}
        </Badge>
        <span>共 {fact.count} 只</span>
        {fact.notes.length > 0 ? <span>{fact.notes.join("；")}</span> : null}
      </div>
      <div className="min-h-0 flex-1 overflow-auto">
      <Table className="min-w-[960px]">
        <TableHeader>
          <TableRow>
            <TableHead>代码</TableHead>
            <TableHead>名称</TableHead>
            <TableHead className="text-right tabular-nums">现价</TableHead>
            <TableHead className="text-right tabular-nums">涨跌幅</TableHead>
            <TableHead className="text-right tabular-nums">连板</TableHead>
            <TableHead className="text-right tabular-nums">首次涨停</TableHead>
            <TableHead className="text-right tabular-nums">最后涨停</TableHead>
            <TableHead className="text-right tabular-nums">炸板次数</TableHead>
            <TableHead className="text-right tabular-nums">封单额</TableHead>
            <TableHead className="text-right tabular-nums">换手率</TableHead>
            <TableHead>板块</TableHead>
          </TableRow>
        </TableHeader>
        <TableBody>
          {fact.stocks.map((stock) => (
            <TableRow key={stock.code}>
              <TableCell className="font-mono text-xs">{stock.code}</TableCell>
              <TableCell className="whitespace-nowrap">{stock.name}</TableCell>
              <TableCell
                className={cn(
                  "text-right tabular-nums",
                  changeClass(stock.change_pct)
                )}
              >
                {formatPrice(stock.price)}
              </TableCell>
              <TableCell
                className={cn(
                  "text-right tabular-nums",
                  changeClass(stock.change_pct)
                )}
              >
                {formatRatioPct(stock.change_pct)}
              </TableCell>
              <TableCell className="text-right tabular-nums">
                {stock.limit_days}板
              </TableCell>
              <TableCell className="text-right tabular-nums">
                {formatTime(stock.first_limit_time)}
              </TableCell>
              <TableCell className="text-right tabular-nums">
                {formatTime(stock.last_limit_time)}
              </TableCell>
              <TableCell className="text-right tabular-nums">
                {stock.break_count}
              </TableCell>
              <TableCell className="text-right tabular-nums">
                {formatAmount(stock.seal_amount)}
              </TableCell>
              <TableCell className="text-right tabular-nums">
                {formatRatioPct(stock.turnover_pct, 2, false)}
              </TableCell>
              <TableCell className="whitespace-nowrap">
                {stock.sector ?? "—"}
              </TableCell>
            </TableRow>
          ))}
        </TableBody>
      </Table>
      </div>
      <Pagination
        className="shrink-0"
        pagination={fact.pagination}
        onChange={setPage}
        onPageSizeChange={(size) => setPageSize(size)}
        unit="只"
      />
    </div>
  );
}
