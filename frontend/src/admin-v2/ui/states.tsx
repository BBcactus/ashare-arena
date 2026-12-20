import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";
import { ShieldAlert } from "lucide-react";
import type { ReactNode } from "react";
import { cn } from "@/lib/utils";

/**
 * v2 页面六态（状态与反馈）原语集合。
 *
 * 与用户端 `components/market/data-state.tsx` 刻意分离：那边服务行情页的紧凑口径，
 * 这里按 `docs/design/admin-console-redesign.md` §5.1 的六态契约重写，不改用户端实现。
 */

export interface TableSkeletonProps {
  rows?: number;
  className?: string;
}

/** 表格加载骨架。状态文字给读屏，骨架本身是装饰（`Skeleton` 自带 `aria-hidden`）。 */
export function TableSkeleton({ rows = 8, className }: TableSkeletonProps) {
  return (
    <div
      data-slot="table-skeleton"
      className={cn("space-y-2", className)}
      role="status"
      aria-live="polite"
      aria-busy="true"
    >
      <span className="sr-only">加载中</span>
      <Skeleton className="h-9 w-full" />
      {Array.from({ length: rows }).map((_, index) => (
        <Skeleton key={index} className="h-8 w-full" />
      ))}
    </div>
  );
}

export interface CardSkeletonProps {
  cards?: number;
  className?: string;
}

/** 卡片组首屏骨架：保持 KPI/摘要卡的网格布局，避免加载完成时跳版。 */
export function CardSkeleton({ cards = 3, className }: CardSkeletonProps) {
  return (
    <div
      data-slot="card-skeleton"
      className={cn("grid gap-4 sm:grid-cols-2 lg:grid-cols-3", className)}
      role="status"
      aria-live="polite"
      aria-busy="true"
    >
      <span className="sr-only">加载中</span>
      {Array.from({ length: cards }).map((_, index) => (
        <Card key={index}>
          <CardContent className="space-y-3 p-4">
            <Skeleton className="h-3 w-24" />
            <Skeleton className="h-7 w-32" />
            <Skeleton className="h-3 w-full" />
          </CardContent>
        </Card>
      ))}
    </div>
  );
}

export interface EmptyStateProps {
  message?: string;
  action?: ReactNode;
  actionLabel?: string;
  onClear?: () => void;
  inline?: boolean;
  className?: string;
}

/**
 * 空态：一句话说原因 + 下一步按钮（若有），不把缺数据写成 0。
 *
 * 默认不再给整页刷新；需要用户动手时由调用方给 `onClear`（清除筛选）或 `action`。
 */
export function EmptyState({
  message,
  action,
  actionLabel = "清除筛选",
  onClear,
  inline = false,
  className,
}: EmptyStateProps) {
  const fallbackAction = onClear ? (
    <Button variant="outline" size="sm" onClick={onClear}>
      {actionLabel}
    </Button>
  ) : null;
  return (
    <div
      data-slot="empty-state"
      className={cn(
        "flex flex-col gap-3 py-10 text-sm text-muted-foreground",
        inline ? "flex-row items-center py-0" : "items-center text-center",
        className,
      )}
    >
      <p>{message || "暂无数据"}</p>
      {action ?? fallbackAction}
    </div>
  );
}

export interface ErrorStateProps {
  message?: string;
  /** 后端错误响应带回的 request_id；有就显示「请求 ID：…」便于查日志。 */
  requestId?: string;
  onRetry?: () => void;
  inline?: boolean;
  className?: string;
}

/**
 * 错误态：调用方给了真实重试入口才渲染「重试」，不造假刷新。
 * `role="alert"` 让读屏立即播报；`message` 由调用方经 `adminErrorMessage` 转译后传入。
 */
export function ErrorState({
  message,
  requestId,
  onRetry,
  inline = false,
  className,
}: ErrorStateProps) {
  const trimmedRequestId = requestId?.trim();
  return (
    <div
      data-slot="error-state"
      role="alert"
      className={cn(
        "flex flex-col gap-3 py-10 text-sm",
        inline ? "flex-row flex-wrap items-center justify-start py-0 text-left" : "items-center text-center",
        className,
      )}
    >
      <div className={cn("flex flex-col gap-1", inline ? "items-start" : "items-center")}>
        <p className="text-destructive">{message || "加载失败"}</p>
        {trimmedRequestId ? (
          <p className="font-mono text-xs text-muted-foreground">请求 ID：{trimmedRequestId}</p>
        ) : null}
      </div>
      {onRetry ? (
        <Button variant="outline" size="sm" onClick={onRetry}>
          重试
        </Button>
      ) : null}
    </div>
  );
}

export interface UpdatingNoticeProps {
  className?: string;
}

/** 旧数据仍在时的弱刷新提示：不遮住内容，也不把旧内容冒充成最新。 */
export function UpdatingNotice({ className }: UpdatingNoticeProps) {
  return (
    <p
      data-slot="updating-notice"
      role="status"
      aria-live="polite"
      className={cn("text-xs text-muted-foreground", className)}
    >
      正在更新…
    </p>
  );
}

export interface InvalidFilterStateProps {
  message: string;
  hint?: string;
  className?: string;
}

/** 筛选参数不合法：不请求、也不是「没有数据」。 */
export function InvalidFilterState({ message, hint, className }: InvalidFilterStateProps) {
  return (
    <div
      data-slot="invalid-filter-state"
      className={cn("flex flex-col items-center gap-1 py-10 text-center text-sm", className)}
    >
      <p className="text-destructive">{message}</p>
      {hint ? <p className="text-xs text-muted-foreground">{hint}</p> : null}
    </div>
  );
}

export interface ForbiddenInlineProps {
  message?: string;
  /** 权限点/权限名（如 "agent:agent:read" 或「赛事管理」），给出时文案为「没有 X 权限」。 */
  permission?: string;
  className?: string;
}

/**
 * 区块级 403：不登出、不跳登录页，只在当前区块说明缺什么权限。
 * 整页 403 由 T0.3 的 StatePage 承接；这里服务 `AsyncContent` 的区块降级。
 */
export function ForbiddenInline({ message, permission, className }: ForbiddenInlineProps) {
  const text =
    message?.trim() ||
    (permission?.trim() ? `没有 ${permission.trim()} 权限` : "当前管理员没有这个区块的访问权限");
  return (
    <div
      data-slot="forbidden-inline"
      role="status"
      className={cn(
        "flex flex-col items-center gap-2 py-10 text-center text-sm text-muted-foreground",
        className,
      )}
    >
      <ShieldAlert className="size-4" aria-hidden="true" />
      <p>{text}</p>
    </div>
  );
}
