import { useState } from "react";

import { EmptyState } from "@/components/market/data-state";
import { StockLink } from "@/components/market/stock-link";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { formatPrice, formatTradeTime, sideClass } from "@/lib/format";
import {
  TRIGGER_KIND_LABEL,
  TRIGGER_STATUS_CANCELLABLE,
  TRIGGER_STATUS_LABEL,
  labelOf,
  type TriggerKind,
  type TriggerStatus,
} from "@/lib/labels";
import { useCancelTrigger } from "@/lib/trading-queries";
import type { TradeScope } from "@/lib/account-scope";
import type { TriggerItem } from "@/lib/types";

const STATUS_VARIANT: Record<
  TriggerStatus,
  "default" | "secondary" | "outline" | "destructive"
> = {
  pending_fill: "outline",
  armed: "secondary",
  paused: "outline",
  firing: "secondary",
  child_live: "secondary",
  filled: "default",
  cancelled: "destructive",
  expired: "outline",
  rejected: "destructive",
};

/** 触发条件：止损是「跌到 ≤」，止盈是「涨到 ≥」，其余按有效价「触及」。 */
export function triggerConditionText(row: TriggerItem): string {
  if (row.stop_price !== null) return `≤ ${formatPrice(row.stop_price)}`;
  if (row.take_profit_price !== null) return `≥ ${formatPrice(row.take_profit_price)}`;
  if (row.trigger_price !== null) return `触及 ${formatPrice(row.trigger_price)}`;
  return "—";
}

/**
 * 条件单/保护单列表（`GET /portfolio/trigger`）。
 *
 * 撤单同样走 agent 通道，scope 必须是这批触发单所属的账户 + 它绑定的 agent。
 * `firing` 之后不能再撤（子单已经在路上），所以按钮只对有可撤状态的行出现。
 */
export function TriggersTable({
  triggers,
  scope,
}: {
  triggers: TriggerItem[];
  scope: TradeScope | null;
}) {
  const cancel = useCancelTrigger(scope);
  const [cancellingId, setCancellingId] = useState<number | null>(null);

  if (triggers.length === 0) {
    return <EmptyState message="暂无条件单" />;
  }

  return (
    <div className="space-y-2">
      {cancel.isError ? (
        <p className="text-sm text-destructive">
          撤销失败：{(cancel.error as Error).message}
        </p>
      ) : null}
      <Table mobileLayout="cards">
        <TableHeader>
          <TableRow>
            <TableHead>创建</TableHead>
            <TableHead>股票</TableHead>
            <TableHead>方向</TableHead>
            <TableHead>类型</TableHead>
            <TableHead className="text-right tabular-nums">触发条件</TableHead>
            <TableHead className="text-right tabular-nums">数量</TableHead>
            <TableHead>状态</TableHead>
            <TableHead>到期</TableHead>
            <TableHead className="text-right tabular-nums">操作</TableHead>
          </TableRow>
        </TableHeader>
        <TableBody>
          {triggers.map((row) => {
            const cancellable = TRIGGER_STATUS_CANCELLABLE.includes(row.status);
            return (
              <TableRow key={row.trigger_id}>
                <TableCell
                  label="创建"
                  className="whitespace-nowrap text-xs text-muted-foreground"
                >
                  {formatTradeTime(row.created_at)}
                </TableCell>
                <TableCell label="股票" className="font-medium">
                  <StockLink code={row.code} name={row.name} />
                </TableCell>
                <TableCell label="方向">
                  <span className={sideClass(row.side)}>
                    {row.side === "buy" ? "买入" : "卖出"}
                  </span>
                </TableCell>
                <TableCell label="类型">
                  {labelOf(TRIGGER_KIND_LABEL, row.kind as TriggerKind)}
                </TableCell>
                <TableCell label="触发条件" className="text-right tabular-nums">
                  {triggerConditionText(row)}
                </TableCell>
                <TableCell label="数量" className="text-right tabular-nums">
                  {row.reserved_qty}
                  {row.reserved_qty !== row.qty ? (
                    <span className="text-xs text-muted-foreground">
                      /{row.qty}
                    </span>
                  ) : null}
                </TableCell>
                <TableCell label="状态">
                  <Badge variant={STATUS_VARIANT[row.status]}>
                    {labelOf(TRIGGER_STATUS_LABEL, row.status)}
                  </Badge>
                  {row.last_block_reason ? (
                    <div
                      className="max-w-[200px] truncate text-[11px] text-muted-foreground"
                      title={row.last_block_reason}
                    >
                      {row.last_block_reason}
                    </div>
                  ) : null}
                </TableCell>
                <TableCell
                  label="到期"
                  className="whitespace-nowrap text-xs text-muted-foreground"
                >
                  {row.valid_until ? formatTradeTime(row.valid_until) : "当日"}
                </TableCell>
                <TableCell label="操作" className="text-right tabular-nums">
                  {cancellable ? (
                    <Button
                      variant="outline"
                      size="sm"
                      disabled={cancellingId === row.trigger_id}
                      title={row.oco_group ? "同组止盈止损一起撤" : undefined}
                      onClick={() => {
                        setCancellingId(row.trigger_id);
                        cancel.mutate(
                          { triggerId: row.trigger_id, oco: row.oco_group !== null },
                          { onSettled: () => setCancellingId(null) },
                        );
                      }}
                    >
                      撤单
                    </Button>
                  ) : null}
                </TableCell>
              </TableRow>
            );
          })}
        </TableBody>
      </Table>
    </div>
  );
}
