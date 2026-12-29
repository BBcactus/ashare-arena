/**
 * `DataTable`：管理端列表的统一数据表格（设计文档 §4.2 / §4.1）。
 *
 * - 四态内建：加载骨架（`TableSkeleton`）/ 错误（`ErrorState`，带 request_id）/
 *   空态（`EmptyState`，清筛选或自定义动作）/ 数据；
 * - 移动端（`<md`）默认降级为卡片（`mobileLayout="cards"`），也可选横向滚动；
 * - 服务端分页（`Pagination`）与可选列排序由调用方给状态，本组件不持有查询；
 * - 行操作列固定在右侧（`sticky right-0`），每行最多一个主操作 + `⋯` 菜单由调用方组织。
 *
 * 明确不做：拖拽列宽、列宽/列序持久化、表格虚拟滚动（设计文档 §4.2）。
 */
import * as React from "react";
import { ArrowDown, ArrowUp, ArrowUpDown } from "lucide-react";

import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import { Pagination } from "@/components/ui/pagination";
import {
  Table,
  TableBody,
  TableCaption,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { adminErrorMessage } from "@/lib/admin-errors";
import { cn } from "@/lib/utils";
import { asyncErrorRequestId } from "./async-content";
import { EmptyState, ErrorState, TableSkeleton } from "./states";

export type DataTableAlign = "left" | "center" | "right";
export type DataTableSortDirection = "asc" | "desc";

export interface DataTableSort {
  readonly id: string;
  readonly direction: DataTableSortDirection;
}

export interface DataTableColumn<T> {
  readonly id: string;
  readonly header: React.ReactNode;
  readonly cell: (row: T, index: number) => React.ReactNode;
  readonly align?: DataTableAlign;
  readonly sortable?: boolean;
  readonly hideOnMobile?: boolean;
  readonly className?: string;
}

export interface DataTableEmptyConfig {
  readonly message?: string;
  readonly action?: React.ReactNode;
  readonly actionLabel?: string;
  readonly onClear?: () => void;
}

export interface DataTableProps<T> {
  readonly columns: readonly DataTableColumn<T>[];
  readonly rows: readonly T[];
  readonly rowKey: (row: T, index: number) => React.Key;
  /** 行级附加类名（如非正常行加浅底色强调）；桌面 `<tr>` 与移动卡片都会应用到。 */
  readonly rowClassName?: (row: T, index: number) => string | undefined;
  readonly isLoading?: boolean;
  readonly error?: unknown;
  /** 显式空态（如后端返回 gap 而不是空数组）；`rows` 为空也会进入空态。 */
  readonly isEmpty?: boolean;
  readonly empty?: DataTableEmptyConfig;
  readonly page?: number;
  readonly pageSize?: number;
  readonly total?: number;
  readonly onPageChange?: (page: number) => void;
  readonly onRetry?: () => void;
  readonly onRowClick?: (row: T, index: number) => void;
  /** 行操作列内容；给这个 prop 才显示右固定操作列。 */
  readonly rowActions?: (row: T, index: number) => React.ReactNode;
  readonly actionsHeader?: React.ReactNode;
  readonly mobileLayout?: "cards" | "scroll";
  readonly toolbar?: React.ReactNode;
  readonly sort?: DataTableSort | null;
  readonly onSortChange?: (next: DataTableSort | null) => void;
  /**
   * 当前展开的行的 key 集合（`rowKey` 返回值；T3.3 追加的可选能力）。
   * 与 `renderExpandedRow` 搭配；不传时表格行为与之前完全一致。
   */
  readonly expandedKeys?: ReadonlySet<React.Key>;
  /**
   * 展开行内容：桌面在行下方渲染一条子行（`colSpan` 覆盖全部列），
   * 移动卡片在卡片底部追加同样内容；不传则不支持展开。
   */
  readonly renderExpandedRow?: (row: T, index: number) => React.ReactNode;
  readonly caption?: string;
  readonly getRowAriaLabel?: (row: T, index: number) => string;
  /** 行点击弹出浮层时的 ARIA 语义（如通知行打开详情 Sheet → `"dialog"`）。 */
  readonly getRowAriaHasPopup?: (row: T, index: number) => React.AriaAttributes["aria-haspopup"];
  /** 分页单位，如「条」「只」。 */
  readonly unit?: string;
  readonly className?: string;
}

/** 纯函数：同列 asc → desc → 取消；换列从 asc 开始。 */
export function nextDataTableSort(
  current: DataTableSort | null | undefined,
  columnId: string,
): DataTableSort | null {
  if (!current || current.id !== columnId) {
    return { id: columnId, direction: "asc" };
  }
  if (current.direction === "asc") {
    return { id: columnId, direction: "desc" };
  }
  return null;
}

/** 数字列右对齐并用等宽数字；居中对齐用于状态徽章。 */
export function dataTableAlignClass(align: DataTableAlign = "left"): string {
  if (align === "right") return "text-right tabular-nums";
  if (align === "center") return "text-center";
  return "text-left";
}

/** 错误经 `adminErrorMessage` 转译，严禁把原始 `error.message` 直接上屏。 */
export function resolveDataTableError(error: unknown): {
  message: string;
  requestId?: string;
} {
  if (typeof error === "string") {
    const trimmed = error.trim();
    return { message: trimmed || "加载失败" };
  }
  return {
    message: adminErrorMessage(error),
    requestId: asyncErrorRequestId(error),
  };
}

function hasErrorValue(error: unknown): boolean {
  return error !== undefined && error !== null && error !== "" && error !== false;
}

export function DataTable<T>({
  columns,
  rows,
  rowKey,
  rowClassName,
  isLoading = false,
  error,
  isEmpty,
  empty,
  page = 1,
  pageSize = 20,
  total,
  onPageChange,
  onRetry,
  onRowClick,
  rowActions,
  actionsHeader = "操作",
  mobileLayout = "cards",
  toolbar,
  sort,
  onSortChange,
  expandedKeys,
  renderExpandedRow,
  caption,
  getRowAriaLabel,
  getRowAriaHasPopup,
  unit = "条",
  className,
}: DataTableProps<T>) {
  const expandable = typeof renderExpandedRow === "function";
  const isRowExpanded = (key: React.Key) => expandable && Boolean(expandedKeys?.has(key));
  const errorVisible = hasErrorValue(error);
  const emptyVisible = !isLoading && !errorVisible && (isEmpty === true || rows.length === 0);
  const state = isLoading
    ? "loading"
    : errorVisible
      ? "error"
      : emptyVisible
        ? "empty"
        : "ready";
  const showCards = mobileLayout === "cards";
  const sortable = onSortChange != null;
  const safePageSize = pageSize > 0 ? pageSize : 20;
  const safePage = page > 0 ? page : 1;
  const effectiveTotal = total ?? rows.length;
  const resolvedError = errorVisible ? resolveDataTableError(error) : null;

  const activateRow = (row: T, index: number) => {
    onRowClick?.(row, index);
  };
  const handleRowKeyDown = (
    event: React.KeyboardEvent<HTMLElement>,
    row: T,
    index: number,
  ) => {
    if (event.key !== "Enter" && event.key !== " ") return;
    if (event.target !== event.currentTarget) return;
    event.preventDefault();
    activateRow(row, index);
  };

  return (
    <div
      data-slot="data-table"
      data-state={state}
      data-mobile-layout={mobileLayout}
      className={cn("space-y-3", className)}
    >
      {toolbar ? (
        <div data-slot="data-table-toolbar" className="flex flex-wrap items-center gap-2">
          {toolbar}
        </div>
      ) : null}

      {isLoading ? (
        <TableSkeleton />
      ) : resolvedError ? (
        <div data-slot="data-table-error">
          <ErrorState
            message={resolvedError.message}
            requestId={resolvedError.requestId}
            onRetry={onRetry}
          />
        </div>
      ) : emptyVisible ? (
        <div data-slot="data-table-empty">
          <EmptyState
            message={empty?.message}
            action={empty?.action}
            actionLabel={empty?.actionLabel}
            onClear={empty?.onClear}
          />
        </div>
      ) : (
        <>
          <div
            data-slot="data-table-table"
            className={cn(showCards && "hidden md:block")}
          >
            <Table className="text-sm">
              {caption ? <TableCaption>{caption}</TableCaption> : null}
              <TableHeader>
                <TableRow className="hover:bg-transparent">
                  {columns.map((column) => {
                    const active = sort?.id === column.id;
                    const canSort = sortable && column.sortable === true;
                    const ariaSort = active
                      ? sort?.direction === "asc"
                        ? "ascending"
                        : "descending"
                      : undefined;
                    return (
                      <TableHead
                        key={column.id}
                        aria-sort={ariaSort}
                        className={cn(
                          "h-9 px-3 text-xs text-muted-foreground",
                          dataTableAlignClass(column.align),
                          column.className,
                        )}
                      >
                        {canSort ? (
                          <Button
                            type="button"
                            variant="ghost"
                            size="sm"
                            className={cn(
                              "-mx-1.5 h-7 gap-1 px-1.5 text-xs font-medium",
                              active ? "text-foreground" : "text-muted-foreground",
                            )}
                            onClick={() => onSortChange?.(nextDataTableSort(sort, column.id))}
                          >
                            {column.header}
                            {active ? (
                              sort?.direction === "asc" ? (
                                <ArrowUp className="size-3.5" aria-hidden="true" />
                              ) : (
                                <ArrowDown className="size-3.5" aria-hidden="true" />
                              )
                            ) : (
                              <ArrowUpDown className="size-3.5 opacity-50" aria-hidden="true" />
                            )}
                          </Button>
                        ) : (
                          column.header
                        )}
                      </TableHead>
                    );
                  })}
                  {rowActions ? (
                    <TableHead className="sticky right-0 z-10 h-9 w-px whitespace-nowrap border-l bg-muted px-3 text-right text-xs text-muted-foreground">
                      {actionsHeader}
                    </TableHead>
                  ) : null}
                </TableRow>
              </TableHeader>
              <TableBody>
                {rows.map((row, index) => {
                  const key = rowKey(row, index);
                  const rowLabel = getRowAriaLabel?.(row, index);
                  const rowPopup = getRowAriaHasPopup?.(row, index);
                  const expanded = isRowExpanded(key);
                  return (
                    <React.Fragment key={key}>
                      <TableRow
                        className={cn(
                          "group",
                          onRowClick && "cursor-pointer",
                          rowClassName?.(row, index),
                        )}
                        tabIndex={onRowClick ? 0 : undefined}
                        aria-label={rowLabel}
                        aria-haspopup={rowPopup}
                        aria-expanded={expandable ? expanded : undefined}
                        onClick={onRowClick ? () => activateRow(row, index) : undefined}
                        onKeyDown={
                          onRowClick
                            ? (event) => handleRowKeyDown(event, row, index)
                            : undefined
                        }
                      >
                        {columns.map((column) => (
                          <TableCell
                            key={column.id}
                            className={cn(
                              "px-3 py-2.5 text-sm",
                              dataTableAlignClass(column.align),
                              column.className,
                            )}
                          >
                            {column.cell(row, index)}
                          </TableCell>
                        ))}
                        {rowActions ? (
                          <TableCell
                            className="sticky right-0 z-10 w-px whitespace-nowrap border-l bg-background px-3 py-2.5 text-right transition-colors group-hover:bg-muted/50"
                            onClick={(event) => event.stopPropagation()}
                            onKeyDown={(event) => event.stopPropagation()}
                          >
                            {rowActions(row, index)}
                          </TableCell>
                        ) : null}
                      </TableRow>
                      {expanded && renderExpandedRow ? (
                        <TableRow
                          data-slot="data-table-expanded-row"
                          className="bg-muted/40 hover:bg-muted/40"
                        >
                          <TableCell
                            colSpan={columns.length + (rowActions ? 1 : 0)}
                            className="px-3 py-2.5 text-xs"
                          >
                            {renderExpandedRow(row, index)}
                          </TableCell>
                        </TableRow>
                      ) : null}
                    </React.Fragment>
                  );
                })}
              </TableBody>
            </Table>
          </div>

          {showCards ? (
            <div data-slot="data-table-cards" className="space-y-2 md:hidden">
              {rows.map((row, index) => {
                const key = rowKey(row, index);
                const rowLabel = getRowAriaLabel?.(row, index);
                const rowPopup = getRowAriaHasPopup?.(row, index);
                const expanded = isRowExpanded(key);
                const visibleColumns = columns.filter((column) => !column.hideOnMobile);
                return (
                  <Card
                    key={key}
                    role={onRowClick ? "button" : undefined}
                    tabIndex={onRowClick ? 0 : undefined}
                    aria-label={rowLabel}
                    aria-haspopup={rowPopup}
                    aria-expanded={expandable ? expanded : undefined}
                    className={cn(
                      onRowClick && "cursor-pointer",
                      rowClassName?.(row, index),
                    )}
                    onClick={onRowClick ? () => activateRow(row, index) : undefined}
                    onKeyDown={
                      onRowClick
                        ? (event) => handleRowKeyDown(event, row, index)
                        : undefined
                    }
                  >
                    <CardContent className="space-y-2 p-3">
                      {visibleColumns.map((column) => (
                        <div
                          key={column.id}
                          className="flex items-baseline justify-between gap-3"
                        >
                          <span className="shrink-0 text-xs text-muted-foreground">
                            {column.header}
                          </span>
                          <span
                            className={cn(
                              "min-w-0 break-words text-right text-sm",
                              dataTableAlignClass(column.align),
                            )}
                          >
                            {column.cell(row, index)}
                          </span>
                        </div>
                      ))}
                      {rowActions ? (
                        <div
                          className="flex justify-end gap-1 border-t pt-2"
                          onClick={(event) => event.stopPropagation()}
                          onKeyDown={(event) => event.stopPropagation()}
                        >
                          {rowActions(row, index)}
                        </div>
                      ) : null}
                      {expanded && renderExpandedRow ? (
                        <div
                          data-slot="data-table-expanded-card"
                          className="border-t pt-2 text-xs"
                          onClick={(event) => event.stopPropagation()}
                          onKeyDown={(event) => event.stopPropagation()}
                        >
                          {renderExpandedRow(row, index)}
                        </div>
                      ) : null}
                    </CardContent>
                  </Card>
                );
              })}
            </div>
          ) : null}
        </>
      )}

      {!isLoading && !resolvedError && !emptyVisible && onPageChange && effectiveTotal > 0 ? (
        <Pagination
          pagination={{
            page: safePage,
            page_size: safePageSize,
            total: effectiveTotal,
            total_pages: Math.max(1, Math.ceil(effectiveTotal / safePageSize)),
          }}
          onChange={onPageChange}
          unit={unit}
        />
      ) : null}
    </div>
  );
}
