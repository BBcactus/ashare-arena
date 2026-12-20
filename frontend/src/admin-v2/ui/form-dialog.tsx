/**
 * `FormDialog`：轻量表单弹窗（≤2 个字段；≥3 个字段用 `FormSheet`）（设计文档 §4.2 / §5.3）。
 * 与 `FormSheet` 共用脏关闭守卫与错误呈现规则。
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
import { cn } from "@/lib/utils";
import { ConfirmDialog } from "./confirm-dialog";
import {
  FORM_DISCARD_COPY,
  useFormCloseGuard,
} from "./form-close-guard";

export interface FormDialogProps {
  readonly open: boolean;
  readonly onOpenChange: (open: boolean) => void;
  readonly title: string;
  readonly description?: React.ReactNode;
  readonly submitLabel: string;
  readonly cancelLabel?: string;
  readonly pendingLabel?: string;
  readonly isPending?: boolean;
  /** 业务侧前置校验未通过时禁用提交按钮（如用户名太短 / 密码不足 8 位）。 */
  readonly submitDisabled?: boolean;
  readonly error?: string | null;
  readonly dirty?: boolean;
  readonly onSubmit: () => void;
  readonly onCancel?: () => void;
  readonly children: React.ReactNode;
  readonly className?: string;
}

export function FormDialog({
  open,
  onOpenChange,
  title,
  description,
  submitLabel,
  cancelLabel = "取消",
  pendingLabel = "保存中…",
  isPending = false,
  submitDisabled = false,
  error,
  dirty = false,
  onSubmit,
  onCancel,
  children,
  className,
}: FormDialogProps) {
  const guard = useFormCloseGuard({ open, dirty, isPending, onCancel, onOpenChange });

  const handleSubmit = (event: React.FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (isPending || submitDisabled) return;
    onSubmit();
  };

  return (
    <>
      <Dialog open={open} onOpenChange={guard.handleOpenChange}>
        <DialogContent
          data-slot="form-dialog"
          aria-describedby={undefined}
          className={cn("sm:max-w-md", className)}
        >
          <DialogHeader>
            <DialogTitle>{title}</DialogTitle>
            {description ? (
              <DialogDescription>{description}</DialogDescription>
            ) : null}
          </DialogHeader>
          <form
            data-slot="form-dialog-form"
            noValidate
            onSubmit={handleSubmit}
            className="space-y-4"
          >
            <div data-slot="form-dialog-body">{children}</div>
            {error ? (
              <p
                data-slot="form-dialog-error"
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
                onClick={guard.requestClose}
              >
                {cancelLabel}
              </Button>
              <Button
                type="submit"
                disabled={isPending || submitDisabled}
                aria-busy={isPending || undefined}
              >
                {isPending ? pendingLabel : submitLabel}
              </Button>
            </DialogFooter>
          </form>
        </DialogContent>
      </Dialog>

      <ConfirmDialog
        open={guard.confirmOpen}
        onOpenChange={(next) => {
          if (!next) guard.setConfirmOpen(false);
        }}
        title={FORM_DISCARD_COPY.title}
        impact={FORM_DISCARD_COPY.impact}
        confirmLabel={FORM_DISCARD_COPY.confirmLabel}
        tone="danger"
        onConfirm={guard.confirmDiscard}
      />
    </>
  );
}
