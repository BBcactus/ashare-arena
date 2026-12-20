import { RefreshCw } from "lucide-react";
import { Button } from "@/components/ui/button";
import { formatBeijingTime } from "@/lib/time";
import { cn } from "@/lib/utils";
import { StatusBadge } from "./status-badge";

/**
 * 数据新鲜度（设计文档 §4.2 / §5.2）。
 * 显示「更新于 HH:mm:ss」+ 刷新按钮；距上次成功更新时间超过 2× 轮询间隔时
 * 挂 warning 徽标「数据可能已过期」，提醒用户看到的是旧值。
 */

export const LAST_UPDATED_DEFAULT_INTERVAL_MS = 30_000;

export interface LastUpdatedProps {
  /** React Query 的 `dataUpdatedAt`（毫秒时间戳；0 表示尚未成功取过数）。 */
  readonly dataUpdatedAt: number;
  readonly isFetching?: boolean;
  readonly onRefresh: () => void;
  /** 轮询间隔（毫秒），默认 30s；过期阈值为 2× 该值。 */
  readonly intervalMs?: number;
  /** 测试/SSR 注入的当前时刻（毫秒），默认 `Date.now()`。 */
  readonly now?: number;
  readonly className?: string;
}

/** 过期判定：严格超过 2× 间隔才算过期；尚未成功更新过（<=0）不算。 */
export function isLastUpdatedStale(
  dataUpdatedAt: number,
  intervalMs: number = LAST_UPDATED_DEFAULT_INTERVAL_MS,
  now: number = Date.now(),
): boolean {
  if (!Number.isFinite(dataUpdatedAt) || dataUpdatedAt <= 0) return false;
  if (!Number.isFinite(intervalMs) || intervalMs <= 0) return false;
  return now - dataUpdatedAt > intervalMs * 2;
}

export function LastUpdated({
  dataUpdatedAt,
  isFetching = false,
  onRefresh,
  intervalMs = LAST_UPDATED_DEFAULT_INTERVAL_MS,
  now,
  className,
}: LastUpdatedProps) {
  const hasTime = Number.isFinite(dataUpdatedAt) && dataUpdatedAt > 0;
  const iso = hasTime ? new Date(dataUpdatedAt).toISOString() : null;
  const stale = hasTime && isLastUpdatedStale(dataUpdatedAt, intervalMs, now ?? Date.now());

  return (
    <div
      data-slot="last-updated"
      className={cn("inline-flex flex-wrap items-center gap-2 text-xs text-muted-foreground", className)}
    >
      {iso ? (
        <time data-slot="last-updated-time" dateTime={iso} className="tabular-nums">
          更新于 {formatBeijingTime(iso, { seconds: true })}
        </time>
      ) : (
        <span data-slot="last-updated-time">尚未更新</span>
      )}
      {stale ? (
        <StatusBadge tone="warning" data-slot="last-updated-stale">
          数据可能已过期
        </StatusBadge>
      ) : null}
      <Button
        type="button"
        variant="ghost"
        size="icon"
        className="size-7 text-muted-foreground"
        aria-label="刷新"
        title="刷新"
        aria-busy={isFetching || undefined}
        disabled={isFetching}
        onClick={onRefresh}
      >
        <RefreshCw className={cn("size-3.5", isFetching && "animate-spin")} aria-hidden="true" />
      </Button>
    </div>
  );
}
