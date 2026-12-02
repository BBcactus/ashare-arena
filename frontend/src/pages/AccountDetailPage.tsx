import { isIdentityId } from "@/lib/identity-ids";
import { PageHeader } from "@/components/layout/page-header";
import { useState, type ReactNode } from "react";
import { Bot } from "lucide-react";
import { Link, useNavigate, useParams } from "react-router-dom";

import { OrderPanel } from "@/components/portfolio/order-panel";
import { AccountAgentBindingDialog } from "@/components/agents/account-agent-binding-dialog";
import { AccountRulesCard } from "@/components/portfolio/account-rules-card";
import { AccountPlaybookCard } from "@/components/portfolio/account-playbook-card";
import { AccountLifecycleActions } from "@/components/portfolio/account-lifecycle-actions";
import { AccountBreakerBanner } from "@/components/portfolio/account-breaker-banner";
import { OrdersTable } from "@/components/portfolio/orders-table";
import { PositionsTable } from "@/components/portfolio/positions-table";
import { TradesTable } from "@/components/portfolio/trades-table";
import { ErrorState, TableSkeleton, EmptyState } from "@/components/market/data-state";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import {
  TooltipProvider,
} from "@/components/ui/tooltip";
import { useAccountDetail } from "@/lib/account-queries";
import { accountTradeScope } from "@/lib/account-scope";
import { changeClass, formatAmount, formatSignedAmount } from "@/lib/format";
import { AGENT_STATUS_LABEL, labelOf } from "@/lib/labels";
import {
  useOrders,
  usePositions,
  useTrades,
} from "@/lib/trading-queries";
import type { PositionItem } from "@/lib/types";
import { cn } from "@/lib/utils";
import { useMyAgents } from "@/lib/user-queries";
import { getAccountStatus } from "@/lib/account-status";

/**
 * 三个交易列表的加载/错误分支。
 *
 * 持仓/委托/成交是 agent 通道，按账户绑定的 agent 查（`accountTradeScope`）；
 * 查不到要如实显示错误，不能用 `?? []` 吞成空表——「读不到」显示成「没有」，
 * 用户会以为账户是空的。
 */
function DataBranch({
  loading,
  error,
  label,
  onRetry,
  children,
}: {
  loading: boolean;
  error: string | null;
  label: string;
  onRetry: () => void;
  children: ReactNode;
}) {
  if (loading) return <TableSkeleton rows={5} />;
  if (error) {
    return <ErrorState message={`读不到这个账户的${label}：${error}`} onRetry={onRetry} />;
  }
  return <>{children}</>;
}

export function AccountDetailPage() {
  const { accountId } = useParams();
  const navigate = useNavigate();
  const id = accountId;
  const validId = isIdentityId(id) ? id : null;
  const detail = useAccountDetail(validId);
  const agentsQuery = useMyAgents();
  // 交易列表/下单都要按这个账户**绑定的 agent** 查，不能用全局选中的 agent（item 154）。
  const scope = accountTradeScope(detail.data);
  const positions = usePositions(scope);
  const orders = useOrders(50, scope);
  const trades = useTrades(50, scope);
  const [preset, setPreset] = useState<{
    code: string;
    price: string;
    qty: number;
  } | null>(null);
  const [bindingOpen, setBindingOpen] = useState(false);

  const account = detail.data;
  const agents = agentsQuery.data?.items ?? [];
  const boundAgent = agents.find((a) => a.agent_id === account?.bound_agent_id);
  const status = account ? getAccountStatus(account) : null;

  const handleSell = (position: PositionItem) => {
    setPreset({
      code: position.code,
      price: String(position.last_price ?? ""),
      qty: position.sellable_qty,
    });
  };

  if (detail.isLoading) {
    return (
      <div className="space-y-4">
        <PageHeader title="账户详情" back={{ to: "/me/accounts" }} />
        <Skeleton className="h-64 w-full" />
      </div>
    );
  }

  if (detail.isError) {
    return (
      <div className="space-y-4">
        <PageHeader title="账户详情" back={{ to: "/me/accounts" }} />
        <ErrorState
          message={`读不到这个账户：${(detail.error as Error).message}`}
          onRetry={() => void detail.refetch()}
        />
      </div>
    );
  }

  if (!account) {
    return (
      <div className="space-y-4">
        <PageHeader title="账户详情" back={{ to: "/me/accounts" }} />
        <Card>
          <CardContent className="text-sm text-muted-foreground">
            找不到这个账户。
            <Link to="/me/accounts" className="ml-1 underline">
              回列表
            </Link>
          </CardContent>
        </Card>
      </div>
    );
  }

  return (
    <TooltipProvider delayDuration={200}>
      <div className="space-y-4">
      <PageHeader
        title={<>{account.name}</>}
        back={{ to: "/me/accounts", label: "返回账户列表" }}
        badges={
          <Badge variant={status?.kind === "contest" ? "secondary" : "outline"} className="text-[10px] font-normal">
            {status?.label}
          </Badge>
        }
        actions={<AccountLifecycleActions account={account} onDeleted={() => navigate("/me/accounts")} />}
        description={
          <>
            <p className="text-xs text-muted-foreground">#{account.account_id}</p>
          </>
        }
      />
      <AccountBreakerBanner
        accountId={account.account_id}
        accountName={account.name}
        breaker={account.breaker}
      />
      <Card>
        <CardHeader>
          <CardTitle className="text-sm">账户概览</CardTitle>
        </CardHeader>
        <CardContent className="grid grid-cols-2 gap-4 sm:grid-cols-4">
          <div>
            <div className="text-[11px] text-muted-foreground">总权益</div>
            <div className="text-lg font-semibold tabular-nums">
              ¥{formatAmount(account.equity ?? 0)}
            </div>
            <div className="text-[11px] text-muted-foreground">
              本金 ¥{formatAmount(account.initial_capital)}
            </div>
          </div>
          <div>
            <div className="text-[11px] text-muted-foreground">累计盈亏</div>
            <div
              className={cn(
                "text-lg font-semibold tabular-nums",
                changeClass(account.total_pnl),
              )}
            >
              {formatSignedAmount(account.total_pnl ?? 0)}
            </div>
          </div>
          <div>
            <div className="text-[11px] text-muted-foreground">现金</div>
            <div className="text-sm font-medium tabular-nums">
              ¥{formatAmount(account.cash)}
            </div>
            <div className="text-[11px] text-muted-foreground tabular-nums">
              可用 ¥{formatAmount(account.available_cash)}
            </div>
          </div>
          <div>
            <div className="text-[11px] text-muted-foreground">持仓市值</div>
            <div className="text-sm font-medium tabular-nums">
              ¥{formatAmount(account.market_value ?? 0)}
            </div>
            <div className="text-[11px] text-muted-foreground">
              {account.position_count} 只
            </div>
          </div>
        </CardContent>
      </Card>

      <Card>
        <CardHeader>
          <CardTitle className="text-sm">绑定的 agent</CardTitle>
        </CardHeader>
        <CardContent>
          {boundAgent ? (
            <div className="flex flex-wrap items-center gap-2">
              <Link
                to={`/me/agents/${boundAgent.agent_id}`}
                className="flex items-center gap-2 text-sm hover:underline"
              >
                <Bot className="size-4 text-muted-foreground" />
                {boundAgent.name}
              </Link>
              <Badge variant="outline" className="text-[10px] font-normal">
                {labelOf(AGENT_STATUS_LABEL, boundAgent.status)}
              </Badge>
            </div>
          ) : account.bound_agent_id != null ? (
            <div className="flex flex-wrap items-center gap-2">
              <Link
                to={`/me/agents/${account.bound_agent_id}`}
                className="flex items-center gap-2 text-sm hover:underline"
              >
                <Bot className="size-4 text-muted-foreground" />
                agent #{account.bound_agent_id}
              </Link>
              {agentsQuery.isError ? (
                <Button
                  size="sm"
                  variant="ghost"
                  onClick={() => void agentsQuery.refetch()}
                >
                  重试
                </Button>
              ) : null}
            </div>
          ) : (
            <span className="text-sm text-muted-foreground">未绑定</span>
          )}
      <Button type="button" size="sm" variant="outline" disabled={account.archived || account.binding_locked} title={account.binding_lock_reason ?? undefined} onClick={() => setBindingOpen(true)}>
            {account.bound_agent_id == null ? "绑定 agent" : "改绑 agent"}
          </Button>
        </CardContent>
      </Card>
      <AccountAgentBindingDialog account={account} open={bindingOpen} onOpenChange={setBindingOpen} />

      <AccountPlaybookCard account={account} />

      <AccountRulesCard account={account} />

      {account.archived ? null : <OrderPanel preset={preset} scope={scope} />}

      <Card>
        <CardContent>
          {scope === null ? (
            <EmptyState message="账户还没绑定 agent" action={<Button variant="outline" size="sm" asChild><Link to="/me/agents">绑定 agent</Link></Button>} />
          ) : (
            <Tabs defaultValue="positions">
              <TabsList className="grid w-full grid-cols-3">
                <TabsTrigger value="positions">持仓</TabsTrigger>
                <TabsTrigger value="orders">委托</TabsTrigger>
                <TabsTrigger value="trades">成交</TabsTrigger>
              </TabsList>
              <TabsContent value="positions" className="mt-4">
                <DataBranch
                  loading={positions.isLoading}
                  error={positions.isError ? (positions.error as Error).message : null}
                  label="持仓"
                  onRetry={() => void positions.refetch()}
                >
                  <PositionsTable
                    positions={positions.data?.fact ?? []}
                    onSell={handleSell}
                  />
                </DataBranch>
              </TabsContent>
              <TabsContent value="orders" className="mt-4">
                <DataBranch
                  loading={orders.isLoading}
                  error={orders.isError ? (orders.error as Error).message : null}
                  label="委托"
                  onRetry={() => void orders.refetch()}
                >
                  <OrdersTable orders={orders.data?.fact ?? []} scope={scope} />
                </DataBranch>
              </TabsContent>
              <TabsContent value="trades" className="mt-4">
                <DataBranch
                  loading={trades.isLoading}
                  error={trades.isError ? (trades.error as Error).message : null}
                  label="成交"
                  onRetry={() => void trades.refetch()}
                >
                  <TradesTable trades={trades.data?.fact ?? []} />
                </DataBranch>
              </TabsContent>
            </Tabs>
          )}
        </CardContent>
      </Card>
      </div>
    </TooltipProvider>
  );
}
