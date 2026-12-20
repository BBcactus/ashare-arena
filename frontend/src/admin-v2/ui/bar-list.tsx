import * as React from "react";
import { Link } from "react-router";
import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";
import { STATUS_BAR_CLASS, isStatusTone } from "./status-badge";
import { EmptyState } from "./states";

/**
 * 横向条形榜（设计文档 §4.2）：一行一个「标签 + 数值 + 相对条」。
 * 超过 8 项默认折叠，只渲染前 8 项；点「查看全部」展开。
 * 条宽用相对最大值的百分比（动态宽度只能走内联 width，无新依赖、不引图表库）。
 */

export const BAR_LIST_DEFAULT_LIMIT = 8;

export interface BarListItem {
  readonly label: React.ReactNode;
  readonly value: number;
  readonly href?: string;
  readonly tone?: string | null;
}

export interface BarListProps {
  readonly items: readonly BarListItem[];
  readonly limit?: number;
  readonly defaultExpanded?: boolean;
  readonly formatValue?: (value: number) => React.ReactNode;
  readonly emptyMessage?: string;
  readonly className?: string;
}

export function visibleBarItems<T>(
  items: readonly T[],
  limit: number = BAR_LIST_DEFAULT_LIMIT,
  expanded = false,
): readonly T[] {
  const safeLimit = Number.isFinite(limit) && limit > 0 ? Math.floor(limit) : BAR_LIST_DEFAULT_LIMIT;
  if (expanded || items.length <= safeLimit) return items;
  return items.slice(0, safeLimit);
}

function maxBarValue(items: readonly BarListItem[]): number {
  let max = 0;
  for (const item of items) {
    if (Number.isFinite(item.value) && item.value > max) max = item.value;
  }
  return max;
}

/** 条宽百分比（0–100，保留 1 位小数，便于测试断言与稳定 SSR 标记）。 */
export function barWidthPercent(value: number, max: number): number {
  if (!Number.isFinite(value) || !Number.isFinite(max) || max <= 0 || value <= 0) return 0;
  const pct = Math.max(0, Math.min(100, (value / max) * 100));
  return Math.round(pct * 10) / 10;
}

export function BarList({
  items,
  limit = BAR_LIST_DEFAULT_LIMIT,
  defaultExpanded = false,
  formatValue,
  emptyMessage,
  className,
}: BarListProps) {
  const [expanded, setExpanded] = React.useState(defaultExpanded);

  if (items.length === 0) {
    return <EmptyState className={className} message={emptyMessage ?? "暂无数据"} inline />;
  }

  const max = maxBarValue(items);
  const visible = visibleBarItems(items, limit, expanded);
  const foldable = items.length > visible.length || expanded;

  return (
    <div data-slot="bar-list" className={cn("space-y-2", className)}>
      <ul className="space-y-2.5">
        {visible.map((item, index) => {
          const width = barWidthPercent(item.value, max);
          const toneClass = isStatusTone(item.tone)
            ? STATUS_BAR_CLASS[item.tone]
            : "bg-primary/70";
          return (
            <li key={index} data-slot="bar-list-item" className="space-y-1">
              <div className="flex items-baseline justify-between gap-3 text-sm">
                <span className="min-w-0 truncate">
                  {item.href ? (
                    <Link
                      to={item.href}
                      className="font-medium text-foreground underline-offset-4 hover:text-primary hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                    >
                      {item.label}
                    </Link>
                  ) : (
                    <span className="font-medium text-foreground">{item.label}</span>
                  )}
                </span>
                <span className="shrink-0 font-mono text-xs tabular-nums text-muted-foreground">
                  {formatValue ? formatValue(item.value) : item.value}
                </span>
              </div>
              <div className="h-1.5 w-full overflow-hidden rounded-full bg-muted" aria-hidden="true">
                <div
                  data-slot="bar-list-bar"
                  className={cn("h-full rounded-full", toneClass)}
                  style={{ width: `${width}%` }}
                />
              </div>
            </li>
          );
        })}
      </ul>
      {foldable ? (
        <Button
          type="button"
          variant="ghost"
          size="sm"
          className="h-7 px-2 text-xs text-muted-foreground"
          aria-expanded={expanded}
          onClick={() => setExpanded((value) => !value)}
        >
          {expanded ? "收起" : "查看全部"}
        </Button>
      ) : null}
    </div>
  );
}
