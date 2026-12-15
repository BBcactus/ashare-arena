import { useMemo } from "react";
import { toast } from "sonner";

import {
  ErrorState,
  EmptyState,
  TableSkeleton,
} from "@/components/market/data-state";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Select } from "@/components/ui/select";
import { useUpdateAccountPlaybook } from "@/lib/account-queries";
import type { AccountDetail } from "@/lib/account-types";
import { useStrategyPlaybooks } from "@/lib/strategy-queries";
import { cn } from "@/lib/utils";
import {
  filterAccountPlaybooks,
  formatAccountPlaybook,
} from "@/components/portfolio/account-playbook";

export function AccountPlaybookCard({ account }: { account: AccountDetail }) {
  const playbooksQuery = useStrategyPlaybooks();
  const update = useUpdateAccountPlaybook(account.account_id);
  const allPlaybooks = playbooksQuery.data?.fact?.items ?? [];
  const allowed = account.rules.allowed_playbooks;
  const playbooks = useMemo(
    () => filterAccountPlaybooks(allPlaybooks, allowed),
    [allowed, allPlaybooks],
  );
  const playbook = formatAccountPlaybook(
    account.playbook_key,
    account.playbook_source,
    allPlaybooks,
  );
  const hasSelection = account.playbook_source === "account";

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
      <CardContent className="grid grid-cols-1 items-center gap-3 sm:grid-cols-[1fr_auto]">
        <div className="flex flex-wrap items-center gap-2">
          <span className="text-sm font-medium">{playbook.name}</span>
          {playbook.sourceLabel ? (
            <Badge
              variant={
                account.playbook_source === "account" ? "default" : "outline"
              }
              className="text-[10px] font-normal"
            >
              {playbook.sourceLabel}
            </Badge>
          ) : null}
        </div>
        {playbook.hint ? (
          <p className="text-xs text-muted-foreground">{playbook.hint}</p>
        ) : null}
        {playbooksQuery.isLoading ? <TableSkeleton rows={1} /> : null}
        {playbooksQuery.isError ? (
          <ErrorState
            message={`读取可用打法失败：${(playbooksQuery.error as Error).message}`}
            onRetry={() => void playbooksQuery.refetch()}
          />
        ) : null}
        {!playbooksQuery.isLoading && !playbooksQuery.isError ? (
          <>
            {allowed.length > 0 ? (
              <p className="text-xs text-muted-foreground">
                账户白名单仅允许：{allowed.join("、")}，已过滤其他打法。
              </p>
            ) : null}
            {playbooks.length === 0 ? (
              <EmptyState
                message={
                  allowed.length > 0
                    ? "白名单内暂无可用打法，请先调整账户规则。"
                    : "暂无可用打法。"
                }
              />
            ) : (
              <div className="flex flex-wrap items-center justify-end gap-2 sm:col-start-2 sm:row-start-1">
                <label htmlFor="account-playbook" className="sr-only">
                  选择账户主打法
                </label>
                <Select
                  id="account-playbook"
                  className={cn(
                    "w-full max-w-full min-w-0 px-3",
                    update.isPending && "opacity-70",
                  )}
                  value={hasSelection ? String(account.playbook_id) : ""}
                  disabled={update.isPending || account.archived}
                  onChange={(event) => void save(event.target.value)}
                >
                  <option value="">选择账户主打法</option>
                  {hasSelection &&
                  account.playbook_key == null &&
                  account.playbook_id != null ? (
                    <option value={String(account.playbook_id)} disabled>
                      原打法已不可用
                    </option>
                  ) : null}
                  {playbooks.map((item) => (
                    <option
                      key={item.id ?? item.key}
                      value={item.id ?? ""}
                      disabled={item.id == null}
                    >
                      {item.name}（{item.key}）
                    </option>
                  ))}
                </Select>
                {hasSelection ? (
                  <Button
                    type="button"
                    size="sm"
                    variant="outline"
                    disabled={update.isPending || account.archived}
                    onClick={() => void clear()}
                  >
                    恢复跟随 agent
                  </Button>
                ) : null}
              </div>
            )}
          </>
        ) : null}
        {account.archived ? (
          <p className="text-xs text-muted-foreground">
            归档账户不能修改主打法。
          </p>
        ) : null}
        {update.isError ? (
          <p role="alert" className="text-sm text-destructive">
            更新主打法失败：{(update.error as Error).message}
          </p>
        ) : null}
      </CardContent>
    </Card>
  );
}
