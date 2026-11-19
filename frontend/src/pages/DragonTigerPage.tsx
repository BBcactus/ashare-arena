import { Link } from "react-router-dom";
import { ArrowLeft } from "lucide-react";

import { DragonTigerTable } from "@/components/market/dragon-tiger-table";
import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";

/** 龙虎榜独立页：16:00 后公布当日榜单。 */
export function DragonTigerPage() {
  return (
    <Card>
      <CardHeader className="flex flex-row items-center justify-between space-y-0">
        <div>
          <CardTitle>龙虎榜</CardTitle>
          <CardDescription>营业部 / 机构席位买卖明细，16:00 后公布</CardDescription>
        </div>
        <Button variant="outline" size="sm" asChild>
          <Link to="/market">
            <ArrowLeft /> 返回行情
          </Link>
        </Button>
      </CardHeader>
      <CardContent>
        <DragonTigerTable />
      </CardContent>
    </Card>
  );
}
