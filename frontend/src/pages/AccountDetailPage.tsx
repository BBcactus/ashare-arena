import { useState } from "react";
import {
  Archive,
  ArchiveRestore,
  Bot,
  ChevronLeft,
  Pencil,
  Trash2,
  Unlink,
} from "lucide-react";
import { Link, useParams } from "react-router-dom";

import { OrderPanel } from "@/components/portfolio/order-panel";
import { OrdersTable } from "@/components/portfolio/orders-table";
import { PositionsTable } from "@/components/portfolio/positions-table";
import { TradesTable } from "@/components/portfolio/trades-table";
import { Alert, AlertDescription } from "@/components/ui/alert";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
  DialogTrigger,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Skeleton } from "@/components/ui/skeleton";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import {
  Tooltip,
  TooltipContent,
  TooltipProvider,
  TooltipTrigger,
} from "@/components/ui/tooltip";
import {
  useAccountDetail,
  useArchiveAccount,
  useBindAccount,
  useDeleteAccount,
  useRenameAccount,
  useUnarchiveAccount,
  useUnbindAccount,
} from "@/lib/account-queries";
import { formatAmount, formatSignedAmount } from "@/lib/format";
import {
  useOrders,
  usePositions,
  useTrades,
} from "@/lib/trading-queries";
import type { PositionItem } from "@/lib/types";
import { cn } from "@/lib/utils";
import { useMyAgents } from "@/lib/user-queries";

const STATUS_LABEL: Record<string, string> = {
  active: "运行中",
  paused: "已暂停",
  disabled: "已停用",
};

function RenameDialog({ accountId, name }: { accountId: number; name: string }) {
  const [open, setOpen] = useState(false);
  const [value, setValue] = useState(name);
  const rename = useRenameAccount();
  return (
    <Dialog open={open} onOpenChange={setOpen}>
      <DialogTrigger asChild>
        <Button size="sm" variant="ghost">
          <Pencil className="mr-1 size-3.5" />
          改名
        </Button>
      </DialogTrigger>
      <DialogContent>
        <DialogHeader>
          <DialogTitle>改账户名</DialogTitle>
        </DialogHeader>
        <Input value={value} maxLength={32} onChange={(e) => setValue(e.target.value)} />
        {rename.error ? (
          <p className="text-xs text-destructive">
            {(rename.error as Error).message}
          </p>
        ) : null}
        <DialogFooter>
          <Button variant="outline" onClick={() => setOpen(false)}>
            取消
          </Button>
          <Button
            disabled={rename.isPending || !value.trim()}
            onClick={() =>
              rename.mutate(
                { accountId, name: value.trim() },
                { onSuccess: () => setOpen(false) },
              )
            }
          >
            保存
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

/** 把账户绑到某个 agent：只能选当前没绑别的账户的 agent。 */
function BindAgentDialog({ accountId }: { accountId: number }) {
  const [open, setOpen] = useState(false);
  const [agentId, setAgentId] = useState<number | null>(null);
  const agentsQuery = useMyAgents();
  const bind = useBindAccount(agentId ?? 0);
  const agents = agentsQuery.data?.items ?? [];

  return (
    <Dialog open={open} onOpenChange={setOpen}>
      <DialogTrigger asChild>
        <Button size="sm" variant="outline">
          <Bot className="mr-1 size-4" />
          绑定 agent
        </Button>
      </DialogTrigger>
      <DialogContent>
        <DialogHeader>
          <DialogTitle>把这个账户绑给 agent</DialogTitle>
        </DialogHeader>
        {agents.length === 0 ? (
          <p className="text-sm text-muted-foreground">还没有 agent。</p>
        ) : (
          <div className="max-h-64 space-y-1 overflow-auto">
            {agents.map((agent) => (
              <Button
                key={agent.agent_id}
                type="button"
                variant="outline"
                onClick={() => setAgentId(agent.agent_id)}
                className={cn(
                  "h-auto w-full justify-between p-2 text-left font-normal",
                  agentId === agent.agent_id && "border-primary bg-accent",
                )}
              >
                <span className="flex items-center gap-2">
                  <Bot className="size-4 text-muted-foreground" />
                  {agent.name}
                </span>
                <span className="text-[11px] font-normal text-muted-foreground">
                  {STATUS_LABEL[agent.status] ?? agent.status}
                </span>
              </Button>
            ))}
          </div>
        )}
        {bind.error ? (
          <p className="text-xs text-destructive">
            {(bind.error as Error).message}
          </p>
        ) : null}
        <DialogFooter>
          <Button variant="outline" onClick={() => setOpen(false)}>
            取消
          </Button>
          <Button
            disabled={agentId == null || bind.isPending}
            onClick={() =>
              bind.mutate(
                { account_id: accountId },
                { onSuccess: () => setOpen(false) },
              )
            }
          >
            绑定
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

function DeleteDialog({
  accountId,
  disabled,
  disabledReason,
}: {
  accountId: number;
  disabled: boolean;
  disabledReason: string;
}) {
  const [open, setOpen] = useState(false);
  const remove = useDeleteAccount();
  return (
    <Dialog open={open} onOpenChange={setOpen}>
      <DialogTrigger asChild>
        <Button
          size="sm"
          variant="ghost"
          className="text-destructive"
          disabled={disabled}
          title={disabled ? disabledReason : "删除这个空账户"}
        >
          <Trash2 className="mr-1 size-3.5" />
          删除
        </Button>
      </DialogTrigger>
      <DialogContent>
        <DialogHeader>
          <DialogTitle>删除账户</DialogTitle>
          <DialogDescription>删除后不可恢复。</DialogDescription>
        </DialogHeader>
        {remove.error ? (
          <Alert variant="destructive">
            <AlertDescription>
              {(remove.error as Error).message}
            </AlertDescription>
          </Alert>
        ) : null}
        <DialogFooter>
          <Button variant="outline" onClick={() => setOpen(false)}>
            取消
          </Button>
          <Button
            variant="destructive"
            disabled={remove.isPending}
            onClick={() =>
              remove.mutate(accountId, { onSuccess: () => setOpen(false) })
            }
          >
            确认删除
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

export function AccountDetailPage() {
  const { accountId } = useParams();
  const id = Number(accountId);
  const detail = useAccountDetail(Number.isFinite(id) ? id : null);
  const agentsQuery = useMyAgents();
  const positions = usePositions(id);
  const orders = useOrders(50, id);
  const trades = useTrades(50, id);
  const archive = useArchiveAccount();
  const unarchive = useUnarchiveAccount();
  const unbind = useUnbindAccount(detail.data?.bound_agent_id ?? 0);
  const [preset, setPreset] = useState<{
    code: string;
    price: string;
    qty: number;
  } | null>(null);

  const account = detail.data;
  const agents = agentsQuery.data?.items ?? [];
  const boundAgent = agents.find((a) => a.agent_id === account?.bound_agent_id);

  const handleSell = (position: PositionItem) => {
    setPreset({
      code: position.code,
      price: String(position.last_price ?? ""),
      qty: position.sellable_qty,
    });
  };

  if (detail.isLoading) {
    return <Skeleton className="h-64 w-full" />;
  }

  if (!account) {
    return (
      <Card>
        <CardContent className="p-4 text-sm text-muted-foreground">
          找不到这个账户。
          <Link to="/me/accounts" className="ml-1 underline">
            回列表
          </Link>
        </CardContent>
      </Card>
    );
  }

  const canDelete = account.activity.total === 0;

  return (
    <TooltipProvider delayDuration={200}>
      <div className="space-y-4">
      <div className="flex flex-wrap items-start justify-between gap-2">
        <div className="flex items-center gap-2">
          <Button asChild variant="ghost" size="icon" className="size-8">
            <Link to="/me/accounts" aria-label="返回账户列表">
              <ChevronLeft className="size-4" />
            </Link>
          </Button>
          <div>
            <div className="flex flex-wrap items-center gap-1.5">
              <h1 className="text-base font-semibold">{account.name}</h1>
              {account.archived ? (
                <Tooltip>
                  <TooltipTrigger asChild>
                    <span className="inline-flex" tabIndex={0}>
                      <Badge
                        variant="outline"
                        className="text-[10px] font-normal"
                      >
                        已归档
                      </Badge>
                    </span>
                  </TooltipTrigger>
                  <TooltipContent>不参与汇总，也不能下单</TooltipContent>
                </Tooltip>
              ) : (
                <Badge variant="secondary" className="text-[10px] font-normal">
                  可用
                </Badge>
              )}
            </div>
            <p className="text-xs text-muted-foreground">
              #{account.account_id}
            </p>
          </div>
        </div>
        <div className="flex flex-wrap items-center gap-1">
          <RenameDialog accountId={account.account_id} name={account.name} />
          {account.archived ? (
            <Button
              size="sm"
              variant="ghost"
              disabled={unarchive.isPending}
              onClick={() => unarchive.mutate(account.account_id)}
            >
              <ArchiveRestore className="mr-1 size-3.5" />
              恢复
            </Button>
          ) : (
            <Button
              size="sm"
              variant="ghost"
              disabled={archive.isPending}
              onClick={() => archive.mutate(account.account_id)}
            >
              <Archive className="mr-1 size-3.5" />
              归档
            </Button>
          )}
          <DeleteDialog
            accountId={account.account_id}
            disabled={!canDelete}
            disabledReason="有交易记录，只能归档"
          />
        </div>
      </div>

      <Card>
        <CardHeader className="pb-2">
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
                (account.total_pnl ?? 0) > 0 && "text-[#e64545]",
                (account.total_pnl ?? 0) < 0 && "text-[#0aa869]",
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
        <CardHeader className="pb-2">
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
                {STATUS_LABEL[boundAgent.status] ?? boundAgent.status}
              </Badge>
              <Button
                size="sm"
                variant="ghost"
                className="text-muted-foreground"
                disabled={unbind.isPending}
                onClick={() => unbind.mutate(account.account_id)}
              >
                <Unlink className="mr-1 size-3.5" />
                解绑
              </Button>
            </div>
          ) : (
            <div className="flex flex-wrap items-center justify-between gap-2">
              <span className="text-sm text-muted-foreground">未绑定</span>
              <BindAgentDialog accountId={account.account_id} />
            </div>
          )}
          {unbind.error ? (
            <p className="mt-2 text-xs text-destructive">
              {(unbind.error as Error).message}
            </p>
          ) : null}
        </CardContent>
      </Card>

      {account.archived ? null : (
        <OrderPanel preset={preset} accountId={account.account_id} />
      )}

      <Card>
        <CardContent className="p-3 sm:p-4">
          <Tabs defaultValue="positions">
            <TabsList className="grid w-full grid-cols-3">
              <TabsTrigger value="positions">持仓</TabsTrigger>
              <TabsTrigger value="orders">委托</TabsTrigger>
              <TabsTrigger value="trades">成交</TabsTrigger>
            </TabsList>
            <TabsContent value="positions" className="mt-4">
              <PositionsTable
                positions={positions.data?.fact ?? []}
                onSell={handleSell}
              />
            </TabsContent>
            <TabsContent value="orders" className="mt-4">
              <OrdersTable orders={orders.data?.fact ?? []} />
            </TabsContent>
            <TabsContent value="trades" className="mt-4">
              <TradesTable trades={trades.data?.fact ?? []} />
            </TabsContent>
          </Tabs>
        </CardContent>
      </Card>
      </div>
    </TooltipProvider>
  );
}
