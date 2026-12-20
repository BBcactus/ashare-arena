/**
 * `FormSheet` / `FormDialog` 共用的脏关闭守卫（设计文档 §4.2 / §5.3）。
 *
 * - 未脏：直接关闭（Esc / 遮罩 / 取消按钮）；
 * - 已脏：不直接关闭，弹二次确认「放弃未保存的修改？」，确认后才关闭并回调 `onCancel`；
 * - 提交中（isPending）：忽略关闭请求。
 */
import * as React from "react";

export type FormCloseAction = "ignore" | "confirm" | "close";

export interface FormCloseGuardInput {
  readonly dirty?: boolean;
  readonly isPending?: boolean;
}

/** 纯函数：一次关闭请求该怎么处理。 */
export function formCloseAction({
  dirty = false,
  isPending = false,
}: FormCloseGuardInput): FormCloseAction {
  if (isPending) return "ignore";
  return dirty ? "confirm" : "close";
}

export const FORM_DISCARD_COPY = {
  title: "放弃未保存的修改？",
  impact: "关闭后本次修改不会保存，原值保持不变。",
  confirmLabel: "放弃修改",
} as const;

export interface FormCloseGuardOptions {
  readonly open: boolean;
  readonly dirty?: boolean;
  readonly isPending?: boolean;
  readonly onCancel?: () => void;
  readonly onOpenChange: (open: boolean) => void;
}

export interface FormCloseGuardResult {
  readonly confirmOpen: boolean;
  readonly setConfirmOpen: (open: boolean) => void;
  /** 关闭请求入口（取消按钮 / Esc / X / 遮罩都会走到这里）。 */
  readonly requestClose: () => void;
  /** 透传给 Sheet/Dialog 的 onOpenChange。 */
  readonly handleOpenChange: (open: boolean) => void;
  /** 二次确认框里点「放弃修改」。 */
  readonly confirmDiscard: () => void;
}

export function useFormCloseGuard({
  open,
  dirty = false,
  isPending = false,
  onCancel,
  onOpenChange,
}: FormCloseGuardOptions): FormCloseGuardResult {
  const [confirmOpen, setConfirmOpen] = React.useState(false);

  React.useEffect(() => {
    if (!open) setConfirmOpen(false);
  }, [open]);

  const closeNow = React.useCallback(() => {
    setConfirmOpen(false);
    onCancel?.();
    onOpenChange(false);
  }, [onCancel, onOpenChange]);

  const requestClose = React.useCallback(() => {
    const action = formCloseAction({ dirty, isPending });
    if (action === "ignore") return;
    if (action === "confirm") {
      setConfirmOpen(true);
      return;
    }
    closeNow();
  }, [dirty, isPending, closeNow]);

  const handleOpenChange = React.useCallback(
    (next: boolean) => {
      if (next) {
        if (!isPending) onOpenChange(true);
        return;
      }
      requestClose();
    },
    [isPending, onOpenChange, requestClose],
  );

  const confirmDiscard = React.useCallback(() => {
    closeNow();
  }, [closeNow]);

  return {
    confirmOpen,
    setConfirmOpen,
    requestClose,
    handleOpenChange,
    confirmDiscard,
  };
}
