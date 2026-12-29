import { nextTableSort } from "@/lib/table-sort";
import { useEffect, useRef, useState, type ReactNode } from "react";
import { ArrowDown, ArrowUp, ArrowUpDown, Columns3 } from "lucide-react";
import { Button } from "./button";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "./table";
import {
  DropdownMenu,
  DropdownMenuCheckboxItem,
  DropdownMenuContent,
  DropdownMenuTrigger,
} from "./dropdown-menu";
import { cn } from "@/lib/utils";
export interface TableSort {
  column: string;
  direction: "asc" | "desc";
}
export interface DataColumn<T> {
  key: string;
  label: string;
  width?: number;
  className?: string;
  render?: (row: T) => ReactNode;
  value?: (row: T) => string | number | null | undefined;
  sortable?: boolean;
  /** 表头与默认单元格同一对齐轴；数值/操作列用 right，其余保持 left。 */
  align?: "left" | "right";
}
interface Preferences {
  columns: Record<string, boolean>;
  widths: Record<string, number>;
  order: string[];
  sort: TableSort | null;
}
/** 统一表格：表头排序、列显隐、菜单拖动排序、无底色列宽拖动与本地偏好。 */
export function DataTable<T>({
  rows,
  columns,
  storageKey,
  rowKey,
  onRowClick,
  renderCell,
  sort: controlledSort,
  onSortChange,
}: {
  rows: T[];
  columns: DataColumn<T>[];
  storageKey: string;
  rowKey: (row: T) => string | number;
  onRowClick?: (row: T) => void;
  renderCell?: (column: DataColumn<T>, row: T) => ReactNode;
  sort?: TableSort | null;
  onSortChange?: (sort: TableSort | null) => void;
}) {
  const [prefs, setPrefs] = useState<Preferences>(() => {
    const base = {
      columns: Object.fromEntries(columns.map((c) => [c.key, true])),
      widths: Object.fromEntries(columns.map((c) => [c.key, c.width ?? 120])),
      order: columns.map((c) => c.key),
      sort: null,
    };
    try {
      const saved = JSON.parse(localStorage.getItem(storageKey) ?? "null");
      if (!saved) return base;
      const keys = new Set(base.order);
      return {
        ...base,
        ...saved,
        columns: { ...base.columns, ...saved.columns },
        widths: { ...base.widths, ...saved.widths },
        order: [
          ...new Set([
            ...(saved.order ?? []).filter((key: string) => keys.has(key)),
            ...base.order,
          ]),
        ],
      };
    } catch {
      return base;
    }
  });
  const drag = useRef<string | null>(null);
  const viewport = useRef<HTMLDivElement>(null);
  const pan = useRef<{ x: number; left: number; moved: boolean } | null>(null);
  const [resize, setResize] = useState<{
    key: string;
    x: number;
    width: number;
  } | null>(null);
  useEffect(() => {
    try {
      localStorage.setItem(storageKey, JSON.stringify(prefs));
    } catch {
      /* optional storage */
    }
  }, [prefs, storageKey]);
  useEffect(() => {
    if (!resize) return;
    const move = (e: MouseEvent) =>
      setPrefs((p) => ({
        ...p,
        widths: {
          ...p.widths,
          [resize.key]: Math.max(
            64,
            Math.min(600, resize.width + e.clientX - resize.x),
          ),
        },
      }));
    const up = () => setResize(null);
    window.addEventListener("mousemove", move);
    window.addEventListener("mouseup", up);
    return () => {
      window.removeEventListener("mousemove", move);
      window.removeEventListener("mouseup", up);
    };
  }, [resize]);
  const visible = prefs.order
    .map((key) => columns.find((c) => c.key === key))
    .filter((c): c is DataColumn<T> => !!c && prefs.columns[c.key] !== false);
  const sort = controlledSort === undefined ? prefs.sort : controlledSort;
  const [showArrow, setShowArrow] = useState(false);
  const arrowTimer = useRef<ReturnType<typeof setTimeout>>();
  useEffect(() => () => clearTimeout(arrowTimer.current), []);
  const sorted =
    onSortChange || !sort
      ? rows
      : [...rows].sort((a, b) => {
          const col = columns.find((c) => c.key === sort.column);
          const av = col?.value?.(a);
          const bv = col?.value?.(b);
          if (av == null || av === "") return bv == null || bv === "" ? 0 : 1;
          if (bv == null || bv === "") return -1;
          const result =
            typeof av === "number" && typeof bv === "number"
              ? av - bv
              : String(av).localeCompare(String(bv), "zh-CN", {
                  numeric: true,
                });
          return sort.direction === "asc" ? result : -result;
        });
  const changeSort = (column: string) => {
    const next = nextTableSort(sort, column);
    setShowArrow(true);
    clearTimeout(arrowTimer.current);
    arrowTimer.current = setTimeout(() => setShowArrow(false), 3000);
    if (onSortChange) onSortChange(next);
    else setPrefs((p) => ({ ...p, sort: next }));
  };
  return (
    <div className="min-w-0 space-y-2">
      <div className="flex justify-end">
        <DropdownMenu>
          <DropdownMenuTrigger asChild>
            <Button size="sm" variant="outline">
              <Columns3 />
              显示列
            </Button>
          </DropdownMenuTrigger>
          <DropdownMenuContent
            align="end"
            className="max-h-[60vh] overflow-auto"
          >
            {prefs.order.map((key) => {
              const column = columns.find((c) => c.key === key);
              if (!column) return null;
              return (
                <DropdownMenuCheckboxItem
                  key={key}
                  checked={prefs.columns[key] !== false}
                  draggable
                  onSelect={(e) => e.preventDefault()}
                  onCheckedChange={(checked) =>
                    setPrefs((p) => ({
                      ...p,
                      columns: { ...p.columns, [key]: checked },
                    }))
                  }
                  onDragStart={() => {
                    drag.current = key;
                  }}
                  onDragOver={(e) => e.preventDefault()}
                  onDrop={(e) => {
                    e.preventDefault();
                    const source = drag.current;
                    if (!source) return;
                    setPrefs((p) => {
                      const order = p.order.filter((id) => id !== source);
                      order.splice(order.indexOf(key), 0, source);
                      return { ...p, order };
                    });
                    drag.current = null;
                  }}
                  title="拖动调整列顺序"
                >
                  {column.label}
                </DropdownMenuCheckboxItem>
              );
            })}
          </DropdownMenuContent>
        </DropdownMenu>
      </div>
      <div
        className="min-w-0 max-w-full"
        onMouseDown={(e) => {
          if (
            e.button !== 0 ||
            (e.target as HTMLElement).closest("button,a,input,select,textarea,[role=separator]")
          )
            return;
          const el = viewport.current!;
          pan.current = { x: e.clientX, left: el.scrollLeft, moved: false };
        }}
        onMouseMove={(e) => {
          const state = pan.current;
          if (state && viewport.current) {
            if (Math.abs(e.clientX - state.x) > 4) state.moved = true;
            viewport.current.scrollLeft = state.left - (e.clientX - state.x);
          }
        }}
        onMouseUp={() => {
          setTimeout(() => {
            pan.current = null;
          }, 0);
        }}
        onMouseLeave={() => {
          pan.current = null;
        }}
        onClickCapture={(e) => {
          if (pan.current?.moved) {
            e.preventDefault();
            e.stopPropagation();
          }
        }}
      >
        <Table className="table-fixed" viewportRef={viewport}>
          <colgroup>
            {visible.map((c) => (
              <col key={c.key} style={{ width: prefs.widths[c.key] }} />
            ))}
          </colgroup>
          <TableHeader>
            <TableRow>
              {visible.map((c) => (
                <TableHead
                  key={c.key}
                  className={cn(
                    "group relative whitespace-nowrap",
                    c.align === "right" ? "text-right" : "text-left",
                  )}
                  aria-sort={
                    sort?.column === c.key
                      ? sort.direction === "asc"
                        ? "ascending"
                        : "descending"
                      : "none"
                  }
                >
                  {c.sortable === false ? (
                    c.label
                  ) : (
                    <Button
                      size="sm"
                      variant="ghost"
                      className="h-7 gap-1 px-1 text-xs"
                      onClick={() => changeSort(c.key)}
                    >
                      {c.label}
                      {sort?.column === c.key ? (
                        sort.direction === "asc" ? (
                          <ArrowUp
                            className={cn(
                              "size-3 transition-opacity",
                              showArrow ? "opacity-100" : "opacity-0",
                            )}
                          />
                        ) : (
                          <ArrowDown
                            className={cn(
                              "size-3 transition-opacity",
                              showArrow ? "opacity-100" : "opacity-0",
                            )}
                          />
                        )
                      ) : (
                        <ArrowUpDown className="size-3 opacity-0 group-hover:opacity-50" />
                      )}
                    </Button>
                  )}
                  <span
                    role="separator"
                    aria-label={`调整${c.label}列宽`}
                    aria-orientation="vertical"
                    className="absolute inset-y-0 right-0 w-1 cursor-col-resize bg-transparent hover:bg-border/50"
                    onMouseDown={(e) => {
                      e.preventDefault();
                      e.stopPropagation();
                      setResize({
                        key: c.key,
                        x: e.clientX,
                        width: prefs.widths[c.key],
                      });
                    }}
                  />
                </TableHead>
              ))}
            </TableRow>
          </TableHeader>
          <TableBody>
            {sorted.map((row) => (
              <TableRow
                key={rowKey(row)}
                className={cn(
                  "focus-visible:bg-muted/70 focus-visible:outline-none",
                  onRowClick && "cursor-pointer",
                )}
                tabIndex={onRowClick ? 0 : undefined}
                onKeyDown={(event) => {
                  if (
                    event.target === event.currentTarget &&
                    (event.key === "Enter" || event.key === " ")
                  ) {
                    event.preventDefault();
                    onRowClick?.(row);
                  }
                }}
                onClick={() => onRowClick?.(row)}
              >
                {visible.map((c) =>
                  renderCell ? (
                    <CellFragment key={c.key}>
                      {renderCell(c, row)}
                    </CellFragment>
                  ) : (
                    <TableCell
                      key={c.key}
                      className={cn("truncate", c.className, c.align === "right" && "text-right")}
                    >
                      {c.render?.(row) ?? c.value?.(row) ?? "—"}
                    </TableCell>
                  ),
                )}
              </TableRow>
            ))}
          </TableBody>
        </Table>
      </div>
    </div>
  );
}
function CellFragment({ children }: { children: ReactNode }) {
  return <>{children}</>;
}
