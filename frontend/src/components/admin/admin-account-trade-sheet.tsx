import { useState, type ReactNode } from "react";
import { useQuery } from "@tanstack/react-query";

import { EmptyState, ErrorState, TableSkeleton } from "@/components/market/data-state";
import { Badge } from "@/components/ui/badge";
import { ScrollArea } from "@/components/ui/scroll-area";
import {
  Sheet,
  SheetContent,
  SheetDescription,
  SheetHeader,
  SheetTitle,
} from "@/components/ui/sheet";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import {
  listAdminAccountLedger,
  listAdminAccountOrders,
  listAdminAccountPositions,
  listAdminAccountTrades,
  listAdminAccountTriggers,
  listAdminAgents,
  listPlatformUsers,
  type AdminAccount,
  type AdminAgentOption,
  type AdminLedgerEntry,
} from "@/lib/admin-api";
import { triggerConditionText } from "@/components/portfolio/triggers-table";
import { changeClass, formatAmount, formatTime, formatTradeTime, sideClass } from "@/lib/format";
import {
  AGENT_STATUS_LABEL,
  LEDGER_TYPE_LABEL,
  ORDER_SIDE_LABEL,
  ORDER_STATUS_LABEL,
  TRIGGER_KIND_LABEL,
  TRIGGER_STATUS_LABEL,
  labelOf,
  type LedgerType,
} from "@/lib/labels";
import type { AgentId } from "@/lib/identity-ids";
import type { OrderItem, PositionItem, TradeItem, TriggerItem } from "@/lib/types";

type TradeTab = "positions" | "orders" | "triggers" | "trades" | "ledger" | "bindings";

/**
 * 后台账户交易明细：任一账户的持仓 / 委托 / 条件单 / 成交 / 资金流水，只读。
 *
 * 不复用用户侧那几张表——那边的表带买卖/撤单按钮并依赖 agent 通道；这里只做
 * 后台核对，字段更全、没有操作入口。
 */
export function AdminAccountTradeSheet({
  account,
  onClose,
}: {
  account: AdminAccount | null;
  onClose: () => void;
}) {
  const [tab, setTab] = useState<TradeTab>("positions");
  const accountId = account?.account_id ?? null;

  const positions = useQuery({
    queryKey: ["admin", "accounts", accountId, "positions"],
    queryFn: () => listAdminAccountPositions(accountId as AdminAccount["account_id"]),
    enabled: accountId !== null && tab === "positions",
  });
  const orders = useQuery({
    queryKey: ["admin", "accounts", accountId, "orders"],
    queryFn: () => listAdminAccountOrders(accountId as AdminAccount["account_id"]),
    enabled: accountId !== null && tab === "orders",
  });
  const trades = useQuery({
    queryKey: ["admin", "accounts", accountId, "trades"],
    queryFn: () => listAdminAccountTrades(accountId as AdminAccount["account_id"]),
    enabled: accountId !== null && tab === "trades",
  });
  const triggers = useQuery({
    queryKey: ["admin", "accounts", accountId, "triggers"],
    queryFn: () => listAdminAccountTriggers(accountId as AdminAccount["account_id"]),
    enabled: accountId !== null && tab === "triggers",
  });
  const ledger = useQuery({
    queryKey: ["admin", "accounts", accountId, "ledger"],
    queryFn: () => listAdminAccountLedger(accountId as AdminAccount["account_id"]),
    enabled: accountId !== null && tab === "ledger",
  });
  // 反向清单：账户只回 bound_agent_ids，agent 的名字/状态/主体用已在缓存里的
  // 管理端 agent 与平台用户列表做客户端 join，不新增后端接口。
  const agents = useQuery({
    queryKey: ["admin", "agents"],
    queryFn: () => listAdminAgents(),
    enabled: accountId !== null && tab === "bindings",
  });
  const users = useQuery({
    queryKey: ["admin", "users"],
    queryFn: listPlatformUsers,
    enabled: accountId !== null && tab === "bindings",
  });
  const boundAgentIds = account?.bound_agent_ids ?? [];
  const agentList = agents.data?.items ?? [];
  const userNames = new Map(
    (users.data?.items ?? []).map((user) => [user.principal_id, user.username]),
  );
  const boundAgents = boundAgentIds.map(
    (agentId) => agentList.find((agent) => agent.agent_id === agentId) ?? null,
  );

  return (
    <Sheet
      open={account !== null}
      onOpenChange={(open) => {
        if (!open) onClose();
      }}
    >
      <SheetContent side="right" className="flex w-full flex-col gap-0 p-0 sm:max-w-4xl">
        <SheetHeader className="border-b px-5 py-4 text-left">
          <SheetTitle className="flex flex-wrap items-baseline gap-2 text-sm font-normal">
            <span>{account?.name ?? ""}</span>
            <span className="font-mono text-[11px] text-muted-foreground">
              #{account?.account_id ?? ""}
            </span>
            {account?.contest_id !== null && account?.contest_id !== undefined ? (
              <Badge variant="secondary" className="text-[10px] font-normal">
                比赛 #{account.contest_id}
              </Badge>
            ) : null}
            {account?.archived ? (
              <Badge variant="outline" className="text-[10px] font-normal">
                已归档
              </Badge>
            ) : null}
          </SheetTitle>
          <SheetDescription asChild>
            <div className="flex flex-wrap gap-x-4 gap-y-1 text-xs">
              <span>
                现金 <span className="tabular-nums">¥{formatAmount(account?.cash)}</span>
              </span>
              <span>
                可用 <span className="tabular-nums">¥{formatAmount(account?.available_cash)}</span>
              </span>
              <span>
                初始本金{" "}
                <span className="tabular-nums">¥{formatAmount(account?.initial_capital)}</span>
              </span>
            </div>
          </SheetDescription>
        </SheetHeader>

        <Tabs
          value={tab}
          onValueChange={(value) => setTab(value as TradeTab)}
          className="flex min-h-0 flex-1 flex-col"
        >
          <div className="px-5 pt-3">
            <TabsList>
              <TabsTrigger value="positions">持仓</TabsTrigger>
              <TabsTrigger value="orders">委托</TabsTrigger>
              <TabsTrigger value="triggers">条件单</TabsTrigger>
              <TabsTrigger value="trades">成交</TabsTrigger>
              <TabsTrigger value="ledger">资金流水</TabsTrigger>
              <TabsTrigger value="bindings">绑定 agent</TabsTrigger>
            </TabsList>
          </div>

          <ScrollArea className="min-h-0 flex-1">
            <TabsContent value="positions" className="px-5 py-4">
              <Branch
                loading={positions.isLoading}
                error={positions.error}
                label="持仓"
                onRetry={() => void positions.refetch()}
                empty={positions.data?.fact.items.length === 0}
              >
                <PositionsTable rows={positions.data?.fact.items ?? []} />
              </Branch>
            </TabsContent>
            <TabsContent value="orders" className="px-5 py-4">
              <Branch
                loading={orders.isLoading}
                error={orders.error}
                label="委托"
                onRetry={() => void orders.refetch()}
                empty={orders.data?.fact.items.length === 0}
              >
                <OrdersTable rows={orders.data?.fact.items ?? []} />
              </Branch>
            </TabsContent>
            <TabsContent value="triggers" className="px-5 py-4">
              <Branch
                loading={triggers.isLoading}
                error={triggers.error}
                label="条件单"
                onRetry={() => void triggers.refetch()}
                empty={triggers.data?.fact.items.length === 0}
              >
                <TriggersTable rows={triggers.data?.fact.items ?? []} />
              </Branch>
            </TabsContent>
            <TabsContent value="trades" className="px-5 py-4">
              <Branch
                loading={trades.isLoading}
                error={trades.error}
                label="成交"
                onRetry={() => void trades.refetch()}
                empty={trades.data?.fact.items.length === 0}
              >
                <TradesTable rows={trades.data?.fact.items ?? []} />
              </Branch>
            </TabsContent>
            <TabsContent value="ledger" className="px-5 py-4">
              <Branch
                loading={ledger.isLoading}
                error={ledger.error}
                label="资金流水"
                onRetry={() => void ledger.refetch()}
                empty={ledger.data?.entries.length === 0}
              >
                <LedgerTable rows={ledger.data?.entries ?? []} />
              </Branch>
            </TabsContent>
            <TabsContent value="bindings" className="px-5 py-4">
              <Branch
                loading={agents.isLoading || users.isLoading}
                error={agents.error ?? users.error}
                label="绑定 agent"
                onRetry={() => {
                  void agents.refetch();
                  void users.refetch();
                }}
                empty={boundAgentIds.length === 0}
              >
                <BoundAgentsTable
                  rows={boundAgents}
                  agentIds={boundAgentIds}
                  userNames={userNames}
                />
              </Branch>
            </TabsContent>
          </ScrollArea>
        </Tabs>
      </SheetContent>
    </Sheet>
  );
}

function Branch({
  loading,
  error,
  label,
  onRetry,
  empty,
  children,
}: {
  loading: boolean;
  error: unknown;
  label: string;
  onRetry: () => void;
  empty: boolean | undefined;
  children: ReactNode;
}) {
  if (loading) return <TableSkeleton rows={5} />;
  if (error) {
    return (
      <ErrorState
        message={`读不到这个账户的${label}：${(error as Error).message}`}
        onRetry={onRetry}
      />
    );
  }
  if (empty) return <EmptyState message={`这个账户没有${label}`} />;
  return <>{children}</>;
}

function PositionsTable({ rows }: { rows: PositionItem[] }) {
  return (
    <Table mobileLayout="cards">
      <TableHeader>
        <TableRow>
          <TableHead>证券</TableHead>
          <TableHead className="text-right">持仓</TableHead>
          <TableHead className="text-right">可卖</TableHead>
          <TableHead className="text-right">成本</TableHead>
          <TableHead className="text-right">现价</TableHead>
          <TableHead className="text-right">市值</TableHead>
          <TableHead className="text-right">浮动盈亏</TableHead>
        </TableRow>
      </TableHeader>
      <TableBody>
        {rows.map((row) => (
          <TableRow key={row.code}>
            <TableCell label="证券">
              <span className="font-mono">{row.code}</span>
              {row.name ? <span className="ml-2">{row.name}</span> : null}
            </TableCell>
            <TableCell label="持仓" className="text-right tabular-nums">
              {row.qty_total}
            </TableCell>
            <TableCell label="可卖" className="text-right tabular-nums">
              {row.sellable_qty}
            </TableCell>
            <TableCell label="成本" className="text-right tabular-nums">
              {formatAmount(row.cost_price)}
            </TableCell>
            <TableCell label="现价" className="text-right tabular-nums">
              {formatAmount(row.last_price)}
            </TableCell>
            <TableCell label="市值" className="text-right tabular-nums">
              ¥{formatAmount(row.market_value)}
            </TableCell>
            <TableCell
              label="浮动盈亏"
              className={`text-right tabular-nums ${changeClass(row.pnl)}`}
            >
              {formatAmount(row.pnl)}
              {row.pnl_pct ? <span className="ml-1 text-xs">{row.pnl_pct}%</span> : null}
            </TableCell>
          </TableRow>
        ))}
      </TableBody>
    </Table>
  );
}

function OrdersTable({ rows }: { rows: OrderItem[] }) {
  return (
    <Table mobileLayout="cards">
      <TableHeader>
        <TableRow>
          <TableHead>时间</TableHead>
          <TableHead>证券</TableHead>
          <TableHead>方向</TableHead>
          <TableHead className="text-right">委托价</TableHead>
          <TableHead className="text-right">数量</TableHead>
          <TableHead className="text-right">已成交</TableHead>
          <TableHead>状态</TableHead>
        </TableRow>
      </TableHeader>
      <TableBody>
        {rows.map((row) => (
          <TableRow key={row.id}>
            <TableCell label="时间" className="whitespace-nowrap text-xs text-muted-foreground">
              {formatTime(row.submitted_at)}
            </TableCell>
            <TableCell label="证券">
              <span className="font-mono">{row.code}</span>
              {row.name ? <span className="ml-2">{row.name}</span> : null}
            </TableCell>
            <TableCell label="方向">
              <SideBadge side={row.side} />
            </TableCell>
            <TableCell label="委托价" className="text-right tabular-nums">
              {formatAmount(row.price)}
            </TableCell>
            <TableCell label="数量" className="text-right tabular-nums">
              {row.qty}
            </TableCell>
            <TableCell label="已成交" className="text-right tabular-nums">
              {row.filled_qty}
            </TableCell>
            <TableCell label="状态">
              {labelOf(ORDER_STATUS_LABEL, row.status)}
            </TableCell>
          </TableRow>
        ))}
      </TableBody>
    </Table>
  );
}

function TriggersTable({ rows }: { rows: TriggerItem[] }) {
  return (
    <Table mobileLayout="cards">
      <TableHeader>
        <TableRow>
          <TableHead>创建</TableHead>
          <TableHead>证券</TableHead>
          <TableHead>方向</TableHead>
          <TableHead>类型</TableHead>
          <TableHead className="text-right">触发条件</TableHead>
          <TableHead className="text-right">数量</TableHead>
          <TableHead>状态</TableHead>
          <TableHead>到期</TableHead>
        </TableRow>
      </TableHeader>
      <TableBody>
        {rows.map((row) => (
          <TableRow key={row.trigger_id}>
            <TableCell label="创建" className="whitespace-nowrap text-xs text-muted-foreground">
              {formatTradeTime(row.created_at)}
            </TableCell>
            <TableCell label="证券">
              <span className="font-mono">{row.code}</span>
            </TableCell>
            <TableCell label="方向">
              <SideBadge side={row.side} />
            </TableCell>
            <TableCell label="类型">
              {labelOf(TRIGGER_KIND_LABEL, row.kind)}
            </TableCell>
            <TableCell label="触发条件" className="text-right tabular-nums">
              {triggerConditionText(row)}
            </TableCell>
            <TableCell label="数量" className="text-right tabular-nums">
              {row.reserved_qty}
              {row.reserved_qty !== row.qty ? (
                <span className="text-xs text-muted-foreground">/{row.qty}</span>
              ) : null}
            </TableCell>
            <TableCell label="状态">
              {labelOf(TRIGGER_STATUS_LABEL, row.status)}
              {row.last_block_reason ? (
                <div
                  className="max-w-[200px] truncate text-[11px] text-muted-foreground"
                  title={row.last_block_reason}
                >
                  {row.last_block_reason}
                </div>
              ) : null}
            </TableCell>
            <TableCell label="到期" className="whitespace-nowrap text-xs text-muted-foreground">
              {row.valid_until ? formatTradeTime(row.valid_until) : "当日"}
            </TableCell>
          </TableRow>
        ))}
      </TableBody>
    </Table>
  );
}

function TradesTable({ rows }: { rows: TradeItem[] }) {
  return (
    <Table mobileLayout="cards">
      <TableHeader>
        <TableRow>
          <TableHead>时间</TableHead>
          <TableHead>证券</TableHead>
          <TableHead>方向</TableHead>
          <TableHead className="text-right">成交价</TableHead>
          <TableHead className="text-right">数量</TableHead>
          <TableHead className="text-right">金额</TableHead>
          <TableHead className="text-right">费用</TableHead>
        </TableRow>
      </TableHeader>
      <TableBody>
        {rows.map((row) => (
          <TableRow key={row.id}>
            <TableCell label="时间" className="whitespace-nowrap text-xs text-muted-foreground">
              {formatTime(row.traded_at)}
            </TableCell>
            <TableCell label="证券">
              <span className="font-mono">{row.code}</span>
              {row.name ? <span className="ml-2">{row.name}</span> : null}
            </TableCell>
            <TableCell label="方向">
              <SideBadge side={row.side} />
            </TableCell>
            <TableCell label="成交价" className="text-right tabular-nums">
              {formatAmount(row.price)}
            </TableCell>
            <TableCell label="数量" className="text-right tabular-nums">
              {row.qty}
            </TableCell>
            <TableCell label="金额" className="text-right tabular-nums">
              ¥{formatAmount(row.amount)}
            </TableCell>
            <TableCell label="费用" className="text-right tabular-nums">
              {formatAmount(row.fee)}
            </TableCell>
          </TableRow>
        ))}
      </TableBody>
    </Table>
  );
}

function LedgerTable({ rows }: { rows: AdminLedgerEntry[] }) {
  return (
    <Table mobileLayout="cards">
      <TableHeader>
        <TableRow>
          <TableHead>日期</TableHead>
          <TableHead>类型</TableHead>
          <TableHead className="text-right">现金变动</TableHead>
          <TableHead className="text-right">股数变动</TableHead>
          <TableHead className="text-right">余额</TableHead>
          <TableHead>备注</TableHead>
        </TableRow>
      </TableHeader>
      <TableBody>
        {rows.map((row) => (
          <TableRow key={row.id}>
            <TableCell label="日期" className="whitespace-nowrap">
              {row.trade_date}
            </TableCell>
            <TableCell label="类型">{labelOf(LEDGER_TYPE_LABEL, row.type as LedgerType)}</TableCell>
            <TableCell
              label="现金变动"
              className={`text-right tabular-nums ${changeClass(row.delta_cash)}`}
            >
              {formatAmount(row.delta_cash)}
            </TableCell>
            <TableCell label="股数变动" className="text-right tabular-nums">
              {row.delta_qty === 0 ? "—" : row.delta_qty}
            </TableCell>
            <TableCell label="余额" className="text-right tabular-nums">
              ¥{formatAmount(row.balance_after)}
            </TableCell>
            <TableCell label="备注" className="max-w-[220px] truncate" title={row.note}>
              {row.note || "—"}
            </TableCell>
          </TableRow>
        ))}
      </TableBody>
    </Table>
  );
}

function BoundAgentsTable({
  rows,
  agentIds,
  userNames,
}: {
  rows: Array<AdminAgentOption | null>;
  agentIds: AgentId[];
  userNames: Map<string, string>;
}) {
  return (
    <Table mobileLayout="cards">
      <TableHeader>
        <TableRow>
          <TableHead>Agent</TableHead>
          <TableHead>状态</TableHead>
          <TableHead>主体</TableHead>
          <TableHead>Agent ID</TableHead>
        </TableRow>
      </TableHeader>
      <TableBody>
        {rows.map((agent, index) => {
          const agentId = agentIds[index];
          return (
            <TableRow key={agentId}>
              <TableCell label="Agent">
                {agent?.name ?? "已不存在的 agent"}
              </TableCell>
              <TableCell label="状态">
                {agent ? labelOf(AGENT_STATUS_LABEL, agent.status) : "—"}
              </TableCell>
              <TableCell label="主体" className="truncate">
                {agent
                  ? (userNames.get(agent.principal_id) ??
                    `#${agent.principal_id.slice(0, 8)}`)
                  : "—"}
              </TableCell>
              <TableCell
                label="Agent ID"
                className="truncate font-mono text-[11px] text-muted-foreground"
              >
                #{agentId}
              </TableCell>
            </TableRow>
          );
        })}
      </TableBody>
    </Table>
  );
}

function SideBadge({ side }: { side: OrderItem["side"] }) {
  return (
    <span className={`text-xs ${sideClass(side)}`}>
      {labelOf(ORDER_SIDE_LABEL, side)}
    </span>
  );
}
