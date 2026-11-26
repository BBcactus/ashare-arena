import { EmptyState } from "@/components/market/data-state";
import { Fragment, useEffect, useMemo, useRef, useState, type MouseEvent } from "react";
import { useNavigate } from "react-router-dom";
import { ArrowDown, ArrowUp, ArrowUpDown, Columns3, GripVertical, Trash2 } from "lucide-react";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  DropdownMenu,
  DropdownMenuCheckboxItem,
  DropdownMenuContent,
  DropdownMenuLabel,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { Skeleton } from "@/components/ui/skeleton";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { useRemoveWatch } from "@/lib/agent-queries";
import type { MyWatchItem } from "@/lib/agent-types";
import type { Quote } from "@/lib/types";
import { changeClass, formatPrice, formatRatioPct } from "@/lib/format";
import { formatBeijingDate, formatBeijingTime } from "@/lib/time";
import { conditionsText } from "@/lib/watch-conditions";
import { cn } from "@/lib/utils";

const SOURCE_LABEL: Record<MyWatchItem["source"], string> = {
  user: "我的",
  agent: "agent",
};

const WATCH_COLUMNS = [
  { key: "code", label: "代码", width: 105 },
  { key: "name", label: "名称", width: 140 },
  { key: "price", label: "现价", width: 100 },
  { key: "change", label: "涨跌幅", width: 105 },
  { key: "addPrice", label: "加入价", width: 105 },
  { key: "sinceAdd", label: "加入后涨跌幅", width: 120 },
  { key: "time", label: "行情时间", width: 155 },
  { key: "conditions", label: "条件", width: 220 },
  { key: "agent", label: "所属 agent", width: 135 },
  { key: "source", label: "来源", width: 85 },
  { key: "expiry", label: "到期", width: 110 },
  { key: "created", label: "加入时间", width: 160 },
  { key: "note", label: "备注", width: 240 },
  { key: "actions", label: "操作", width: 75 },
] as const;
type WatchColumn = (typeof WATCH_COLUMNS)[number]["key"];
type SortColumn = Exclude<WatchColumn, "actions">;
type SortState = { column: SortColumn; direction: "asc" | "desc" };
interface WatchTablePreferences {
  columns: Record<WatchColumn, boolean>;
  order: WatchColumn[];
  widths: Record<WatchColumn, number>;
  sort: SortState | null;
}
const WATCH_TABLE_PREFERENCES_KEY = "ashare.watchlist.table.v1";
const DEFAULT_PREFERENCES: WatchTablePreferences = {
  columns: Object.fromEntries(WATCH_COLUMNS.map(({ key }) => [key, true])) as Record<WatchColumn, boolean>,
  order: WATCH_COLUMNS.map(({ key }) => key),
  widths: Object.fromEntries(WATCH_COLUMNS.map(({ key, width }) => [key, width])) as Record<WatchColumn, number>,
  sort: null,
};
const WATCH_COLUMN_KEYS = new Set<WatchColumn>(WATCH_COLUMNS.map(({ key }) => key));

function readPreferences(): WatchTablePreferences {
  try {
    const raw = localStorage.getItem(WATCH_TABLE_PREFERENCES_KEY);
    if (!raw) return DEFAULT_PREFERENCES;
    const saved = JSON.parse(raw) as Partial<WatchTablePreferences>;
    const order = Array.isArray(saved.order)
      ? [...new Set(saved.order.filter((key): key is WatchColumn => WATCH_COLUMN_KEYS.has(key)))]
      : [];
    // 老 localStorage 里没有的新列：插到默认顺序中前一个已存在列的后面，而不是一律追加到末尾。
    for (const column of WATCH_COLUMNS) {
      if (order.includes(column.key)) continue;
      const defaultIndex = DEFAULT_PREFERENCES.order.indexOf(column.key);
      let insertAt = order.length;
      for (let index = defaultIndex - 1; index >= 0; index -= 1) {
        const predecessorIndex = order.indexOf(DEFAULT_PREFERENCES.order[index]);
        if (predecessorIndex >= 0) { insertAt = predecessorIndex + 1; break; }
      }
      order.splice(insertAt, 0, column.key);
    }
    const widths = { ...DEFAULT_PREFERENCES.widths };
    for (const [key, value] of Object.entries(saved.widths ?? {})) {
      if (WATCH_COLUMN_KEYS.has(key as WatchColumn) && typeof value === "number" && Number.isFinite(value)) {
        widths[key as WatchColumn] = Math.min(600, Math.max(64, value));
      }
    }
    const sortColumn = saved.sort?.column;
    const sort: SortState | null = sortColumn && WATCH_COLUMN_KEYS.has(sortColumn)
      ? { column: sortColumn, direction: saved.sort?.direction === "asc" ? "asc" : "desc" }
      : null;
    return {
      columns: { ...DEFAULT_PREFERENCES.columns, ...saved.columns },
      order,
      widths,
      sort,
    };
  } catch {
    return DEFAULT_PREFERENCES;
  }
}

function numberValue(value: unknown): number | null {
  if (value === null || value === undefined || value === "") return null;
  const parsed = Number(value);
  return Number.isFinite(parsed) ? parsed : null;
}

/** 加入后涨跌幅 = (现价 − 加入价) / 加入价；缺快照或缺行情时返回 null（显示「—」）。 */
function sinceAddValue(item: MyWatchItem, quote: Quote | undefined): number | null {
  const addPrice = numberValue(item.add_price);
  const currentPrice = numberValue(quote?.price);
  if (addPrice === null || addPrice === 0 || currentPrice === null) return null;
  return (currentPrice - addPrice) / addPrice;
}

function columnValue(
  column: SortColumn,
  item: MyWatchItem,
  quote: Quote | undefined,
): string | number | null {
  switch (column) {
    case "code": return item.code;
    case "name": return quote?.name || item.name;
    case "price": return numberValue(quote?.price);
    case "change": return numberValue(quote?.change_pct);
    case "addPrice": return numberValue(item.add_price);
    case "sinceAdd": return sinceAddValue(item, quote);
    case "time": return quote?.as_of ?? null;
    case "conditions": return conditionsText(item.conditions);
    case "agent": return item.agent_name;
    case "source": return SOURCE_LABEL[item.source];
    case "expiry": return item.expires_at;
    case "created": return item.created_at;
    case "note": return item.note;
  }
}

function compareValues(left: string | number | null, right: string | number | null): number {
  if (left === null || left === "") return right === null || right === "" ? 0 : 1;
  if (right === null || right === "") return -1;
  if (typeof left === "number" && typeof right === "number") return left - right;
  return String(left).localeCompare(String(right), "zh-CN", { numeric: true, sensitivity: "base" });
}

/**
 * 自选表：宽列在独立横向滚动区里展示，列顺序、宽度和排序都在表头直接操作。
 * 行内仍保留整行跳转和用户自选的删除按钮。
 */
export function WatchTable({
  items,
  quotes,
  missing,
  loading = false,
}: {
  items: MyWatchItem[];
  quotes: Map<string, Quote>;
  missing: string[];
  loading?: boolean;
}) {
  const navigate = useNavigate();
  const remove = useRemoveWatch();
  const [preferences, setPreferences] = useState<WatchTablePreferences>(readPreferences);
  const { columns, order: columnOrder, widths, sort } = preferences;
  const [resizing, setResizing] = useState<{ column: WatchColumn; x: number; width: number } | null>(null);
  const scrollRef = useRef<HTMLDivElement>(null);
  const dragRef = useRef<{ x: number; left: number; viewport: HTMLElement } | null>(null);
  const movedRef = useRef(false);
  const draggedColumnRef = useRef<WatchColumn | null>(null);

  useEffect(() => {
    const timer = window.setTimeout(() => {
      try {
        localStorage.setItem(WATCH_TABLE_PREFERENCES_KEY, JSON.stringify(preferences));
      } catch {
        // The current table still works if browser storage is unavailable.
      }
    }, 180);
    return () => window.clearTimeout(timer);
  }, [preferences]);

  useEffect(() => {
    if (!resizing) return;
    const onMove = (event: globalThis.MouseEvent) => {
      const delta = event.clientX - resizing.x;
      setPreferences((current) => ({
        ...current,
        widths: { ...current.widths, [resizing.column]: Math.min(600, Math.max(64, resizing.width + delta)) },
      }));
    };
    const onUp = () => setResizing(null);
    window.addEventListener("mousemove", onMove);
    window.addEventListener("mouseup", onUp, { once: true });
    return () => {
      window.removeEventListener("mousemove", onMove);
      window.removeEventListener("mouseup", onUp);
    };
  }, [resizing]);

  const visibleColumns = useMemo(
    () => columnOrder.filter((key) => columns[key]).map((key) => WATCH_COLUMNS.find((column) => column.key === key)!),
    [columnOrder, columns],
  );
  const sortedItems = useMemo(() => sort ? [...items].sort((left, right) => {
    const leftValue = columnValue(sort.column, left, quotes.get(left.code));
    const rightValue = columnValue(sort.column, right, quotes.get(right.code));
    if (leftValue === null || leftValue === "") return rightValue === null || rightValue === "" ? 0 : 1;
    if (rightValue === null || rightValue === "") return -1;
    const result = compareValues(leftValue, rightValue);
    return sort.direction === "asc" ? result : -result;
  }) : items, [items, quotes, sort]);

  if (loading) {
    return <div className="space-y-2 p-1">{Array.from({ length: 6 }).map((_, index) => <Skeleton key={index} className="h-9 w-full" />)}</div>;
  }
  if (items.length === 0) return <EmptyState message="自选是空的" />;

  const beginDrag = (event: MouseEvent<HTMLDivElement>) => {
    if (event.button !== 0 || (event.target as HTMLElement).closest("button,[role=separator]")) return;
    const viewport = scrollRef.current?.querySelector<HTMLElement>(".relative.w-full.overflow-auto");
    if (!viewport || viewport.scrollWidth <= viewport.clientWidth) return;
    dragRef.current = { x: event.clientX, left: viewport.scrollLeft, viewport };
    movedRef.current = false;
    event.preventDefault();
  };
  const moveDrag = (event: MouseEvent<HTMLDivElement>) => {
    const drag = dragRef.current;
    if (!drag) return;
    const delta = event.clientX - drag.x;
    if (Math.abs(delta) > 3) movedRef.current = true;
    drag.viewport.scrollLeft = drag.left - delta;
  };
  const endDrag = () => {
    dragRef.current = null;
    if (movedRef.current) window.setTimeout(() => { movedRef.current = false; }, 0);
  };
  const reorderColumn = (source: WatchColumn, target: WatchColumn) => {
    if (source === target) return;
    setPreferences((current) => {
      const next = [...current.order];
      const from = next.indexOf(source);
      const to = next.indexOf(target);
      if (from < 0 || to < 0) return current;
      next.splice(from, 1);
      next.splice(to, 0, source);
      return { ...current, order: next };
    });
  };
  const toggleSort = (column: SortColumn) => {
    setPreferences((current) => {
      if (!current.sort || current.sort.column !== column) {
        return { ...current, sort: { column, direction: "asc" } };
      }
      if (current.sort.direction === "asc") {
        return { ...current, sort: { column, direction: "desc" } };
      }
      return { ...current, sort: null };
    });
  };
  const renderCell = (column: WatchColumn, item: MyWatchItem, quote: Quote | undefined, isMissing: boolean) => {
    switch (column) {
      case "code": return <TableCell className="whitespace-nowrap font-mono text-xs">{item.code}</TableCell>;
      case "name": return <TableCell className="whitespace-nowrap font-medium">{quote?.name || item.name || "—"}</TableCell>;
      case "price": return <TableCell className="whitespace-nowrap text-right tabular-nums">{isMissing ? <span className="text-xs text-muted-foreground">缺</span> : formatPrice(quote?.price)}</TableCell>;
      case "change": return <TableCell className={cn("whitespace-nowrap text-right tabular-nums", changeClass(quote?.change_pct))}>{isMissing ? "—" : formatRatioPct(quote?.change_pct)}</TableCell>;
      case "addPrice": return <TableCell className="whitespace-nowrap text-right tabular-nums">{item.add_price ? formatPrice(item.add_price) : "—"}</TableCell>;
      case "sinceAdd": {
        const value = sinceAddValue(item, quote);
        return <TableCell className={cn("whitespace-nowrap text-right tabular-nums", changeClass(value))}>{value === null ? "—" : formatRatioPct(value)}</TableCell>;
      }
      case "time": return <TableCell className="whitespace-nowrap text-right text-xs tabular-nums text-muted-foreground">{isMissing || !quote?.as_of ? "—" : formatBeijingTime(quote.as_of)}</TableCell>;
      case "conditions": {
        const text = `${conditionsText(item.conditions)}${item.on_trigger === "once" ? " · 只提醒一次" : ""}`;
        return <TableCell className="max-w-[220px] truncate whitespace-nowrap text-xs text-muted-foreground" title={text}>{text}</TableCell>;
      }
      case "agent": return <TableCell className="max-w-[135px] truncate whitespace-nowrap text-xs">{item.agent_name}</TableCell>;
      case "source": return <TableCell className="whitespace-nowrap"><Badge variant={item.source === "agent" ? "secondary" : "outline"} className="text-[10px]">{SOURCE_LABEL[item.source]}</Badge></TableCell>;
      case "expiry": {
        const expired = item.expires_at !== null && new Date(item.expires_at).getTime() <= Date.now();
        return <TableCell className={cn("whitespace-nowrap text-xs tabular-nums", expired ? "text-destructive" : "text-muted-foreground")}>{item.expires_at ? formatBeijingDate(item.expires_at) : "不过期"}</TableCell>;
      }
      case "created": return <TableCell className="whitespace-nowrap text-xs tabular-nums text-muted-foreground">{item.created_at ? formatBeijingTime(item.created_at, { date: true }) : "—"}</TableCell>;
      case "note": return <TableCell className="max-w-[240px] truncate whitespace-nowrap text-xs text-muted-foreground" title={item.note || undefined}>{item.note || "—"}</TableCell>;
      case "actions": return <TableCell className="whitespace-nowrap text-right tabular-nums">{item.source === "user" ? <Button type="button" variant="ghost" size="icon" aria-label={`删除 ${item.code}`} disabled={remove.isPending} onClick={(event) => { event.stopPropagation(); remove.mutate({ code: item.code, source: "user", agentId: item.agent_id }); }}><Trash2 /></Button> : <span className="text-xs text-muted-foreground">只读</span>}</TableCell>;
    }
  };

  return (
    <div className="space-y-2">
      <div className="flex justify-end">
        <DropdownMenu>
          <DropdownMenuTrigger asChild><Button size="sm" variant="outline"><Columns3 />显示列</Button></DropdownMenuTrigger>
          <DropdownMenuContent align="end" className="max-h-[70vh] overflow-y-auto">
            <DropdownMenuLabel>显示列 · 拖动排序</DropdownMenuLabel>
            {columnOrder.map((key) => {
              const column = WATCH_COLUMNS.find((item) => item.key === key)!;
              return (
                <DropdownMenuCheckboxItem
                  key={key}
                  checked={columns[key]}
                  draggable
                  onSelect={(event) => event.preventDefault()}
                  onCheckedChange={(checked) => setPreferences((current) => ({ ...current, columns: { ...current.columns, [key]: checked } }))}
                  onDragStart={(event) => { draggedColumnRef.current = key; event.dataTransfer.effectAllowed = "move"; }}
                  onDragOver={(event) => event.preventDefault()}
                  onDrop={(event) => { event.preventDefault(); if (draggedColumnRef.current) reorderColumn(draggedColumnRef.current, key); draggedColumnRef.current = null; }}
                  onDragEnd={() => { draggedColumnRef.current = null; }}
                  title="拖动此项调整列顺序"
                >
                  <GripVertical className="-ml-1 mr-1 size-3.5 text-muted-foreground" />{column.label}
                </DropdownMenuCheckboxItem>
              );
            })}
          </DropdownMenuContent>
        </DropdownMenu>
      </div>

      <div
        ref={scrollRef}
        className="cursor-grab active:cursor-grabbing"
        onMouseDown={beginDrag}
        onMouseMove={moveDrag}
        onMouseUp={endDrag}
        onMouseLeave={endDrag}
        onClickCapture={(event) => {
          if (!movedRef.current) return;
          event.preventDefault();
          event.stopPropagation();
          movedRef.current = false;
        }}
        aria-label="自选表格，可按住鼠标横向拖动"
      >
        <Table className="table-fixed">
          <colgroup>{visibleColumns.map((column) => <col key={column.key} style={{ width: widths[column.key] }} />)}</colgroup>
          <TableHeader>
            <TableRow>
              {visibleColumns.map((column) => (
                <TableHead key={column.key} aria-sort={column.key === "actions" ? undefined : sort?.column === column.key ? (sort.direction === "asc" ? "ascending" : "descending") : "none"} className="group relative h-10 whitespace-nowrap px-2">
                  {column.key === "actions" ? column.label : (
                    <Button type="button" variant="ghost" size="sm" className="h-7 gap-1 px-1.5 text-xs font-medium text-muted-foreground" onClick={() => toggleSort(column.key)}>
                      {column.label}
                      {sort?.column === column.key
                        ? sort.direction === "asc" ? <ArrowUp className="size-3 text-primary" /> : <ArrowDown className="size-3 text-primary" />
                        : <ArrowUpDown className="size-3 opacity-0 transition-opacity group-hover:opacity-60" />}
                    </Button>
                  )}
                  {column.key !== "actions" ? (
                    <span
                      role="separator"
                      aria-orientation="vertical"
                      aria-label={`拖动调整${column.label}列宽`}
                      title="拖动调整列宽"
                      className="absolute right-0 top-1/2 z-10 h-8 w-2.5 -translate-y-1/2 cursor-col-resize touch-none rounded-sm bg-border/60 hover:bg-primary"
                      onMouseDown={(event) => {
                        event.preventDefault();
                        event.stopPropagation();
                        setResizing({ column: column.key, x: event.clientX, width: widths[column.key] });
                      }}
                    />
                  ) : null}
                </TableHead>
              ))}
            </TableRow>
          </TableHeader>
          <TableBody>
            {sortedItems.map((item) => {
              const quote = quotes.get(item.code);
              const isMissing = !quote && missing.includes(item.code);
              return (
                <TableRow key={item.id} className="cursor-pointer" onClick={() => navigate(`/market/stock/${item.code}`)}>
                  {visibleColumns.map((column) => (
                    <Fragment key={column.key}>{renderCell(column.key, item, quote, isMissing)}</Fragment>
                  ))}
                </TableRow>
              );
            })}
          </TableBody>
        </Table>
      </div>
    </div>
  );
}
