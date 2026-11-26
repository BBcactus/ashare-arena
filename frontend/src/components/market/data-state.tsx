import { Button } from "@/components/ui/button";
import { Skeleton } from "@/components/ui/skeleton";
import type { ReactNode } from "react";
import { cn } from "@/lib/utils";

/** 表格加载骨架。 */
export function TableSkeleton({ rows = 8 }: { rows?: number }) {
  return (
    <div className="space-y-2" aria-label="加载中">
      <Skeleton className="h-9 w-full" />
      {Array.from({ length: rows }).map((_, index) => (
        <Skeleton key={index} className="h-8 w-full" />
      ))}
    </div>
  );
}

/** 空态：无数据时明说原因（后端 gap），不当 0。 */
export function EmptyState({
  message,
  action,
  inline = false,
}: {
  message: string;
  action?: ReactNode;
  inline?: boolean;
}) {
  return (
    <div className={cn("flex flex-col gap-3 py-10 text-sm text-muted-foreground", inline ? "flex-row items-center py-0" : "items-center text-center")}>
      <p>{message || "暂无数据"}</p>
      {action ?? (
        <Button variant="outline" size="sm" onClick={() => window.location.reload()}>
          刷新
        </Button>
      )}
    </div>
  );
}

/** 错误态：带重试。 */
export function ErrorState({
  message,
  onRetry = () => window.location.reload(),
  inline = false,
}: {
  message?: string;
  onRetry?: () => void;
  inline?: boolean;
}) {
  return (
    <div role="alert" className={cn("flex flex-col gap-3 py-10 text-sm", inline ? "flex-row items-center py-0" : "items-center text-center")}>
      <p className="text-destructive">{message || "加载失败"}</p>
      <Button variant="outline" size="sm" onClick={onRetry}>
        重试
      </Button>
    </div>
  );
}
