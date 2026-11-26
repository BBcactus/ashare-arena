import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { Sparkline } from "@/components/market/sparkline";
import { chipSmClass } from "@/components/ui/badge";
import { CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { changeClass, formatAmount, formatRatioPct, toNumber } from "@/lib/format";
import type { SectorProfileFact } from "@/lib/types";
import { cn } from "@/lib/utils";

/** 板块详情（紧凑版）：概况 + 占比走势 + 资金 + 成分股。 */
export function SectorDetail({
  fact,
  onOpenStock,
}: {
  fact: SectorProfileFact;
  onOpenStock: (code: string) => void;
}) {
  const board = fact.board;
  const shares = fact.history
    .map((point) => toNumber(point.share))
    .filter((value): value is number => value !== null);
  const flows = fact.flow.slice(-20);
  const metrics: Array<{ label: string; value: string; tone?: string }> = [
    { label: "成交额", value: formatAmount(board.amount) },
    { label: "占比", value: formatRatioPct(board.share, 2, false) },
    { label: "区间均值", value: formatRatioPct(fact.share_window.avg, 2, false) },
    { label: "水位", value: board.share && fact.share_window.avg ? `${(Number(board.share) / fact.share_window.avg).toFixed(2)}x` : "—" },
    { label: "主力净流入", value: formatAmount(board.main_net), tone: changeClass(board.main_net) },
    { label: "涨跌幅", value: formatRatioPct(board.change_pct), tone: changeClass(board.change_pct) },
    { label: "涨停", value: board.zt_count ? `${board.zt_count} 家` : "—" },
    { label: "数据日", value: board.trade_date },
  ];
  return (
    <>
      <CardHeader>
        <div className="flex flex-wrap items-center gap-2">
          <CardTitle className="text-sm">{board.board_name}</CardTitle>
          <span className="text-[11px] text-muted-foreground">{board.board_code}</span>
          <span className={cn("rounded bg-muted text-muted-foreground", chipSmClass)}>
            {board.kind === "concept" ? "概念" : "行业"}
          </span>
        </div>
      </CardHeader>
      <CardContent className="space-y-3">

        <div className="grid grid-cols-2 gap-x-3 gap-y-1.5 sm:grid-cols-4">
          {metrics.map((item) => (
            <div key={item.label}>
              <p className="text-[10px] text-muted-foreground">{item.label}</p>
              <p className={cn("tabular-nums text-xs font-medium", item.tone)}>{item.value}</p>
            </div>
          ))}
        </div>

        <div className="rounded-md border p-2">
          <div className="mb-1 flex items-center justify-between text-[10px] text-muted-foreground">
            <span>近 {shares.length} 日成交额占比</span>
            <span>最新 {formatRatioPct(fact.share_window.last, 2, false)}</span>
          </div>
          <div className="text-primary">
            <Sparkline values={shares} height={54} className="h-[54px]" />
          </div>
        </div>

        {flows.length > 0 ? (
          <div>
            <p className="mb-1 text-[10px] text-muted-foreground">近 {flows.length} 日主力净流入</p>
            <div className="flex items-end gap-[2px]">
              {(() => {
                const max = Math.max(...flows.map((p) => Math.abs(toNumber(p.main_net) ?? 0)), 1);
                return flows.map((point) => {
                  const net = toNumber(point.main_net) ?? 0;
                  const height = Math.max(2, (Math.abs(net) / max) * 34);
                  return (
                    <span
                      key={point.trade_date}
                      title={`${point.trade_date} ${formatAmount(point.main_net)}`}
                      className={cn("flex-1 rounded-sm", net >= 0 ? "bg-up/70" : "bg-down/70")}
                      style={{ height }}
                    />
                  );
                });
              })()}
            </div>
          </div>
        ) : null}

        <div>
          <div className="mb-1 flex items-center justify-between text-[10px] text-muted-foreground">
            <span>成分股 {fact.member_count} 只</span>
            <span>按代码排序</span>
          </div>
          <div className="max-h-[320px] overflow-auto rounded-md border">
            <Table className="min-w-[420px]">
              <TableHeader className="sticky top-0 bg-background">
                <TableRow>
                  <TableHead className="h-7 px-2 text-[11px]">代码</TableHead>
                  <TableHead className="h-7 px-2 text-[11px]">名称</TableHead>
                  <TableHead className="h-7 px-2 text-right tabular-nums text-[11px]">换手</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {fact.members.map((member) => (
                  <TableRow
                    key={member.code}
                    className="cursor-pointer"
                    onClick={() => onOpenStock(member.code)}
                  >
                    <TableCell className="px-2 py-1 text-[11px] tabular-nums">{member.code}</TableCell>
                    <TableCell className="px-2 py-1 text-[11px]">{member.name}</TableCell>
                    <TableCell className="px-2 py-1 text-right text-[11px] tabular-nums">
                      {member.turnover_pct == null
                        ? "—"
                        : formatRatioPct(member.turnover_pct, 2, false)}
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          </div>
        </div>
        {fact.notes && fact.notes.length > 0 ? (
          <p className="text-[10px] text-muted-foreground">{fact.notes.join("；")}</p>
        ) : null}
      </CardContent>
    </>
  );
}
