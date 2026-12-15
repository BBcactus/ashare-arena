import { ChevronLeft, ChevronRight } from "lucide-react"

import { Button } from "@/components/ui/button"
import { pageItems, paginationView } from "@/lib/pagination-model"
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

/** 统一分页条：页码 + 上一页/下一页 + 可选每页条数。配合后端 `fact.pagination` 使用。 */
export function Pagination({
  pagination,
  onChange,
  onPageSizeChange,
  pageSizeOptions = [20, 50, 100],
  unit = "条",
  className,
}: PaginationProps) {
  const view = paginationView(pagination)
  if (!view) return null
  const { page, pageSize, total, totalPages, from, to, canPrevious, canNext } = view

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
          aria-label="上一页"
          disabled={!canPrevious}
          onClick={() => onChange(page - 1)}
        >
          <ChevronLeft aria-hidden="true" />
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
              aria-label={`第 ${item} 页`}
              aria-current={item === page ? "page" : undefined}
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
          aria-label="下一页"
          disabled={!canNext}
          onClick={() => onChange(page + 1)}
        >
          <ChevronRight aria-hidden="true" />
        </Button>
      </div>
    </div>
  )
}
