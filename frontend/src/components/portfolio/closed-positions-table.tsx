import { useState } from "react";
import { Link } from "react-router";
import { ChevronRight } from "lucide-react";

import { DataTable, type DataColumn } from "@/components/ui/data-table";
import {
  changeClass,
  formatPrice,
  formatRatioPct,
  formatSignedAmount,
  formatTradeTime,
  toNumber,
} from "@/lib/format";
import type { ClosedPositionItem } from "@/lib/types";
import { cn } from "@/lib/utils";

/**
 * 当日清仓（已卖光的持仓）：与在持仓分开成表、可折叠。
 *
 * 单独存在的理由是对账：账户顶部的「当日盈亏」= 全部持仓（含当日清仓）的日盈亏，
 * 只显示在持仓时清仓那部分的盈亏看不到，两处数字永远对不上。
 */
function afterSellReturn(row: ClosedPositionItem): number | null {
  if (!row.quote_as_of) return null;
  const sellPrice = toNumber(row.closed_avg_price);
  const lastPrice = toNumber(row.last_price);
  if (sellPrice === null || sellPrice <= 0 || lastPrice === null) return null;
  return (lastPrice - sellPrice) / sellPrice;
}

export function ClosedPositionsTable({
  positions,
  defaultOpen = true,
}: {
  positions: ClosedPositionItem[];
  defaultOpen?: boolean;
}) {
  const [open, setOpen] = useState(defaultOpen);
  if (positions.length === 0) return null;

  const realized = positions.reduce((sum, row) => sum + (toNumber(row.realized_pnl) ?? 0), 0);
  const daily = positions.reduce((sum, row) => sum + (toNumber(row.daily_pnl) ?? 0), 0);

  const columns: DataColumn<ClosedPositionItem>[] = [
    {
      key: "code",
      label: "证券",
      width: 150,
      value: (row) => row.code,
      render: (row) => (
        <div className="text-right">
          <Link to={`/market/stock/${row.code}`} className="hover:underline">
            {row.name ?? row.code}
          </Link>
          <div className="font-mono text-[11px] text-muted-foreground">{row.code}</div>
        </div>
      ),
    },
    {
      key: "closedQty",
      label: "清仓股数",
      width: 100,
      value: (row) => row.closed_qty,
      render: (row) => row.closed_qty,
    },
    {
      key: "avgPrice",
      label: "卖出均价",
      width: 110,
      value: (row) => toNumber(row.closed_avg_price),
      render: (row) => formatPrice(row.closed_avg_price),
    },
    {
      key: "lastPrice",
      label: "现价",
      width: 95,
      value: (row) => (row.quote_as_of ? toNumber(row.last_price) : null),
      render: (row) =>
        row.quote_as_of ? (
          <span title={`行情 ${formatTradeTime(row.quote_as_of)}`}>
            {formatPrice(row.last_price)}
          </span>
        ) : (
          <span className="text-muted-foreground" title="无实时行情">
            —
          </span>
        ),
    },
    {
      key: "afterSell",
      label: "卖出后涨幅",
      width: 115,
      value: afterSellReturn,
      render: (row) => {
        const value = afterSellReturn(row);
        return (
          <span
            className={changeClass(value)}
            title="卖出后涨幅 =（现价 − 卖出均价）÷ 卖出均价"
          >
            {formatRatioPct(value)}
          </span>
        );
      },
    },
    {
      key: "netAmount",
      label: "卖出净额",
      width: 120,
      value: (row) => toNumber(row.closed_net_amount),
      render: (row) => (
        <span title="扣除佣金、印花税、过户费后的现金回款">{formatPrice(row.closed_net_amount)}</span>
      ),
    },
    {
      key: "realized",
      label: "已实现盈亏",
      width: 120,
      value: (row) => toNumber(row.realized_pnl),
      render: (row) => (
        <span
          className={changeClass(row.realized_pnl)}
          title="本轮建仓到清仓：卖出净额 − 买入含费金额"
        >
          {formatSignedAmount(row.realized_pnl)}
        </span>
      ),
    },
    {
      key: "daily",
      label: "当日盈亏",
      width: 130,
      value: (row) => toNumber(row.daily_pnl),
      render: (row) => (
        <div className="text-right leading-4">
          <div className={changeClass(row.daily_pnl)}>{formatSignedAmount(row.daily_pnl)}</div>
          <div className="text-[11px] text-muted-foreground">
            {formatRatioPct(row.daily_pnl_pct)}
          </div>
        </div>
      ),
    },
    {
      key: "closedAt",
      label: "清仓时间",
      width: 145,
      value: (row) => row.closed_at,
      render: (row) => (
        <span className="text-xs text-muted-foreground">
          {row.closed_at ? formatTradeTime(row.closed_at) : "—"}
        </span>
      ),
    },
  ];

  return (
    <section className="mt-4 rounded-md border border-dashed">
      <button
        type="button"
        onClick={() => setOpen((value) => !value)}
        className="flex w-full items-center justify-between gap-3 px-3 py-2 text-left text-sm hover:bg-accent/40"
        aria-expanded={open}
      >
        <span className="flex items-center gap-2">
          <ChevronRight
            className={cn("h-4 w-4 text-muted-foreground transition-transform", open && "rotate-90")}
          />
          <span className="font-medium">今日清仓</span>
          <span className="rounded-full bg-muted px-2 text-[11px] text-muted-foreground">
            {positions.length}
          </span>
        </span>
        <span className="flex items-center gap-3 text-[11px] text-muted-foreground">
          <span>
            已实现 <span className={changeClass(realized)}>{formatSignedAmount(realized)}</span>
          </span>
          <span>
            当日 <span className={changeClass(daily)}>{formatSignedAmount(daily)}</span>
          </span>
        </span>
      </button>
      {open ? (
        <div className="border-t px-2 pb-2 pt-1">
          <DataTable
            rows={positions}
            columns={columns.map((column) => ({ ...column, align: "right", className: "tabular-nums" }))}
            storageKey="ashare.portfolio.positions.closed.v3"
            rowKey={(row) => row.code}
          />
        </div>
      ) : null}
    </section>
  );
}
