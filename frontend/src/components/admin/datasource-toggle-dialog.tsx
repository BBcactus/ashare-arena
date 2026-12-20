import { ErrorState } from "@/components/market/data-state";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import type { AdminDatasourceItem } from "@/lib/admin-api";
import { adminErrorMessage } from "@/lib/admin-errors";
import { planDatasourceToggle } from "@/lib/datasource-toggle";

export interface DatasourceToggleConfirmProps {
  target: AdminDatasourceItem;
  pending: boolean;
  error: unknown;
  onCancel: () => void;
  onConfirm: () => void;
}

/**
 * 开关确认内容（从 Dialog 壳拆出，便于单测失败重试与禁用态）。
 * 不负责发请求：确认后立即生效、失败在原位给错误与「重试」，不改成 toast 报错。
 */
export function DatasourceToggleConfirm({
  target,
  pending,
  error,
  onCancel,
  onConfirm,
}: DatasourceToggleConfirmProps) {
  const plan = planDatasourceToggle(target);
  const failed = Boolean(error);
  return (
    <>
      <div className="space-y-2 text-sm">
        <div className="flex flex-wrap items-center gap-1.5 text-xs">
          <span className="text-muted-foreground">当前</span>
          <Badge
            variant={target.effective.enabled ? "secondary" : "outline"}
            className="text-[10px] font-normal"
          >
            {plan.currentLabel}
          </Badge>
          <span className="text-muted-foreground">→</span>
          <Badge variant="outline" className="text-[10px] font-normal">
            {plan.nextLabel}
          </Badge>
          <span className="text-[11px] text-muted-foreground">
            （{plan.defaultLabel}）
          </span>
        </div>
        <p className="text-xs text-muted-foreground">{plan.consequence}</p>
        {target.note ? (
          <p className="rounded-md bg-muted/50 p-2 text-xs text-muted-foreground">
            {target.note}
          </p>
        ) : null}
      </div>
      {failed ? (
        <ErrorState
          inline
          message={`${plan.failurePrefix}：${adminErrorMessage(error)}`}
        />
      ) : null}
      <DialogFooter>
        <Button variant="outline" disabled={pending} onClick={onCancel}>
          取消
        </Button>
        <Button disabled={pending} onClick={onConfirm}>
          {pending ? "处理中…" : failed ? "重试" : plan.confirmLabel}
        </Button>
      </DialogFooter>
    </>
  );
}

export function DatasourceToggleDialog({
  target,
  pending,
  error,
  onCancel,
  onConfirm,
}: {
  target: AdminDatasourceItem | null;
  pending: boolean;
  error: unknown;
  onCancel: () => void;
  onConfirm: (item: AdminDatasourceItem) => void;
}) {
  return (
    <Dialog
      open={target !== null}
      onOpenChange={(open) => {
        if (!open && !pending) onCancel();
      }}
    >
      <DialogContent className="max-w-md">
        {target ? (
          <>
            <DialogHeader>
              <DialogTitle>{planDatasourceToggle(target).title}</DialogTitle>
              <DialogDescription className="font-mono text-xs">
                {target.id}
              </DialogDescription>
            </DialogHeader>
            <DatasourceToggleConfirm
              target={target}
              pending={pending}
              error={error}
              onCancel={onCancel}
              onConfirm={() => onConfirm(target)}
            />
          </>
        ) : null}
      </DialogContent>
    </Dialog>
  );
}
