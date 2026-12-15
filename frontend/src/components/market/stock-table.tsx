import { useState, type ReactNode } from "react";
import {
  DataTable,
  type TableSort,
  type DataColumn,
} from "@/components/ui/data-table";
import { Button } from "@/components/ui/button";
import { Pagination } from "@/components/ui/pagination";
import { useMarketSearch, useRanking } from "@/lib/queries";
import {
  changeClass,
  formatAmount,
  formatLots,
  formatPrice,
  formatRatioPct,
  toNumber,
} from "@/lib/format";
import type { RankingItem, RankingSort } from "@/lib/types";
import { marketGapMessage, marketLoadErrorMessage, marketPartialMessage } from "@/lib/market-messages";
import { EmptyState, ErrorState, TableSkeleton } from "./data-state";
type StockRow = Pick<
  RankingItem,
  "code" | "name" | "volume" | "amount" | "turnover_rate"
> & { price: string | number | null; change_pct: string | number | null };
function StockRows({
  items,
  onSelect,
  sort,
  onSortChange,
}: {
  items: StockRow[];
  onSelect: (code: string) => void;
  sort?: TableSort | null;
  onSortChange?: (sort: TableSort | null) => void;
}) {
  const columns: DataColumn<StockRow>[] = [
    {
      key: "code",
      label: "代码",
      width: 90,
      value: (r) => r.code,
      sortable: !onSortChange,
    },
    {
      key: "name",
      label: "名称",
      width: 120,
      value: (r) => r.name,
      sortable: !onSortChange,
    },
    {
      key: "price",
      label: "现价",
      value: (r) => toNumber(r.price),
      render: (r) => (
        <span className={changeClass(r.change_pct)}>
          {formatPrice(r.price)}
        </span>
      ),
      sortable: !onSortChange,
      align: "right",
      className: "tabular-nums",
    },
    {
      key: "change_pct",
      label: "涨跌幅",
      value: (r) => toNumber(r.change_pct),
      render: (r) => (
        <span className={changeClass(r.change_pct)}>
          {formatRatioPct(r.change_pct)}
        </span>
      ),
      align: "right",
      className: "tabular-nums",
    },
    {
      key: "volume",
      label: "成交量",
      value: (r) => r.volume,
      render: (r) => formatLots(r.volume),
      align: "right",
      className: "tabular-nums",
    },
    {
      key: "amount",
      label: "成交额",
      value: (r) => toNumber(r.amount),
      render: (r) => formatAmount(r.amount),
      align: "right",
      className: "tabular-nums",
    },
    {
      key: "turnover_rate",
      label: "换手率",
      value: (r) => toNumber(r.turnover_rate),
      render: (r) => formatRatioPct(r.turnover_rate, 2, false),
      align: "right",
      className: "tabular-nums",
    },
  ];
  return (
    <DataTable
      storageKey="ashare.market.stocks.table.v1"
      rows={items}
      columns={columns}
      rowKey={(r) => r.code}
      onRowClick={(r) => onSelect(r.code)}
      sort={sort}
      onSortChange={onSortChange}
    />
  );
}
interface StockTableProps {
  onSelect: (code: string) => void;
  /** 受控模式（如 `/market/stocks` 把状态放 URL）；不传则组件内部管理。 */
  sort?: RankingSort | null;
  direction?: "asc" | "desc";
  page?: number;
  pageSize?: number;
  onSortChange?: (sort: RankingSort | null, direction?: "asc" | "desc") => void;
  onPageChange?: (page: number) => void;
  onPageSizeChange?: (pageSize: number) => void;
  /** 搜索词（代码/名称/拼音首字母）：非空时走搜索接口，不分页。 */
  q?: string;
  onClearSearch?: () => void;
}

/** 个股列表：全市场（约 5000+ 只）服务端分页，3s 刷新。 */
export function StockTable({
  onSelect,
  sort: sortProp,
  direction: directionProp,
  page: pageProp,
  pageSize: sizeProp,
  onSortChange,
  onPageChange,
  onPageSizeChange,
  q,
  onClearSearch,
}: StockTableProps) {
  const [innerDirection, setInnerDirection] = useState<"asc" | "desc">("desc");
  const [innerSort, setInnerSort] = useState<RankingSort | null>(null);
  const [innerPage, setInnerPage] = useState(1);
  const [innerPageSize, setInnerPageSize] = useState(20);

  const direction = directionProp ?? innerDirection;
  const sort = sortProp === undefined ? innerSort : sortProp;
  const page = pageProp ?? innerPage;
  const pageSize = sizeProp ?? innerPageSize;

  const setSort = (next: RankingSort | null, nextDirection: "asc" | "desc") => {
    setInnerSort(next);
    setInnerDirection(nextDirection);
    setInnerPage(1);
    if (onSortChange) onSortChange(next, nextDirection);
    else onPageChange?.(1);
  };
  const setPage = (next: number) => {
    setInnerPage(next);
    onPageChange?.(next);
  };
  const setPageSize = (next: number) => {
    setInnerPageSize(next);
    setInnerPage(1);
    if (onPageSizeChange) onPageSizeChange(next);
    else onPageChange?.(1);
  };

  const keyword = (q ?? "").trim();
  const searching = keyword.length > 0;
  const query = useRanking(sort ?? "change_pct", page, pageSize, sort ? direction : "desc");
  const searchQuery = useMarketSearch(keyword, 50);

  // 搜索态保持后端相关性排序（精确代码 > 名称 > 首字母前缀 > 包含）
  const searchItems = (searchQuery.data?.fact?.stocks ?? []).map((row) => ({
    code: row.code,
    name: row.name,
    price: row.price,
    change_pct: row.change_pct,
    volume: null as number | null,
    amount: null as string | null,
    turnover_rate: null as string | null,
  }));

  let content: ReactNode;
  if (searching && searchQuery.isPending) {
    content = <TableSkeleton rows={8} />;
  } else if (searching && searchQuery.isError) {
    content = (
      <ErrorState
        message={marketLoadErrorMessage("stock-list")}
        onRetry={() => void searchQuery.refetch()}
      />
    );
  } else if (searching) {
    const result = searchQuery.data;
    content =
      searchItems.length === 0 ? (
        <EmptyState message={marketGapMessage("stock-list", result?.gap, "没有匹配的个股")} />
      ) : (
        <div className="flex h-full min-h-0 flex-col">
          <div className="mb-2 flex shrink-0 items-center justify-between text-xs text-muted-foreground">
            <span>
              搜索「{keyword}」 · {searchItems.length} 条
            </span>
            {onClearSearch && (
              <Button variant="ghost" size="sm" onClick={onClearSearch}>
                清空搜索
              </Button>
            )}
          </div>
          <div className="min-h-0 flex-1 overflow-auto">
            <StockRows items={searchItems} onSelect={onSelect} />
          </div>
        </div>
      );
  } else if (query.isPending) {
    content = <TableSkeleton rows={10} />;
  } else if (query.isError) {
    content = (
      <ErrorState
        message={marketLoadErrorMessage("stock-list")}
        onRetry={() => void query.refetch()}
      />
    );
  } else {
    const result = query.data;
    const items = result?.fact?.items ?? [];
    if (!result?.fact || items.length === 0) {
      content = <EmptyState message={marketGapMessage("stock-list", result?.gap, "暂无个股行情")} />;
    } else {
      content = (
        <div className="flex h-full min-h-0 flex-col">
          {result.gap ? (
            <p className="mb-2 text-xs text-muted-foreground">{marketPartialMessage("stock-list")}</p>
          ) : null}
          <div className="min-h-0 flex-1 overflow-auto">
            <StockRows
              items={items}
              onSelect={onSelect}
              sort={sort ? { column: sort, direction } : null}
              onSortChange={(next) =>
                setSort(next?.column as RankingSort ?? null, next?.direction ?? "desc")
              }
            />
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

  return <div className="flex h-full min-h-0 flex-col gap-3">{content}</div>;
}
