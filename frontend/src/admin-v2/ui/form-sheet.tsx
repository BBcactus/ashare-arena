/**
 * `FormSheet`：新建/编辑表单抽屉（≥3 个字段；≤2 字段用 `FormDialog`）（设计文档 §4.2 / §5.3）。
 *
 * - 已脏时关闭（取消 / Esc / X / 遮罩）先弹二次确认「放弃未保存的修改？」；
 * - 提交中禁按钮、拦截关闭；`error` 固定在 footer 上方 `role="alert"`；
 * - 字段级错误由 `Field` 在各自下方展示，表单提交失败保留用户输入。
 */
import * as React from "react";
import { Button } from "@/components/ui/button";
import {
  Sheet,
  SheetContent,
  SheetDescription,
  SheetFooter,
  SheetHeader,
  SheetTitle,
} from "@/components/ui/sheet";
import { cn } from "@/lib/utils";
import { ConfirmDialog } from "./confirm-dialog";
import {
  FORM_DISCARD_COPY,
  useFormCloseGuard,
} from "./form-close-guard";

export { Field } from "./field";

export interface FormSheetProps {
  readonly open: boolean;
  readonly onOpenChange: (open: boolean) => void;
  readonly title: string;
  readonly description?: React.ReactNode;
  readonly submitLabel: string;
  readonly cancelLabel?: string;
  readonly pendingLabel?: string;
  readonly isPending?: boolean;
  readonly error?: string | null;
  /**
   * 错误文案后的就地操作（如乐观锁 409 的「重新加载最新值」）。
   * 仅在有 `error` 时渲染，向后兼容的可选扩展（T1.4 配置中心）。
   */
  readonly errorAction?: React.ReactNode;
  /** 额外禁用提交按钮（如字段校验未通过），默认 false。 */
  readonly submitDisabled?: boolean;
  readonly dirty?: boolean;
  readonly onSubmit: () => void;
  readonly onCancel?: () => void;
  readonly children: React.ReactNode;
  readonly className?: string;
}

/** 表单主体容器：把字段按 `space-y-4` 纵向排（配合 `Field` 使用）。 */
export function FormFields({
  children,
  className,
}: {
  readonly children: React.ReactNode;
  readonly className?: string;
}) {
  return (
    <div data-slot="form-fields" className={cn("space-y-4", className)}>
      {children}
    </div>
  );
}

export function FormSheet({
  open,
  onOpenChange,
  title,
  description,
  submitLabel,
  cancelLabel = "取消",
  pendingLabel = "保存中…",
  isPending = false,
  error,
  errorAction,
  submitDisabled = false,
  dirty = false,
  onSubmit,
  onCancel,
  children,
  className,
}: FormSheetProps) {
  const guard = useFormCloseGuard({ open, dirty, isPending, onCancel, onOpenChange });

  const handleSubmit = (event: React.FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (isPending || submitDisabled) return;
    onSubmit();
  };

  return (
    <>
      <Sheet open={open} onOpenChange={guard.handleOpenChange}>
        <SheetContent
          data-slot="form-sheet"
          aria-describedby={undefined}
          className={cn("flex w-full flex-col overflow-y-auto sm:max-w-lg", className)}
        >
          <SheetHeader>
            <SheetTitle>{title}</SheetTitle>
            {description ? (
              <SheetDescription>{description}</SheetDescription>
            ) : null}
          </SheetHeader>
          <form
            data-slot="form-sheet-form"
            noValidate
            onSubmit={handleSubmit}
            className="flex min-h-0 flex-1 flex-col gap-4"
          >
            <div data-slot="form-sheet-body" className="flex-1">
              {children}
            </div>
            {error ? (
              <p
                data-slot="form-sheet-error"
                role="alert"
                className="text-sm text-destructive"
              >
                {error}
                {errorAction ? <> {errorAction}</> : null}
              </p>
            ) : null}
            <SheetFooter data-slot="form-sheet-footer" className="gap-2 border-t pt-4">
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
            </SheetFooter>
          </form>
        </SheetContent>
      </Sheet>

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
