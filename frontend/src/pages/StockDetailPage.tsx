import { useParams } from "react-router-dom";

import { EmptyState } from "@/components/market/data-state";
import { MarketNav } from "@/components/market/market-nav";
import { StockDetailContent } from "@/components/market/stock-detail";
import { PageHeader } from "@/components/layout/page-header";

/** 个股详情独立页：/market/stock/:code（返回入口固定指向个股列表，直达也能出去）。 */
export function StockDetailPage() {
  const { code } = useParams<{ code: string }>();

  if (!code) {
    return (
      <div className="space-y-4">
        <PageHeader
          title="个股详情"
          back={{ to: "/market/stocks", label: "返回个股列表" }}
        />
        <EmptyState message="缺少股票代码" />
      </div>
    );
  }

  return (
    <div className="space-y-4">
      <PageHeader
        title="个股详情"
        back={{ to: "/market/stocks", label: "返回个股列表" }}
      />
      <MarketNav />
      <StockDetailContent code={code} />
    </div>
  );
}
