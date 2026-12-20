import * as React from "react";
import { cn } from "@/lib/utils";

/**
 * 全站状态色唯一口径（设计文档 §4.1 / §4.2）：
 * 绿=成功/正常、蓝=信息/进行中、琥珀=警告/暂停/偏差、红=危险/失败、灰=停用/归档/未知。
 * `running` 与 `info` 共用蓝色系，但带旋转点表达「正在进行」。
 */
export type StatusTone = "neutral" | "info" | "success" | "warning" | "danger" | "running";

export const STATUS_TONES: readonly StatusTone[] = [
  "neutral",
  "info",
  "success",
  "warning",
  "danger",
  "running",
];

/** 徽标容器（边框/底色/文字）的五套色调映射。 */
export const STATUS_BADGE_CLASS: Record<StatusTone, string> = {
  neutral: "border-border bg-muted text-muted-foreground",
  info: "border-sky-200 bg-sky-50 text-sky-700 dark:border-sky-900/60 dark:bg-sky-950/40 dark:text-sky-300",
  success:
    "border-emerald-200 bg-emerald-50 text-emerald-700 dark:border-emerald-900/60 dark:bg-emerald-950/40 dark:text-emerald-300",
  warning:
    "border-amber-200 bg-amber-50 text-amber-800 dark:border-amber-900/60 dark:bg-amber-950/40 dark:text-amber-300",
  danger:
    "border-red-200 bg-red-50 text-red-700 dark:border-red-900/60 dark:bg-red-950/40 dark:text-red-300",
  running:
    "border-sky-200 bg-sky-50 text-sky-700 dark:border-sky-900/60 dark:bg-sky-950/40 dark:text-sky-300",
};

/** 徽标前小圆点（`running` 用旋转环，不走这里）。 */
export const STATUS_DOT_CLASS: Record<StatusTone, string> = {
  neutral: "bg-muted-foreground",
  info: "bg-sky-500",
  success: "bg-emerald-500",
  warning: "bg-amber-500",
  danger: "bg-red-500",
  running: "bg-sky-500",
};

/** 同色系文字（KPI 数字、差量等复用，避免页面散写颜色类）。 */
export const STATUS_TEXT_CLASS: Record<StatusTone, string> = {
  neutral: "text-foreground",
  // 浅色用 700 阶：600 落在白底/浅灰底上 <4.5:1（T4.2 sweep 实测 sky-600≈4.10、emerald-600≈3.77、
  // amber-600≈3.19、red-600 对 muted≈4.40）；暗色仍用 400 阶，对比度已达标。
  info: "text-sky-700 dark:text-sky-400",
  success: "text-emerald-700 dark:text-emerald-400",
  warning: "text-amber-700 dark:text-amber-400",
  danger: "text-red-700 dark:text-red-400",
  running: "text-sky-700 dark:text-sky-400",
};

/** 同色系进度条/条形图填充（BarList 复用）。 */
export const STATUS_BAR_CLASS: Record<StatusTone, string> = {
  neutral: "bg-muted-foreground/50",
  info: "bg-sky-500",
  success: "bg-emerald-500",
  warning: "bg-amber-500",
  danger: "bg-red-500",
  running: "bg-sky-500",
};

export function isStatusTone(tone: unknown): tone is StatusTone {
  return typeof tone === "string" && (STATUS_TONES as readonly string[]).includes(tone);
}

const TONE_BY_VALUE: Record<string, StatusTone> = {
  // success：正常 / 成功 / 已连接
  success: "success",
  ok: "success",
  active: "success",
  enabled: "success",
  online: "success",
  completed: "success",
  complete: "success",
  succeeded: "success",
  passed: "success",
  healthy: "success",
  connected: "success",
  done: "success",
  正常: "success",
  成功: "success",
  已完成: "success",
  已启用: "success",
  已连接: "success",
  健康: "success",
  在线: "success",
  // info：排队 / 待处理
  info: "info",
  pending: "info",
  queued: "info",
  scheduled: "info",
  in_progress: "info",
  processing: "info",
  waiting: "info",
  进行中: "info",
  待处理: "info",
  排队中: "info",
  等待中: "info",
  // running：正在执行，带旋转点
  running: "running",
  live: "running",
  streaming: "running",
  refreshing: "running",
  运行中: "running",
  执行中: "running",
  刷新中: "running",
  // warning：警告 / 暂停 / 偏差
  warning: "warning",
  warn: "warning",
  paused: "warning",
  degraded: "warning",
  stale: "warning",
  retrying: "warning",
  delayed: "warning",
  partial: "warning",
  timeout: "warning",
  警告: "warning",
  暂停: "warning",
  已暂停: "warning",
  降级: "warning",
  延迟: "warning",
  部分成功: "warning",
  超时: "warning",
  // danger：错误 / 失败 / 熔断
  danger: "danger",
  error: "danger",
  failed: "danger",
  failure: "danger",
  dead: "danger",
  down: "danger",
  broken: "danger",
  cancelled: "danger",
  canceled: "danger",
  rejected: "danger",
  offline: "danger",
  unhealthy: "danger",
  blocked: "danger",
  危险: "danger",
  失败: "danger",
  错误: "danger",
  异常: "danger",
  已取消: "danger",
  已拒绝: "danger",
  离线: "danger",
  // neutral：停用 / 归档 / 未知
  neutral: "neutral",
  unknown: "neutral",
  archived: "neutral",
  disabled: "neutral",
  inactive: "neutral",
  draft: "neutral",
  stopped: "neutral",
  skipped: "neutral",
  停用: "neutral",
  已停用: "neutral",
  归档: "neutral",
  已归档: "neutral",
  未知: "neutral",
  草稿: "neutral",
};

/**
 * 后端状态值 → tone。未知值统一回落 `neutral`（原文由调用方照常作为 children 显示）。
 */
export function statusToneOf(value: string | null | undefined): StatusTone {
  if (!value) return "neutral";
  const key = value.trim().toLowerCase().replace(/[\s-]+/g, "_");
  return TONE_BY_VALUE[key] ?? "neutral";
}

export interface StatusBadgeProps extends React.HTMLAttributes<HTMLSpanElement> {
  tone?: StatusTone | (string & {}) | null;
  children?: React.ReactNode;
}

/**
 * 所有状态徽标的唯一出口。未知 tone 回落 neutral，children 原文照常展示。
 * `running` 的圆点是旋转环（`animate-spin`），读屏忽略（`aria-hidden`）。
 */
export function StatusBadge({ tone = "neutral", children, className, ...props }: StatusBadgeProps) {
  const resolved: StatusTone = isStatusTone(tone) ? tone : "neutral";
  const running = resolved === "running";
  return (
    <span
      data-slot="status-badge"
      data-tone={resolved}
      className={cn(
        "inline-flex shrink-0 items-center gap-1.5 whitespace-nowrap rounded-md border px-2 py-0.5 text-xs font-medium leading-4",
        STATUS_BADGE_CLASS[resolved],
        className,
      )}
      {...props}
    >
      <span
        aria-hidden="true"
        data-slot="status-badge-dot"
        className={cn(
          "shrink-0 rounded-full",
          running
            ? "size-2 animate-spin border-2 border-current border-t-transparent bg-transparent"
            : cn("size-1.5", STATUS_DOT_CLASS[resolved]),
        )}
      />
      {children}
    </span>
  );
}
