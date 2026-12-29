/**
 * `ConfirmDialog`：不可逆/高风险操作的统一确认框（设计文档 §4.2 / §5.3）。
 *
 * - `tone="danger"` → 红色破坏性按钮；`impact` 写清「保留什么、失去什么」；
 * - `requireText` 要求输入指定文本（删账户/管理员等），`requireReason` 要求填写原因
 *   （取消比赛/解除熔断等）；
 * - 条件未满足或 `isPending` 时主按钮禁用；提交中禁用两个按钮并拦截关闭；
 * - `error`（如 409/403）保留在框内、不自动关闭，输入值不清空。
 */
import * as React from "react";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import { cn } from "@/lib/utils";
import { Field } from "./field";

export type ConfirmDialogTone = "danger" | "default";

export interface ConfirmDialogValues {
  readonly confirmText: string;
  readonly reason: string;
}

export interface ConfirmDialogGateInput {
  readonly requireText?: string;
  readonly requireReason?: boolean;
  readonly confirmText?: string;
  readonly reason?: string;
  readonly isPending?: boolean;
  /** 业务侧前置条件不满足（如后端预检拒绝）；调用方须在 `impact` 里说明原因。 */
  readonly confirmDisabled?: boolean;
}

/** 纯函数：主按钮是否可点（未满足条件 / 提交中都不行）。 */
export function canConfirmDialog({
  requireText,
  requireReason = false,
  confirmText = "",
  reason = "",
  isPending = false,
  confirmDisabled = false,
}: ConfirmDialogGateInput): boolean {
  if (isPending || confirmDisabled) return false;
  const required = requireText?.trim() ?? "";
  if (required && confirmText.trim() !== required) return false;
  if (requireReason && reason.trim() === "") return false;
  return true;
}

export interface ConfirmDialogProps {
  readonly open: boolean;
  readonly onOpenChange: (open: boolean) => void;
  readonly title: string;
  /** 写清这次操作的后果：保留什么、失去什么。 */
  readonly impact: React.ReactNode;
  readonly confirmLabel: string;
  readonly tone?: ConfirmDialogTone;
  /** 要求用户逐字输入该文本后才能继续（如账号名）。 */
  readonly requireText?: string;
  /** 要求填写原因后才能继续。 */
  readonly requireReason?: boolean;
  /**
   * 渲染可选原因输入框（不要求必填）。用于保留旧页「取消赛事原因可留空」的行为；
   * 与 `requireReason` 同时为 true 时按必填处理。向后兼容的可选扩展（T2.3 比赛管理）。
   */
  readonly showReason?: boolean;
  readonly reasonLabel?: string;
  readonly reasonPlaceholder?: string;
  /** 原因输入的最大长度（如风控原因/备注保留旧页的 200 字上限）。 */
  readonly reasonMaxLength?: number;
  readonly isPending?: boolean;
  /** 业务侧前置条件不满足时禁用主按钮；原因由调用方写进 `impact` 可见文案。 */
  readonly confirmDisabled?: boolean;
  readonly error?: string | null;
  readonly pendingLabel?: string;
  readonly cancelLabel?: string;
  readonly onConfirm: (values: ConfirmDialogValues) => void;
  readonly className?: string;
}

export function ConfirmDialog({
  open,
  onOpenChange,
  title,
  impact,
  confirmLabel,
  tone = "default",
  requireText,
  requireReason = false,
  showReason = false,
  reasonLabel = "原因",
  reasonPlaceholder,
  reasonMaxLength,
  isPending = false,
  confirmDisabled = false,
  error,
  pendingLabel = "提交中…",
  cancelLabel = "取消",
  onConfirm,
  className,
}: ConfirmDialogProps) {
  const [confirmText, setConfirmText] = React.useState("");
  const [reason, setReason] = React.useState("");
  const requiredText = requireText?.trim() ?? "";
  const needsText = requiredText !== "";
  const baseId = React.useId();
  const textId = `${baseId}-confirm-text`;
  const reasonId = `${baseId}-reason`;

  React.useEffect(() => {
    if (!open) {
      setConfirmText("");
      setReason("");
    }
  }, [open]);

  const canConfirm = canConfirmDialog({
    requireText,
    requireReason,
    confirmText,
    reason,
    isPending,
    confirmDisabled,
  });

  const handleOpenChange = (next: boolean) => {
    if (isPending) return;
    onOpenChange(next);
  };

  const showTextMismatch =
    needsText && confirmText.trim() !== "" && confirmText.trim() !== requiredText;
  const reasonVisible = requireReason || showReason;

  return (
    <Dialog open={open} onOpenChange={handleOpenChange}>
      <DialogContent
        data-slot="confirm-dialog"
        className={cn("sm:max-w-md", className)}
        aria-describedby={undefined}
      >
        <DialogHeader>
          <DialogTitle>{title}</DialogTitle>
          <DialogDescription asChild>
            <div data-slot="confirm-dialog-impact" className="text-sm text-muted-foreground">
              {impact}
            </div>
          </DialogDescription>
        </DialogHeader>

        {needsText || reasonVisible ? (
          <div data-slot="confirm-dialog-fields" className="space-y-4">
            {needsText ? (
              <Field
                label={
                  <>
                    输入 <span className="font-semibold text-foreground">{requiredText}</span>{" "}
                    确认
                  </>
                }
                htmlFor={textId}
                required
                error={showTextMismatch ? "输入内容不一致" : undefined}
              >
                <Input
                  id={textId}
                  value={confirmText}
                  onChange={(event) => setConfirmText(event.target.value)}
                  autoComplete="off"
                  spellCheck={false}
                  disabled={isPending}
                  placeholder={requiredText}
                />
              </Field>
            ) : null}
            {reasonVisible ? (
              <Field label={reasonLabel} htmlFor={reasonId} required={requireReason}>
                <Textarea
                  id={reasonId}
                  value={reason}
                  onChange={(event) => setReason(event.target.value)}
                  rows={3}
                  disabled={isPending}
                  maxLength={reasonMaxLength}
                  placeholder={
                    reasonPlaceholder ?? (requireReason ? `请填写${reasonLabel}` : "可选")
                  }
                  required={requireReason}
                />
              </Field>
            ) : null}
          </div>
        ) : null}

        {error ? (
          <p
            data-slot="confirm-dialog-error"
            role="alert"
            className="text-sm text-destructive"
          >
            {error}
          </p>
        ) : null}

        <DialogFooter className="gap-2">
          <Button
            type="button"
            variant="outline"
            disabled={isPending}
            onClick={() => handleOpenChange(false)}
          >
            {cancelLabel}
          </Button>
          <Button
            type="button"
            variant={tone === "danger" ? "destructive" : "default"}
            disabled={!canConfirm}
            aria-busy={isPending || undefined}
            onClick={() => {
              if (!canConfirm) return;
              onConfirm({ confirmText, reason });
            }}
          >
            {isPending ? pendingLabel : confirmLabel}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
