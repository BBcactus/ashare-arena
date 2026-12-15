import * as React from "react"

import { resolveTableEdges, type TableScrollEdges } from "@/lib/table-scroll"
import { cn } from "@/lib/utils"

function assignRef<T>(ref: React.Ref<T> | undefined, value: T | null) {
  if (!ref) return
  if (typeof ref === "function") ref(value)
  else (ref as React.MutableRefObject<T | null>).current = value
}

const Table = React.forwardRef<
  HTMLTableElement,
  Omit<React.HTMLAttributes<HTMLTableElement>, "onScroll"> & {
    mobileLayout?: "scroll" | "cards"
    /** 真正的横滚容器；需要操作 scrollLeft 的调用方（如 DataTable 拖拽）从这里拿。 */
    viewportRef?: React.Ref<HTMLDivElement>
    viewportClassName?: string
    /** 横滚容器上的滚动回调（表格本身的 onScroll 不再有意义）。 */
    onScroll?: React.UIEventHandler<HTMLDivElement>
  }
>(
  (
    {
      className,
      mobileLayout = "scroll",
      viewportRef,
      viewportClassName,
      onScroll,
      ...props
    },
    ref,
  ) => {
    const scrollerRef = React.useRef<HTMLDivElement | null>(null)
    const [edges, setEdges] = React.useState<TableScrollEdges>({
      left: false,
      right: false,
      scrollable: false,
    })

    const measure = React.useCallback(() => {
      const el = scrollerRef.current
      if (!el) return
      const next = resolveTableEdges(
        el.scrollLeft,
        el.scrollWidth,
        el.clientWidth,
      )
      setEdges((prev) =>
        prev.left === next.left &&
        prev.right === next.right &&
        prev.scrollable === next.scrollable
          ? prev
          : next,
      )
    }, [])

    const attachScroller = React.useCallback(
      (node: HTMLDivElement | null) => {
        scrollerRef.current = node
        assignRef(viewportRef, node)
      },
      [viewportRef],
    )

    React.useEffect(() => {
      const el = scrollerRef.current
      measure()
      if (!el) return
      const observer =
        typeof ResizeObserver === "undefined"
          ? null
          : new ResizeObserver(() => measure())
      observer?.observe(el)
      if (el.firstElementChild) observer?.observe(el.firstElementChild)
      return () => observer?.disconnect()
    }, [measure])

    return (
      <div className="relative w-full">
        <div
          ref={attachScroller}
          onScroll={(event) => {
            measure()
            onScroll?.(event)
          }}
          tabIndex={edges.scrollable ? 0 : undefined}
          role={edges.scrollable ? "group" : undefined}
          aria-label={edges.scrollable ? "表格内容可横向滚动" : undefined}
          data-table-scroll={edges.scrollable ? "true" : undefined}
          className={cn(
            "w-full overflow-auto focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-inset",
            viewportClassName,
          )}
        >
          <table
            ref={ref}
            data-mobile-layout={mobileLayout}
            className={cn("w-full caption-bottom text-xs", className)}
            {...props}
          />
        </div>
        {edges.left ? (
          <div
            aria-hidden="true"
            data-table-fade="left"
            className="pointer-events-none absolute inset-y-0 left-0 w-6 bg-gradient-to-r from-foreground/15 to-transparent"
          />
        ) : null}
        {edges.right ? (
          <div
            aria-hidden="true"
            data-table-fade="right"
            className="pointer-events-none absolute inset-y-0 right-0 w-6 bg-gradient-to-l from-foreground/15 to-transparent"
          />
        ) : null}
      </div>
    )
  },
)
Table.displayName = "Table"

const TableHeader = React.forwardRef<
  HTMLTableSectionElement,
  React.HTMLAttributes<HTMLTableSectionElement>
>(({ className, ...props }, ref) => (
  <thead ref={ref} className={cn("[&_tr]:border-b", className)} {...props} />
))
TableHeader.displayName = "TableHeader"

const TableBody = React.forwardRef<
  HTMLTableSectionElement,
  React.HTMLAttributes<HTMLTableSectionElement>
>(({ className, ...props }, ref) => (
  <tbody
    ref={ref}
    className={cn("[&_tr:last-child]:border-0", className)}
    {...props}
  />
))
TableBody.displayName = "TableBody"

const TableFooter = React.forwardRef<
  HTMLTableSectionElement,
  React.HTMLAttributes<HTMLTableSectionElement>
>(({ className, ...props }, ref) => (
  <tfoot
    ref={ref}
    className={cn(
      "border-t bg-muted/50 font-medium [&>tr]:last:border-b-0",
      className
    )}
    {...props}
  />
))
TableFooter.displayName = "TableFooter"

const TableRow = React.forwardRef<
  HTMLTableRowElement,
  React.HTMLAttributes<HTMLTableRowElement>
>(({ className, ...props }, ref) => (
  <tr
    ref={ref}
    className={cn(
      "border-b transition-colors hover:bg-muted/50 data-[state=selected]:bg-muted",
      className
    )}
    {...props}
  />
))
TableRow.displayName = "TableRow"

const TableHead = React.forwardRef<
  HTMLTableCellElement,
  React.ThHTMLAttributes<HTMLTableCellElement>
>(({ className, ...props }, ref) => (
  <th
    ref={ref}
    className={cn(
      "h-10 whitespace-nowrap bg-muted/40 px-3 text-left text-xs align-middle font-medium text-muted-foreground [&:has([role=checkbox])]:pr-0 [&>[role=checkbox]]:translate-y-[2px]",
      className
    )}
    {...props}
  />
))
TableHead.displayName = "TableHead"

const TableCell = React.forwardRef<
  HTMLTableCellElement,
  React.TdHTMLAttributes<HTMLTableCellElement> & { label?: string }
>(({ className, label, ...props }, ref) => (
  <td
    ref={ref}
    data-label={label}
    className={cn(
      "h-11 px-3 py-3 text-left align-middle leading-relaxed [&:has([role=checkbox])]:pr-0 [&>[role=checkbox]]:translate-y-[2px]",
      className
    )}
    {...props}
  />
))
TableCell.displayName = "TableCell"

const TableCaption = React.forwardRef<
  HTMLTableCaptionElement,
  React.HTMLAttributes<HTMLTableCaptionElement>
>(({ className, ...props }, ref) => (
  <caption
    ref={ref}
    className={cn("mt-4 text-sm text-muted-foreground", className)}
    {...props}
  />
))
TableCaption.displayName = "TableCaption"

export {
  Table,
  TableHeader,
  TableBody,
  TableFooter,
  TableHead,
  TableRow,
  TableCell,
  TableCaption,
}
