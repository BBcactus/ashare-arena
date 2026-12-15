import { useState } from "react";
import { Link } from "react-router-dom";
import { Wallet, ChevronDown } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Card, CardContent } from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";
import { EmptyState, ErrorState } from "@/components/market/data-state";
import { DataTable, type DataColumn } from "@/components/ui/data-table";
import { useCalendarPortfolio } from "@/lib/calendar-queries";
import type { CalendarPosition, CalendarTrade } from "@/lib/calendar-api";
import type { AgentId } from "@/lib/identity-ids";
import {
  changeClass,
  formatAmount,
  formatPrice,
  formatRatioPct,
  formatSignedAmount,
  toNumber,
} from "@/lib/format";
import { accountDisplayName } from "@/lib/account-name";
import { beijingToday } from "@/lib/time";
const columns: DataColumn<CalendarPosition>[] = [
  {
    key: "name",
    label: "股票",
    width: 150,
    value: (row) => row.name ?? row.code,
    render: (row) => (
      <Link
        to={`/market/stock/${row.code}`}
        className="font-medium hover:underline"
      >
        {row.name ?? row.code}
        <span className="ml-1 text-[10px] text-muted-foreground">
          {row.code}
        </span>
      </Link>
    ),
  },
  {
    key: "qty",
    label: "持股数量",
    width: 100,
    value: (row) => row.qty,
    align: "right",
    className: "tabular-nums",
  },
  {
    key: "cost",
    label: "成本价",
    value: (row) => toNumber(row.cost_price),
    render: (row) => formatPrice(row.cost_price),
    align: "right",
    className: "tabular-nums",
  },
  {
    key: "close",
    label: "收盘价",
    value: (row) => toNumber(row.close_price),
    render: (row) => formatPrice(row.close_price),
    align: "right",
    className: "tabular-nums",
  },
  {
    key: "value",
    label: "持仓市值",
    value: (row) => toNumber(row.market_value),
    render: (row) =>
      row.market_value == null ? "—" : `¥${formatAmount(row.market_value)}`,
    align: "right",
    className: "tabular-nums",
  },
  {
    key: "pnl",
    label: "持仓浮盈亏",
    width: 140,
    value: (row) => toNumber(row.unrealized_pnl),
    render: (row) => (
      <span className={changeClass(row.unrealized_pnl)}>
        {formatSignedAmount(row.unrealized_pnl)}
        <span className="ml-1 text-[10px]">
          {formatRatioPct(row.unrealized_pct)}
        </span>
      </span>
    ),
    align: "right",
    className: "tabular-nums",
  },
];
const tradeColumns: DataColumn<CalendarTrade>[] = [
  { key: "stock", label: "股票", width: 150, value: (row) => row.name ?? row.code,
    render: (row) => <Link to={`/market/stock/${row.code}`} className="font-medium hover:underline">{row.name ?? row.code}<span className="ml-1 text-[10px] text-muted-foreground">{row.code}</span></Link> },
  { key: "side", label: "方向", width: 70, value: (row) => row.side,
    render: (row) => <span className={row.side === "buy" ? "text-up" : "text-down"}>{row.side === "buy" ? "买入" : "卖出"}</span> },
  { key: "qty", label: "数量（股）", width: 100, value: (row) => row.qty, align: "right", className: "tabular-nums" },
  { key: "price", label: "成交均价", value: (row) => toNumber(row.price), render: (row) => formatPrice(row.price), align: "right", className: "tabular-nums" },
  { key: "amount", label: "成交金额", value: (row) => toNumber(row.amount), render: (row) => formatAmount(row.amount), align: "right", className: "tabular-nums" },
  { key: "fee", label: "费用", width: 90, value: (row) => toNumber(row.fee), render: (row) => formatPrice(row.fee), align: "right", className: "tabular-nums" },
  { key: "realized", label: "卖出已实现盈亏", width: 150, value: (row) => toNumber(row.realized_pnl),
    render: (row) => <span className={changeClass(row.realized_pnl)} title={row.side === "sell" && row.realized_pnl == null ? "历史买入成本不完整" : undefined}>{row.side === "sell" ? formatSignedAmount(row.realized_pnl) : "—"}</span>, align: "right", className: "tabular-nums" },
];
export function CalendarPortfolioCard({
  day,
  agentId,
}: {
  day: string;
  agentId: AgentId | null;
}) {
  const [expanded, setExpanded] = useState(false);
  const future = day > beijingToday();
  const query = useCalendarPortfolio(future ? null : day, agentId);
  return (
    <Card>
      <button
        type="button"
        className="flex w-full items-center justify-between gap-3 px-4 py-4 text-left"
        aria-expanded={expanded}
        onClick={() => setExpanded((value) => !value)}
      >
        <span className="flex items-center gap-2 text-sm font-semibold">
          <Wallet className="size-4" />
          收益与持仓
        </span>
        <span className="ml-auto text-xs text-muted-foreground">{day}</span>
        <ChevronDown
          className={`size-4 transition-transform ${expanded ? "rotate-180" : ""}`}
        />
      </button>
      <div hidden={!expanded}>
        <CardContent className="space-y-3">
          {future ? (
            <EmptyState message="未来日期还没有收益和持仓记录" />
          ) : query.isPending ? (
            <Skeleton className="h-32 w-full" />
          ) : query.error ? (
            <ErrorState
              message={query.error.message}
              onRetry={() => void query.refetch()}
            />
          ) : !query.data?.accounts.length ? (
            <EmptyState message="该日期没有可展示的绑定账户" />
          ) : (
            <>
              {query.data.valuation_date !== day ? (
                <p className="text-xs text-muted-foreground">
                  休市日，价格及收益使用 {query.data.valuation_date}{" "}
                  的最近交易日记录。
                </p>
              ) : null}
              {query.data.accounts.map((account) => (
                <section
                  key={account.account_id}
                  className="min-w-0 space-y-3 rounded-lg border p-3"
                >
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <Link
                      to={`/me/accounts/${account.account_id}`}
                      className="text-sm font-semibold hover:underline"
                    >
                      {accountDisplayName(account)}
                    </Link>
                    <Badge variant="outline">
                      {account.source === "contest" ? "比赛账户" : "个人账户"}
                    </Badge>
                  </div>
                  <div className="grid grid-cols-2 gap-3 sm:grid-cols-4">
                    <Metric
                      label="当日收益（剔除出入金）"
                      value={
                        account.pnl
                          ? `¥${formatSignedAmount(account.pnl.amount_ex_flow)}`
                          : "—"
                      }
                      tone={changeClass(account.pnl?.amount_ex_flow)}
                      hint={
                        account.pnl
                          ? formatRatioPct(account.pnl.pct_ex_flow)
                          : undefined
                      }
                    />
                    <Metric
                      label="收盘权益"
                      value={
                        account.equity_close == null
                          ? "—"
                          : `¥${formatAmount(account.equity_close)}`
                      }
                    />
                    <Metric
                      label="收盘现金"
                      value={
                        account.cash_close == null
                          ? "—"
                          : `¥${formatAmount(account.cash_close)}`
                      }
                    />
                    <Metric
                      label="持仓市值"
                      value={
                        account.market_value == null
                          ? "—"
                          : `¥${formatAmount(account.market_value)}`
                      }
                    />
                  </div>
                  {(account.trades ?? []).length > 0 ? (
                    <div className="space-y-1">
                      <p className="text-xs font-medium">当日成交（含已卖出股票）</p>
                      <DataTable rows={account.trades} columns={tradeColumns} storageKey="ashare.calendar.trades.v1" rowKey={(row) => `${row.code}:${row.side}`} />
                      <p className="text-[10px] text-muted-foreground">卖出盈亏按含买入费用的持仓成本计算，并扣除卖出费用；当日收益按上一交易日权益计算。</p>
                    </div>
                  ) : null}
                  {account.positions === null ? (
                    <p className="text-xs text-muted-foreground">
                      历史持仓暂不可还原
                    </p>
                  ) : account.positions.length ? (
                    <DataTable
                      rows={account.positions}
                      columns={columns}
                      storageKey="ashare.calendar.positions.v1"
                      rowKey={(row) => row.code}
                    />
                  ) : (
                    <p className="rounded-md bg-muted/40 px-3 py-2 text-xs text-muted-foreground">
                      收盘无持仓{(account.trades ?? []).some((row) => row.side === "sell") ? "，当日卖出记录见上表" : "（按历史成交重放）"}
                    </p>
                  )}
                  {account.gaps.length ? (
                    <p className="text-xs text-muted-foreground">
                      {account.gaps.join("；")}
                    </p>
                  ) : null}
                </section>
              ))}
              {query.data.gaps.length ? (
                <p className="text-xs text-muted-foreground">
                  {query.data.gaps.join("；")}
                </p>
              ) : null}
              <p className="text-[10px] text-muted-foreground">
                {query.data.source}。成本含买入费用，浮盈亏相对持仓成本。
              </p>
            </>
          )}
        </CardContent>
      </div>
    </Card>
  );
}
function Metric({
  label,
  value,
  tone,
  hint,
}: {
  label: string;
  value: string;
  tone?: string;
  hint?: string;
}) {
  return (
    <div className="min-w-0">
      <div className="text-[10px] text-muted-foreground">{label}</div>
      <div className={`mt-1 text-sm font-medium tabular-nums ${tone ?? ""}`}>
        {value}
      </div>
      {hint ? (
        <div className={`text-xs tabular-nums ${tone ?? ""}`}>{hint}</div>
      ) : null}
    </div>
  );
}
