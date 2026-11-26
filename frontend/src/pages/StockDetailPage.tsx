import { PageHeader } from "@/components/layout/page-header";
import { Link, useParams } from "react-router-dom";

import { StockDetailContent } from "@/components/market/stock-detail";
import { Button } from "@/components/ui/button";
import { EmptyState } from "@/components/market/data-state";

/** 个股详情独立页：/market/stock/:code（浏览器后退可回到列表）。 */
export function StockDetailPage() {
  const { code } = useParams<{ code: string }>();

  if (!code) {
    return (
      <div className="space-y-4">
        <PageHeader title="个股详情" back />
        <EmptyState message="缺少股票代码" />
      </div>
    );
  }

  return (
    <div className="space-y-4">
      <PageHeader title="个股详情" back />
      <div className="flex items-center gap-2">
        <Button variant="link" size="sm" asChild>
          <Link to="/market/stocks">个股列表</Link>
        </Button>
      </div>
      <StockDetailContent code={code} />
    </div>
  );
}
