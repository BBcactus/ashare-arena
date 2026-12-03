import { useState } from "react";
import { toast } from "sonner";

import { ErrorState } from "@/components/market/data-state";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { formatAmount } from "@/lib/format";
import {
  accountArchiveBlockReason,
  accountErrorMessage,
  getAccountStatus,
} from "@/lib/account-status";
import { useArchiveAccount, useDeleteAccount } from "@/lib/account-queries";
import type { MyAccount } from "@/lib/account-types";
import { ApiError } from "@/lib/api-error";

type AccountAction = "archive" | "delete";

export function AccountLifecycleActions({
  account,
  compact = false,
  onDeleted,
}: {
  account: Pick<
    MyAccount,
    "account_id" | "name" | "cash" | "archived" | "source"
  > & {
    position_count?: number;
    is_contest?: boolean;
    contest_phase?: string | null;
    binding_locked?: boolean;
    binding_lock_reason?: string | null;
    contest_name?: string | null;
    contest?: { name?: string | null } | null;
  };
  compact?: boolean;
  onDeleted?: () => void;
}) {
  const status = getAccountStatus(account);
  const archiveBlockReason = accountArchiveBlockReason(account);
  const contestLocked = account.is_contest || account.source === "contest";
  const [action, setAction] = useState<AccountAction | null>(null);
  const archive = useArchiveAccount();
  const remove = useDeleteAccount();
  const mutation = action === "archive" ? archive : remove;
  const busy = archive.isPending || remove.isPending;

  const close = () => {
    if (!busy) {
      setAction(null);
      archive.reset();
      remove.reset();
    }
  };

  const confirm = async () => {
    if (!action || (action === "archive" && archiveBlockReason)) return;
    try {
      if (action === "archive") {
        await archive.mutateAsync(account.account_id);
        toast.success("账户已归档，现金已退回本金池并解绑 agent");
      } else {
        await remove.mutateAsync(account.account_id);
        toast.success("账户已删除");
        onDeleted?.();
      }
      close();
    } catch (error) {
      toast.error(
        accountErrorMessage(
          error instanceof ApiError ? error.code : undefined,
          error instanceof Error ? error.message : undefined,
        ),
      );
    }
  };

  const error = mutation.error;
  const errorText = error
    ? accountErrorMessage(
        error instanceof ApiError ? error.code : undefined,
        error instanceof Error ? error.message : undefined,
      )
    : null;

  return (
    <>
      <div
        className={
          compact ? "flex shrink-0 gap-1" : "flex flex-wrap items-center gap-2"
        }
      >
        {contestLocked ? (
          <>
            <Button
              type="button"
              size="sm"
              variant="outline"
              disabled
              title={account.binding_lock_reason ?? status.description}
            >
              比赛账户不可归档
            </Button>
            {!compact ? (
              <span className="text-xs text-muted-foreground">
                {status.description}
              </span>
            ) : null}
          </>
        ) : status.kind === "archived" ? (
          <Button
            type="button"
            size="sm"
            variant="destructive"
            onClick={() => setAction("delete")}
          >
            删除账户
          </Button>
        ) : (
          <Button
            type="button"
            size="sm"
            variant="outline"
            disabled={!!archiveBlockReason}
            title={archiveBlockReason ?? undefined}
            onClick={() => setAction("archive")}
          >
            归档账户
          </Button>
        )}
        {!compact && archiveBlockReason && !contestLocked ? (
          <span className="text-xs text-muted-foreground">
            {archiveBlockReason}
          </span>
        ) : null}
      </div>

      <Dialog
        open={action !== null}
        onOpenChange={(open) => {
          if (!open) close();
        }}
      >
        <DialogContent>
          <DialogHeader>
            <DialogTitle>
              {action === "delete" ? "删除账户" : "归档账户"}
            </DialogTitle>
            <DialogDescription>
              {action === "delete"
                ? `确认删除「${account.name}」？删除后不可恢复。`
                : `确认归档「${account.name}」？归档后现金 ${formatAmount(account.cash)} 元将全额回本金池，并解绑 agent。归档前须全部卖出持仓并撤销未成交委托。`}
            </DialogDescription>
          </DialogHeader>
          {errorText ? (
            <ErrorState
              inline
              message={errorText}
              onRetry={() => mutation.reset()}
            />
          ) : null}
          <DialogFooter>
            <Button
              type="button"
              variant="ghost"
              disabled={busy}
              onClick={close}
            >
              取消
            </Button>
            <Button
              type="button"
              variant={action === "delete" ? "destructive" : "default"}
              disabled={busy || (action === "archive" && !!archiveBlockReason)}
              onClick={() => void confirm()}
            >
              {busy ? "处理中…" : action === "delete" ? "确认删除" : "确认归档"}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </>
  );
}
