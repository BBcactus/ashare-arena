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
  formatRatioPct,
  formatSignedAmount,
} from "@/lib/format";
import { useEffect, useState } from "react";

import { Pagination } from "@/components/ui/pagination";
import { useSectorFlow } from "@/lib/queries";
import { isUpstreamValueRow, rowFlowRatio, rowValueHint } from "@/lib/sector-flow";
import { marketGapMessage, marketLoadErrorMessage } from "@/lib/market-messages";
import { cn } from "@/lib/utils";

import { EmptyState, ErrorState, TableSkeleton } from "./data-state";
import { SectorFlowSource } from "./sector-flow-source";

interface SectorFlowBoardProps {
  /** 迷你卡模式：只取前 8 行、不出分页条（首页右栏「主线板块」用）。 */
  compact?: boolean;
  kind?: "industry" | "concept";
}

/** 板块资金流（主力净流入，盘中 5 分钟跟随后端快照刷新）。 */
export function SectorFlowBoard({ compact = false, kind = "industry" }: SectorFlowBoardProps) {
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(compact ? 8 : 50);
  const query = useSectorFlow(kind, page, compact ? 8 : pageSize);
  useEffect(() => {
    setPage(1);
  }, [pageSize]);

  if (query.isPending) return <TableSkeleton rows={12} />;
  if (query.isError) {
    return (
      <ErrorState
        message={marketLoadErrorMessage("sector-flow")}
        onRetry={() => void query.refetch()}
      />
    );
  }

  const result = query.data;
  const fact = result?.fact;
  if (!fact || fact.sectors.length === 0) {
    return <EmptyState message={marketGapMessage("sector-flow", result?.gap, "暂无板块资金流数据")} />;
  }

  return (
    <div className="flex h-full min-h-0 flex-col gap-2">
      <div className="flex flex-wrap items-center justify-between gap-x-2 gap-y-1">
        <span className="text-[10px] text-muted-foreground">
          {compact ? "按净流入" : `${fact.count} 个${kind === "concept" ? "概念" : "行业"} · 按净流入`}
        </span>
        <SectorFlowSource fact={fact} asOf={result?.as_of} compact={compact} />
      </div>
      <div className="min-h-0 flex-1 overflow-auto">
      <Table className={compact ? "min-w-0" : "min-w-[520px]"}>
        <TableHeader>
          <TableRow>
            <TableHead className="w-12 text-right tabular-nums">排名</TableHead>
            <TableHead>板块</TableHead>
            <TableHead className="text-right tabular-nums">主力净流入</TableHead>
            <TableHead className="text-right tabular-nums">净流入占比</TableHead>
          </TableRow>
        </TableHeader>
        <TableBody>
          {fact.sectors.map((sector, index) => {
            const upstream = isUpstreamValueRow(sector, fact);
            const hint = rowValueHint(sector, fact);
            return (
              <TableRow key={sector.sector_code}>
                <TableCell className="text-right text-xs text-muted-foreground tabular-nums">
                  {index + 1}
                </TableCell>
                <TableCell className="whitespace-nowrap">
                  {sector.sector_name}
                  {upstream ? (
                    <span
                      className="ml-1 rounded bg-muted px-1 text-[9px] font-normal text-muted-foreground"
                      title={hint ?? undefined}
                    >
                      上游
                    </span>
                  ) : null}
                </TableCell>
                <TableCell
                  className={cn(
                    "text-right tabular-nums",
                    changeClass(sector.net_inflow)
                  )}
                  title={hint ?? undefined}
                >
                  {formatSignedAmount(sector.net_inflow)}
                </TableCell>
                <TableCell
                  className={cn(
                    "text-right tabular-nums",
                    changeClass(rowFlowRatio(sector))
                  )}
                >
                  {formatRatioPct(rowFlowRatio(sector))}
                </TableCell>
              </TableRow>
            );
          })}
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
