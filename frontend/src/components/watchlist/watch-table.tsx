import { useNavigate } from "react-router-dom";
import { Trash2 } from "lucide-react";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Skeleton } from "@/components/ui/skeleton";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { useRemoveWatch } from "@/lib/agent-queries";
import type { MyWatchItem } from "@/lib/agent-types";
import type { Quote } from "@/lib/types";
import {
  changeClass,
  formatPrice,
  formatRatioPct,
} from "@/lib/format";
import { formatBeijingDate, formatBeijingTime } from "@/lib/time";
import { conditionsText } from "@/lib/watch-conditions";
import { cn } from "@/lib/utils";

const SOURCE_LABEL: Record<MyWatchItem["source"], string> = {
  user: "我的",
  agent: "agent",
};

/**
 * 自选表（用户视角）：同一只票可能被多个 agent 各加一份，所以每行都标「所属 agent」；
 * 行情按 `GET /market/quotes` 批量补，缺数据显式标「缺」，不当 0。
 */
export function WatchTable({
  items,
  quotes,
  missing,
  loading = false,
}: {
  items: MyWatchItem[];
  quotes: Map<string, Quote>;
  missing: string[];
  loading?: boolean;
}) {
  const navigate = useNavigate();
  const remove = useRemoveWatch();

  if (loading) {
    return (
      <div className="space-y-2 p-1">
        {Array.from({ length: 6 }).map((_, index) => (
          <Skeleton key={index} className="h-9 w-full" />
        ))}
      </div>
    );
  }

  if (items.length === 0) {
    return (
      <div className="py-10 text-center text-sm text-muted-foreground">
        自选是空的
      </div>
    );
  }

  return (
    <Table>
      <TableHeader>
        <TableRow>
          <TableHead className="w-[120px]">代码</TableHead>
          <TableHead>名称</TableHead>
          <TableHead className="text-right">现价</TableHead>
          <TableHead className="text-right">涨跌幅</TableHead>
          <TableHead className="hidden text-right md:table-cell">行情时间</TableHead>
          <TableHead className="hidden lg:table-cell">条件</TableHead>
          <TableHead className="w-[140px]">所属 agent</TableHead>
          <TableHead className="w-[90px]">来源</TableHead>
          <TableHead className="hidden lg:table-cell">到期</TableHead>
          <TableHead className="hidden md:table-cell">备注</TableHead>
          <TableHead className="w-[60px] text-right">操作</TableHead>
        </TableRow>
      </TableHeader>
      <TableBody>
        {items.map((item) => {
          const quote = quotes.get(item.code);
          const isMissing = !quote && missing.includes(item.code);
          const expired =
            item.expires_at !== null &&
            new Date(item.expires_at).getTime() <= Date.now();
          return (
            <TableRow
              key={item.id}
              className="cursor-pointer"
              onClick={() => navigate(`/market/stock/${item.code}`)}
            >
              <TableCell className="font-mono text-xs">{item.code}</TableCell>
              <TableCell className="font-medium">
                {quote?.name || item.name || "-"}
              </TableCell>
              <TableCell className="text-right tabular-nums">
                {isMissing ? (
                  <span className="text-xs text-muted-foreground">缺</span>
                ) : (
                  formatPrice(quote?.price)
                )}
              </TableCell>
              <TableCell
                className={cn(
                  "text-right tabular-nums",
                  changeClass(quote?.change_pct)
                )}
              >
                {isMissing ? "-" : formatRatioPct(quote?.change_pct)}
              </TableCell>
              <TableCell className="hidden text-right text-xs tabular-nums text-muted-foreground md:table-cell">
                {isMissing || !quote?.as_of ? "-" : formatBeijingTime(quote.as_of)}
              </TableCell>
              <TableCell
                className="hidden max-w-[240px] truncate text-xs text-muted-foreground lg:table-cell"
                title={conditionsText(item.conditions)}
              >
                {conditionsText(item.conditions)}
                {item.on_trigger === "once" ? (
                  <span className="ml-1 text-[10px]">· 一次</span>
                ) : null}
              </TableCell>
              <TableCell className="max-w-[140px] truncate text-xs">
                {item.agent_name}
              </TableCell>
              <TableCell>
                <Badge
                  variant={item.source === "agent" ? "secondary" : "outline"}
                  className="text-[10px]"
                >
                  {SOURCE_LABEL[item.source]}
                </Badge>
              </TableCell>
              <TableCell
                className={cn(
                  "hidden text-xs tabular-nums lg:table-cell",
                  expired ? "text-destructive" : "text-muted-foreground"
                )}
              >
                {item.expires_at ? formatBeijingDate(item.expires_at) : "不过期"}
              </TableCell>
              <TableCell className="hidden max-w-[280px] truncate text-xs text-muted-foreground md:table-cell">
                {item.note || "-"}
              </TableCell>
              <TableCell className="text-right">
                {item.source === "user" ? (
                  <Button
                    type="button"
                    variant="ghost"
                    size="icon"
                    aria-label={`删除 ${item.code}`}
                    disabled={remove.isPending}
                    onClick={(event) => {
                      event.stopPropagation();
                      remove.mutate({
                        code: item.code,
                        source: "user",
                        agentId: item.agent_id,
                      });
                    }}
                  >
                    <Trash2 className="size-4" />
                  </Button>
                ) : (
                  <span className="text-xs text-muted-foreground">只读</span>
                )}
              </TableCell>
            </TableRow>
          );
        })}
      </TableBody>
    </Table>
  );
}
