import * as React from "react";
import { cn } from "@/lib/utils";
import { EmptyState } from "./states";

/**
 * 键值清单（设计文档 §4.2）：两列对齐，值可设等宽（权限点、trace_id、枚举、哈希）。
 * 缺值不写 0，统一用 `—` 占位。
 */

export interface KeyValueItem {
  readonly label: React.ReactNode;
  readonly value: React.ReactNode;
  readonly mono?: boolean;
}

export interface KeyValueListProps {
  readonly items: readonly KeyValueItem[];
  readonly emptyMessage?: string;
  readonly className?: string;
}

function isEmptyValue(value: React.ReactNode): boolean {
  return value === null || value === undefined || value === "";
}

export function KeyValueList({
  items,
  emptyMessage,
  className,
}: KeyValueListProps) {
  if (items.length === 0) {
    return <EmptyState className={className} message={emptyMessage ?? "暂无字段"} inline />;
  }
  return (
    <dl data-slot="key-value-list" className={cn("space-y-2 text-sm", className)}>
      {items.map((item, index) => (
        <div key={index} data-slot="key-value-row" className="flex items-start gap-4">
          <dt className="w-32 shrink-0 text-muted-foreground">{item.label}</dt>
          <dd
            className={cn(
              "min-w-0 flex-1 break-words text-foreground",
              item.mono && "font-mono text-xs leading-5",
            )}
          >
            {isEmptyValue(item.value) ? (
              <span className="text-muted-foreground">—</span>
            ) : (
              item.value
            )}
          </dd>
        </div>
      ))}
    </dl>
  );
}
