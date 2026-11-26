import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { useEffect, useState } from "react";

import { Pagination } from "@/components/ui/pagination";
import { changeClass, formatSignedAmount } from "@/lib/format";
import { useDragonTiger } from "@/lib/queries";
import { cn } from "@/lib/utils";

import { EmptyState, ErrorState, TableSkeleton } from "./data-state";

function joinInstitutions(rows: string[]): string {
  return rows.length > 0 ? rows.join("、") : "-";
}

/** 龙虎榜（16:00 后公布当日；10s 刷新）。 */
export function DragonTigerTable() {
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(50);
  const query = useDragonTiger(page, pageSize);
  useEffect(() => {
    setPage(1);
  }, [pageSize]);

  if (query.isPending) return <TableSkeleton rows={8} />;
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
  if (!fact || fact.rows.length === 0) {
    return <EmptyState message={result?.gap ?? "暂无龙虎榜数据"} />;
  }

  return (
    <div className="flex h-full min-h-0 flex-col gap-3">
      <div className="flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
        <span>{fact.trade_date}</span>
        <span>共 {fact.count} 只</span>
        {fact.notes.length > 0 ? <span>{fact.notes.join("；")}</span> : null}
      </div>
      <div className="min-h-0 flex-1 overflow-auto">
      <Table className="min-w-[880px]">
        <TableHeader>
          <TableRow>
            <TableHead>代码</TableHead>
            <TableHead>名称</TableHead>
            <TableHead className="text-right tabular-nums">净买入</TableHead>
            <TableHead>买入机构</TableHead>
            <TableHead>卖出机构</TableHead>
            <TableHead>上榜原因</TableHead>
          </TableRow>
        </TableHeader>
        <TableBody>
          {fact.rows.map((row) => {
            const buy = joinInstitutions(row.buy_inst);
            const sell = joinInstitutions(row.sell_inst);
            return (
              <TableRow key={row.code}>
                <TableCell className="font-mono text-xs">{row.code}</TableCell>
                <TableCell className="whitespace-nowrap">{row.name}</TableCell>
                <TableCell
                  className={cn(
                    "text-right tabular-nums",
                    changeClass(row.net_buy)
                  )}
                >
                  {formatSignedAmount(row.net_buy)}
                </TableCell>
                <TableCell
                  className="max-w-[220px] truncate"
                  title={buy}
                >
                  {buy}
                </TableCell>
                <TableCell
                  className="max-w-[220px] truncate"
                  title={sell}
                >
                  {sell}
                </TableCell>
                <TableCell className="max-w-[220px] truncate" title={row.reason}>
                  {row.reason || "-"}
                </TableCell>
              </TableRow>
            );
          })}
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
