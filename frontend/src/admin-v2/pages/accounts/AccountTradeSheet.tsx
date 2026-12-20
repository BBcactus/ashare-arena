/**
 * 账户交易明细抽屉（T2.1）：`DetailSheet(lg)` 内嵌五个只读 tab（plan §3 parity #2）：
 * 持仓 / 委托 / 成交 / 条件单 / 流水。
 *
 * - 五张表全部走 `DataTable`（内建骨架/错误/空态/移动端卡片），错误统一
 *   `adminErrorMessage` 并保留「读不到这个账户的……」上下文前缀；
 * - 每张表的数据只在抽屉挂载时查询（页面仅在选中账户时挂载本组件）；
 * - 绑定关系不在这里列：绑定/解绑有独立 `FormDialog`，不再保留旧页第六个 tab。
 */
import * as React from "react";

import { useQuery } from "@tanstack/react-query";
import {
  listAdminAccountLedger,
  listAdminAccountOrders,
  listAdminAccountPositions,
  listAdminAccountTrades,
  listAdminAccountTriggers,
  type AdminAccount,
  type AdminLedgerEntry,
} from "@/lib/admin-api";
import { adminErrorMessage } from "@/lib/admin-errors";
import {
  changeClass,
  formatAmount,
  formatTime,
  formatTradeTime,
  sideClass,
} from "@/lib/format";
import {
  LEDGER_TYPE_LABEL,
  ORDER_SIDE_LABEL,
  ORDER_STATUS_LABEL,
  TRIGGER_KIND_LABEL,
  TRIGGER_STATUS_LABEL,
  labelOf,
  type LedgerType,
} from "@/lib/labels";
import type { OrderItem, PositionItem, TradeItem, TriggerItem } from "@/lib/types";
import { cn } from "@/lib/utils";
import { qk } from "../../api/query-keys";
import { asyncErrorRequestId } from "../../ui/async-content";
import { DataTable, type DataTableColumn } from "../../ui/data-table";
import { DetailSheet } from "../../ui/detail-sheet";
import { StatusBadge } from "../../ui/status-badge";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import {
  ACCOUNT_DETAIL_TABS,
  ACCOUNT_DETAIL_TAB_LABEL,
  TRIGGER_VALIDITY_SAME_DAY,
  accountKind,
  ledgerQtyText,
  triggerConditionText,
  type AccountDetailTab,
} from "./account-model";

/* ---------------- 表格列（模块级常量，避免每次渲染重建） ---------------- */

const POSITION_COLUMNS: readonly DataTableColumn<PositionItem>[] = [
  {
    id: "security",
    header: "证券",
    cell: (row) => (
      <span>
        <span className="font-mono">{row.code}</span>
        {row.name ? <span className="ml-2">{row.name}</span> : null}
      </span>
    ),
  },
  {
    id: "qty",
    header: "持仓",
    align: "right",
    cell: (row) => row.qty_total,
  },
  {
    id: "sellable",
    header: "可卖",
    align: "right",
    cell: (row) => row.sellable_qty,
  },
  {
    id: "cost",
    header: "成本",
    align: "right",
    cell: (row) => formatAmount(row.cost_price),
  },
  {
    id: "price",
    header: "现价",
    align: "right",
    cell: (row) => formatAmount(row.last_price),
  },
  {
    id: "marketValue",
    header: "市值",
    align: "right",
    cell: (row) => `¥${formatAmount(row.market_value)}`,
  },
  {
    id: "pnl",
    header: "浮动盈亏",
    align: "right",
    cell: (row) => (
      <span className={changeClass(row.pnl)}>
        {formatAmount(row.pnl)}
        {row.pnl_pct ? <span className="ml-1 text-xs">{row.pnl_pct}%</span> : null}
      </span>
    ),
  },
];

function sideCell(side: OrderItem["side"]): React.ReactNode {
  return (
    <span className={cn("text-xs", sideClass(side))}>
      {labelOf(ORDER_SIDE_LABEL, side)}
    </span>
  );
}

function securityCell(code: string, name?: string | null): React.ReactNode {
  return (
    <span>
      <span className="font-mono">{code}</span>
      {name ? <span className="ml-2">{name}</span> : null}
    </span>
  );
}

const ORDER_COLUMNS: readonly DataTableColumn<OrderItem>[] = [
  {
    id: "time",
    header: "时间",
    cell: (row) => (
      <span className="whitespace-nowrap text-xs text-muted-foreground">
        {formatTime(row.submitted_at)}
      </span>
    ),
  },
  { id: "security", header: "证券", cell: (row) => securityCell(row.code, row.name) },
  { id: "side", header: "方向", cell: (row) => sideCell(row.side) },
  { id: "price", header: "委托价", align: "right", cell: (row) => formatAmount(row.price) },
  { id: "qty", header: "数量", align: "right", cell: (row) => row.qty },
  { id: "filled", header: "已成交", align: "right", cell: (row) => row.filled_qty },
  {
    id: "status",
    header: "状态",
    cell: (row) => labelOf(ORDER_STATUS_LABEL, row.status),
  },
];

const TRADE_COLUMNS: readonly DataTableColumn<TradeItem>[] = [
  {
    id: "time",
    header: "时间",
    cell: (row) => (
      <span className="whitespace-nowrap text-xs text-muted-foreground">
        {formatTime(row.traded_at)}
      </span>
    ),
  },
  { id: "security", header: "证券", cell: (row) => securityCell(row.code, row.name) },
  { id: "side", header: "方向", cell: (row) => sideCell(row.side) },
  { id: "price", header: "成交价", align: "right", cell: (row) => formatAmount(row.price) },
  { id: "qty", header: "数量", align: "right", cell: (row) => row.qty },
  { id: "amount", header: "金额", align: "right", cell: (row) => `¥${formatAmount(row.amount)}` },
  { id: "fee", header: "费用", align: "right", cell: (row) => formatAmount(row.fee) },
];

const TRIGGER_COLUMNS: readonly DataTableColumn<TriggerItem>[] = [
  {
    id: "createdAt",
    header: "创建",
    cell: (row) => (
      <span className="whitespace-nowrap text-xs text-muted-foreground">
        {formatTradeTime(row.created_at)}
      </span>
    ),
  },
  {
    id: "security",
    header: "证券",
    cell: (row) => <span className="font-mono">{row.code}</span>,
  },
  { id: "side", header: "方向", cell: (row) => sideCell(row.side) },
  {
    id: "kind",
    header: "类型",
    cell: (row) => labelOf(TRIGGER_KIND_LABEL, row.kind),
  },
  {
    id: "condition",
    header: "触发条件",
    align: "right",
    cell: (row) => triggerConditionText(row),
  },
  {
    id: "qty",
    header: "数量",
    align: "right",
    cell: (row) => (
      <span>
        {row.reserved_qty}
        {row.reserved_qty !== row.qty ? (
          <span className="text-xs text-muted-foreground">/{row.qty}</span>
        ) : null}
      </span>
    ),
  },
  {
    id: "status",
    header: "状态",
    cell: (row) => (
      <div className="space-y-0.5">
        <span>{labelOf(TRIGGER_STATUS_LABEL, row.status)}</span>
        {row.last_block_reason ? (
          <div
            className="max-w-[200px] truncate text-[11px] text-muted-foreground"
            title={row.last_block_reason}
          >
            {row.last_block_reason}
          </div>
        ) : null}
      </div>
    ),
  },
  {
    id: "validUntil",
    header: "到期",
    cell: (row) => (
      <span className="whitespace-nowrap text-xs text-muted-foreground">
        {row.valid_until ? formatTradeTime(row.valid_until) : TRIGGER_VALIDITY_SAME_DAY}
      </span>
    ),
  },
];

const LEDGER_COLUMNS: readonly DataTableColumn<AdminLedgerEntry>[] = [
  {
    id: "date",
    header: "日期",
    cell: (row) => <span className="whitespace-nowrap">{row.trade_date}</span>,
  },
  {
    id: "type",
    header: "类型",
    cell: (row) => labelOf(LEDGER_TYPE_LABEL, row.type as LedgerType),
  },
  {
    id: "deltaCash",
    header: "现金变动",
    align: "right",
    cell: (row) => (
      <span className={changeClass(row.delta_cash)}>{formatAmount(row.delta_cash)}</span>
    ),
  },
  {
    id: "deltaQty",
    header: "股数变动",
    align: "right",
    cell: (row) => ledgerQtyText(row.delta_qty),
  },
  {
    id: "balance",
    header: "余额",
    align: "right",
    cell: (row) => `¥${formatAmount(row.balance_after)}`,
  },
  {
    id: "note",
    header: "备注",
    cell: (row) => (
      <span className="block max-w-[220px] truncate" title={row.note}>
        {row.note || "—"}
      </span>
    ),
  },
];

/* ---------------- 抽屉 ---------------- */

export interface AccountTradeSheetProps {
  readonly open: boolean;
  readonly onOpenChange: (open: boolean) => void;
  readonly account: AdminAccount;
  /** 初始激活 tab（默认持仓）：测试/后续深链用。 */
  readonly initialTab?: AccountDetailTab;
}

/**
 * 明细错误保留「读不到这个账户的…」上下文，同时不再把原始 `error.message` 上屏。
 * 包一层 Error 让 `DataTable` 仍能经 `adminErrorMessage` 转译并带出 request_id。
 */
function tabError(error: unknown, label: string): Error | undefined {
  if (!error) return undefined;
  const wrapped = new Error(
    `读不到这个账户的${label}：${adminErrorMessage(error)}`,
  ) as Error & { request_id?: string };
  const requestId = asyncErrorRequestId(error);
  if (requestId) wrapped.request_id = requestId;
  return wrapped;
}

export function AccountTradeSheet({
  open,
  onOpenChange,
  account,
  initialTab = "positions",
}: AccountTradeSheetProps) {
  const [tab, setTab] = React.useState<AccountDetailTab>(initialTab);
  const accountId = account.account_id;

  React.useEffect(() => {
    setTab(initialTab);
  }, [initialTab, accountId]);

  const positions = useQuery({
    queryKey: qk.accounts.positions(accountId),
    queryFn: () => listAdminAccountPositions(accountId),
    retry: false,
    enabled: open,
  });
  const orders = useQuery({
    queryKey: qk.accounts.orders(accountId),
    queryFn: () => listAdminAccountOrders(accountId),
    retry: false,
    enabled: open,
  });
  const trades = useQuery({
    queryKey: qk.accounts.trades(accountId),
    queryFn: () => listAdminAccountTrades(accountId),
    retry: false,
    enabled: open,
  });
  const triggers = useQuery({
    queryKey: qk.accounts.triggers(accountId),
    queryFn: () => listAdminAccountTriggers(accountId),
    retry: false,
    enabled: open,
  });
  const ledger = useQuery({
    queryKey: qk.accounts.ledger(accountId),
    queryFn: () => listAdminAccountLedger(accountId),
    retry: false,
    enabled: open,
  });

  const handleTabChange = (value: string) => {
    if ((ACCOUNT_DETAIL_TABS as readonly string[]).includes(value)) {
      setTab(value as AccountDetailTab);
    }
  };

  const kindText =
    account.contest_id !== null && account.contest_id !== undefined
      ? `比赛 #${account.contest_id}`
      : accountKind(account);

  return (
    <DetailSheet
      open={open}
      onOpenChange={onOpenChange}
      title={account.name}
      description={
        <span className="inline-flex flex-wrap items-center gap-1.5">
          <span className="font-mono text-xs">#{account.account_id}</span>
          <StatusBadge tone={account.contest_id !== null ? "info" : "neutral"}>
            {kindText}
          </StatusBadge>
          {account.archived ? <StatusBadge tone="warning">已归档</StatusBadge> : null}
        </span>
      }
      width="lg"
    >
      <DetailSheet.Body>
        <div
          data-slot="account-trade-summary"
          className="grid grid-cols-3 gap-3 rounded-md border p-3 text-xs"
        >
          <div className="space-y-0.5">
            <div className="text-muted-foreground">现金</div>
            <div className="tabular-nums">¥{formatAmount(account.cash)}</div>
          </div>
          <div className="space-y-0.5">
            <div className="text-muted-foreground">可用</div>
            <div className="tabular-nums">¥{formatAmount(account.available_cash)}</div>
          </div>
          <div className="space-y-0.5">
            <div className="text-muted-foreground">初始本金</div>
            <div className="tabular-nums">¥{formatAmount(account.initial_capital)}</div>
          </div>
        </div>

        <Tabs value={tab} onValueChange={handleTabChange}>
          <TabsList className="flex h-auto w-full justify-start gap-0.5 overflow-x-auto">
            {ACCOUNT_DETAIL_TABS.map((key) => (
              <TabsTrigger key={key} value={key} data-slot="account-detail-tab">
                {ACCOUNT_DETAIL_TAB_LABEL[key]}
              </TabsTrigger>
            ))}
          </TabsList>

          <TabsContent value="positions">
            <DataTable<PositionItem>
              columns={POSITION_COLUMNS}
              rows={positions.data?.fact?.items ?? []}
              rowKey={(row) => row.code}
              isLoading={positions.isLoading}
              error={tabError(positions.error, "持仓")}
              empty={{ message: "这个账户没有持仓" }}
              onRetry={() => {
                void positions.refetch();
              }}
              caption="账户持仓"
            />
          </TabsContent>

          <TabsContent value="orders">
            <DataTable<OrderItem>
              columns={ORDER_COLUMNS}
              rows={orders.data?.fact?.items ?? []}
              rowKey={(row) => row.id}
              isLoading={orders.isLoading}
              error={tabError(orders.error, "委托")}
              empty={{ message: "这个账户没有委托" }}
              onRetry={() => {
                void orders.refetch();
              }}
              caption="账户委托"
            />
          </TabsContent>

          <TabsContent value="trades">
            <DataTable<TradeItem>
              columns={TRADE_COLUMNS}
              rows={trades.data?.fact?.items ?? []}
              rowKey={(row) => row.id}
              isLoading={trades.isLoading}
              error={tabError(trades.error, "成交")}
              empty={{ message: "这个账户没有成交" }}
              onRetry={() => {
                void trades.refetch();
              }}
              caption="账户成交"
            />
          </TabsContent>

          <TabsContent value="triggers">
            <DataTable<TriggerItem>
              columns={TRIGGER_COLUMNS}
              rows={triggers.data?.fact?.items ?? []}
              rowKey={(row) => row.trigger_id}
              isLoading={triggers.isLoading}
              error={tabError(triggers.error, "条件单")}
              empty={{ message: "这个账户没有条件单" }}
              onRetry={() => {
                void triggers.refetch();
              }}
              caption="账户条件单"
            />
          </TabsContent>

          <TabsContent value="ledger">
            <DataTable<AdminLedgerEntry>
              columns={LEDGER_COLUMNS}
              rows={ledger.data?.entries ?? []}
              rowKey={(row) => row.id}
              isLoading={ledger.isLoading}
              error={tabError(ledger.error, "流水")}
              empty={{ message: "这个账户没有流水" }}
              onRetry={() => {
                void ledger.refetch();
              }}
              caption="账户流水"
            />
          </TabsContent>
        </Tabs>
      </DetailSheet.Body>
    </DetailSheet>
  );
}
