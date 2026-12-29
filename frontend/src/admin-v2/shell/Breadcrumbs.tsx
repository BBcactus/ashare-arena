import { createContext, useContext } from "react";
import { Link } from "react-router";
import { ChevronRight } from "lucide-react";
import { cn } from "@/lib/utils";

/**
 * 顶栏面包屑 + 对象名尾项设置（T0.2）。
 *
 * 层级：组名 › 页名（› 对象名）。最后一项是当前页，不渲染成链接；
 * 页面组件通过 `useBreadcrumbTail` 设置对象名（如 Agent 名 / 会话标题），离开页面自动失效。
 */

export interface AdminBreadcrumbItem {
  readonly label: string;
  readonly to?: string;
}

export type BreadcrumbTailSetter = (tail: string | null) => void;

export const BreadcrumbTailContext = createContext<BreadcrumbTailSetter | null>(null);

export function useBreadcrumbTail(): BreadcrumbTailSetter {
  const setTail = useContext(BreadcrumbTailContext);
  if (!setTail) throw new Error("useBreadcrumbTail 只能在 AdminShell 内使用");
  return setTail;
}

export interface BreadcrumbsProps {
  readonly items: readonly AdminBreadcrumbItem[];
  readonly tail?: string | null;
  readonly className?: string;
}

export function Breadcrumbs({ items, tail, className }: BreadcrumbsProps) {
  const trimmedTail = tail?.trim();
  const entries: AdminBreadcrumbItem[] = trimmedTail
    ? [...items, { label: trimmedTail }]
    : [...items];
  if (entries.length === 0) return null;

  return (
    <nav aria-label="面包屑" className={cn("min-w-0", className)}>
      <ol className="flex min-w-0 items-center gap-1 text-sm text-muted-foreground">
        {entries.map((entry, index) => {
          const isLast = index === entries.length - 1;
          const label = isLast ? (
            <span aria-current="page" className="block truncate text-foreground">
              {entry.label}
            </span>
          ) : entry.to ? (
            <Link
              to={entry.to}
              className="block truncate rounded-sm hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
            >
              {entry.label}
            </Link>
          ) : (
            <span className="block truncate">{entry.label}</span>
          );
          return (
            <li
              key={`${entry.label}-${index}`}
              className={cn(
                "flex min-w-0 items-center gap-1",
                !isLast && "hidden sm:flex",
              )}
            >
              {label}
              {!isLast ? (
                <ChevronRight className="size-3.5 shrink-0 opacity-60" aria-hidden="true" />
              ) : null}
            </li>
          );
        })}
      </ol>
    </nav>
  );
}
