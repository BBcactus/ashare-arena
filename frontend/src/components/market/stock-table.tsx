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
import { Pagination } from "@/components/ui/pagination";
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
  /** 受控模式（如 `/market/stocks` 把状态放 URL）；不传则组件内部管理。 */
  sort?: RankingSort;
  page?: number;
  pageSize?: number;
  onSortChange?: (sort: RankingSort) => void;
  onPageChange?: (page: number) => void;
  onPageSizeChange?: (pageSize: number) => void;
}

/** 个股列表：全市场（约 5000+ 只）服务端分页，3s 刷新。 */
export function StockTable({
  onSelect,
  sort: sortProp,
  page: pageProp,
  pageSize: sizeProp,
  onSortChange,
  onPageChange,
  onPageSizeChange,
}: StockTableProps) {
  const [innerSort, setInnerSort] = useState<RankingSort>("change_pct");
  const [innerPage, setInnerPage] = useState(1);
  const [innerPageSize, setInnerPageSize] = useState(20);

  const sort = sortProp ?? innerSort;
  const page = pageProp ?? innerPage;
  const pageSize = sizeProp ?? innerPageSize;

  const setSort = (next: RankingSort) => {
    setInnerSort(next);
    onSortChange?.(next);
    setPage(1);
  };
  const setPage = (next: number) => {
    setInnerPage(next);
    onPageChange?.(next);
  };
  const setPageSize = (next: number) => {
    setInnerPageSize(next);
    onPageSizeChange?.(next);
    setPage(1);
  };

  const query = useRanking(sort, page, pageSize);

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
        <div className="flex h-full min-h-0 flex-col">
          {result.gap ? (
            <p className="mb-2 text-xs text-muted-foreground">{result.gap}</p>
          ) : null}
          <div className="min-h-0 flex-1 overflow-auto">
          <Table className="min-w-[560px] md:min-w-[720px]">
            <TableHeader>
              <TableRow>
                <TableHead>代码</TableHead>
                <TableHead>名称</TableHead>
                <TableHead className="text-right">现价</TableHead>
                <TableHead className="text-right">涨跌幅</TableHead>
                <TableHead className="hidden text-right md:table-cell">成交量</TableHead>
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
                  <TableCell className="hidden text-right tabular-nums md:table-cell">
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
          </div>
          <Pagination
            className="mt-2 shrink-0"
            pagination={result.fact.pagination}
            onChange={setPage}
            onPageSizeChange={(size) => {
              setPageSize(size);
              setPage(1);
            }}
            unit="只"
          />
        </div>
      );
    }
  }

  return (
    <div className="flex h-full min-h-0 flex-col gap-3">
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
