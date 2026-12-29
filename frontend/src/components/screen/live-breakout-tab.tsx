/**
 * 「今日盘中突破」视图（S3，design §5.4）。
 *
 * 读的是盘中扫描写入的实时快照（`screen_live_hit`），口径与「指标选股」的
 * 盘后日线不同：价格/量比都是扫描那一刻的值，`hit_count` 是这只票当天被扫到几次。
 * 所以标题右侧必须挂「截至 HH:mm」——不挂就会把 09:40 的价当成现价。
 *
 * 桌面 Table、手机（<768px）卡片，不横向滚动。
 */
import { useMediaQuery } from "@/lib/use-media-query";
import { Card, CardContent, CardHeaderRow, CardTitle } from "@/components/ui/card";
import { marketLoadErrorMessage } from "@/lib/market-messages";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { Button } from "@/components/ui/button";
import { EmptyState, ErrorState, TableSkeleton } from "@/components/market/data-state";
import { StockLink } from "@/components/market/stock-link";
import {
  changeClass,
  formatPrice,
  formatRatioPct,
  formatTime,
  formatTradeTime,
  toNumber,
} from "@/lib/format";
import { useLiveScreenHits, type LiveScreenCoverage, type LiveScreenHit } from "@/lib/live-screen-queries";
import { cn } from "@/lib/utils";

const COLUMNS = [
  { label: "代码", numeric: false },
  { label: "名称", numeric: false },
  { label: "现价", numeric: true },
  { label: "涨跌幅", numeric: true },
  { label: "量比", numeric: true },
  { label: "箱体上沿", numeric: true },
  { label: "突破幅度", numeric: true },
  { label: "首见", numeric: true },
  { label: "命中", numeric: true },
] as const;

export function LiveBreakoutTab() {
  const query = useLiveScreenHits();
  const isDesktop = useMediaQuery("(min-width: 768px)");
  const payload = query.data;

  if (query.isPending) {
    return (
      <Card>
        <CardContent className="pt-6">
          <TableSkeleton rows={6} />
        </CardContent>
      </Card>
    );
  }
  if (query.isError) {
    return (
      <Card>
        <CardContent className="pt-6">
          <ErrorState
            inline
            message={marketLoadErrorMessage("screen-live")}
            onRetry={() => void query.refetch()}
          />
        </CardContent>
      </Card>
    );
  }

  const hits = payload?.hits ?? [];
  const asOf = payload?.as_of ?? null;
  const gaps = coverageGaps(payload?.coverage);

  return (
    <Card>
      <CardHeaderRow>
        <CardTitle className="flex items-center gap-2">
          今日盘中突破
          <span className="text-xs font-normal text-muted-foreground">
            {hits.length} 只
          </span>
        </CardTitle>
        <div className="flex items-center gap-2">
          {gaps.map((gap) => (
            <span key={gap.label} className="text-xs text-muted-foreground tabular-nums">
              {gap.label} {gap.value}
            </span>
          ))}
          {asOf ? (
            <span className="text-xs text-muted-foreground tabular-nums">
              截至 {formatTradeTime(asOf)}
            </span>
          ) : null}
        </div>
      </CardHeaderRow>
      <CardContent>
        {hits.length === 0 ? (
          <EmptyState
            message={asOf ? "今天还没有盘中突破" : "还没有盘中扫描记录"}
            action={
              <Button variant="outline" size="sm" onClick={() => void query.refetch()}>
                刷新
              </Button>
            }
          />
        ) : isDesktop ? (
          <div className="overflow-x-auto rounded-lg border">
            <Table>
              <TableHeader>
                <TableRow>
                  {COLUMNS.map((column) => (
                    <TableHead
                      key={column.label}
                      className={cn(column.numeric && "text-right")}
                    >
                      {column.label}
                    </TableHead>
                  ))}
                </TableRow>
              </TableHeader>
              <TableBody>
                {hits.map((hit) => (
                  <TableRow key={hit.code}>
                    <TableCell className="font-mono text-xs">{hit.code}</TableCell>
                    <TableCell className="max-w-40 font-medium">
                      <StockLink code={hit.code} name={hit.name}>
                        <span className="min-w-0 truncate">{hit.name}</span>
                      </StockLink>
                      {hit.is_st ? (
                        <span className="ml-1 text-[10px] text-muted-foreground">ST</span>
                      ) : null}
                    </TableCell>
                    <TableCell className="text-right tabular-nums">
                      {formatPrice(hit.price)}
                    </TableCell>
                    <TableCell
                      className={cn(
                        "text-right tabular-nums",
                        changeClass(hit.change_pct),
                      )}
                    >
                      {formatRatioPct(hit.change_pct)}
                    </TableCell>
                    <TableCell className="text-right tabular-nums">
                      {formatVolumeRatio(hit.volume_ratio)}
                    </TableCell>
                    <TableCell className="text-right tabular-nums">
                      {formatPrice(hit.box_high)}
                    </TableCell>
                    <TableCell className="text-right tabular-nums">
                      {formatRatioPct(hit.break_pct, 2, false)}
                    </TableCell>
                    <TableCell className="text-right text-xs text-muted-foreground tabular-nums">
                      {formatTime(hit.first_seen_at)}
                    </TableCell>
                    <TableCell className="text-right text-xs text-muted-foreground tabular-nums">
                      {hit.hit_count} 次
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          </div>
        ) : (
          <div className="flex flex-col gap-2">
            {hits.map((hit) => (
              <MobileHit key={hit.code} hit={hit} />
            ))}
          </div>
        )}
      </CardContent>
    </Card>
  );
}

function MobileHit({ hit }: { hit: LiveScreenHit }) {
  return (
    <div className="flex flex-col gap-2 rounded-lg border p-3">
      <div className="flex items-baseline justify-between gap-2">
        <StockLink code={hit.code} name={hit.name} className="items-baseline">
          <span className="min-w-0 truncate font-medium">{hit.name}</span>
          <span className="shrink-0 text-xs text-muted-foreground tabular-nums">{hit.code}</span>
        </StockLink>
        <span className={cn("shrink-0 text-sm tabular-nums", changeClass(hit.change_pct))}>
          {formatRatioPct(hit.change_pct)}
        </span>
      </div>
      <div className="grid grid-cols-3 gap-2 text-xs text-muted-foreground">
        <Stat label="现价" value={formatPrice(hit.price)} />
        <Stat label="量比" value={formatVolumeRatio(hit.volume_ratio)} />
        <Stat label="箱体上沿" value={formatPrice(hit.box_high)} />
        <Stat label="突破幅度" value={formatRatioPct(hit.break_pct, 2, false)} />
        <Stat label="首见" value={formatTime(hit.first_seen_at)} />
        <Stat label="命中" value={`${hit.hit_count} 次`} />
      </div>
    </div>
  );
}

function Stat({ label, value }: { label: string; value: string }) {
  return (
    <div className="flex flex-col">
      <span className="text-[11px]">{label}</span>
      <span className="text-foreground tabular-nums">{value}</span>
    </div>
  );
}

function formatVolumeRatio(value: string | number | null | undefined): string {
  const num = toNumber(value);
  return num === null ? "—" : num.toFixed(2);
}

/** 只展示非 0 的缺口：缺数据不当 0，全 0 时不打扰。 */
function coverageGaps(
  coverage: LiveScreenCoverage | undefined,
): { label: string; value: number }[] {
  if (!coverage) return [];
  const gaps: { label: string; value: number }[] = [];
  if (coverage.failed_batches) gaps.push({ label: "失败批次", value: coverage.failed_batches });
  if (coverage.price_missing) gaps.push({ label: "缺价", value: coverage.price_missing });
  if (coverage.history_short) gaps.push({ label: "历史不足", value: coverage.history_short });
  return gaps;
}
