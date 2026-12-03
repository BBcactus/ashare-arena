import { useQuery } from "@tanstack/react-query";

import { apiGet } from "@/lib/api";
import { useMarketLive } from "@/lib/market-clock";
import type { ToolResult } from "@/lib/types";

export type MarketIndexGroupKey = "cn" | "hk" | "global" | "futures_fx";
export type MarketIndexChart = "minute" | "daily";

export interface MarketIndexItem {
  key: string;
  name: string;
  secid: string;
  market?: string;
  groups?: MarketIndexGroupKey[];
  currency?: string | null;
  chart: MarketIndexChart;
  series?: string | null;
  available: boolean;
  price: number | null;
  change: number | null;
  change_pct: number | null;
  trade_date: string | null;
  as_of: string | null;
  final?: boolean;
  stale: boolean;
  continuous?: boolean;
  gap?: string | null;
}

export interface MarketIndexGroup {
  group: MarketIndexGroupKey;
  label: string;
  items: MarketIndexItem[];
}

export interface MarketIndexesFact {
  trade_date: string | null;
  session: string | null;
  groups: MarketIndexGroup[];
}

export interface MarketIndexKlineBar {
  trade_date: string;
  open: number | string;
  high: number | string;
  low: number | string;
  close: number | string;
  volume: number;
  amount: number | string | null;
  as_of?: string;
  ingested_at?: string;
  source?: string;
  is_final?: boolean;
}

export interface MarketIndexKlineFact {
  key: string;
  name: string;
  market: string;
  chart: MarketIndexChart;
  bars: MarketIndexKlineBar[];
  source?: string;
  synced_at?: string | null;
}

export interface MarketIndexMinuteBar {
  bar_time: string;
  open: number | string;
  high: number | string;
  low: number | string;
  close: number | string;
  volume: number;
  amount: number | string | null;
}

export interface MarketIndexMinuteFact {
  index: string;
  name: string;
  trade_date: string | null;
  granularity?: number;
  klt?: number;
  bars: MarketIndexMinuteBar[];
  prev_close: number | string | null;
  is_final?: boolean;
  source?: string;
}

export interface MarketSessionFact {
  session_label?: string;
  session?: string;
  is_trading_day: boolean;
  holiday?: string | null;
  now_text?: string;
}

export function useMarketIndexes() {
  return useQuery({
    queryKey: ["market", "indexes"],
    queryFn: () => apiGet<ToolResult<MarketIndexesFact>>("/market/indexes"),
    staleTime: 8_000,
    refetchInterval: 10_000,
  });
}

export function useMarketIndexKline(key: string, count = 250, fullHistory = false) {
  const live = useMarketLive();
  return useQuery({
    queryKey: ["market", "index", key, "daily", count, fullHistory],
    placeholderData: (previous, query) => query?.queryKey[2] === key ? previous : undefined,
    queryFn: () =>
      apiGet<ToolResult<MarketIndexKlineFact>>(
        `/market/index/${encodeURIComponent(key)}/kline`,
        { count, full_history: fullHistory || undefined },
      ),
    enabled: Boolean(key),
    staleTime: 30_000,
    refetchInterval: live ? 30_000 : false,
  });
}

export function useMarketIndexMinute(key: string, granularity: 1 | 5) {
  const live = useMarketLive();
  return useQuery({
    queryKey: ["market", "index", key, "minute", granularity],
    queryFn: () =>
      apiGet<ToolResult<MarketIndexMinuteFact>>(
        `/market/index/${encodeURIComponent(key)}/minute`,
        { granularity },
      ),
    enabled: Boolean(key),
    staleTime: 15_000,
    refetchInterval: live ? 15_000 : false,
  });
}

export function useMarketSession() {
  return useQuery({
    queryKey: ["market", "session"],
    queryFn: () => apiGet<ToolResult<MarketSessionFact>>("/market/session"),
    staleTime: 60_000,
  });
}
