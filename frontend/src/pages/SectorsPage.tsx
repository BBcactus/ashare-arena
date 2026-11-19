import { Link } from "react-router-dom";
import { ArrowLeft } from "lucide-react";

import { SectorFlowBoard } from "@/components/market/sector-flow-board";
import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";

/** 板块独立页：行业板块主力资金流。 */
export function SectorsPage() {
  return (
    <Card>
      <CardHeader className="flex flex-row items-center justify-between space-y-0">
        <div>
          <CardTitle>板块资金</CardTitle>
          <CardDescription>
            行业板块主力净流入；东财不可用时自动降级新浪（无净流入字段）
          </CardDescription>
        </div>
        <Button variant="outline" size="sm" asChild>
          <Link to="/market">
            <ArrowLeft /> 返回行情
          </Link>
        </Button>
      </CardHeader>
      <CardContent>
        <SectorFlowBoard />
      </CardContent>
    </Card>
  );
}
