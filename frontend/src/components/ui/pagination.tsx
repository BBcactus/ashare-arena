import { ChevronLeft, ChevronRight } from "lucide-react"

import { Button } from "@/components/ui/button"
import { cn } from "@/lib/utils"
import type { PaginationMeta } from "@/lib/types"

export type { PaginationMeta } from "@/lib/types"

const paginationClassName =
  "flex flex-wrap items-center justify-between gap-2 border-t pt-2 text-[11px] text-muted-foreground"

interface CursorPaginationProps {
  total: number
  hasPrevious: boolean
  hasMore: boolean
  isFetching?: boolean
  onPrevious: () => void
  onNext: () => void
  unit?: string
  description?: string
  className?: string
}

/** 游标分页只提供前后翻页，不把游标栈当成可跳转的页码。 */
export function CursorPagination({
  total,
  hasPrevious,
  hasMore,
  isFetching = false,
  onPrevious,
  onNext,
  unit = "个会话",
  description,
  className,
}: CursorPaginationProps) {
  return (
    <div className={cn(paginationClassName, className)}>
      <span>
        共 <b className="tabular-nums text-foreground">{total}</b> {unit}
        {description}
      </span>
      <div className="flex flex-wrap items-center gap-1">
        <Button
          size="sm"
          variant="outline"
          className="h-7 px-2"
          disabled={!hasPrevious || isFetching}
          onClick={onPrevious}
        >
          <ChevronLeft />
          上一页
        </Button>
        <Button
          size="sm"
          variant="outline"
          className="h-7 px-2"
          disabled={!hasMore || isFetching}
          onClick={onNext}
        >
          下一页
          <ChevronRight />
        </Button>
      </div>
    </div>
  )
}

interface PaginationProps {
  pagination: PaginationMeta | undefined
  onChange: (page: number) => void
  onPageSizeChange?: (pageSize: number) => void
  pageSizeOptions?: number[]
  /** 单位名词，如「只」「条」「个板块」。 */
  unit?: string
  className?: string
}

/** 页码序列：首尾常驻，当前页左右各 1 页，其余用省略号。 */
function pageItems(page: number, totalPages: number): (number | "gap")[] {
  if (totalPages <= 7) return Array.from({ length: totalPages }, (_, i) => i + 1)
  const items: (number | "gap")[] = [1]
  const start = Math.max(2, Math.min(page - 1, totalPages - 4))
  const end = Math.min(totalPages - 1, Math.max(page + 1, 5))
  if (start > 2) items.push("gap")
  for (let i = start; i <= end; i += 1) items.push(i)
  if (end < totalPages - 1) items.push("gap")
  items.push(totalPages)
  return items
}

/** 统一分页条：页码 + 上一页/下一页 + 可选每页条数。配合后端 `fact.pagination` 使用。 */
export function Pagination({
  pagination,
  onChange,
  onPageSizeChange,
  pageSizeOptions = [20, 50, 100],
  unit = "条",
  className,
}: PaginationProps) {
  if (!pagination || pagination.total_pages <= 0) return null
  const { page, page_size: pageSize, total, total_pages: totalPages } = pagination
  const from = total === 0 ? 0 : (page - 1) * pageSize + 1
  const to = Math.min(page * pageSize, total)

  return (
    <div
      className={cn(
        paginationClassName,
        className
      )}
    >
      <span>
        第 <b className="tabular-nums text-foreground">{from}</b>–
        <b className="tabular-nums text-foreground">{to}</b> {unit} · 共{" "}
        <b className="tabular-nums text-foreground">{total}</b> {unit} · 第 {page}/{totalPages} 页
      </span>
      <div className="flex flex-wrap items-center gap-1">
        {onPageSizeChange && (
          <div className="mr-1 flex items-center gap-1">
            {pageSizeOptions.map((size) => (
              <Button
                key={size}
                size="sm"
                variant={size === pageSize ? "secondary" : "ghost"}
                className="h-7 px-2"
                onClick={() => onPageSizeChange(size)}
              >
                {size}/页
              </Button>
            ))}
          </div>
        )}
        <Button
          size="sm"
          variant="outline"
          className="h-7 px-2"
          disabled={page <= 1}
          onClick={() => onChange(page - 1)}
        >
          <ChevronLeft />
        </Button>
        {pageItems(page, totalPages).map((item, index) =>
          item === "gap" ? (
            <span key={`gap-${index}`} className="px-1">
              …
            </span>
          ) : (
            <Button
              key={item}
              size="sm"
              variant={item === page ? "default" : "outline"}
              className="h-7 min-w-7 px-2"
              onClick={() => onChange(item)}
            >
              {item}
            </Button>
          )
        )}
        <Button
          size="sm"
          variant="outline"
          className="h-7 px-2"
          disabled={page >= totalPages}
          onClick={() => onChange(page + 1)}
        >
          <ChevronRight />
        </Button>
      </div>
    </div>
  )
}
