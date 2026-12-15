import { PageHeader } from "@/components/layout/page-header";
import { useEffect, useMemo, useState } from "react";
import { useSearchParams } from "react-router-dom";

import { EmptyState, ErrorState, TableSkeleton } from "@/components/market/data-state";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardTitle, CardHeaderRow, CardHeader } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { useCandidates } from "@/lib/queries";
import { candidateResultSummary } from "@/lib/candidate-date-view";
import { marketGapMessage, marketLoadErrorMessage } from "@/lib/market-messages";
import { formatAmount, formatRatioPct, toNumber } from "@/lib/format";
import { cn } from "@/lib/utils";
import type { Candidate, CandidateDims, CandidateRole } from "@/lib/types";

/** 角色过滤项，顺序与打分卡的强弱一致（真龙最强）。 */
const ROLE_FILTERS: (CandidateRole | "")[] = [
  "",
  "真龙",
  "空间板",
  "卡位",
  "跟风",
  "补涨",
  "伪龙头",
  "观察",
];

/** 角色配色：越强越红，跟风/观察走中性，伪龙头走绿（形态好看但不该重仓）。 */
const ROLE_VARIANT: Record<CandidateRole, "default" | "secondary" | "outline"> = {
  真龙: "default",
  空间板: "default",
  卡位: "secondary",
  跟风: "secondary",
  补涨: "outline",
  伪龙头: "outline",
  观察: "outline",
};

/** 各维度满分，与 `backend/app/analysis/domain/scoring.py` 的 DIM_MAX 对齐（只用于画条）。
 * v6 起龙虎榜附加分启用（≤10）：15:35 首评时当日榜未发布，该维为 0；
 * 20:30 `candidate-rescore` 重评分后才有分。 */
export const DIM_MAX: Record<keyof CandidateDims, number> = {
  concept: 14,
  industry: 8,
  seal: 22,
  time: 15,
  height: 15,
  break: 12,
  turnover: 8,
  cap: 8,
  flow: 6,
  lhb: 10,
};

const DIM_ORDER: (keyof CandidateDims)[] = [
  "concept",
  "industry",
  "seal",
  "time",
  "height",
  "break",
  "turnover",
  "cap",
  "flow",
  "lhb",
];

const DIM_LABEL: Record<keyof CandidateDims, string> = {
  concept: "概念",
  industry: "行业",
  seal: "封单",
  time: "封板时间",
  height: "连板高度",
  break: "炸板",
  turnover: "换手",
  cap: "市值",
  flow: "资金流",
  lhb: "龙虎榜",
};

/** 总分：后端是 Decimal 字符串（"82.20"），统一转 number 再格式化，别直接 `.toFixed()`。 */
function scoreText(value: string | number | null | undefined) {
  const num = toNumber(value);
  return num === null ? "—" : num.toFixed(2);
}

/** 封单比 / 换手率：后端是 ratio（0.0557 = 5.57%），无涨跌语义，不带正负号。 */
function pctText(value: string | number | null | undefined) {
  return formatRatioPct(value, 2, false);
}

const VALID_ROLES = new Set<string>(ROLE_FILTERS.filter((role) => role !== ""));

/** 非法角色（手改 URL）当「全部」，别让后端 400 把整页变成错误态。 */
function normalizeRole(raw: string | null): CandidateRole | "" {
  return raw && VALID_ROLES.has(raw) ? (raw as CandidateRole) : "";
}

function ScoreBar({ label, value, max }: { label: string; value: number; max: number }) {
  const pct = max > 0 ? Math.min(100, Math.max(0, (value / max) * 100)) : 0;
  return (
    <div className="space-y-1">
      <div className="flex items-baseline justify-between text-xs">
        <span className="text-muted-foreground">{label}</span>
        <span className="tabular-nums">
          {value.toFixed(1)}
          <span className="text-muted-foreground"> / {max}</span>
        </span>
      </div>
      <div className="h-1.5 overflow-hidden rounded-full bg-muted">
        <div className="h-full rounded-full bg-up" style={{ width: `${pct}%` }} />
      </div>
    </div>
  );
}

export function CandidateDetail({ item }: { item: Candidate | null }) {
  if (!item) {
    return (
      <Card className="h-full">
        <CardContent className="flex h-full items-center justify-center text-xs text-muted-foreground">
          选一只候选看打分
        </CardContent>
      </Card>
    );
  }

  const dims = item.dims ?? {};
  return (
    <Card className="flex h-full min-h-0 flex-col">
      <CardHeader>
        <div className="flex items-start justify-between gap-2">
          <div className="min-w-0">
            <CardTitle className="flex items-baseline gap-2">
              {item.name}
              <span className="tabular-nums text-xs font-normal text-muted-foreground">
                {item.code}
              </span>
            </CardTitle>
            <CardDescription>
              {item.trade_date}
              {item.concept ? ` · ${item.concept}` : ""}
              {item.sector ? ` · ${item.sector}` : ""}
            </CardDescription>
          </div>
          <div className="text-right tabular-nums">
            <div className="text-xl font-semibold tabular-nums text-up">
              {scoreText(item.score)}
            </div>
            <Badge variant={ROLE_VARIANT[item.role] ?? "outline"}>{item.role}</Badge>
          </div>
        </div>
        <div className="grid grid-cols-3 gap-x-2 gap-y-1 text-xs">
          <div>
            <span className="text-muted-foreground">连板 </span>
            <span className="tabular-nums">{item.board_count ?? "—"}</span>
          </div>
          <div>
            <span className="text-muted-foreground">封单比 </span>
            <span className="tabular-nums">{pctText(item.seal_pct)}</span>
          </div>
          <div>
            <span className="text-muted-foreground">封单 </span>
            <span className="tabular-nums">{formatAmount(item.seal_amount)}</span>
          </div>
          <div>
            <span className="text-muted-foreground">炸板 </span>
            <span className="tabular-nums">{item.break_count ?? "—"}</span>
          </div>
          <div>
            <span className="text-muted-foreground">换手 </span>
            <span className="tabular-nums">{pctText(item.turnover)}</span>
          </div>
          <div>
            <span className="text-muted-foreground">首封 </span>
            <span className="tabular-nums">{item.first_seal ?? "—"}</span>
          </div>
        </div>
      </CardHeader>
      <CardContent className="min-h-0 flex-1 space-y-4 overflow-auto">
        <div className="space-y-2.5">
          {DIM_ORDER.map((key) => (
            <ScoreBar
              key={key}
              label={DIM_LABEL[key]}
              value={Number(dims[key] ?? 0)}
              max={DIM_MAX[key]}
            />
          ))}
        </div>
        {item.reasons && item.reasons.length > 0 ? (
          <div className="space-y-1.5 border-t pt-3">
            <div className="text-xs font-medium text-muted-foreground">打分理由</div>
            <ul className="space-y-1 text-xs leading-relaxed">
              {item.reasons.map((reason) => (
                <li key={reason} className="flex gap-1.5">
                  <span className="text-muted-foreground">·</span>
                  <span>{reason}</span>
                </li>
              ))}
            </ul>
          </div>
        ) : null}
        {item.engine_version ? (
          <div className="tabular-nums text-[11px] text-muted-foreground">
            引擎 {item.engine_version}
          </div>
        ) : null}
      </CardContent>
    </Card>
  );
}

/**
 * 龙头识别打分卡（只读）。
 *
 * 盘后打分：15:35 首评（当日龙虎榜尚未发布，LHB 维为 0 并在理由里注明），
 * 20:30 榜单落库后覆盖重评分、纳入 LHB 附加分。未生成时后端返回 `fact=null` + `gap`，
 * 这里当空态渲染，不报错。日期走 URL `?date=`（空 = 最近交易日），角色过滤走 `?role=`。
 */
export function CandidatesPage() {
  const [searchParams, setSearchParams] = useSearchParams();
  const [selectedCode, setSelectedCode] = useState<string | null>(null);

  const dateParam = searchParams.get("date") ?? "";
  const roleParam = normalizeRole(searchParams.get("role"));

  function patchParams(next: { date?: string; role?: string }) {
    const params = new URLSearchParams(searchParams);
    for (const [key, value] of Object.entries(next)) {
      if (value) params.set(key, value);
      else params.delete(key);
    }
    setSearchParams(params, { replace: true });
  }

  const candidates = useCandidates(dateParam || undefined, roleParam || undefined);
  const fact = candidates.data?.fact ?? null;
  const gapMessage = marketGapMessage(
    "candidates",
    candidates.data?.gap,
    "暂无候选，等待盘后打分",
  );
  const items = useMemo(() => fact?.items ?? [], [fact]);

  // 切日期/角色时清空选中，默认落到分数最高的一只
  useEffect(() => {
    setSelectedCode(null);
  }, [dateParam, roleParam]);

  useEffect(() => {
    if (items.length === 0) return;
    setSelectedCode((current) =>
      current && items.some((item) => item.code === current)
        ? current
        : (items[0]?.code ?? null)
    );
  }, [items]);

  const selected = items.find((item) => item.code === selectedCode) ?? null;

  return (
    <div className="space-y-4">
      <PageHeader title="候选池" />
      <Card>
        <CardHeaderRow>
          <div className="min-w-0 space-y-1">
            <CardDescription>
              {fact
                ? `${candidateResultSummary(fact.trade_date, fact.count, roleParam)}${
                    dateParam ? "" : " · 最新交易日"
                  }`
                : `${dateParam || "最新交易日"} · 盘后 15:35 打分，龙虎榜 20:30 后纳入`}
            </CardDescription>
          </div>
          <div className="flex flex-wrap items-center gap-1">
            {dateParam ? null : (
              <span className="text-xs text-muted-foreground">默认最新交易日</span>
            )}
            <Input
              type="date"
              className="h-7 w-36 text-xs"
              aria-label="交易日"
              value={dateParam}
              onChange={(event) => patchParams({ date: event.target.value })}
            />
            {dateParam ? (
              <Button
                variant="ghost"
                size="sm"
                className="h-7 px-2 text-xs"
                onClick={() => patchParams({ date: "" })}
              >
                最新
              </Button>
            ) : null}
          </div>
        </CardHeaderRow>
        <CardContent>
          <div className="flex flex-wrap gap-1">
            {ROLE_FILTERS.map((role) => (
              <Button
                key={role || "all"}
                type="button"
                size="sm"
                variant={roleParam === role ? "default" : "outline"}
                className="h-7 px-2 text-xs"
                onClick={() => patchParams({ role })}
              >
                {role || "全部"}
              </Button>
            ))}
          </div>
        </CardContent>
      </Card>

      <div className="grid min-h-[520px] gap-3 lg:grid-cols-[minmax(0,1fr)_380px]">
        <Card className="min-w-0">
          <CardContent><div className="-mx-4 -mb-4">
            {candidates.isPending ? (
              <div className="p-4">
                <TableSkeleton rows={8} />
              </div>
            ) : candidates.isError ? (
              <ErrorState
                message={marketLoadErrorMessage("candidates")}
                onRetry={() => void candidates.refetch()}
              />
            ) : items.length === 0 ? (
              <EmptyState
                message={
                  dateParam
                    ? `${dateParam} 该交易日暂无候选池，请换一天`
                    : gapMessage
                }
              />
            ) : (
              <div className="max-h-[calc(100vh-260px)] overflow-auto">
                <Table className="min-w-[760px]">
                  <TableHeader className="sticky top-0 z-10 bg-card">
                    <TableRow>
                      <TableHead className="w-16">代码</TableHead>
                      <TableHead>名称</TableHead>
                      <TableHead className="text-right tabular-nums">总分</TableHead>
                      <TableHead>角色</TableHead>
                      <TableHead className="text-right tabular-nums">连板</TableHead>
                      <TableHead>概念</TableHead>
                      <TableHead>行业</TableHead>
                      <TableHead className="text-right tabular-nums">封单比</TableHead>
                    </TableRow>
                  </TableHeader>
                  <TableBody>
                    {items.map((item) => (
                      <TableRow
                        key={item.code}
                        className={cn(
                          "cursor-pointer focus-visible:bg-muted/70 focus-visible:outline-none",
                          item.code === selectedCode && "bg-muted/60"
                        )}
                        tabIndex={0}
                        onKeyDown={(event) => {
                          if (
                            event.target === event.currentTarget &&
                            (event.key === "Enter" || event.key === " ")
                          ) {
                            event.preventDefault();
                            setSelectedCode(item.code);
                          }
                        }}
                        onClick={() => setSelectedCode(item.code)}
                      >
                        <TableCell className="tabular-nums text-xs text-muted-foreground">
                          {item.code}
                        </TableCell>
                        <TableCell className="text-xs font-medium">{item.name}</TableCell>
                        <TableCell className="text-right text-xs font-semibold tabular-nums">
                          {scoreText(item.score)}
                        </TableCell>
                        <TableCell>
                          <Badge variant={ROLE_VARIANT[item.role] ?? "outline"}>
                            {item.role}
                          </Badge>
                        </TableCell>
                        <TableCell className="text-right text-xs tabular-nums">
                          {item.board_count ?? "—"}
                        </TableCell>
                        <TableCell className="max-w-[120px] truncate text-xs">
                          {item.concept ? (
                            <span>
                              {item.concept}
                              <span className="ml-1 text-muted-foreground tabular-nums">
                                {item.concept_zt}
                              </span>
                            </span>
                          ) : (
                            <span className="text-muted-foreground">—</span>
                          )}
                        </TableCell>
                        <TableCell className="max-w-[140px] truncate text-xs text-muted-foreground">
                          {item.sector ?? "—"}
                        </TableCell>
                        <TableCell className="text-right text-xs tabular-nums">
                          {pctText(item.seal_pct)}
                        </TableCell>
                      </TableRow>
                    ))}
                  </TableBody>
                </Table>
              </div>
            )}
          </div></CardContent>
        </Card>

        <CandidateDetail item={selected} />
      </div>
    </div>
  );
}
