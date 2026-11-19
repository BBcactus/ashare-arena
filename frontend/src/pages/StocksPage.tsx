import { Link, useNavigate } from "react-router-dom";
import { ArrowLeft } from "lucide-react";

import { StockTable } from "@/components/market/stock-table";
import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";

/** 个股独立页：全量排行 + 点击打开详情。 */
export function StocksPage() {
  const navigate = useNavigate();

  return (
    <div className="space-y-4">
      <Card>
        <CardHeader className="flex flex-row items-center justify-between space-y-0">
          <div>
            <CardTitle>个股行情</CardTitle>
            <CardDescription>按涨跌幅 / 成交额 / 换手率排序，3 秒刷新</CardDescription>
          </div>
          <Button variant="outline" size="sm" asChild>
            <Link to="/market">
              <ArrowLeft /> 返回行情
            </Link>
          </Button>
        </CardHeader>
        <CardContent>
          <StockTable onSelect={(code) => navigate(`/market/stock/${code}`)} />
        </CardContent>
      </Card>
    </div>
  );
}
