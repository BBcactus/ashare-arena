import { EmptyState } from "@/components/market/data-state";
import { Button } from "@/components/ui/button";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { changeClass, formatPrice, formatRatioPct, toNumber } from "@/lib/format";
import { formatBeijingTime } from "@/lib/time";
import type { PositionItem } from "@/lib/types";
import { cn } from "@/lib/utils";

interface PositionsTableProps {
  positions: PositionItem[];
  onSell: (position: PositionItem) => void;
}

function pnlPct(position: PositionItem): number | null {
  const pnl = toNumber(position.pnl);
  const cost = toNumber(position.cost_price);
  const qty = position.qty_total;
  if (pnl === null || cost === null || cost <= 0 || qty <= 0) return null;
  return pnl / (cost * qty);
}

export function PositionsTable({ positions, onSell }: PositionsTableProps) {
  if (positions.length === 0) {
    return (
      <EmptyState message="这个账户还没有持仓" />
    );
  }

  return (
    <Table>
      <TableHeader>
        <TableRow>
          <TableHead>股票</TableHead>
          <TableHead className="text-right tabular-nums">持仓</TableHead>
          <TableHead className="hidden text-right tabular-nums sm:table-cell">可用</TableHead>
          <TableHead className="text-right tabular-nums">成本</TableHead>
          <TableHead className="text-right tabular-nums">现价</TableHead>
          <TableHead className="hidden text-right tabular-nums sm:table-cell">市值</TableHead>
          <TableHead className="text-right tabular-nums">盈亏</TableHead>
          <TableHead className="text-right tabular-nums">操作</TableHead>
        </TableRow>
      </TableHeader>
      <TableBody>
        {positions.map((position) => {
          const pct = pnlPct(position);
          // `quote_as_of` 为空 = 这次重估没拿到行情，`last_price`/`market_value` 是库里旧值，
          // 直接当现价展示会误导（用户以为是最新价）。
          const hasQuote = Boolean(position.quote_as_of);
          return (
            <TableRow key={position.code}>
              <TableCell>
                <div className="font-medium">
                  {position.name ?? position.code}
                </div>
                <div className="text-xs text-muted-foreground">
                  {position.code}
                </div>
              </TableCell>
              <TableCell className="text-right tabular-nums">
                {position.qty_total}
              </TableCell>
              <TableCell className="hidden text-right tabular-nums sm:table-cell">
                {position.sellable_qty}
                {position.frozen_qty > 0 ? (
                  <span className="text-xs text-muted-foreground">
                    （冻结 {position.frozen_qty}）
                  </span>
                ) : null}
              </TableCell>
              <TableCell className="text-right tabular-nums">
                {formatPrice(position.cost_price)}
              </TableCell>
              <TableCell className="text-right tabular-nums">
                {hasQuote ? formatPrice(position.last_price) : "—"}
                <div className="text-[10px] text-muted-foreground">
                  {hasQuote
                    ? formatBeijingTime(position.quote_as_of)
                    : "无实时行情"}
                </div>
              </TableCell>
              <TableCell className="hidden text-right tabular-nums sm:table-cell">
                {hasQuote ? formatPrice(position.market_value) : "—"}
              </TableCell>
              <TableCell
                className={cn(
                  "text-right tabular-nums",
                  changeClass(position.pnl)
                )}
              >
                <div>{formatPrice(position.pnl)}</div>
                <div className="text-xs">
                  {formatRatioPct(pct, 2, false)}
                </div>
              </TableCell>
              <TableCell className="text-right tabular-nums">
                <Button
                  variant="destructive"
                  size="sm"
                  onClick={() => onSell(position)}
                  disabled={position.sellable_qty <= 0}
                >
                  卖出
                </Button>
              </TableCell>
            </TableRow>
          );
        })}
      </TableBody>
    </Table>
  );
}
