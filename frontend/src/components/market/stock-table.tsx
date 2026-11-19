import { useState } from "react";
import type { ReactNode } from "react";

import { Button } from "@/components/ui/button";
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
  formatLots,
  formatPrice,
  formatRatioPct,
} from "@/lib/format";
import { useRanking } from "@/lib/queries";
import type { RankingSort } from "@/lib/types";
import { cn } from "@/lib/utils";

import { EmptyState, ErrorState, TableSkeleton } from "./data-state";

const SORT_OPTIONS: { value: RankingSort; label: string }[] = [
  { value: "change_pct", label: "涨跌幅" },
  { value: "amount", label: "成交额" },
  { value: "turnover_rate", label: "换手率" },
];

interface StockTableProps {
  onSelect: (code: string) => void;
}

/** 个股列表：100 只，3s 刷新，行点击打开详情抽屉。 */
export function StockTable({ onSelect }: StockTableProps) {
  const [sort, setSort] = useState<RankingSort>("change_pct");
  const query = useRanking(sort);

  let content: ReactNode;
  if (query.isPending) {
    content = <TableSkeleton rows={10} />;
  } else if (query.isError) {
    content = (
      <ErrorState
        message={query.error.message}
        onRetry={() => void query.refetch()}
      />
    );
  } else {
    const result = query.data;
    const items = result?.fact?.items ?? [];
    if (!result?.fact || items.length === 0) {
      content = <EmptyState message={result?.gap ?? "暂无个股行情"} />;
    } else {
      content = (
        <>
          {result.gap ? (
            <p className="mb-2 text-xs text-muted-foreground">{result.gap}</p>
          ) : null}
          <Table className="min-w-[720px]">
            <TableHeader>
              <TableRow>
                <TableHead>代码</TableHead>
                <TableHead>名称</TableHead>
                <TableHead className="text-right">现价</TableHead>
                <TableHead className="text-right">涨跌幅</TableHead>
                <TableHead className="text-right">成交量</TableHead>
                <TableHead className="text-right">成交额</TableHead>
                <TableHead className="text-right">换手率</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {items.map((item) => (
                <TableRow
                  key={item.code}
                  className="cursor-pointer"
                  onClick={() => onSelect(item.code)}
                >
                  <TableCell className="font-mono text-xs">
                    {item.code}
                  </TableCell>
                  <TableCell className="whitespace-nowrap">
                    {item.name}
                  </TableCell>
                  <TableCell
                    className={cn(
                      "text-right tabular-nums",
                      changeClass(item.change_pct)
                    )}
                  >
                    {formatPrice(item.price)}
                  </TableCell>
                  <TableCell
                    className={cn(
                      "text-right tabular-nums",
                      changeClass(item.change_pct)
                    )}
                  >
                    {formatRatioPct(item.change_pct)}
                  </TableCell>
                  <TableCell className="text-right tabular-nums">
                    {formatLots(item.volume)}
                  </TableCell>
                  <TableCell className="text-right tabular-nums">
                    {formatAmount(item.amount)}
                  </TableCell>
                  <TableCell className="text-right tabular-nums">
                    {formatRatioPct(item.turnover_rate, 2, false)}
                  </TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </>
      );
    }
  }

  return (
    <div className="space-y-3">
      <div className="flex flex-wrap items-center gap-2">
        <span className="text-xs text-muted-foreground">排序</span>
        {SORT_OPTIONS.map((option) => (
          <Button
            key={option.value}
            size="sm"
            variant={sort === option.value ? "default" : "outline"}
            onClick={() => setSort(option.value)}
          >
            {option.label}
          </Button>
        ))}
        <span className="ml-auto text-xs text-muted-foreground">
          3 秒刷新 · 点击行查看详情
        </span>
      </div>
      {content}
    </div>
  );
}
