import { useState } from "react";
import { Link } from "react-router-dom";
import { ArrowLeft } from "lucide-react";

import { LimitUpLadder } from "@/components/market/limit-up-ladder";
import { LimitUpPoolTable } from "@/components/market/limit-up-pool-table";
import { StockDetail } from "@/components/market/stock-detail";
import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";

/** 涨停独立页：连板天梯 + 涨停池明细。 */
export function LimitUpPage() {
  const [selectedCode, setSelectedCode] = useState<string | null>(null);

  return (
    <div className="space-y-4">
      <Card>
        <CardHeader className="flex flex-row items-center justify-between space-y-0">
          <div>
            <CardTitle>涨停</CardTitle>
            <CardDescription>连板天梯与涨停池，15:05 后定格为终值</CardDescription>
          </div>
          <Button variant="outline" size="sm" asChild>
            <Link to="/market">
              <ArrowLeft /> 返回行情
            </Link>
          </Button>
        </CardHeader>
        <CardContent>
          <Tabs defaultValue="ladder">
            <TabsList className="grid w-full grid-cols-2">
              <TabsTrigger value="ladder">连板天梯</TabsTrigger>
              <TabsTrigger value="pool">涨停池</TabsTrigger>
            </TabsList>
            <TabsContent value="ladder" className="mt-4">
              <LimitUpLadder onSelect={setSelectedCode} />
            </TabsContent>
            <TabsContent value="pool" className="mt-4">
              <LimitUpPoolTable />
            </TabsContent>
          </Tabs>
        </CardContent>
      </Card>

      <StockDetail
        code={selectedCode}
        open={selectedCode !== null}
        onOpenChange={(open) => {
          if (!open) setSelectedCode(null);
        }}
      />
    </div>
  );
}
