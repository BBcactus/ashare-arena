import { ErrorState, EmptyState } from "@/components/market/data-state";
import { useMemo, useState } from "react";
import { Link, useNavigate, useSearchParams } from "react-router-dom";
import { ArrowLeft, Search } from "lucide-react";

import { PoolRows, SectorRankList, SortSwitch } from "@/components/market/sector-rank-list";
import { SectorDetail } from "@/components/market/sector-detail";
import { SectorFlowSource } from "@/components/market/sector-flow-source";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Skeleton } from "@/components/ui/skeleton";
import { useSectorBoard, useSectorFlowEnds, useSectorProfile } from "@/lib/queries";
import { isUpstreamValueRow, rowValueHint } from "@/lib/sector-flow";
import type { SectorBoardRow, SectorFlowFact, SectorFlowItem } from "@/lib/types";
import { cn } from "@/lib/utils";

const KINDS = [
  { key: "industry", label: "行业" },
  { key: "concept", label: "概念" },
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
  const sort = params.get("sort") ?? "share";
  const page = Number(params.get("page") ?? "1") || 1;
  const board = params.get("board");
  const [keyword, setKeyword] = useState(params.get("q") ?? "");
  const [draft, setDraft] = useState(keyword);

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
    setKeyword(next);
    patch({ q: next || null, page: null });
  };

  return (
    <div className="space-y-3">
      <div className="flex flex-wrap items-center gap-2">
        <Button variant="ghost" size="sm" asChild>
          <Link to="/market">
            <ArrowLeft /> 返回行情
          </Link>
        </Button>
        <div className="flex items-center gap-1 rounded-md bg-muted p-0.5">
          {KINDS.map((item) => (
            <button
              key={item.key}
              type="button"
              onClick={() => patch({ kind: item.key, board: null, page: null })}
              className={cn(
                "rounded px-2.5 py-1 text-xs text-muted-foreground",
                kind === item.key && "bg-background text-foreground shadow-sm",
              )}
            >
              {item.label}
            </button>
          ))}
        </div>
        <div className="relative ml-auto w-[260px]">
          <Search className="pointer-events-none absolute left-2 top-1/2 size-3.5 -translate-y-1/2 text-muted-foreground" />
          <Input
            value={draft}
            onChange={(event) => setDraft(event.target.value)}
            onKeyDown={(event) => {
              if (event.key === "Enter") submitKeyword();
            }}
            placeholder="板块名称 / 代码 / 拼音"
            className="h-8 pl-7 text-xs"
          />
        </div>
        <SortSwitch value={sort} onChange={(next) => patch({ sort: next, page: null })} />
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
              <span className="text-[10px] font-normal text-muted-foreground">
                {fact?.trade_date ?? "—"} · 共 {fact?.count ?? 0} 个
              </span>
            </CardTitle>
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
