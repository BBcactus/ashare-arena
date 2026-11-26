import { ErrorState } from "@/components/market/data-state";
import { Link } from "react-router-dom";
import { useNavigate } from "react-router-dom";

import { AuctionCard } from "@/components/market/auction-card";
import {
  DashboardCard,
  DashboardCardBody,
  DashboardCardHeader,
} from "@/components/market/dashboard-card";
import { EmotionSummary } from "@/components/market/emotion-summary";
import { EmotionTrend } from "@/components/market/emotion-trend";
import { IndexBar } from "@/components/market/index-bar";
import { LeadersCard } from "@/components/market/leaders-card";
import { CapitalLhbCard } from "@/components/market/capital-lhb-card";
import { NewsMiniCard } from "@/components/market/news-mini-card";
import { LimitUpBoard } from "@/components/market/limit-up-board";
import { PoolMiniCard } from "@/components/market/pool-mini-card";
import { SealTrendCard } from "@/components/market/seal-trend-card";
import { SectorFlowBoard } from "@/components/market/sector-flow-board";
import { OverseasCard } from "@/components/market/overseas-card";
import { SectorWaterCard } from "@/components/market/sector-water-card";
import { StockTable } from "@/components/market/stock-table";
import { ThemeCard } from "@/components/market/theme-card";
import { WeatherGrid } from "@/components/market/weather-grid";
import { CardTitle } from "@/components/ui/card";
import {
  useBrokenBoardPool,
  useEmotion,
  useLimitDownPool,
  useLimitUpLadder,
} from "@/lib/queries";

/**
 * 行情首页（盘面 Dashboard，参照 Board 页）：
 * 指数条 → 情绪大卡 → 左 8 栏（梯队/趋势/个股全市场表）→ 右 4 栏（领涨/板块/炸板/跌停）
 * → 底部横排小卡（天气/竞价/板块水位/题材/资金面，自然高度、不出卡内滚动条）。
 */
export function MarketPage() {
  const navigate = useNavigate();
  const openStock = (code: string) => navigate(`/market/stock/${code}`);
  const emotion = useEmotion();
  const ladder = useLimitUpLadder();
  const fact = emotion.data?.fact ?? null;
  const brokenBoard = useBrokenBoardPool();
  const limitDown = useLimitDownPool();
  const ladderDate = ladder.data?.fact?.trade_date;
  const ladderHref = ladderDate
    ? `/market/limit-up?date=${ladderDate}`
    : "/market/limit-up";

  return (
    <div className="space-y-4">
      <IndexBar />
      <OverseasCard />
      {fact ? <WeatherGrid cells={fact.weather} /> : null}
      {emotion.isError ? <ErrorState message={emotion.error.message} onRetry={() => void emotion.refetch()} /> : <EmotionSummary fact={fact} gap={emotion.data?.gap ?? null} />}

      <div className="grid gap-4 lg:grid-cols-12">
        <div className="space-y-4 lg:col-span-8">
          <DashboardCard size="auto">
            <DashboardCardHeader className="flex flex-row items-center justify-between space-y-0">
              <CardTitle className="text-sm">连板梯队</CardTitle>
              <div className="flex items-center gap-3">
                <Link
                  to="/market/candidates"
                  className="text-[11px] text-muted-foreground hover:text-foreground"
                >
                  候选池 ↗
                </Link>
                <Link
                  to={ladderHref}
                  className="text-[11px] text-muted-foreground hover:text-foreground"
                >
                  历史 / 全景 ↗
                </Link>
              </div>
            </DashboardCardHeader>
            <DashboardCardBody scroll={false} className="p-3">
              {ladder.isError ? <ErrorState message={ladder.error.message} onRetry={() => void ladder.refetch()} /> : <LimitUpBoard
                selected={null}
                onSelect={(stock) => openStock(stock.code)}
                data={ladder.data?.fact ?? null}
                isLoading={ladder.isLoading}
                maxStocks={10}
                compact
              />}
            </DashboardCardBody>
          </DashboardCard>

          <div className="grid gap-4 sm:grid-cols-2">
            <EmotionTrend />
            <SealTrendCard />
          </div>

          <div className="grid gap-4 sm:grid-cols-2">
          <PoolMiniCard
            title="炸板股"
            data={brokenBoard.data}
            isLoading={brokenBoard.isLoading}
            error={brokenBoard.error}
            onRetry={() => void brokenBoard.refetch()}
            onSelect={openStock}
            hint={(row) => (row.open_times ? `炸 ${row.open_times} 次` : null)}
          />
          <PoolMiniCard
            title="跌停股"
            data={limitDown.data}
            isLoading={limitDown.isLoading}
            error={limitDown.error}
            onRetry={() => void limitDown.refetch()}
            onSelect={openStock}
            hint={(row) => {
              const days = row.days ?? row.limit_days;
              return days ? `连跌 ${days} 天` : null;
            }}
          />
          </div>
        </div>

        <div className="space-y-4 lg:col-span-4">
          <LeadersCard onSelect={openStock} />
          <NewsMiniCard />
          <DashboardCard size="auto">
            <DashboardCardHeader className="flex flex-row items-center justify-between space-y-0">
              <CardTitle className="text-sm">主线板块</CardTitle>
              <Link
                to="/market/sectors"
                className="text-[11px] text-muted-foreground hover:text-foreground"
              >
                板块全景 ↗
              </Link>
            </DashboardCardHeader>
            <DashboardCardBody className="p-3">
              <SectorFlowBoard compact />
            </DashboardCardBody>
          </DashboardCard>
          <CapitalLhbCard onSelect={openStock} />
        </div>
      </div>

      <div className="grid gap-4 sm:grid-cols-2 xl:grid-cols-3">
        <AuctionCard />
        <SectorWaterCard />
        <ThemeCard />
      </div>

      <DashboardCard size="auto">
        <DashboardCardHeader className="flex flex-row items-center justify-between space-y-0">
          <CardTitle className="text-sm">个股行情</CardTitle>
          <Link
            to="/market/stocks"
            className="text-[11px] text-muted-foreground hover:text-foreground"
          >
            全市场筛选 ↗
          </Link>
        </DashboardCardHeader>
        <DashboardCardBody scroll={false} className="p-3 pt-0">
          <StockTable onSelect={openStock} />
        </DashboardCardBody>
      </DashboardCard>
    </div>
  );
}
