import { useState } from "react";
import { Bot, ChevronLeft, ChevronRight, Wallet } from "lucide-react";
import { Link } from "react-router-dom";

import { ErrorState } from "@/components/market/data-state";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
} from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";
import { useMyAccounts } from "@/lib/account-queries";
import { useCapitalPool } from "@/lib/capital-queries";
import { formatAmount } from "@/lib/format";
import { cn } from "@/lib/utils";
import { useMyAgents } from "@/lib/user-queries";

export function AccountsPage() {
  const [includeArchived, setIncludeArchived] = useState(false);
  const accountsQuery = useMyAccounts(includeArchived);
  const agentsQuery = useMyAgents();
  const poolQuery = useCapitalPool();
  const items = accountsQuery.data?.items ?? [];
  const agentName = (agentId: number | null) =>
    (agentsQuery.data?.items ?? []).find((a) => a.agent_id === agentId)?.name ??
    `agent #${agentId}`;
  // 池子读不到时显示「—」而不是 ¥0.00：缺数据不是零余额。
  const poolText = (value?: number) =>
    poolQuery.isError || value == null ? "—" : `¥${formatAmount(value)}`;

  return (
    <div className="space-y-4">
      <div className="flex items-center justify-between gap-2">
        <div className="flex items-center gap-2">
          <Button
            asChild
            variant="ghost"
            size="icon"
            className="size-8"
            aria-label="返回我的"
          >
            <Link to="/me">
              <ChevronLeft className="size-4" />
            </Link>
          </Button>
          <h1 className="text-base font-semibold">股票账户</h1>
        </div>
        <div className="flex items-center gap-3">
          <div className="text-right text-[11px] tabular-nums text-muted-foreground">
            <div>池中可用 {poolText(poolQuery.data?.available_capital)}</div>
            <div>已分配 {poolText(poolQuery.data?.allocated_capital)}</div>
          </div>
          <Button asChild size="sm" variant="outline">
            <Link to="/capital">我的本金</Link>
          </Button>
        </div>
      </div>

      <div className="flex items-center gap-2">
        <Button
          type="button"
          size="sm"
          variant={includeArchived ? "secondary" : "outline"}
          className="h-7 px-2.5 text-xs"
          onClick={() => setIncludeArchived((v) => !v)}
        >
          {includeArchived ? "含已归档" : "只看可用"}
        </Button>
        <span className="text-[11px] text-muted-foreground">
          共 {accountsQuery.isError ? "—" : (accountsQuery.data?.count ?? 0)} 个
        </span>
      </div>

      {accountsQuery.isLoading ? (
        <div className="space-y-2">
          <Skeleton className="h-16 w-full" />
          <Skeleton className="h-16 w-full" />
        </div>
      ) : accountsQuery.isError ? (
        <Card>
          <CardContent className="p-4">
            <ErrorState
              message={`读不到账户列表：${(accountsQuery.error as Error).message}`}
              onRetry={() => void accountsQuery.refetch()}
            />
          </CardContent>
        </Card>
      ) : items.length === 0 ? (
        <Card>
          <CardContent className="flex flex-col items-center gap-3 p-8 text-center">
            <Wallet className="size-6 text-muted-foreground" />
            <p className="text-sm text-muted-foreground">账户由管理员开通</p>
          </CardContent>
        </Card>
      ) : (
        <div className="space-y-2">
          {items.map((account) => (
            <Link
              key={account.account_id}
              to={`/me/accounts/${account.account_id}`}
              className="group block"
            >
              <Card
                className={cn(
                  "transition-colors hover:bg-accent/40",
                  account.archived && "opacity-70",
                )}
              >
                <CardContent className="flex items-center gap-3 p-3 sm:p-4">
                  <span className="rounded-md bg-muted p-2 text-muted-foreground">
                    <Wallet className="size-4" />
                  </span>
                  <div className="min-w-0 flex-1">
                    <div className="flex flex-wrap items-center gap-1.5">
                      <span className="truncate text-sm font-medium">
                        {account.name}
                      </span>
                      {account.archived ? (
                        <Badge variant="outline" className="text-[10px] font-normal">
                          已归档
                        </Badge>
                      ) : null}
                      {account.bound_agent_id != null ? (
                        <Badge
                          variant="secondary"
                          className="text-[10px] font-normal"
                        >
                          <Bot className="mr-1 size-3" />
                          {agentName(account.bound_agent_id)}
                        </Badge>
                      ) : (
                        <Badge variant="outline" className="text-[10px] font-normal">
                          未绑定
                        </Badge>
                      )}
                    </div>
                    <div className="mt-1 flex flex-wrap gap-x-3 text-[11px] text-muted-foreground">
                      <span className="tabular-nums">
                        可用 ¥{formatAmount(account.cash)}
                      </span>
                      {account.equity != null ? (
                        <span className="tabular-nums">
                          权益 ¥{formatAmount(account.equity)}
                        </span>
                      ) : null}
                    </div>
                  </div>
                  <ChevronRight className="size-4 shrink-0 text-muted-foreground transition-transform group-hover:translate-x-0.5" />
                </CardContent>
              </Card>
            </Link>
          ))}
        </div>
      )}
    </div>
  );
}
