import { useNavigate } from "react-router-dom";

import { AuctionCard } from "@/components/market/auction-card";
import { CapitalCard } from "@/components/market/capital-card";
import {
  DashboardCard,
  DashboardCardBody,
  DashboardCardHeader,
} from "@/components/market/dashboard-card";
import { DragonTigerTable } from "@/components/market/dragon-tiger-table";
import { EmotionSummary } from "@/components/market/emotion-summary";
import { EmotionTrend } from "@/components/market/emotion-trend";
import { IndexBar } from "@/components/market/index-bar";
import { LeadersCard } from "@/components/market/leaders-card";
import { LimitUpLadder } from "@/components/market/limit-up-ladder";
import { LimitUpPoolTable } from "@/components/market/limit-up-pool-table";
import { PoolMiniCard } from "@/components/market/pool-mini-card";
import { SealTrendCard } from "@/components/market/seal-trend-card";
import { SectorFlowBoard } from "@/components/market/sector-flow-board";
import { SectorWaterCard } from "@/components/market/sector-water-card";
import { StockTable } from "@/components/market/stock-table";
import { ThemeCard } from "@/components/market/theme-card";
import { WeatherGrid } from "@/components/market/weather-grid";
import { CardTitle } from "@/components/ui/card";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { useBrokenBoardPool, useEmotion, useLimitDownPool } from "@/lib/queries";

/**
 * 行情首页（盘面 Dashboard，参照龙头战法 Board 页）：
 * 指数条 → 情绪大卡 → 左 8 栏（梯队/趋势/表格）→ 右 4 栏（天气/竞价/领涨/板块/池子/题材/资金）。
 * 桌面（≥900px）每张卡固定高度、内容在卡内滚动；窄屏自然高度堆叠。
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
          <DashboardCard size="lg">
            <DashboardCardHeader className="flex flex-row items-center justify-between space-y-0">
              <CardTitle className="text-sm">连板梯队</CardTitle>
              <span className="text-[11px] text-muted-foreground">
                {fact?.trade_date ?? "-"} · 最高 {fact?.max_board ?? "-"} 板
              </span>
            </DashboardCardHeader>
            <DashboardCardBody className="p-3">
              <LimitUpLadder onSelect={openStock} />
            </DashboardCardBody>
          </DashboardCard>

          <EmotionTrend />
          <SealTrendCard />

          <DashboardCard size="xl">
            <Tabs defaultValue="stocks" className="flex min-h-0 flex-1 flex-col">
              <DashboardCardHeader className="flex flex-row items-center justify-between gap-2">
                <TabsList className="grid w-full max-w-md grid-cols-4">
                  <TabsTrigger value="stocks">个股</TabsTrigger>
                  <TabsTrigger value="limit-up">涨停池</TabsTrigger>
                  <TabsTrigger value="dragon-tiger">龙虎榜</TabsTrigger>
                  <TabsTrigger value="sector-flow">板块资金</TabsTrigger>
                </TabsList>
              </DashboardCardHeader>
              <DashboardCardBody className="flex flex-col p-3 pt-0">
                <TabsContent value="stocks" className="mt-2 min-h-0 flex-1">
                  <StockTable onSelect={openStock} />
                </TabsContent>
                <TabsContent value="limit-up" className="mt-2 min-h-0 flex-1">
                  <LimitUpPoolTable />
                </TabsContent>
                <TabsContent value="dragon-tiger" className="mt-2 min-h-0 flex-1">
                  <DragonTigerTable />
                </TabsContent>
                <TabsContent value="sector-flow" className="mt-2 min-h-0 flex-1">
                  <SectorFlowBoard />
                </TabsContent>
              </DashboardCardBody>
            </Tabs>
          </DashboardCard>
        </div>

        <div className="space-y-4 lg:col-span-4">
          {fact ? <WeatherGrid cells={fact.weather} /> : null}
          <AuctionCard />
          <LeadersCard onSelect={openStock} />
          <DashboardCard size="md">
            <DashboardCardHeader className="flex flex-row items-center justify-between space-y-0">
              <CardTitle className="text-sm">主线板块</CardTitle>
              <span className="text-[11px] text-muted-foreground">主力净流入</span>
            </DashboardCardHeader>
            <DashboardCardBody className="p-3">
              <SectorFlowBoard compact />
            </DashboardCardBody>
          </DashboardCard>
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
              const days = row.days ?? row.limit_days;
              return days ? `连跌 ${days} 天` : null;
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
