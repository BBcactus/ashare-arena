import type { AgentId } from "@/lib/identity-ids";
import { PageHeader } from "@/components/layout/page-header";
import { useState } from "react";
import { Bot, ChevronRight, Wallet } from "lucide-react";
import { Link } from "react-router-dom";
import { useSearchParams } from "react-router-dom";

import { EmptyState, ErrorState, TableSkeleton } from "@/components/market/data-state";
import { AccountAgentBindingDialog } from "@/components/agents/account-agent-binding-dialog";
import { AccountLifecycleActions } from "@/components/portfolio/account-lifecycle-actions";
import { AccountBreakerBanner } from "@/components/portfolio/account-breaker-banner";
import { CrossAgentAccounts } from "@/components/portfolio/cross-agent-accounts";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
} from "@/components/ui/card";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { useMyAccounts } from "@/lib/account-queries";
import { useCapitalPool } from "@/lib/capital-queries";
import { formatAmount } from "@/lib/format";
import { cn } from "@/lib/utils";
import { useMyAgents } from "@/lib/user-queries";
import { useStrategyPlaybooks } from "@/lib/strategy-queries";
import { parseAccountsView, nextViewParams } from "@/lib/view-params";
import type { AccountPlaybookPresentation } from "@/components/portfolio/account-playbook";
import { formatAccountPlaybook } from "@/components/portfolio/account-playbook";
import { getAccountStatus } from "@/lib/account-status";

function AccountRow({
  account,
  agentName,
  playbook,
}: {
  account: NonNullable<ReturnType<typeof useMyAccounts>["data"]>["items"][number];
  agentName: string;
  playbook: AccountPlaybookPresentation;
}) {
  const [bindingOpen, setBindingOpen] = useState(false);
  const status = getAccountStatus(account);
  const playbookName = `${playbook.name}${playbook.sourceLabel ? `（${playbook.sourceLabel}）` : ""}${playbook.hint ? `：${playbook.hint}` : ""}`;
  return (
    <div className="space-y-2">
      <AccountBreakerBanner
        accountId={account.account_id}
        accountName={account.name}
        breaker={account.breaker}
      />
      <Card className={cn("transition-colors hover:bg-accent/40", account.archived && "opacity-70")}>
      <CardContent className="flex items-center gap-3">
        <span className="rounded-md bg-muted p-2 text-muted-foreground"><Wallet className="size-4" /></span>
        <Link to={`/me/accounts/${account.account_id}`} className="min-w-0 flex-1">
          <div className="flex flex-wrap items-center gap-1.5">
            <span className="truncate text-sm font-medium">{account.name}</span>
            <Badge variant={status.kind === "contest" ? "secondary" : "outline"} className="text-[10px] font-normal">{status.label}</Badge>
            {account.bound_agent_id != null ? (
              <Badge variant="secondary" className="text-[10px] font-normal"><Bot className="mr-1 size-3" />{agentName}</Badge>
            ) : <Badge variant="outline" className="text-[10px] font-normal">未绑定</Badge>}
          </div>
          <div className="mt-1 flex flex-wrap gap-x-3 text-[11px] text-muted-foreground">
            <span className="tabular-nums">可用 ¥{formatAmount(account.cash)}</span>
            {account.equity != null ? <span className="tabular-nums">权益 ¥{formatAmount(account.equity)}</span> : null}
            <span className="max-w-40 truncate" title={playbookName}>主打法：{playbookName}</span>
          </div>
        </Link>
        <AccountLifecycleActions account={account} compact />
        <Button
          type="button"
          size="sm"
          variant="outline"
          aria-label={`${account.bound_agent_id == null ? "绑定" : "改绑"} ${account.name} 的 agent`}
          disabled={account.archived || account.binding_locked}
          title={account.binding_lock_reason ?? undefined}
          onClick={() => setBindingOpen(true)}
        >
          {account.bound_agent_id == null ? "绑定 agent" : "改绑 agent"}
        </Button>
        <ChevronRight className="size-4 shrink-0 text-muted-foreground" />
      </CardContent>
      <AccountAgentBindingDialog account={account} open={bindingOpen} onOpenChange={setBindingOpen} />
      </Card>
    </div>
  );
}

export function AccountsPage() {
  const [searchParams, setSearchParams] = useSearchParams();
  const view = parseAccountsView(searchParams);
  const includeArchived = view.includeArchived;

  function patch(next: Record<string, string | null>, replace = false) {
    const target = nextViewParams(next);
    if (!target) return;
    setSearchParams(target, { replace });
  }

  const accountsQuery = useMyAccounts(includeArchived);
  const agentsQuery = useMyAgents(1, 200);
  const playbooksQuery = useStrategyPlaybooks();
  const poolQuery = useCapitalPool();
  const items = accountsQuery.data?.items ?? [];
  const agentName = (agentId: AgentId | null) =>
    (agentsQuery.data?.items ?? []).find((a) => a.agent_id === agentId)?.name ??
    `agent #${agentId}`;
  const playbookOptions = playbooksQuery.data?.fact?.items ?? [];
  // 池子读不到时显示「—」而不是 ¥0.00：缺数据不是零余额。
  const poolText = (value?: number) =>
    poolQuery.isError || value == null ? "—" : `¥${formatAmount(value)}`;

  return (
    <div className="space-y-4">
      <PageHeader
        title={<>股票账户</>}
        back={{ to: "/me", label: "返回我的" }}
        actions={
          <>
            <div className="flex items-center gap-3">
              <div className="text-right text-[11px] tabular-nums text-muted-foreground">
                <div>池中可用 {poolText(poolQuery.data?.available_capital)}</div>
                <div>已分配 {poolText(poolQuery.data?.allocated_capital)}</div>
              </div>
              <Button asChild size="sm" variant="outline">
                <Link to="/capital">我的本金</Link>
              </Button>
            </div>
          </>
        }
      />

      <Tabs
        value={view.tab}
        onValueChange={(next) => patch({ tab: next === "mine" ? null : next })}
        className="space-y-4"
      >
        <div className="flex flex-wrap items-center justify-between gap-2">
          <TabsList>
            <TabsTrigger value="mine">我的账户</TabsTrigger>
            <TabsTrigger value="cross">跨 agent 总览</TabsTrigger>
          </TabsList>
          <div className="flex items-center gap-2">
            <Button
              type="button"
              size="sm"
              variant={includeArchived ? "secondary" : "outline"}
              className="h-7 px-2.5 text-xs"
              onClick={() => patch({ archived: includeArchived ? null : "1" })}
            >
              {includeArchived ? "含已归档" : "只看可用"}
            </Button>
            {view.tab === "mine" ? (
              <span className="text-[11px] text-muted-foreground">
                共 {accountsQuery.isError ? "—" : (accountsQuery.data?.count ?? 0)} 个
              </span>
            ) : null}
          </div>
        </div>

        <TabsContent value="mine" className="mt-0">
          {accountsQuery.isLoading ? (
            <TableSkeleton rows={2} />
          ) : accountsQuery.isError ? (
            <Card>
              <CardContent>
                <ErrorState
                  message={`读不到账户列表：${(accountsQuery.error as Error).message}`}
                  onRetry={() => void accountsQuery.refetch()}
                />
              </CardContent>
            </Card>
          ) : items.length === 0 ? (
            <Card>
              <CardContent className="flex flex-col items-center gap-3 text-center">
                <Wallet className="size-6 text-muted-foreground" />
                <EmptyState
                  message="还没有账户"
                  action={<Button asChild size="sm" variant="outline"><Link to="/capital">前往资金池创建账户</Link></Button>}
                />
              </CardContent>
            </Card>
          ) : (
            <div className="space-y-2">
              {items.map((account) => (
                <AccountRow
                  key={account.account_id}
                  account={account}
                  agentName={agentName(account.bound_agent_id)}
                  playbook={formatAccountPlaybook(account.playbook_key, account.playbook_source, playbookOptions)}
                />
              ))}
            </div>
          )}
        </TabsContent>

        <TabsContent value="cross" className="mt-0">
          <CrossAgentAccounts includeArchived={includeArchived} />
        </TabsContent>
      </Tabs>
    </div>
  );
}
