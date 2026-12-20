/**
 * 风控与运维页的两个确认框（统一走 `ConfirmDialog requireReason`，设计文档 §5.3）。
 *
 * - 紧急停止置位/解除：原因必填，上限 200 字（旧页 `maxLength={200}`）；
 * - 解除熔断：备注/核查结论必填，上限 200 字；
 * 错误（409/403 等）由调用方传入并保留在框内，不自动关闭、不清空输入。
 */
import type { AdminRiskBreaker } from "@/lib/admin-api";
import { ConfirmDialog } from "../../ui/confirm-dialog";
import {
  breakerClearImpact,
  NOTE_MAX_LENGTH,
  REASON_MAX_LENGTH,
} from "./risk-model";

export interface KillSwitchDialogProps {
  readonly open: boolean;
  readonly enabled: boolean;
  readonly isPending?: boolean;
  readonly error?: string | null;
  readonly onOpenChange: (open: boolean) => void;
  readonly onConfirm: (reason: string) => void;
}

export function KillSwitchDialog({
  open,
  enabled,
  isPending = false,
  error = null,
  onOpenChange,
  onConfirm,
}: KillSwitchDialogProps) {
  return (
    <ConfirmDialog
      open={open}
      onOpenChange={onOpenChange}
      title={enabled ? "解除紧急停止" : "置位紧急停止"}
      impact={
        enabled
          ? "解除后新委托立即恢复，已有委托不受影响。"
          : "置位后所有新委托被拒（撤单照常），解除前不会自动恢复。"
      }
      confirmLabel={enabled ? "解除" : "置位"}
      tone={enabled ? "default" : "danger"}
      requireReason
      reasonLabel="原因"
      reasonMaxLength={REASON_MAX_LENGTH}
      reasonPlaceholder={enabled ? "解除依据" : "事故说明"}
      isPending={isPending}
      error={error}
      onConfirm={({ reason }) => onConfirm(reason.trim())}
    />
  );
}

export interface ClearBreakerDialogProps {
  readonly breaker: AdminRiskBreaker | null;
  readonly isPending?: boolean;
  readonly error?: string | null;
  readonly onOpenChange: (open: boolean) => void;
  readonly onConfirm: (breaker: AdminRiskBreaker, note: string) => void;
}

export function ClearBreakerDialog({
  breaker,
  isPending = false,
  error = null,
  onOpenChange,
  onConfirm,
}: ClearBreakerDialogProps) {
  return (
    <ConfirmDialog
      open={breaker !== null}
      onOpenChange={onOpenChange}
      title="解除熔断"
      impact={breaker ? breakerClearImpact(breaker) : ""}
      confirmLabel="解除"
      requireReason
      reasonLabel="备注"
      reasonMaxLength={NOTE_MAX_LENGTH}
      reasonPlaceholder="核查结论"
      isPending={isPending}
      error={error}
      onConfirm={({ reason }) => {
        if (breaker) onConfirm(breaker, reason.trim());
      }}
    />
  );
}
