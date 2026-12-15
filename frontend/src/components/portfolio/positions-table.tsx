import { Link } from "react-router-dom";
import type { ReactNode } from "react";
import { EmptyState } from "@/components/market/data-state";
import { Button } from "@/components/ui/button";
import { DataTable, type DataColumn } from "@/components/ui/data-table";
import {
  formatTradeTime,
  changeClass,
  formatPrice,
  formatRatioPct,
  formatSignedAmount,
  toNumber,
} from "@/lib/format";
import type { PositionItem, PositionProtection } from "@/lib/types";
import { cn } from "@/lib/utils";

interface PositionsTableProps {
  positions: PositionItem[];
  onSell: (position: PositionItem) => void;
}

function accumulatedPnl(position: PositionItem): string {
  // 后端给了累计口径（浮动 + 已实现）就用它，老响应/缺明细时退回浮动
  return position.total_pnl ?? position.pnl;
}

function displayCost(position: PositionItem): string {
  return position.diluted_cost ?? position.cost_price;
}

function pnlPct(position: PositionItem): number | null {
  if (position.total_pnl_pct !== undefined && position.total_pnl_pct !== null) {
    return toNumber(position.total_pnl_pct);
  }
  if (position.pnl_pct !== undefined) return toNumber(position.pnl_pct);
  const pnl = toNumber(position.pnl);
  const cost = toNumber(position.cost_price);
  const qty = position.qty_total;
  if (pnl === null || cost === null || cost <= 0 || qty <= 0) return null;
  return pnl / (cost * qty);
}

function Pair({ top, bottom, className, title }: { top: ReactNode; bottom: ReactNode; className?: string; title?: string }) {
  return <div className={cn("space-y-1 py-1 text-right leading-4", className)} title={title}>
    <div className="font-medium">{top}</div>
    <div className="text-[11px]">{bottom}</div>
  </div>;
}

function Protection({ position }: { position: PositionItem }) {
  const legs = position.protection ?? [];
  const line = (field: "take_profit_price" | "stop_price") => {
    const matching = legs.filter((leg) => leg[field] != null);
    return matching.length ? [...new Set(matching.map((leg) => formatPrice(leg[field])))].join(" / ") : "未设置";
  };
  const status: Record<string, string> = { pending_fill: "待成交激活", armed: "已生效", paused: "已暂停", firing: "触发中", child_live: "已委托" };
  const description = (leg: PositionProtection) => `${leg.take_profit_price != null ? "止盈" : "止损"} ${formatPrice(leg.take_profit_price ?? leg.stop_price)} · ${status[leg.status] ?? leg.status} · ${leg.reserved_qty} 股${leg.last_block_reason ? ` · ${leg.last_block_reason}` : ""}`;
  const profit = line("take_profit_price");
  const stop = line("stop_price");
  return <Pair top={<span className={profit === "未设置" ? "text-muted-foreground" : "text-up"}>{profit}</span>} bottom={<span className={stop === "未设置" ? "text-muted-foreground" : "text-down"}>{stop}</span>}
    title={legs.length ? legs.map(description).join("\n") : "尚未设置服务端止盈止损保护"} />;
}

export function PositionsTable({ positions, onSell }: PositionsTableProps) {
  if (positions.length === 0) {
    return <EmptyState message="这个账户还没有持仓" />;
  }

  const quoted = (position: PositionItem) => Boolean(position.quote_as_of);
  const columns: DataColumn<PositionItem>[] = [
    { key: "value", label: "市值", width: 140, value: (row) => quoted(row) ? toNumber(row.market_value) : null,
      render: (row) => <Pair top={<Link to={`/market/stock/${row.code}`} className="hover:underline">{row.name ?? row.code}</Link>}
        bottom={<span className="text-muted-foreground">{quoted(row) ? formatPrice(row.market_value) : "—"}</span>} /> },
    { key: "pnl", label: "盈亏", width: 110, value: (row) => quoted(row) ? toNumber(accumulatedPnl(row)) : null,
      render: (row) => <Pair top={quoted(row) ? formatSignedAmount(accumulatedPnl(row)) : "—"} bottom={quoted(row) ? formatRatioPct(pnlPct(row)) : "—"}
        className={quoted(row) ? changeClass(accumulatedPnl(row)) : "text-muted-foreground"}
        title={row.total_pnl != null
          ? `累计盈亏 = 浮动 ${formatSignedAmount(row.pnl)} + 本轮已实现 ${formatSignedAmount(row.realized_pnl)}`
          : "累计盈亏 = 持仓市值 − 本轮含费净投入"} /> },
    { key: "qty", label: "持仓/可用", width: 100, value: (row) => row.qty_total,
      render: (row) => <Pair top={row.qty_total} bottom={<span className="text-muted-foreground">{row.sellable_qty}</span>}
        title={`持仓 ${row.qty_total} 股，可卖 ${row.sellable_qty} 股${row.frozen_qty ? `，委托冻结 ${row.frozen_qty} 股` : ""}`} /> },
    { key: "price", label: "成本/现价", width: 100, value: (row) => quoted(row) ? toNumber(row.last_price) : null,
      render: (row) => <Pair top={formatPrice(displayCost(row))} bottom={<span className="text-muted-foreground">{quoted(row) ? formatPrice(row.last_price) : "—"}</span>}
        title={row.diluted_cost != null && row.diluted_cost !== row.cost_price
          ? `摊薄成本 ${formatPrice(row.diluted_cost)}（已扣本轮卖出回收）；持仓成本 ${formatPrice(row.cost_price)}${quoted(row) ? `；行情 ${formatTradeTime(row.quote_as_of)}` : ""}`
          : quoted(row) ? `行情 ${formatTradeTime(row.quote_as_of)}` : "无实时行情"} /> },
    { key: "daily", label: "当日盈亏", width: 120, value: (row) => quoted(row) ? toNumber(row.daily_pnl) : null,
      render: (row) => <Pair top={quoted(row) ? formatSignedAmount(row.daily_pnl) : "—"} bottom={quoted(row) ? formatRatioPct(row.daily_pnl_pct) : "—"}
        className={quoted(row) ? changeClass(row.daily_pnl) : "text-muted-foreground"}
        title={row.daily_pnl_gap ?? `${row.daily_pnl_date ?? ""}：现持仓市值−昨收持仓市值+卖出净额−买入含费金额；收益率分母为昨收持仓市值+当日买入含费金额`} /> },
    { key: "weight", label: "个股仓位", width: 95, value: (row) => toNumber(row.position_pct),
      render: (row) => <span title="个股市值 ÷ 账户总权益">{formatRatioPct(row.position_pct, 2, false)}</span> },
    { key: "protection", label: "止盈/止损", width: 140, sortable: false, render: (row) => <Protection position={row} /> },
    { key: "code", label: "证券代码", width: 100, value: (row) => row.code,
      render: (row) => <Link className="font-mono hover:underline" to={`/market/stock/${row.code}`}>{row.code}</Link> },
    { key: "days", label: "持股天数", width: 95, value: (row) => row.holding_days,
      render: (row) => <span title={row.opened_on ? `${row.opened_on} 本轮建仓，自然日计数（买入首日1天）` : "缺少完整的本轮建仓记录"}>{row.holding_days == null ? "—" : `${row.holding_days} 天`}</span> },
    { key: "breakEven", label: "回本涨幅", width: 100, value: (row) => quoted(row) ? toNumber(row.break_even_pct) : null,
      render: (row) => <span title="恢复到含费持仓成本所需的涨幅；未预估未来卖出费用，已盈利时为0">{quoted(row) ? formatRatioPct(row.break_even_pct, 2, false) : "—"}</span> },
    { key: "actions", label: "操作", width: 80, sortable: false,
      render: (row) => <Button variant="destructive" size="sm" onClick={() => onSell(row)} disabled={row.sellable_qty <= 0}>卖出</Button> },
    { key: "openedAt", label: "买入时间", width: 145, value: (row) => row.opened_at,
      render: (row) => <span className="text-xs text-muted-foreground" title="本轮持仓首次买入时间">{row.opened_at ? formatTradeTime(row.opened_at) : "—"}</span> },
  ];
  return <DataTable rows={positions} columns={columns.map((column) => ({ ...column, align: "right", className: "tabular-nums" }))}
    storageKey="ashare.portfolio.positions.v2" rowKey={(row) => row.code} />;
}
