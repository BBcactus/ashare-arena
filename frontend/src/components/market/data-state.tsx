import { Button } from "@/components/ui/button";
import { Skeleton } from "@/components/ui/skeleton";
import type { ReactNode } from "react";
import { cn } from "@/lib/utils";

/** 表格加载骨架。状态文字给读屏，骨架本身是装饰（`aria-hidden`）。 */
export function TableSkeleton({ rows = 8 }: { rows?: number }) {
  return (
    <div className="space-y-2" role="status" aria-live="polite" aria-busy="true">
      <span className="sr-only">加载中</span>
      <Skeleton className="h-9 w-full" />
      {Array.from({ length: rows }).map((_, index) => (
        <Skeleton key={index} className="h-8 w-full" />
      ))}
    </div>
  );
}

/**
 * 空态：无数据时明说原因（后端 gap），不当 0。
 *
 * 默认**不再**给「刷新」（整页 reload 既不是重试也不保状态）。需要用户动手时由调用方给：
 * - `onClear`：清除当前筛选（`actionLabel` 改按钮文案）；
 * - `action`：完全自定义，`action={false}` 表示什么按钮都不渲染。
 */
export function EmptyState({
  message,
  action,
  actionLabel = "清除筛选",
  onClear,
  inline = false,
}: {
  message: string;
  action?: ReactNode;
  actionLabel?: string;
  onClear?: () => void;
  inline?: boolean;
}) {
  const fallbackAction = onClear ? (
    <Button variant="outline" size="sm" onClick={onClear}>
      {actionLabel}
    </Button>
  ) : null;
  return (
    <div className={cn("flex flex-col gap-3 py-10 text-sm text-muted-foreground", inline ? "flex-row items-center py-0" : "items-center text-center")}>
      <p>{message || "暂无数据"}</p>
      {action ?? fallbackAction}
    </div>
  );
}

/**
 * 错误态：只在调用方给了真实的重试入口时才渲染「重试」。
 * 没有 `onRetry` 就只说明错误，不做整页 reload 之类的假重试。
 */
export function ErrorState({
  message,
  onRetry,
  inline = false,
}: {
  message?: string;
  onRetry?: () => void;
  inline?: boolean;
}) {
  return (
    <div role="alert" className={cn("flex flex-col gap-3 py-10 text-sm", inline ? "flex-row items-center py-0" : "items-center text-center")}>
      <p className="text-destructive">{message || "加载失败"}</p>
      {onRetry ? (
        <Button variant="outline" size="sm" onClick={onRetry}>
          重试
        </Button>
      ) : null}
    </div>
  );
}

/**
 * 旧数据仍在时的弱刷新提示：不遮住内容，也不把旧内容冒充成最新。
 * 失败另用 `ErrorState inline`（带真实重试），本组件只表达「正在更新」。
 */
export function UpdatingNotice({ className }: { className?: string }) {
  return (
    <p
      role="status"
      aria-live="polite"
      className={cn("text-xs text-muted-foreground", className)}
    >
      正在更新…
    </p>
  );
}

/**
 * 筛选参数不合法：不请求、也不是「没有数据」。
 * 可见提示放在筛选输入旁边（`aria-describedby` 关联），这里是列表区域的说明。
 */
export function InvalidFilterState({
  message,
  hint,
}: {
  message: string;
  hint?: string;
}) {
  return (
    <div className="flex flex-col items-center gap-1 py-10 text-center text-sm">
      <p className="text-destructive">{message}</p>
      {hint ? <p className="text-xs text-muted-foreground">{hint}</p> : null}
    </div>
  );
}
