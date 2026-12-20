/**
 * 任务管理页的反馈件：确认框、行内错误、带 Tooltip 的截断文本。
 *
 * 错误「就近」的落点：
 * - 确认框内：`ConfirmDialog` 的 `error`（`role="alert"`，`data-slot="confirm-dialog-error"`）；
 * - 任务表：任务列徽标下方（`role="alert"`，`data-slot="task-action-error"`）；
 * - 历史表：结果列下方（同上）。
 * 注：`DataTable` 同时渲染桌面表格与移动卡片两份 DOM，所以不用重复 id / `aria-describedby`，
 * 由 `role="alert"` 让可见的那一份被读出。
 * 不再出现旧页的页面级错误横幅。
 */
import type { ReactNode } from "react";
import { Button } from "@/components/ui/button";
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip";
import { cn } from "@/lib/utils";
import { ConfirmDialog } from "../../ui/confirm-dialog";
import {
  TASK_CONFIRM_BUTTONS,
  TASK_CONFIRM_SPEC,
  taskConfirmImpact,
  type TaskConfirmRequest,
} from "./tasks-model";

export function TaskRowActionError({
  message,
  className,
}: {
  readonly message: string;
  readonly className?: string;
}) {
  return (
    <p
      data-slot="task-action-error"
      role="alert"
      className={cn(
        "max-w-[320px] whitespace-normal break-words text-[11px] leading-snug text-destructive",
        className,
      )}
    >
      {message}
    </p>
  );
}

/** 截断文本：完整内容走 Tooltip，不用裸 `title` 作为唯一解释。 */
export function TaskTruncatedText({
  text,
  className,
}: {
  readonly text: string;
  readonly className?: string;
}) {
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <span
          tabIndex={0}
          className={cn(
            "block max-w-[320px] truncate rounded-sm text-[11px] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring",
            className,
          )}
        >
          {text}
        </span>
      </TooltipTrigger>
      <TooltipContent className="max-w-[360px] break-words">
        {text}
      </TooltipContent>
    </Tooltip>
  );
}

export interface TaskActionConfirmDialogProps {
  readonly pending: TaskConfirmRequest | null;
  readonly error: string | null;
  readonly isPending: boolean;
  readonly onCancel: () => void;
  readonly onConfirm: () => void;
}

/**
 * 立即执行 / 暂停 / 恢复的确认框：标题、说明、按钮文案与旧页逐字一致。
 * 关闭由调用方清掉 `pending`，错误保留在行内（行/按钮就近）。
 */
export function TaskActionConfirmDialog({
  pending,
  error,
  isPending,
  onCancel,
  onConfirm,
}: TaskActionConfirmDialogProps) {
  if (!pending) return null;
  const spec = TASK_CONFIRM_SPEC[pending.action];
  return (
    <ConfirmDialog
      open
      onOpenChange={(open) => {
        if (!open && !isPending) onCancel();
      }}
      title={spec.title}
      impact={taskConfirmImpact(pending.action, pending.task.name)}
      confirmLabel={TASK_CONFIRM_BUTTONS.confirmLabel}
      pendingLabel={TASK_CONFIRM_BUTTONS.pendingLabel}
      cancelLabel={TASK_CONFIRM_BUTTONS.cancelLabel}
      isPending={isPending}
      error={error}
      onConfirm={() => onConfirm()}
    />
  );
}

/** 行内工具提示按钮（图标 + 文字，aria-label 带任务名便于多行区分）。 */
export function TaskActionButton({
  label,
  ariaLabel,
  icon,
  variant = "ghost",
  disabled,
  hint,
  onClick,
}: {
  readonly label: string;
  readonly ariaLabel: string;
  readonly icon: ReactNode;
  readonly variant?: "outline" | "ghost";
  readonly disabled: boolean;
  readonly hint: string;
  readonly onClick: () => void;
}) {
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <Button
          type="button"
          size="sm"
          variant={variant}
          className="px-2"
          disabled={disabled}
          aria-label={ariaLabel}
          onClick={onClick}
        >
          {icon}
          {label}
        </Button>
      </TooltipTrigger>
      <TooltipContent>{hint}</TooltipContent>
    </Tooltip>
  );
}
