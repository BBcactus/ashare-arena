import { Link, useNavigate, useParams } from "react-router-dom";
import { ArrowLeft } from "lucide-react";

import { StockDetailContent } from "@/components/market/stock-detail";
import { Button } from "@/components/ui/button";
import { EmptyState } from "@/components/market/data-state";

/** 个股详情独立页：/market/stock/:code（浏览器后退可回到列表）。 */
export function StockDetailPage() {
  const { code } = useParams<{ code: string }>();
  const navigate = useNavigate();

  if (!code) {
    return <EmptyState message="缺少股票代码" />;
  }

  return (
    <div className="space-y-4">
      <div className="flex items-center gap-2">
        <Button variant="outline" size="sm" onClick={() => navigate(-1)}>
          <ArrowLeft /> 返回
        </Button>
        <Button variant="link" size="sm" asChild>
          <Link to="/market/stocks">个股列表</Link>
        </Button>
      </div>
      <StockDetailContent code={code} />
    </div>
  );
}
