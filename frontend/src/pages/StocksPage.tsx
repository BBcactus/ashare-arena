import { PageHeader } from "@/components/layout/page-header";
import { MarketNav } from "@/components/market/market-nav";
import { useEffect, useState } from "react";
import { useNavigate, useSearchParams } from "react-router-dom";

import { StockTable } from "@/components/market/stock-table";

import { StockSearchInput } from "@/components/market/stock-search-input";
import { Card, CardContent, CardTitle, CardHeaderRow } from "@/components/ui/card";
import type { RankingSort } from "@/lib/types";

const SORTS: RankingSort[] = ["change_pct", "volume", "amount", "turnover_rate"];
const SIZES = [20, 50, 100];

function positiveInt(raw: string | null, fallback: number, max = Number.MAX_SAFE_INTEGER) {
  const value = Number(raw);
  if (!Number.isFinite(value)) return fallback;
  const int = Math.floor(value);
  return int >= 1 && int <= max ? int : fallback;
}

/** 个股独立页：全市场排行 + 点击打开详情。页码/排序写进 URL，刷新不丢。 */
export function StocksPage() {
  const navigate = useNavigate();
  const [params, setParams] = useSearchParams();

  const sortRaw = params.get("sort");
  const sort: RankingSort | null = SORTS.includes(sortRaw as RankingSort)
    ? (sortRaw as RankingSort)
    : null;
  const page = positiveInt(params.get("page"), 1);
  const pageSize = positiveInt(params.get("size"), 20, 100);
  const safeSize = SIZES.includes(pageSize) ? pageSize : 20;
  const q = params.get("q") ?? "";
  const [searchText, setSearchText] = useState(q);

  useEffect(() => {
    setSearchText(q);
  }, [q]);

  /** 输入 300ms 后写 URL；清空立即回到全市场排行。 */
  useEffect(() => {
    if (searchText.trim() === q) return;
    const timer = window.setTimeout(() => {
      const merged = new URLSearchParams(params);
      const keyword = searchText.trim();
      if (keyword) merged.set("q", keyword);
      else merged.delete("q");
      merged.set("page", "1");
      setParams(merged, { replace: true });
    }, 300);
    return () => window.clearTimeout(timer);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [searchText, q]);

  const update = (next: Record<string, string | number | null>) => {
    const merged = new URLSearchParams(params);
    for (const [key, value] of Object.entries(next)) {
      if (value === null) merged.delete(key); else merged.set(key, String(value));
    }
    setParams(merged, { replace: true });
  };

  return (
    <div className="space-y-4">
      <PageHeader title="个股" back={{ to: "/market" }} />
      <MarketNav />
      <Card className="flex min-h-0 flex-col min-[900px]:h-[calc(100vh-140px)]">
        <CardHeaderRow>
          <div>
            <CardTitle>个股行情</CardTitle>
          </div>
        </CardHeaderRow>
        <CardContent className="flex min-h-0 flex-1 flex-col gap-2">
          <StockSearchInput value={searchText} onChange={setSearchText} className="max-w-xs" label="搜索个股" />
          <StockTable
            q={q}
            onClearSearch={() => setSearchText("")}
            onSelect={(code) => navigate(`/market/stock/${code}`)}
            sort={sort}
            direction={params.get("direction") === "asc" ? "asc" : "desc"}
            page={page}
            pageSize={safeSize}
            onSortChange={(next, direction) => update({ sort: next, direction: next ? direction ?? "desc" : null, page: 1 })}
            onPageChange={(next) => update({ page: next })}
            onPageSizeChange={(next) => update({ size: next, page: 1 })}
          />
        </CardContent>
      </Card>
    </div>
  );
}
