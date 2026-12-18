import type { ReactNode } from "react";
import { Link, type To } from "react-router";

import { cn } from "@/lib/utils";

export interface SegmentedControlOption<T extends string> {
  value: T;
  label: ReactNode;
  /** 有 `to` 就渲染成 Link（路由切换型分段控件，如指数切换）。 */
  to?: To;
  /** 当前视图不支持该选项时禁用（仍可见并可被读屏读出）。 */
  disabled?: boolean;
}

export interface SegmentedControlProps<T extends string> {
  options: ReadonlyArray<SegmentedControlOption<T>>;
  value: T | null;
  onValueChange?: (value: T) => void;
  /** 链接型分段控件用来替换历史记录，避免每切一次都压一条栈。 */
  replace?: boolean;
  className?: string;
}

const ITEM_CLASS =
  "shrink-0 whitespace-nowrap rounded px-2.5 py-1 text-xs text-muted-foreground transition-colors hover:text-foreground";

/**
 * 分段控件（一组互斥选项，muted 底 + 选中块）。
 *
 * 两种渲染由 option 决定：给 `to` 走 Link，不给走 button。尺寸与容器只有这一份，
 * 别在页面里再手写 `<button className="rounded px-2 py-0.5 …">`。
 */
export function SegmentedControl<T extends string>({
  options,
  value,
  onValueChange,
  replace,
  className,
}: SegmentedControlProps<T>) {
  return (
    <div
      className={cn(
        // 选项多到放不下时整条横向滚动（指数 6 项在 375 宽下会溢出），
        // 而不是让标签折行成两行——折行的分段控件看起来像坏掉的表格。
        "flex max-w-full shrink-0 items-center gap-1 overflow-x-auto rounded-md bg-muted p-0.5",
        className
      )}
    >
      {options.map((option) => {
        const active = option.value === value;
        const itemClass = cn(
          ITEM_CLASS,
          active && "bg-background text-foreground shadow-sm",
          option.disabled && "cursor-not-allowed opacity-50"
        );
        if (option.to !== undefined) {
          return (
            <Link
              key={option.value}
              to={option.to}
              replace={replace}
              aria-current={active ? "page" : undefined}
              className={itemClass}
            >
              {option.label}
            </Link>
          );
        }
        return (
          <button
            key={option.value}
            type="button"
            aria-pressed={active}
            disabled={option.disabled}
            onClick={() => onValueChange?.(option.value)}
            className={itemClass}
          >
            {option.label}
          </button>
        );
      })}
    </div>
  );
}
