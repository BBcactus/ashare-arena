import { PageHeader } from "@/components/layout/page-header";
import { MarketNav } from "@/components/market/market-nav";
import { ErrorState, EmptyState } from "@/components/market/data-state";
import { useEffect, useMemo, useState } from "react";
import { useNavigate, useSearchParams } from "react-router-dom";

import { PoolRows, SectorRankList, SortSwitch } from "@/components/market/sector-rank-list";
import { SectorDetail } from "@/components/market/sector-detail";
import { SectorFlowSource } from "@/components/market/sector-flow-source";

import { Badge } from "@/components/ui/badge";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { SearchInput } from "@/components/ui/search-input";
import { SegmentedControl } from "@/components/ui/segmented-control";
import { Skeleton } from "@/components/ui/skeleton";
import { useSectorBoard, useSectorFlowEnds, useSectorProfile } from "@/lib/queries";
import { isUpstreamValueRow, rowValueHint } from "@/lib/sector-flow";
import { beijingToday, formatBeijingTime } from "@/lib/time";
import type { SectorBoardRow, SectorFlowFact, SectorFlowItem } from "@/lib/types";

const KINDS = [
  { value: "industry", label: "行业" },
  { value: "concept", label: "概念" },
] as const;

/** 资金流行 → 资金池行。本地口径下没算出来的行标「上游」，缺值不补 0。 */
function toPoolRow(row: SectorFlowItem, fact: SectorFlowFact | null) {
  return {
    board_code: row.sector_code,
    board_name: row.sector_name,
    main_net: row.net_inflow,
    change_pct: row.change_pct ?? null,
    mark: isUpstreamValueRow(row, fact) ? "上游" : null,
    note: rowValueHint(row, fact),
  };
}

/** 板块页（资金池 + 板块榜 + 详情）。 */
export function SectorsPage() {
  const [params, setParams] = useSearchParams();
  const navigate = useNavigate();
  const kind = params.get("kind") === "concept" ? "concept" : "industry";
  const sort = ["share", "change", "zt"].includes(params.get("sort") ?? "") ? params.get("sort")! : "share";
  const page = Number(params.get("page") ?? "1") || 1;
  const board = params.get("board");
  const keyword = params.get("q") ?? "";
  const [draft, setDraft] = useState(keyword);
  useEffect(() => setDraft(keyword), [keyword]);
  useEffect(() => {
    if (draft.trim() === keyword) return;
    const timer = window.setTimeout(() => {
      setParams((current) => {
        const next = new URLSearchParams(current);
        if (draft.trim()) next.set("q", draft.trim()); else next.delete("q");
        next.delete("page");
        next.delete("board");
        return next;
      }, { replace: true });
    }, 250);
    return () => window.clearTimeout(timer);
  }, [draft, keyword, setParams]);

  const patch = (next: Record<string, string | null>, replace = true) => {
    const merged = new URLSearchParams(params);
    for (const [key, value] of Object.entries(next)) {
      if (value === null || value === "") merged.delete(key);
      else merged.set(key, value);
    }
    setParams(merged, { replace });
  };

  const boardQuery = useSectorBoard(kind, page, 50, sort, keyword || undefined);
  // 资金池走 sector-flow 两端（净流入前 N / 净流出前 N）：盘中 5 分钟跟本地快照，
  // 不像原先 sector-pool 那样停在上一个资金流日。
  const flowQuery = useSectorFlowEnds(kind, 6);
  const fact = boardQuery.data?.fact;
  const rows = fact?.boards ?? [];
  // 当天行从盘中资金流快照现算（`data_source=sector_flow_tick`）；老后端没有来源字段时，
  // 用「非 stale 且数据日是今天」兜底，两者都不满足按日频落库展示。
  const boardRealtime =
    fact?.data_source === "sector_flow_tick" ||
    (fact?.stale === false && fact?.trade_date === beijingToday());
  const selectedCode = board ?? rows[0]?.board_code ?? null;
  const profileQuery = useSectorProfile(selectedCode);
  const flowFact = flowQuery.fact;
  const inflowRows = useMemo(
    () => flowQuery.inflow.map((row) => toPoolRow(row, flowFact)),
    [flowQuery.inflow, flowFact],
  );
  const outflowRows = useMemo(
    () => flowQuery.outflow.map((row) => toPoolRow(row, flowFact)),
    [flowQuery.outflow, flowFact],
  );

  const selected = useMemo(
    () => rows.find((row) => row.board_code === selectedCode) ?? null,
    [rows, selectedCode],
  );

  const pick = (row: SectorBoardRow) => patch({ board: row.board_code });
  const openStock = (code: string) => navigate(`/market/stock/${code}`);

  const submitKeyword = () => {
    const next = draft.trim();
    patch({ q: next || null, page: null, board: null });
  };

  return (
    <div className="space-y-4">
      <PageHeader title="板块资金" back={{ to: "/market" }} />
      <MarketNav />
      <div className="flex flex-wrap items-center gap-2">

        <SegmentedControl
          options={KINDS}
          value={kind}
          onValueChange={(next) => patch({ kind: next, board: null, page: null })}
        />
        <SearchInput
          className="ml-auto w-[260px]"
          value={draft}
          aria-label="搜索板块"
          onChange={(event) => setDraft(event.target.value)}
          onClear={() => setDraft("")}
          onKeyDown={(event) => {
            if (event.key === "Enter" && !event.nativeEvent.isComposing) submitKeyword();
          }}
          placeholder="板块名称 / 代码 / 拼音"
        />
      </div>

      <SectorFlowSource fact={flowFact} asOf={flowQuery.asOf} className="px-0.5" />

      <Card>
        <CardHeader>
          <CardTitle className="flex items-center justify-between text-sm">
            <span>{kind === "concept" ? "概念" : "行业"}资金</span>
            <span className="text-[10px] font-normal text-muted-foreground">主力净流入</span>
          </CardTitle>
        </CardHeader>
        <CardContent className="grid gap-x-6 gap-y-2 sm:grid-cols-2">
          <div>
            <p className="mb-1 text-[10px] text-muted-foreground">净流入靠前</p>
            {flowQuery.isLoading ? (
              <Skeleton className="h-24 w-full" />
            ) : flowQuery.isError ? (
              <ErrorState message={flowQuery.error?.message ?? "板块资金流不可用"} onRetry={() => void flowQuery.refetch()} />
            ) : (
              <PoolRows rows={inflowRows} onSelect={(code) => patch({ board: code })} tone="in" />
            )}
          </div>
          <div>
            <p className="mb-1 text-[10px] text-muted-foreground">净流出靠前</p>
            {flowQuery.isLoading ? (
              <Skeleton className="h-24 w-full" />
            ) : flowQuery.isError ? (
              <ErrorState message={flowQuery.error?.message ?? "板块资金流不可用"} onRetry={() => void flowQuery.refetch()} />
            ) : (
              <PoolRows rows={outflowRows} onSelect={(code) => patch({ board: code })} tone="out" />
            )}
          </div>
        </CardContent>
      </Card>

      <div className="grid gap-3 lg:grid-cols-[360px_minmax(0,1fr)]">
        <Card className="min-w-0">
          <CardHeader>
            <CardTitle className="flex items-center justify-between text-sm">
              <span>板块榜</span>
              <span className="flex items-center gap-1.5 text-[10px] font-normal text-muted-foreground">
                {boardRealtime ? (
                  <Badge
                    variant="outline"
                    className="border-border/70 px-1 py-0 font-normal leading-4"
                    title={`当天行从 sector_flow_tick 现算，报价时点 ${formatBeijingTime(boardQuery.data?.as_of)}`}
                  >
                    盘中实时
                  </Badge>
                ) : null}
                {fact?.trade_date ?? "—"} · 共 {fact?.pagination?.total ?? fact?.count ?? 0} 个
              </span>
            </CardTitle>
            <div className="mt-2 flex flex-wrap items-center justify-between gap-2">
              <SortSwitch value={sort} onChange={(next) => patch({ sort: next, page: null })} />
              {fact?.coverage?.missing ? <span className="text-[10px] text-muted-foreground">{fact.coverage.quoted} 个有当日快照 · {fact.coverage.missing} 个待补齐</span> : null}
            </div>
          </CardHeader>
          <CardContent className="min-w-0">
            {boardQuery.isError ? <ErrorState message={boardQuery.error.message} onRetry={() => void boardQuery.refetch()} /> : <SectorRankList
              rows={rows}
              selected={selectedCode}
              onSelect={pick}
              pagination={fact?.pagination}
              onPageChange={(next) => patch({ page: String(next) })}
              isLoading={boardQuery.isLoading}
            />}
          </CardContent>
        </Card>

        <Card className="min-w-0">
          {profileQuery.isLoading ? (
            <CardContent>
              <div className="space-y-2">
                <Skeleton className="h-6 w-40" />
                <Skeleton className="h-24 w-full" />
                <Skeleton className="h-40 w-full" />
              </div>
            </CardContent>
          ) : profileQuery.isError ? (
            <CardContent>
              <ErrorState message={profileQuery.error.message} onRetry={() => void profileQuery.refetch()} />
            </CardContent>
          ) : profileQuery.data?.fact ? (
            <SectorDetail fact={profileQuery.data.fact} onOpenStock={openStock} />
          ) : (
            <CardContent>
              <EmptyState message={selected ? `板块「${selected.board_name}」暂无详情数据` : "暂无详情数据"} />
            </CardContent>
          )}
        </Card>
      </div>
    </div>
  );
}
