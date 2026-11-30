import { useState } from "react";
import { toast } from "sonner";

import { PageHeader } from "@/components/layout/page-header";
import { EmptyState, ErrorState, TableSkeleton } from "@/components/market/data-state";
import { Badge } from "@/components/ui/badge";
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
import { approvalConfirmation, configRequestEmptyMessage, validateRejectionNote } from "@/lib/config-request-utils";
import type { ConfigRequest } from "@/lib/config-request-utils";
import { useApproveConfigRequest, useConfigRequests, useRejectConfigRequest } from "@/lib/config-request-queries";
import { formatBeijingTime } from "@/lib/time";

export function ConfigRequestsPage() {
  const pending = useConfigRequests("pending");
  const approved = useConfigRequests("approved");
  const rejected = useConfigRequests("rejected");
  const approve = useApproveConfigRequest();
  const reject = useRejectConfigRequest();
  const [target, setTarget] = useState<ConfigRequest | null>(null);
  const [dialogMode, setDialogMode] = useState<"approve" | "reject" | null>(null);
  const [note, setNote] = useState("");
  const [historyOpen, setHistoryOpen] = useState(false);
  const [formError, setFormError] = useState<string | null>(null);
  const items = pending.data?.items ?? [];
  const history = [...(approved.data?.items ?? []), ...(rejected.data?.items ?? [])]
    .sort((a, b) => Date.parse(b.decided_at ?? "") - Date.parse(a.decided_at ?? ""));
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
    reject.mutate({ id: target.id, note: note.trim() }, {
      onSuccess: () => {
        toast.success("已拒绝角色变更申请");
        closeDialog(false);
      },
      onError: (error) => toast.error(`拒绝失败：${error.message}`),
    });
  }

  return (
    <div className="space-y-4">
      <PageHeader title="角色变更审批" description="审核 agent 提交的角色变更申请。" />
      <Card>
        <CardContent className="pt-4">
          <h2 className="mb-3 text-sm font-semibold">待审批</h2>
          {pending.isPending ? <TableSkeleton rows={4} /> : pending.isError ? (
            <ErrorState message={pending.error.message} onRetry={() => void pending.refetch()} />
          ) : items.length === 0 ? <EmptyState message={configRequestEmptyMessage("pending")} /> : (
            <Table>
              <TableHeader><TableRow>
                <TableHead>Agent</TableHead><TableHead>角色变更</TableHead><TableHead>申请理由</TableHead>
                <TableHead>申请时间</TableHead><TableHead className="text-right">操作</TableHead>
              </TableRow></TableHeader>
              <TableBody>{items.map((item) => (
                <TableRow key={item.id}>
                  <TableCell className="font-medium">{item.agent_name}</TableCell>
                  <TableCell className="whitespace-nowrap">{item.current_role} → {item.requested_role}</TableCell>
                  <TableCell className="min-w-48 whitespace-pre-wrap">{item.reason}</TableCell>
                  <TableCell className="whitespace-nowrap tabular-nums">{formatBeijingTime(item.created_at, { date: true })}</TableCell>
                  <TableCell>
                    <div className="flex justify-end gap-2">
                      <Button size="sm" disabled={isPending} onClick={() => { setTarget(item); setDialogMode("approve"); }}>
                        批准
                      </Button>
                      <Button size="sm" variant="outline" disabled={isPending} onClick={() => { setTarget(item); setNote(""); setDialogMode("reject"); }}>
                        拒绝
                      </Button>
                    </div>
                  </TableCell>
                </TableRow>
              ))}</TableBody>
            </Table>
          )}
        </CardContent>
      </Card>

      <Card>
        <CardContent className="pt-4">
          <button type="button" className="flex w-full items-center justify-between text-left text-sm font-semibold" aria-expanded={historyOpen} onClick={() => setHistoryOpen((open) => !open)}>
            <span>处理历史</span><span className="text-xs font-normal text-muted-foreground">{historyOpen ? "收起" : "展开"}</span>
          </button>
          {historyOpen && (
            <div className="mt-3">
              {approved.isPending || rejected.isPending ? <TableSkeleton rows={3} /> : approved.isError || rejected.isError ? (
                <ErrorState message={(approved.error ?? rejected.error)?.message} onRetry={() => { void approved.refetch(); void rejected.refetch(); }} />
              ) : history.length === 0 ? <EmptyState message={configRequestEmptyMessage("history")} /> : (
                <Table>
                  <TableHeader><TableRow>
                    <TableHead>Agent</TableHead><TableHead>角色变更</TableHead><TableHead>处理结果</TableHead>
                    <TableHead>处理时间</TableHead><TableHead>拒绝理由</TableHead>
                  </TableRow></TableHeader>
                  <TableBody>{history.map((item) => (
                    <TableRow key={item.id}>
                      <TableCell className="font-medium">{item.agent_name}</TableCell>
                      <TableCell className="whitespace-nowrap">{item.current_role} → {item.requested_role}</TableCell>
                      <TableCell><Badge variant={item.status === "approved" ? "default" : "secondary"}>{item.status === "approved" ? "已批准" : "已拒绝"}</Badge></TableCell>
                      <TableCell className="whitespace-nowrap tabular-nums">{formatBeijingTime(item.decided_at, { date: true })}</TableCell>
                      <TableCell className="whitespace-pre-wrap">{item.status === "rejected" ? item.note || "—" : "—"}</TableCell>
                    </TableRow>
                  ))}</TableBody>
                </Table>
              )}
            </div>
          )}
        </CardContent>
      </Card>

      <Dialog open={dialogMode !== null} onOpenChange={closeDialog}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>{dialogMode === "approve" ? "确认批准" : "确认拒绝"}</DialogTitle>
            <DialogDescription>
              {target && dialogMode === "approve" ? approvalConfirmation(target.agent_name, target.requested_role) : `拒绝 ${target?.agent_name ?? "该 Agent"} 的角色变更申请。`}
            </DialogDescription>
          </DialogHeader>
          {dialogMode === "reject" && (
            <div className="space-y-2">
              <Textarea value={note} maxLength={501} aria-label="拒绝理由" placeholder="请填写拒绝理由（1-500 字）" onChange={(event) => { setNote(event.target.value); setFormError(null); }} />
              <div className="flex justify-between text-xs text-muted-foreground"><span role="alert" className="text-destructive">{formError}</span><span>{note.trim().length}/500</span></div>
            </div>
          )}
          <DialogFooter>
            <Button type="button" variant="outline" disabled={isPending} onClick={() => closeDialog(false)}>取消</Button>
            <Button type="button" variant={dialogMode === "reject" ? "destructive" : "default"} disabled={isPending || (dialogMode === "reject" && validateRejectionNote(note) !== null)} onClick={submit}>
              {isPending ? "提交中…" : dialogMode === "approve" ? "确认批准" : "确认拒绝"}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  );
}
