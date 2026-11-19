import { Button } from "@/components/ui/button";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { changeClass, formatPrice, toNumber } from "@/lib/format";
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
      <p className="py-8 text-center text-sm text-muted-foreground">
        暂无持仓
      </p>
    );
  }

  return (
    <Table>
      <TableHeader>
        <TableRow>
          <TableHead>股票</TableHead>
          <TableHead className="text-right">持仓</TableHead>
          <TableHead className="hidden text-right sm:table-cell">可用</TableHead>
          <TableHead className="text-right">成本</TableHead>
          <TableHead className="text-right">现价</TableHead>
          <TableHead className="hidden text-right sm:table-cell">市值</TableHead>
          <TableHead className="text-right">盈亏</TableHead>
          <TableHead className="text-right">操作</TableHead>
        </TableRow>
      </TableHeader>
      <TableBody>
        {positions.map((position) => {
          const pct = pnlPct(position);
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
                {formatPrice(position.last_price)}
              </TableCell>
              <TableCell className="hidden text-right tabular-nums sm:table-cell">
                {formatPrice(position.market_value)}
              </TableCell>
              <TableCell
                className={cn(
                  "text-right tabular-nums",
                  changeClass(position.pnl)
                )}
              >
                <div>{formatPrice(position.pnl)}</div>
                <div className="text-xs">
                  {pct === null ? "-" : `${(pct * 100).toFixed(2)}%`}
                </div>
              </TableCell>
              <TableCell className="text-right">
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
