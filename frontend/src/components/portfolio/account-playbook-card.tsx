import { useMemo } from "react";
import { toast } from "sonner";

import { ErrorState, EmptyState, TableSkeleton } from "@/components/market/data-state";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { useUpdateAccountPlaybook } from "@/lib/account-queries";
import type { AccountDetail } from "@/lib/account-types";
import { useStrategyPlaybooks } from "@/lib/strategy-queries";
import { cn } from "@/lib/utils";
import { effectiveAccountPlaybookId, filterAccountPlaybooks } from "@/components/portfolio/account-playbook";

type AgentLike = { playbook_id?: number | null } | null | undefined;

export function AccountPlaybookCard({
  account,
  boundAgent,
}: {
  account: AccountDetail;
  boundAgent: AgentLike;
}) {
  const playbooksQuery = useStrategyPlaybooks();
  const update = useUpdateAccountPlaybook(account.account_id);
  const allPlaybooks = playbooksQuery.data?.fact?.items ?? [];
  const allowed = account.rules.allowed_playbooks;
  const playbooks = useMemo(
    () => filterAccountPlaybooks(allPlaybooks, allowed),
    [allowed, allPlaybooks],
  );
  const effectiveId = effectiveAccountPlaybookId(account.playbook_id, boundAgent?.playbook_id);
  const effective = allPlaybooks.find((item) => item.id === effectiveId);
  const source = account.playbook_id != null ? "account" : "agent_fallback";
  const hasSelection = account.playbook_id != null;

  const save = async (value: string) => {
    if (!value) return;
    try {
      await update.mutateAsync(Number(value));
      toast.success("已更新账户主打法");
    } catch {
      // mutation error is rendered below, keeping the select available for retry
    }
  };

  const clear = async () => {
    try {
      await update.mutateAsync(null);
      toast.success("已恢复跟随 agent 主打法");
    } catch {
      // mutation error is rendered below
    }
  };

  return (
    <Card>
      <CardHeader>
        <CardTitle className="text-sm">主打法</CardTitle>
      </CardHeader>
      <CardContent className="space-y-3">
        <div className="flex flex-wrap items-center gap-2">
          <span className="text-sm font-medium">
            {effective?.name ?? account.playbook_key ?? "未设置打法"}
          </span>
          <Badge variant={source === "account" ? "default" : "outline"} className="text-[10px] font-normal">
            {source === "account" ? "本账户设定" : "跟随 agent 主打法"}
          </Badge>
        </div>
        {playbooksQuery.isLoading ? <TableSkeleton rows={1} /> : null}
        {playbooksQuery.isError ? (
          <ErrorState message={`读取可用打法失败：${(playbooksQuery.error as Error).message}`} onRetry={() => void playbooksQuery.refetch()} />
        ) : null}
        {!playbooksQuery.isLoading && !playbooksQuery.isError ? (
          <>
            {allowed.length > 0 ? (
              <p className="text-xs text-muted-foreground">账户白名单仅允许：{allowed.join("、")}，已过滤其他打法。</p>
            ) : null}
            {playbooks.length === 0 ? (
              <EmptyState
                message={allowed.length > 0 ? "白名单内暂无可用打法，请先调整账户规则。" : "暂无可用打法。"}
              />
            ) : (
              <div className="flex flex-wrap items-center gap-2">
                <label htmlFor="account-playbook" className="sr-only">选择账户主打法</label>
                <select
                  id="account-playbook"
                  className={cn("h-9 min-w-52 rounded-md border bg-background px-3 text-sm", update.isPending && "opacity-70")}
                  value={hasSelection ? String(account.playbook_id) : ""}
                  disabled={update.isPending || account.archived}
                  onChange={(event) => void save(event.target.value)}
                >
                  <option value="">选择账户主打法</option>
                  {playbooks.map((item) => (
                    <option key={item.id ?? item.key} value={item.id ?? ""} disabled={item.id == null}>
                      {item.name}（{item.key}）
                    </option>
                  ))}
                </select>
                {hasSelection ? (
                  <Button type="button" size="sm" variant="outline" disabled={update.isPending || account.archived} onClick={() => void clear()}>
                    恢复跟随 agent
                  </Button>
                ) : null}
              </div>
            )}
          </>
        ) : null}
        {account.archived ? <p className="text-xs text-muted-foreground">归档账户不能修改主打法。</p> : null}
        {update.isError ? <p role="alert" className="text-sm text-destructive">更新主打法失败：{(update.error as Error).message}</p> : null}
      </CardContent>
    </Card>
  );
}
