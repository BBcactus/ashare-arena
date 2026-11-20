import { useEffect, useState } from "react";
import { Link, useNavigate, useSearchParams } from "react-router-dom";
import { ArrowLeft } from "lucide-react";

import { StockTable } from "@/components/market/stock-table";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import type { RankingSort } from "@/lib/types";

const SORTS: RankingSort[] = ["change_pct", "amount", "turnover_rate"];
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
  const sort: RankingSort = SORTS.includes(sortRaw as RankingSort)
    ? (sortRaw as RankingSort)
    : "change_pct";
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

  const update = (next: Record<string, string | number>) => {
    const merged = new URLSearchParams(params);
    for (const [key, value] of Object.entries(next)) {
      merged.set(key, String(value));
    }
    setParams(merged, { replace: true });
  };

  return (
    <div className="space-y-4">
      <Card className="flex min-h-0 flex-col min-[900px]:h-[calc(100vh-140px)]">
        <CardHeader className="flex shrink-0 flex-row items-center justify-between space-y-0">
          <div>
            <CardTitle>个股行情</CardTitle>
            <CardDescription>
              全市场分页（约 5000+ 只），按涨跌幅 / 成交额 / 换手率排序，3 秒刷新
            </CardDescription>
          </div>
          <Button variant="outline" size="sm" asChild>
            <Link to="/market">
              <ArrowLeft /> 返回行情
            </Link>
          </Button>
        </CardHeader>
        <CardContent className="flex min-h-0 flex-1 flex-col gap-2">
          <Input
            value={searchText}
            onChange={(event) => setSearchText(event.target.value)}
            placeholder="代码 / 名称 / 拼音首字母，如 yhdz"
            className="h-8 max-w-xs"
            aria-label="搜索个股"
          />
          <StockTable
            q={q}
            onClearSearch={() => setSearchText("")}
            onSelect={(code) => navigate(`/market/stock/${code}`)}
            sort={sort}
            page={page}
            pageSize={safeSize}
            onSortChange={(next) => update({ sort: next, page: 1 })}
            onPageChange={(next) => update({ page: next })}
            onPageSizeChange={(next) => update({ size: next, page: 1 })}
          />
        </CardContent>
      </Card>
    </div>
  );
}
