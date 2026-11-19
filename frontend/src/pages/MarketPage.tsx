import { useState } from "react";

import { DragonTigerTable } from "@/components/market/dragon-tiger-table";
import { IndexBar } from "@/components/market/index-bar";
import { LimitUpPoolTable } from "@/components/market/limit-up-pool-table";
import { SectorFlowBoard } from "@/components/market/sector-flow-board";
import { StockDetail } from "@/components/market/stock-detail";
import { StockTable } from "@/components/market/stock-table";
import { Card, CardContent } from "@/components/ui/card";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";

export function MarketPage() {
  const [selectedCode, setSelectedCode] = useState<string | null>(null);

  return (
    <div className="space-y-4">
      <IndexBar />

      <Card>
        <CardContent className="p-3 sm:p-4">
          <Tabs defaultValue="stocks">
            <TabsList className="grid w-full grid-cols-4">
              <TabsTrigger value="stocks">个股</TabsTrigger>
              <TabsTrigger value="limit-up">涨停池</TabsTrigger>
              <TabsTrigger value="dragon-tiger">龙虎榜</TabsTrigger>
              <TabsTrigger value="sector-flow">板块资金</TabsTrigger>
            </TabsList>

            <TabsContent value="stocks" className="mt-4">
              <StockTable onSelect={setSelectedCode} />
            </TabsContent>
            <TabsContent value="limit-up" className="mt-4">
              <LimitUpPoolTable />
            </TabsContent>
            <TabsContent value="dragon-tiger" className="mt-4">
              <DragonTigerTable />
            </TabsContent>
            <TabsContent value="sector-flow" className="mt-4">
              <SectorFlowBoard />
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
