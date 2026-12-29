/**
 * 选股结果（design §7.2 结果表 + §7.1 列定义）。
 *
 * - 结果由引擎按 DSL 现算（`useScreenResult`），排序改的是 `order_by` 并重发查询——
 *   不在前端本地排序，避免与引擎分页口径不一致；
 * - 每行可展开看命中原因（`items[].matched[]`：条件文本 / 期望 / 实际 / 是否通过）；
 * - 空结果只说 `empty_reason` 的人话，并自动跑一次 `explain` 给放宽建议，不显示「0 只」；
 * - 桌面 Table、手机（<768px）卡片，不横向滚动。
 */
import { useEffect, useRef, useState } from "react";
import { ArrowDown, ArrowUp, Check, ChevronDown, X } from "lucide-react";

import { EmptyState, ErrorState, TableSkeleton } from "@/components/market/data-state";
import { StockLink } from "@/components/market/stock-link";
import { Button } from "@/components/ui/button";
import { marketLoadErrorMessage } from "@/lib/market-messages";
import { Card } from "@/components/ui/card";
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
import {
  boardLabel,
  currentSort,
  emptyReasonText,
  formatConditionValue,
} from "@/lib/screen-conditions";
import {
  useScreenExplain,
  useScreenResult,
  type ScreenAccountSelection,
} from "@/lib/screen-queries";
import { accountLimitUpEvidenceText, screenMatchSummary } from "@/lib/screen-account";
import { relaxationHints } from "@/lib/screen-explain";
import type {
  ScreenAccountLimitUpEvidence,
  ScreenFieldSpec,
  ScreenItem,
  ScreenMatchedLeaf,
  ScreenQueryDsl,
} from "@/lib/screen-types";
import { useMediaQuery } from "@/lib/use-media-query";
import { cn } from "@/lib/utils";

const COLUMNS: { key: string; label: string; numeric: boolean }[] = [
  { key: "code", label: "代码", numeric: false },
  { key: "name", label: "名称", numeric: false },
  { key: "board", label: "板块", numeric: false },
  { key: "close", label: "现价", numeric: true },
  { key: "change_pct_1d", label: "涨跌幅", numeric: true },
  { key: "turnover_rate", label: "换手", numeric: true },
  { key: "volume_ratio", label: "量比", numeric: true },
];

export function ScreenResultView({
  query,
  fields,
  onSort,
  accountContext,
}: {
  query: ScreenQueryDsl;
  fields: Map<string, ScreenFieldSpec>;
  onSort: (column: string) => void;
  accountContext?: ScreenAccountSelection | null;
}) {
  const result = useScreenResult(query, accountContext);
  const explain = useScreenExplain();
  const isDesktop = useMediaQuery("(min-width: 768px)");
  const [expanded, setExpanded] = useState<Set<string>>(new Set());
  const [showExcluded, setShowExcluded] = useState(false);
  const explainedKey = useRef<string | null>(null);
  const requestKey = JSON.stringify({ query, accountContext: accountContext ?? null });
  const fact = result.data?.fact;
  const isEmpty = Boolean(fact && fact.items.length === 0);
  // explain 是异步的：只有「解释的就是当前这条查询」时才展示，避免改条件后贴出上一条的建议。
  const explainedFact =
    explain.data?.fact && JSON.stringify(explain.variables) === requestKey
      ? explain.data.fact
      : null;
  const hints = explainedFact ? relaxationHints(explainedFact, query, fields) : [];
  const excluded = explainedFact?.excluded_by_account_constraints ?? [];
  const appliedConstraints = fact?.account_context?.constraints_applied ?? 0;
  const constraintsMeta = fact?.account_constraints;

  useEffect(() => {
    // 同一条查询只解释一次：空结果时补「放宽建议」，用户改条件后换 key 再解释。
    if (!isEmpty || explainedKey.current === requestKey) return;
    explainedKey.current = requestKey;
    explain.mutate({ query, accountContext: accountContext ?? null });
    // explain.mutate 是稳定引用，只关心查询本身变化
  }, [isEmpty, query, requestKey, accountContext, explain]);

  if (result.isLoading && !fact) return <TableSkeleton rows={6} />;
  if (result.isError && !fact) {
    return (
      <ErrorState
        inline
        message={marketLoadErrorMessage("screen")}
        onRetry={() => void result.refetch()}
      />
    );
  }
  if (!fact) return null;

  const toggle = (code: string) => {
    setExpanded((prev) => {
      const next = new Set(prev);
      if (next.has(code)) next.delete(code);
      else next.add(code);
      return next;
    });
  };

  const sort = currentSort(query);
  const countText =
    fact.matched_count > 0
      ? `命中 ${fact.matched_count} / 全市场 ${fact.universe_count}`
      : null;
  const constraintParts: string[] = [];
  const factAccountContext = fact.account_context;
  if (factAccountContext) {
    const accountLabel =
      factAccountContext.account_name?.trim() || factAccountContext.account_id.slice(0, 8);
    constraintParts.push(`适用账户 ${accountLabel}`);
    constraintParts.push(
      appliedConstraints > 0 ? `已套用 ${appliedConstraints} 条账户规则` : "未套用账户规则",
    );
  } else if (appliedConstraints > 0) {
    constraintParts.push(`已套用 ${appliedConstraints} 条账户规则`);
  }
  if (constraintsMeta?.excluded_count) {
    constraintParts.push(`规则排除 ${constraintsMeta.excluded_count} 只`);
  }
  const showExcludedList = excluded.length > 0 && (showExcluded || isEmpty);

  return (
    <div className="flex flex-col gap-2">
      {(countText || constraintParts.length > 0) && (
        <div className="flex flex-wrap items-center gap-x-2 gap-y-1 text-xs text-muted-foreground">
          {countText ? (
            <span>
              {countText}
              {fact.trade_date ? ` · ${fact.trade_date}` : ""}
            </span>
          ) : null}
          {fact.live?.enabled ? (
            <span>
              盘中实时{fact.live.quote_as_of ? ` · 截至 ${formatBeijingTime(fact.live.quote_as_of)}` : ""}
            </span>
          ) : null}
          {constraintParts.length > 0 ? <span>{constraintParts.join(" · ")}</span> : null}
          {constraintsMeta?.excluded_count && !isEmpty ? (
            <Button
              variant="ghost"
              size="sm"
              className="h-6 px-2 text-xs"
              onClick={() => {
                if (explainedFact) setShowExcluded((prev) => !prev);
                else {
                  setShowExcluded(true);
                  explain.mutate({ query, accountContext: accountContext ?? null });
                }
              }}
            >
              {showExcluded ? "收起排除原因" : "查看排除原因"}
            </Button>
          ) : null}
        </div>
      )}

      {isEmpty ? (
        <div className="flex flex-col gap-2 rounded-lg border px-3 py-4">
          <EmptyState inline message={emptyReasonText(fact.empty_reason)} action={false} />
          {explain.isPending ? (
            <span className="text-xs text-muted-foreground">正在分析放宽建议…</span>
          ) : null}
          {hints.length > 0 ? (
            <ul className="list-disc space-y-1 pl-5 text-xs text-muted-foreground">
              {hints.map((hint) => (
                <li key={hint}>{hint}</li>
              ))}
            </ul>
          ) : null}
        </div>
      ) : null}

      {showExcludedList ? <ExcludedReasons items={excluded} /> : null}

      {!isEmpty && isDesktop ? (
        <div className="overflow-x-auto rounded-lg border">
          <Table>
            <TableHeader>
              <TableRow>
                {COLUMNS.map((column) => {
                  const spec = fields.get(column.key);
                  const sortable = spec ? spec.sortable !== false : column.key !== "code" && column.key !== "name";
                  const active = sort?.column === column.key;
                  return (
                    <TableHead
                      key={column.key}
                      className={cn(column.numeric && "text-right", sortable && "cursor-pointer select-none")}
                      aria-sort={active ? (sort?.direction === "asc" ? "ascending" : "descending") : undefined}
                      onClick={sortable ? () => onSort(column.key) : undefined}
                    >
                      <span className={cn("inline-flex items-center gap-1", column.numeric && "justify-end")}>
                        {column.label}
                        {active ? (
                          sort?.direction === "asc" ? (
                            <ArrowUp className="size-3" />
                          ) : (
                            <ArrowDown className="size-3" />
                          )
                        ) : null}
                      </span>
                    </TableHead>
                  );
                })}
                <TableHead className="text-right">匹配情况</TableHead>
                <TableHead className="w-8" />
              </TableRow>
            </TableHeader>
            <TableBody>
              {fact.items.map((item) => (
                <RowWithEvidence
                  key={item.code}
                  item={item}
                  fields={fields}
                  open={expanded.has(item.code)}
                  onToggle={() => toggle(item.code)}
                />
              ))}
            </TableBody>
          </Table>
        </div>
      ) : null}

      {!isEmpty && !isDesktop ? (
        <div className="flex flex-col gap-2">
          {fact.items.map((item) => (
            <Card key={item.code} className="gap-2 p-3">
              <div className="flex items-baseline justify-between gap-2">
                <StockLink code={item.code} name={item.name} className="items-baseline">
                  <span className="min-w-0 truncate font-medium">{item.name}</span>
                  <span className="shrink-0 text-xs text-muted-foreground tabular-nums">{item.code}</span>
                </StockLink>
                <ChangeBadge value={item.change_pct_1d} />
              </div>
              <div className="grid grid-cols-3 gap-2 text-xs text-muted-foreground">
                <Stat label="板块" value={boardLabel(item.board)} />
                <Stat label="现价" value={formatPrice(item.close)} />
                <Stat label="换手" value={formatRatioPct(item.turnover_rate, 2, false)} />
                <Stat label="量比" value={formatVolumeRatio(item.volume_ratio)} />
                <Stat label="指标条件" value={screenMatchSummary(item).mobileMetric} />
                <Stat
                  label="账户规则"
                  value={screenMatchSummary(item).mobileAccount}
                />
                <Stat label="缺口" value={`${item.missing?.length ?? 0} 项`} />
              </div>
              <Button
                variant="ghost"
                size="sm"
                className="justify-between"
                onClick={() => toggle(item.code)}
              >
                命中原因
                <ChevronDown className={cn("size-4 transition-transform", expanded.has(item.code) && "rotate-180")} />
              </Button>
              {expanded.has(item.code) ? (
                <Evidence item={item} fields={fields} />
              ) : null}
            </Card>
          ))}
        </div>
      ) : null}
    </div>
  );
}

function RowWithEvidence({
  item,
  fields,
  open,
  onToggle,
}: {
  item: ScreenItem;
  fields: Map<string, ScreenFieldSpec>;
  open: boolean;
  onToggle: () => void;
}) {
  return (
    <>
      <TableRow>
        <TableCell className="font-mono text-xs">{item.code}</TableCell>
        <TableCell className="max-w-40 font-medium">
          <StockLink code={item.code} name={item.name}>
            <span className="min-w-0 truncate">{item.name}</span>
          </StockLink>
        </TableCell>
        <TableCell className="text-xs text-muted-foreground">{boardLabel(item.board)}</TableCell>
        <TableCell className="text-right tabular-nums">{formatPrice(item.close)}</TableCell>
        <TableCell className={cn("text-right tabular-nums", changeClass(item.change_pct_1d))}>
          {formatRatioPct(item.change_pct_1d)}
        </TableCell>
        <TableCell className="text-right tabular-nums">
          {formatRatioPct(item.turnover_rate, 2, false)}
        </TableCell>
        <TableCell className="text-right tabular-nums">{formatVolumeRatio(item.volume_ratio)}</TableCell>
        <TableCell className="text-right text-xs text-muted-foreground">
          <MatchSummary item={item} />
        </TableCell>
        <TableCell>
          <Button variant="ghost" size="icon" className="size-7" aria-label={open ? "收起命中原因" : "展开命中原因"} onClick={onToggle}>
            <ChevronDown className={cn("size-4 transition-transform", open && "rotate-180")} />
          </Button>
        </TableCell>
      </TableRow>
      {open ? (
        <TableRow className="bg-muted/30 hover:bg-muted/30">
          <TableCell colSpan={COLUMNS.length + 2} className="p-3">
            <Evidence item={item} fields={fields} />
          </TableCell>
        </TableRow>
      ) : null}
    </>
  );
}

/** 命中原因：指标条件与账户规则分组展示，避免把「指标 0 条但账户规则通过」误读为不符合。 */
function Evidence({ item, fields }: { item: ScreenItem; fields: Map<string, ScreenFieldSpec> }) {
  const matched = item.matched ?? [];
  const missing = item.missing ?? [];
  const constraints = item.account_constraints ?? [];
  return (
    <div className="flex flex-col gap-1.5 text-xs">
      {constraints.length > 0 ? (
        <div className="space-y-1">
          <div className="text-[11px] font-medium text-muted-foreground">账户规则</div>
          {constraints.map((evidence, index) => (
            <div
              key={`${evidence.rule_id ?? "rule"}-${index}`}
              className="flex flex-wrap items-center gap-x-2 gap-y-1"
            >
              {evidence.passed ? (
                <Check className="size-3.5 text-emerald-600" aria-label="账户规则通过" />
              ) : (
                <X className="size-3.5 text-destructive" aria-label="账户规则未通过" />
              )}
              <span>{accountLimitUpEvidenceText(evidence)}</span>
            </div>
          ))}
        </div>
      ) : null}
      {matched.length > 0 ? (
        <div className="space-y-1">
          <div className="text-[11px] font-medium text-muted-foreground">指标条件</div>
          {matched.map((leaf, index) => (
            <MiniCondition key={`${leaf.field}-${index}`} leaf={leaf} fields={fields} />
          ))}
        </div>
      ) : null}
      {matched.length === 0 && constraints.length === 0 ? (
        <span className="text-muted-foreground">没有命中明细</span>
      ) : null}
      {missing.length > 0 ? (
        <span className="text-muted-foreground">未取到数据：{missing.join("、")}</span>
      ) : null}
    </div>
  );
}

function MatchSummary({ item }: { item: ScreenItem }) {
  const summary = screenMatchSummary(item);
  const passed = summary.accountRuleCount > 0 && summary.accountRulePassed === summary.accountRuleCount;
  return (
    <span className={passed && summary.metricCount === 0 ? "text-emerald-700" : undefined}>
      {summary.label}
    </span>
  );
}

function ExcludedReasons({
  items,
}: {
  items: (ScreenAccountLimitUpEvidence & { code?: string | null; name?: string | null })[];
}) {
  return (
    <ul className="flex flex-col gap-1 rounded-lg border px-3 py-2 text-xs text-muted-foreground">
      {items.map((evidence, index) => (
        <li key={`${evidence.code ?? ""}-${evidence.rule_id ?? index}-${index}`}>
          <span className="font-mono">{evidence.code ?? "—"}</span>
          {evidence.name ? ` ${evidence.name}` : ""}：{accountLimitUpEvidenceText(evidence)}
        </li>
      ))}
    </ul>
  );
}

function MiniCondition({ leaf, fields }: { leaf: ScreenMatchedLeaf; fields: Map<string, ScreenFieldSpec> }) {
  const spec = fields.get(leaf.field);
  // 引擎的 `text` 已经按人读口径拼好（含「字段 ≥ 字段 × 系数」），这里不再用 expected 重拼。
  const text = leaf.text;
  const actual = formatConditionValue(spec, leaf.actual);
  return (
    <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
      {leaf.passed ? (
        <Check className="size-3.5 text-emerald-600" aria-label="通过" />
      ) : (
        <X className="size-3.5 text-destructive" aria-label="未通过" />
      )}
      <span>{text}</span>
      <span className="text-muted-foreground">
        实际 {actual}
        {leaf.field && !spec ? `（${leaf.field}）` : ""}
      </span>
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

function ChangeBadge({ value }: { value: number | string | null | undefined }) {
  return (
    <span className={cn("shrink-0 text-sm tabular-nums", changeClass(value))}>
      {formatRatioPct(value)}
    </span>
  );
}

function formatVolumeRatio(value: number | string | null | undefined): string {
  const num = toNumber(value);
  return num === null ? "—" : num.toFixed(2);
}
