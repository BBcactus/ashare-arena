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
  formatPercent,
  formatSignedAmount,
} from "@/lib/format";
import { useEffect, useState } from "react";

import { Pagination } from "@/components/ui/pagination";
import { useSectorFlow } from "@/lib/queries";
import { cn } from "@/lib/utils";

import { EmptyState, ErrorState, TableSkeleton } from "./data-state";

interface SectorFlowBoardProps {
  /** 迷你卡模式：只取前 8 行、不出分页条（首页右栏「主线板块」用）。 */
  compact?: boolean;
}

/** 板块资金流（主力净流入，10s 刷新）。 */
export function SectorFlowBoard({ compact = false }: SectorFlowBoardProps) {
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(compact ? 8 : 50);
  const query = useSectorFlow("industry", page, compact ? 8 : pageSize);
  useEffect(() => {
    setPage(1);
  }, [pageSize]);

  if (query.isPending) return <TableSkeleton rows={12} />;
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
  if (!fact || fact.sectors.length === 0) {
    return <EmptyState message={result?.gap ?? "暂无板块资金流数据"} />;
  }

  return (
    <div className="flex h-full min-h-0 flex-col gap-3">
      {!compact && (
        <div className="text-xs text-muted-foreground">
          共 {fact.count} 个行业板块 · 按主力净流入排序
        </div>
      )}
      <div className="min-h-0 flex-1 overflow-auto">
      <Table className={compact ? "min-w-0" : "min-w-[520px]"}>
        <TableHeader>
          <TableRow>
            <TableHead className="w-12 text-right">排名</TableHead>
            <TableHead>板块</TableHead>
            <TableHead className="text-right">主力净流入</TableHead>
            <TableHead className="text-right">净流入占比</TableHead>
          </TableRow>
        </TableHeader>
        <TableBody>
          {fact.sectors.map((sector, index) => (
            <TableRow key={sector.sector_code}>
              <TableCell className="text-right text-xs text-muted-foreground tabular-nums">
                {index + 1}
              </TableCell>
              <TableCell className="whitespace-nowrap">
                {sector.sector_name}
              </TableCell>
              <TableCell
                className={cn(
                  "text-right tabular-nums",
                  changeClass(sector.net_inflow)
                )}
              >
                {formatSignedAmount(sector.net_inflow)}
              </TableCell>
              <TableCell
                className={cn(
                  "text-right tabular-nums",
                  changeClass(sector.level.net_inflow_pct)
                )}
              >
                {formatPercent(sector.level.net_inflow_pct)}
              </TableCell>
            </TableRow>
          ))}
        </TableBody>
      </Table>
      </div>
      {compact ? null : (
        <Pagination
          className="shrink-0"
          pagination={fact.pagination}
          onChange={setPage}
          onPageSizeChange={(size) => setPageSize(size)}
          unit="个板块"
        />
      )}
    </div>
  );
}
