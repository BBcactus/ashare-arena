import { Link, useNavigate } from "react-router-dom";
import { ArrowUpRight } from "lucide-react";

import { CapitalCard } from "@/components/market/capital-card";
import { DragonTigerTable } from "@/components/market/dragon-tiger-table";
import { EmotionSummary } from "@/components/market/emotion-summary";
import { EmotionTrend } from "@/components/market/emotion-trend";
import { IndexBar } from "@/components/market/index-bar";
import { LeadersCard } from "@/components/market/leaders-card";
import { LimitUpLadder } from "@/components/market/limit-up-ladder";
import { LimitUpPoolTable } from "@/components/market/limit-up-pool-table";
import { SectorFlowBoard } from "@/components/market/sector-flow-board";
import { StockTable } from "@/components/market/stock-table";
import { SealTrendCard } from "@/components/market/seal-trend-card";
import { SectorWaterCard } from "@/components/market/sector-water-card";
import { PoolMiniCard } from "@/components/market/pool-mini-card";
import { ThemeCard } from "@/components/market/theme-card";
import { WeatherGrid } from "@/components/market/weather-grid";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { useBrokenBoardPool, useEmotion, useLimitDownPool } from "@/lib/queries";

function FullPageLink({ to }: { to: string }) {
  return (
    <Button variant="link" size="sm" asChild className="h-auto px-0">
      <Link to={to}>
        查看全部 <ArrowUpRight />
      </Link>
    </Button>
  );
}

/**
 * 行情首页（盘面 Dashboard，参照龙头战法 Board 页）：
 * 指数条 → 情绪大卡 → 左 8 栏（连板梯队 + 个股/池子/龙虎榜/板块表）→ 右 4 栏（天气/领涨/板块资金）。
 */
export function MarketPage() {
  const navigate = useNavigate();
  const openStock = (code: string) => navigate(`/market/stock/${code}`);
  const emotion = useEmotion();
  const fact = emotion.data?.fact ?? null;
  const brokenBoard = useBrokenBoardPool();
  const limitDown = useLimitDownPool();

  return (
    <div className="space-y-4">
      <IndexBar />
      <EmotionSummary fact={fact} gap={emotion.data?.gap ?? null} />

      <div className="grid gap-4 lg:grid-cols-12">
        <div className="space-y-4 lg:col-span-8">
          <Card>
            <CardHeader className="flex-row items-center justify-between space-y-0 pb-2">
              <CardTitle className="text-sm">连板梯队</CardTitle>
              <FullPageLink to="/market/limit-up" />
            </CardHeader>
            <CardContent className="p-3 pt-0">
              <LimitUpLadder onSelect={openStock} />
            </CardContent>
          </Card>

          <EmotionTrend />
          <SealTrendCard />

          <Card>
            <CardContent className="p-3 sm:p-4">
              <Tabs defaultValue="stocks">
                <div className="flex items-center justify-between gap-2">
                  <TabsList className="grid w-full max-w-md grid-cols-4">
                    <TabsTrigger value="stocks">个股</TabsTrigger>
                    <TabsTrigger value="limit-up">涨停池</TabsTrigger>
                    <TabsTrigger value="dragon-tiger">龙虎榜</TabsTrigger>
                    <TabsTrigger value="sector-flow">板块资金</TabsTrigger>
                  </TabsList>
                </div>

                <TabsContent value="stocks" className="mt-3">
                  <div className="mb-2 flex justify-end">
                    <FullPageLink to="/market/stocks" />
                  </div>
                  <StockTable onSelect={openStock} />
                </TabsContent>
                <TabsContent value="limit-up" className="mt-3">
                  <div className="mb-2 flex justify-end">
                    <FullPageLink to="/market/limit-up" />
                  </div>
                  <LimitUpPoolTable />
                </TabsContent>
                <TabsContent value="dragon-tiger" className="mt-3">
                  <div className="mb-2 flex justify-end">
                    <FullPageLink to="/market/dragon-tiger" />
                  </div>
                  <DragonTigerTable />
                </TabsContent>
                <TabsContent value="sector-flow" className="mt-3">
                  <div className="mb-2 flex justify-end">
                    <FullPageLink to="/market/sectors" />
                  </div>
                  <SectorFlowBoard />
                </TabsContent>
              </Tabs>
            </CardContent>
          </Card>
        </div>

        <div className="space-y-4 lg:col-span-4">
          {fact ? <WeatherGrid cells={fact.weather} /> : null}
          <LeadersCard onSelect={openStock} />
          <Card>
            <CardHeader className="flex-row items-center justify-between space-y-0 pb-2">
              <CardTitle className="text-sm">主线板块</CardTitle>
              <FullPageLink to="/market/sectors" />
            </CardHeader>
            <CardContent className="max-h-[360px] overflow-auto p-3 pt-0">
              <SectorFlowBoard />
            </CardContent>
          </Card>
          <PoolMiniCard
            title="炸板股"
            data={brokenBoard.data}
            isLoading={brokenBoard.isLoading}
            onSelect={openStock}
            hint={(row) => (row.open_times ? `炸 ${row.open_times} 次` : null)}
          />
          <PoolMiniCard
            title="跌停股"
            data={limitDown.data}
            isLoading={limitDown.isLoading}
            onSelect={openStock}
            hint={(row) => {
              const days = row.days ?? row.limit_days
              return days ? `连跌 ${days} 天` : null
            }}
          />
          <SectorWaterCard />
          <ThemeCard />
          <CapitalCard />
        </div>
      </div>
    </div>
  );
}
