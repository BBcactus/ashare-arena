/**
 * 盘中箱体突破命中（S3，design §5.4 读路径）。
 *
 * 只走 REST：`GET /api/v1/analysis/screen/live`。与 `screen_query` 的差别在口径——
 * 这里读的是盘中每隔几秒扫描一次写下的**实时快照**（`screen_live_hit`），
 * 不是收盘定格的日线。`as_of` 是那一拍行情的时间，页面必须展示，
 * 否则会把 09:40 的价格当成「现在」，也会把「今天无扫描」误读成「今天没有突破」。
 */
import { useQuery } from "@tanstack/react-query";

import { apiGet } from "@/lib/api";

/** 一次盘中扫描命中的单只股票（字段即 `screen_live_hit` 的行，Decimal 落字符串）。 */
export interface LiveScreenHit {
  trade_date: string;
  pattern: string;
  code: string;
  name: string;
  price: string;
  change_pct: string | null;
  volume_ratio: string | null;
  volume: number | null;
  amount: string | null;
  box_high: string;
  box_low: string | null;
  box_amp: string | null;
  break_pct: string | null;
  is_st: boolean;
  first_seen_at: string;
  last_seen_at: string;
  hit_count: number;
  max_break_pct: string | null;
  max_volume_ratio: string | null;
  as_of: string;
  ingested_at: string;
  event_published_at: string | null;
}

/**
 * 该扫描日的覆盖率：缺数据不当 0，`null` = 该日没有可用的扫描记录。
 * 只有 `requested` 是「请求了多少只」，其余三项是各类缺口计数。
 */
export interface LiveScreenCoverage {
  requested: number | null;
  history_short: number | null;
  failed_batches: number | null;
  price_missing: number | null;
}

export interface LiveScreenPayload {
  trade_date: string | null;
  pattern: string;
  as_of: string | null;
  hits: LiveScreenHit[];
  coverage: LiveScreenCoverage;
}

/** 目前只有箱体突破一个形态（S3 只暴露这一种）。 */
export const LIVE_SCREEN_PATTERN = "box_breakout_20";

/** 单次拉取的命中上限（后端默认与上限都是 200，超过没意义：全市场同时突破不会这么多）。 */
export const LIVE_SCREEN_LIMIT = 200;

/**
 * 盘中突破命中。扫描每 3 秒一拍，页面 30 秒刷一次足够——
 * 再快也只是把同一批 `hit_count` 加一。
 */
export function useLiveScreenHits(limit = LIVE_SCREEN_LIMIT) {
  return useQuery({
    queryKey: ["screen", "live", LIVE_SCREEN_PATTERN, limit],
    queryFn: () =>
      apiGet<LiveScreenPayload>("/analysis/screen/live", {
        pattern: LIVE_SCREEN_PATTERN,
        limit,
      }),
    staleTime: 30_000,
    refetchInterval: 30_000,
    retry: false,
  });
}
