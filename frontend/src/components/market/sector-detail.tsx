import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { useSectorMemberQuotes } from "@/lib/queries";
import { SectorShareChart } from "@/components/market/sector-share-chart";
import { chipSmClass } from "@/components/ui/badge";
import { CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import {
  changeClass,
  formatAmount,
  formatPrice,
  formatRatioPct,
  toNumber,
} from "@/lib/format";
import type { Quote, SectorProfileFact } from "@/lib/types";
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
  // 分层加载：只有详情打开、且处于交易时段才补实时价；盘后直接用库里的日线字段。
  const liveQuotes = useSectorMemberQuotes(fact.members.map((member) => member.code));
  const quotesByCode = new Map<string, Quote>(
    (liveQuotes.data?.fact?.items ?? []).map((quote) => [quote.code, quote] as const)
  );
  const flows = fact.flow.slice(-20);
  const local = fact.history_source === "local_members_daily";
  const history = local ? fact.local_history ?? [] : fact.history;
  const shares = history.map((point) => toNumber(point.share)).filter((value): value is number => value != null);
  const average = local ? (shares.length ? shares.reduce((a, b) => a + b, 0) / shares.length : null) : fact.share_window.avg ?? null;
  const lastShare = local ? history[history.length - 1]?.share : fact.share_window.last;
  const metrics: Array<{ label: string; value: string; tone?: string }> = [
    { label: "成交额", value: formatAmount(board.amount) },
    { label: "占比", value: formatRatioPct(board.share, 2, false) },
    { label: "区间均值", value: formatRatioPct(fact.share_window.avg, 2, false) },
    { label: "水位", value: board.share && fact.share_window.avg ? `${(Number(board.share) / fact.share_window.avg).toFixed(2)}x` : "—" },
    { label: "主力净流入", value: formatAmount(board.main_net), tone: changeClass(board.main_net) },
    { label: "涨跌幅", value: formatRatioPct(board.change_pct), tone: changeClass(board.change_pct) },
    { label: "涨停", value: board.zt_count != null ? `${board.zt_count} 家` : "—" },
    { label: "数据日", value: board.trade_date ?? "—" },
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
            <span>近 {history.length} 日成交额占比 · {local ? "同日成分聚合" : "上游快照"}</span>
            <span>最新 {formatRatioPct(lastShare, 2, false)}</span>
          </div>
          <SectorShareChart history={history} average={average} />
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
            <span>
              成分股 {fact.member_count} 只
              {quotesByCode.size > 0 ? ` · 实时价 ${quotesByCode.size} 只` : ""}
            </span>
            <span>按代码排序</span>
          </div>
          <div className="max-h-[320px] overflow-auto rounded-md border">
            <Table className="min-w-[520px]">
              <TableHeader className="sticky top-0 z-10 bg-muted/40 backdrop-blur">
                <TableRow>
                  <TableHead className="text-left">代码</TableHead>
                  <TableHead className="text-left">名称</TableHead>
                  <TableHead className="text-right">现价</TableHead>
                  <TableHead className="text-right">涨跌幅</TableHead>
                  <TableHead className="text-right">换手</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {fact.members.map((member) => {
                  const quote = quotesByCode.get(member.code) ?? null;
                  const price = quote?.price ?? member.price ?? null;
                  const changePct = quote?.change_pct ?? member.change_pct ?? null;
                  const stale = !quote && (member.stale || member.quote_missing);
                  return (
                    <TableRow
                      key={member.code}
                      className="cursor-pointer"
                      onClick={() => onOpenStock(member.code)}
                    >
                      <TableCell className="tabular-nums">{member.code}</TableCell>
                      <TableCell>{member.name}</TableCell>
                      <TableCell
                        className={cn("text-right tabular-nums", changeClass(changePct))}
                        title={
                          stale
                            ? `末根日线 ${member.trade_date ?? "—"}，非板块最新交易日`
                            : undefined
                        }
                      >
                        {formatPrice(price)}
                        {stale ? <span className="ml-0.5 text-muted-foreground">*</span> : null}
                      </TableCell>
                      <TableCell className={cn("text-right tabular-nums", changeClass(changePct))}>
                        {formatRatioPct(changePct)}
                      </TableCell>
                      <TableCell className="text-right tabular-nums text-muted-foreground">
                        {formatRatioPct(member.turnover_pct, 2, false)}
                      </TableCell>
                    </TableRow>
                  );
                })}
              </TableBody>
            </Table>
          </div>
          <p className="mt-1 text-[10px] text-muted-foreground">
            交易时段显示实时价（5s），盘后为最近一根日线；带 * 的为该股最后一根日线早于板块最新交易日（停牌或采集滞后）。
          </p>
        </div>
        {fact.notes && fact.notes.length > 0 ? (
          <p className="text-[10px] text-muted-foreground">{fact.notes.join("；")}</p>
        ) : null}
      </CardContent>
    </>
  );
}
