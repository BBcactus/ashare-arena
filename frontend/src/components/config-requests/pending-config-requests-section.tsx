import { useState } from "react";
import { toast } from "sonner";

import { EmptyState, ErrorState, TableSkeleton } from "@/components/market/data-state";
import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { Textarea } from "@/components/ui/textarea";
import { useApproveConfigRequest, useConfigRequests, useRejectConfigRequest } from "@/lib/config-request-queries";
import {
  approvalConfirmation,
  configRequestEmptyMessage,
  removeConfigRequest,
  shouldRenderPendingSection,
  validateRejectionNote,
  type ConfigRequest,
} from "@/lib/config-request-utils";
import { formatBeijingTime } from "@/lib/time";

interface PendingConfigRequestsSectionProps {
  /** 角色页不展示数量为 0 的空区块；审批页保留空状态提示。 */
  hideWhenEmpty?: boolean;
}

export function PendingConfigRequestsSection({ hideWhenEmpty = false }: PendingConfigRequestsSectionProps) {
  const pending = useConfigRequests("pending");
  const approve = useApproveConfigRequest();
  const reject = useRejectConfigRequest();
  const [target, setTarget] = useState<ConfigRequest | null>(null);
  const [dialogMode, setDialogMode] = useState<"approve" | "reject" | null>(null);
  const [note, setNote] = useState("");
  const [formError, setFormError] = useState<string | null>(null);
  const [dismissedIds, setDismissedIds] = useState<Set<string>>(() => new Set());
  const items = [...dismissedIds].reduce(
    (remaining, id) => removeConfigRequest(remaining, id),
    pending.data?.items ?? [],
  );
  const isPending = approve.isPending || reject.isPending;

  function closeDialog(open: boolean) {
    if (open) return;
    setDialogMode(null);
    setTarget(null);
    setNote("");
    setFormError(null);
  }

  function submit() {
    if (!target || !dialogMode) return;
    if (dialogMode === "approve") {
      approve.mutate(target.id, {
        onSuccess: () => {
          setDismissedIds((ids) => new Set(ids).add(target.id));
          toast.success("已批准角色变更申请");
          closeDialog(false);
        },
        onError: (error) => toast.error(`批准失败：${error.message}`),
      });
      return;
    }
    const validationError = validateRejectionNote(note);
    setFormError(validationError);
    if (validationError) return;
    reject.mutate(
      { id: target.id, note: note.trim() },
      {
        onSuccess: () => {
          setDismissedIds((ids) => new Set(ids).add(target.id));
          toast.success("已拒绝角色变更申请");
          closeDialog(false);
        },
        onError: (error) => toast.error(`拒绝失败：${error.message}`),
      },
    );
  }

  if (hideWhenEmpty && !pending.isPending && !pending.isError && !shouldRenderPendingSection(items)) {
    return null;
  }

  return (
    <>
      <Card>
        <CardContent className="pt-4">
          <h2 className="mb-3 text-sm font-semibold">待批申请</h2>
          {pending.isPending ? (
            <TableSkeleton rows={4} />
          ) : pending.isError ? (
            <ErrorState message={pending.error.message} onRetry={() => void pending.refetch()} />
          ) : items.length === 0 ? (
            <EmptyState message={configRequestEmptyMessage("pending")} />
          ) : (
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead>Agent</TableHead>
                  <TableHead>角色变更</TableHead>
                  <TableHead>申请理由</TableHead>
                  <TableHead>申请时间</TableHead>
                  <TableHead className="text-right">操作</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {items.map((item) => (
                  <TableRow key={item.id}>
                    <TableCell className="font-medium">{item.agent_name}</TableCell>
                    <TableCell className="whitespace-nowrap">
                      {item.current_role} → {item.requested_role}
                    </TableCell>
                    <TableCell className="min-w-48 whitespace-pre-wrap">{item.reason}</TableCell>
                    <TableCell className="whitespace-nowrap tabular-nums">
                      {formatBeijingTime(item.created_at, { date: true })}
                    </TableCell>
                    <TableCell className="text-right">
                      <div className="flex justify-end gap-2">
                        <Button
                          size="sm"
                          disabled={isPending}
                          onClick={() => {
                            setTarget(item);
                            setDialogMode("approve");
                          }}
                        >
                          批准
                        </Button>
                        <Button
                          size="sm"
                          variant="outline"
                          disabled={isPending}
                          onClick={() => {
                            setTarget(item);
                            setNote("");
                            setDialogMode("reject");
                          }}
                        >
                          拒绝
                        </Button>
                      </div>
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          )}
        </CardContent>
      </Card>

      <Dialog open={dialogMode !== null} onOpenChange={closeDialog}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>{dialogMode === "approve" ? "确认批准" : "确认拒绝"}</DialogTitle>
            <DialogDescription>
              {target && dialogMode === "approve"
                ? approvalConfirmation(target.agent_name, target.requested_role)
                : `拒绝 ${target?.agent_name ?? "该 Agent"} 的角色变更申请。`}
            </DialogDescription>
          </DialogHeader>
          {dialogMode === "reject" ? (
            <div className="space-y-2">
              <Textarea
                value={note}
                maxLength={501}
                aria-label="拒绝理由"
                placeholder="请填写拒绝理由（1-500 字）"
                onChange={(event) => {
                  setNote(event.target.value);
                  setFormError(null);
                }}
              />
              <div className="flex justify-between text-xs text-muted-foreground">
                <span role="alert" className="text-destructive">{formError}</span>
                <span>{note.trim().length}/500</span>
              </div>
            </div>
          ) : null}
          <DialogFooter>
            <Button type="button" variant="outline" disabled={isPending} onClick={() => closeDialog(false)}>
              取消
            </Button>
            <Button
              type="button"
              variant={dialogMode === "reject" ? "destructive" : "default"}
              disabled={isPending || (dialogMode === "reject" && validateRejectionNote(note) !== null)}
              onClick={submit}
            >
              {isPending ? "提交中…" : dialogMode === "approve" ? "确认批准" : "确认拒绝"}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </>
  );
}
