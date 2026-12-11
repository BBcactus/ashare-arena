/**
 * marketdata 查询定义（TanStack Query）。
 * queryKey 约定：['market', resource, ...params]。
 *
 * 轮询一律挂 `useMarketLive()`：盘后（15:05 之后 / 周末）数据已定格，关掉轮询，
 * 打开页面只取一次（item 117：别再「每次打开页面都重新拉」）。
 */
import { keepPreviousData, useQuery } from "@tanstack/react-query";

import { apiGet } from "@/lib/api";
import { toNumber } from "@/lib/format";
import { useMarketLive } from "@/lib/market-clock";
import type {
  BoardHistoryFact,
  Candidate,
  CandidatesFact,
  Depth,
  DragonTigerFact,
  EmotionFact,
  IndexKlineFact,
  IndexSnapshotFact,
  MarketSearchFact,
  NewsFact,
  NewsStatsFact,
  KlineFact,
  MinuteFact,
  StockProfileFact,
  LadderFact,
  LimitUpDatesFact,
  LhbDatesFact,
  LhbDetailRow,
  LhbProfilesFact,
  LhbSeatsFact,
  AuctionBoardFact,
  AuctionProcessFact,
  PoolFact,
  SealFact,
  SectorBoardFact,
  SectorPoolFact,
  SectorProfileFact,
  SectorWaterFact,
  Quote,
  RankingFact,
  RankingSort,
  RelativeStrengthBenchmark,
  RelativeStrengthFact,
  RelativeStrengthRankingFact,
  SectorFlowFact,
  ToolResult,
  ZtPoolFact,
} from "@/lib/types";
import type { QuotesResult } from "@/lib/agent-types";

/** 指数条：6 个 A 股指数（与后端 INDEX_LABELS 一致）。 */
export const INDEX_ITEMS = [
  { key: "sh", label: "上证指数" },
  { key: "sz", label: "深证成指" },
  { key: "cyb", label: "创业板指" },
  { key: "kc50", label: "科创50" },
  { key: "bj50", label: "北证50" },
  { key: "hs300", label: "沪深300" },
] as const;

export type IndexKey = (typeof INDEX_ITEMS)[number]["key"];

/** 个股排行：3s 刷新。 */
export function useRanking(sort: RankingSort, page = 1, pageSize = 20, direction: "asc" | "desc" = "desc") {
  const live = useMarketLive();
  return useQuery({
    queryKey: ["market", "ranking", sort, page, pageSize, direction],
    queryFn: () =>
      apiGet<ToolResult<RankingFact>>("/market/ranking", {
        sort,
        direction,
        page,
        page_size: pageSize,
      }),
    refetchInterval: live ? 3000 : false,
    // 领涨卡与个股表用同一个 key，2s 内重挂载不再重复拉
    staleTime: live ? 2000 : 60_000,
    placeholderData: keepPreviousData,
  });
}

/**
 * 单只个股相对强度：RS 由日线收盘算出，收盘后才变，盘中 60s 一轮足够。
 * 停牌股后端用自己最后一根日线，`stale=true` 时 rank/rs_percentile 为 null。
 */
export function useRelativeStrength(
  code: string | null,
  window = 20,
  benchmark: RelativeStrengthBenchmark = "hs300"
) {
  const live = useMarketLive();
  return useQuery({
    queryKey: ["market", "relative-strength", code, window, benchmark],
    queryFn: () => {
      if (!code) throw new Error("缺少股票代码");
      return apiGet<ToolResult<RelativeStrengthFact>>(
        `/market/relative-strength/${code}`,
        { window, benchmark }
      );
    },
    enabled: Boolean(code),
    refetchInterval: live ? 60_000 : false,
    staleTime: 30_000,
    placeholderData: (previous, query) =>
      query?.queryKey[2] === code ? previous : undefined,
  });
}

/** 相对强度榜：全市场按 RS 排序，服务端分页。 */
export function useRelativeStrengthRanking(
  window = 20,
  benchmark: RelativeStrengthBenchmark = "hs300",
  direction: "asc" | "desc" = "desc",
  page = 1,
  pageSize = 50
) {
  const live = useMarketLive();
  return useQuery({
    queryKey: [
      "market",
      "relative-strength-ranking",
      window,
      benchmark,
      direction,
      page,
      pageSize,
    ],
    queryFn: () =>
      apiGet<ToolResult<RelativeStrengthRankingFact>>(
        "/market/relative-strength-ranking",
        { window, benchmark, direction, page, page_size: pageSize }
      ),
    refetchInterval: live ? 60_000 : false,
    staleTime: 30_000,
    placeholderData: keepPreviousData,
  });
}

/** 指数快照：6 个指数 + 9 个外盘（顶栏与首页共用，10s 刷新）。 */
export function useIndexSnapshot() {
  const live = useMarketLive();
  return useQuery({
    queryKey: ["market", "index-snapshot"],
    queryFn: () => apiGet<ToolResult<IndexSnapshotFact>>("/market/index-snapshot"),
    refetchInterval: live ? 10_000 : false,
    placeholderData: keepPreviousData,
  });
}

/** 个股 + 板块搜索（代码/名称/全拼/首字母）。 */
export function useMarketSearch(q: string, limit = 20) {
  const keyword = q.trim();
  return useQuery({
    queryKey: ["market", "search", keyword, limit],
    queryFn: () =>
      apiGet<ToolResult<MarketSearchFact>>("/market/search", {
        q: keyword,
        limit,
      }),
    enabled: keyword.length > 0,
    placeholderData: keepPreviousData,
    staleTime: 5_000,
  });
}

/** 指数最新两根日 K（用于算涨跌）：3s 刷新。 */
export function useIndexKline(index: IndexKey) {
  const live = useMarketLive();
  return useQuery({
    queryKey: ["market", "index", index, "kline"],
    queryFn: () =>
      apiGet<ToolResult<IndexKlineFact>>(`/market/index/${index}/kline`, {
        period: "1d",
        count: 2,
      }),
    refetchInterval: live ? 3000 : false,
  });
}

/** 指数日线历史（详情页）：按窗口加载，60s 刷新。 */
export function useIndexHistory(index: IndexKey, count = 250, fullHistory = false) {
  const live = useMarketLive();
  return useQuery({
    queryKey: ["market", "index", index, "history", count, fullHistory],
    placeholderData: (previous, query) => query?.queryKey[2] === index ? previous : undefined,
    queryFn: () =>
      apiGet<ToolResult<IndexKlineFact>>(`/market/index/${index}/kline`, {
        period: "1d",
        count,
        full_history: fullHistory || undefined,
      }),
    refetchInterval: live ? 60000 : false,
  });
}

/** 涨停池：10s 刷新。 */
export function useLimitUpPool(page = 1, pageSize = 50) {
  const live = useMarketLive();
  return useQuery({
    queryKey: ["market", "limit-up-pool", page, pageSize],
    queryFn: () =>
      apiGet<ToolResult<ZtPoolFact>>("/market/limit-up-pool", { page, page_size: pageSize }),
    refetchInterval: live ? 10000 : false,
  });
}

/** 炸板池：最新日 10s 刷新；历史日定格不再轮询。`tradeDate` 省略=最新交易日。 */
export function useBrokenBoardPool(tradeDate?: string) {
  const live = useMarketLive();
  return useQuery({
    queryKey: ["market", "broken-board-pool", tradeDate ?? "latest"],
    queryFn: () =>
      apiGet<ToolResult<PoolFact>>(
        "/market/broken-board-pool",
        { page_size: 200, date: tradeDate || undefined }
      ),
    refetchInterval: tradeDate || !live ? false : 10000,
  });
}

/** 跌停池：最新日 10s 刷新；历史日定格不再轮询。`tradeDate` 省略=最新交易日。 */
export function useLimitDownPool(tradeDate?: string) {
  const live = useMarketLive();
  return useQuery({
    queryKey: ["market", "limit-down-pool", tradeDate ?? "latest"],
    queryFn: () =>
      apiGet<ToolResult<PoolFact>>(
        "/market/limit-down-pool",
        { page_size: 200, date: tradeDate || undefined }
      ),
    refetchInterval: tradeDate || !live ? false : 10000,
  });
}

/** 封单走势：30s 刷新。 */
export function useSealSnapshot() {
  const live = useMarketLive();
  return useQuery({
    queryKey: ["market", "seal-snapshot"],
    queryFn: () => apiGet<ToolResult<SealFact>>("/market/seal-snapshot", undefined),
    refetchInterval: live ? 30000 : false,
    staleTime: 15_000,
  });
}

/** 板块水位：60s 刷新。 */
export function useSectorWater(kind = "industry", limit = 8) {
  const live = useMarketLive();
  return useQuery({
    queryKey: ["market", "sector-water", kind, limit],
    queryFn: () =>
      apiGet<ToolResult<SectorWaterFact>>("/market/sector-water", { kind, limit }),
    refetchInterval: live ? 60000 : false,
    staleTime: 30_000,
  });
}

/** 集合竞价全表：30s 刷新（盘后读库稳定）。 */
export function useAuctionBoard(
  page = 1,
  pageSize = 100,
  order: "amount" | "pct" | "desc" = "amount",
  filter: "all" | "limit" | "up3" | "down3" = "all",
  q = ""
) {
  const live = useMarketLive();
  return useQuery({
    queryKey: ["market", "auction-board", page, pageSize, order, filter, q],
    queryFn: () =>
      apiGet<ToolResult<AuctionBoardFact>>("/market/auction-board", {
        page,
        page_size: pageSize,
        order,
        filter,
        q: q || undefined,
      }),
    refetchInterval: live ? 30000 : false,
    staleTime: 15_000,
  });
}

/**
 * 单票竞价过程帧（09:15–09:25）：盘中 15s 刷新，盘后/历史日只取一次。
 * `tradeDate` 省略 = 最新交易日；`code` 为空时不发请求。
 */
export function useAuctionProcess(code: string | null, tradeDate?: string | null) {
  const live = useMarketLive();
  return useQuery({
    queryKey: ["market", "auction-process", code ?? "", tradeDate ?? "latest"],
    queryFn: () =>
      apiGet<ToolResult<AuctionProcessFact>>("/market/auction/process", {
        code: code ?? "",
        trade_date: tradeDate || undefined,
        limit: 200,
      }),
    enabled: Boolean(code),
    refetchInterval: live ? 15000 : false,
    staleTime: live ? 10_000 : 60_000,
  });
}

/** 连板天梯：最新日 10s 刷新；历史日定格不再轮询。`tradeDate` 省略=最新交易日。 */
export function useLimitUpLadder(tradeDate?: string) {
  const live = useMarketLive();
  return useQuery({
    queryKey: ["market", "limit-up-ladder", tradeDate ?? "latest"],
    queryFn: () =>
      apiGet<ToolResult<LadderFact>>(
        "/market/limit-up-ladder",
        tradeDate ? { date: tradeDate } : undefined
      ),
    refetchInterval: tradeDate || !live ? false : 10000,
  });
}

/** 可用交易日（倒序，最新在前）：涨停页日期切换器的上下限。 */
export function useLimitUpDates(limit = 90) {
  return useQuery({
    queryKey: ["market", "limit-up-dates", limit],
    queryFn: () =>
      apiGet<ToolResult<LimitUpDatesFact>>("/market/limit-up/dates", { limit }),
    staleTime: 60_000,
  });
}

/** 龙虎榜：10s 刷新。 */
export function useDragonTiger(page = 1, pageSize = 50) {
  const live = useMarketLive();
  return useQuery({
    queryKey: ["market", "dragon-tiger", page, pageSize],
    queryFn: () =>
      apiGet<ToolResult<DragonTigerFact>>("/market/dragon-tiger", { page, page_size: pageSize }),
    refetchInterval: live ? 10000 : false,
  });
}

/** 龙虎榜明细（按日期，含派生列）。 */
export function useLhbDetail(date?: string) {
  const live = useMarketLive();
  return useQuery({
    queryKey: ["market", "lhb-detail", date ?? "latest"],
    queryFn: () =>
      apiGet<ToolResult<{ trade_date: string; count: number; stocks: LhbDetailRow[]; notes: string[] }>>(
        "/market/lhb/detail",
        date ? { date } : undefined
      ),
    refetchInterval: live ? 10000 : false,
  });
}

/** 龙虎榜日期条：最近 N 个交易日。 */
export function useLhbDates(limit = 12) {
  return useQuery({
    queryKey: ["market", "lhb-dates", limit],
    queryFn: () => apiGet<ToolResult<LhbDatesFact>>("/market/lhb/dates", { limit }),
    staleTime: 60000,
  });
}

/** 活跃席位画像。 */
export function useLhbSeats(limit = 50) {
  return useQuery({
    queryKey: ["market", "lhb-seats", limit],
    queryFn: () => apiGet<ToolResult<LhbSeatsFact>>("/market/lhb/seats", { limit }),
    staleTime: 300000,
  });
}

/** 资金画像（游资别名）。 */
export function useLhbProfiles(limit = 50) {
  return useQuery({
    queryKey: ["market", "lhb-profiles", limit],
    queryFn: () => apiGet<ToolResult<LhbProfilesFact>>("/market/lhb/profiles", { limit }),
    staleTime: 300000,
  });
}

/** 强势股池（冲刺）。 */
export function useSprintPool() {
  const live = useMarketLive();
  return useQuery({
    queryKey: ["market", "sprint-pool"],
    queryFn: () => apiGet<ToolResult<PoolFact>>("/market/sprint-pool", undefined),
    refetchInterval: live ? 10000 : false,
  });
}

/**
 * 板块资金流：盘中 5 分钟一轮。
 *
 * 节奏由数据源决定，不由页面决定：`sector-flow-live` 采集任务本身 300s 拍一次全市场资金流
 * （`backend/app/marketdata/application/sector_flow_local.py`），后端读的是这一拍的内存快照。
 * 前端比它快就是空转（同一拍重复拉），比它慢就会落后一拍——所以跟它对齐到 300s。
 * 盘后整块数据定格，`useMarketLive()` 关掉轮询。
 */
export function useSectorFlow(
  kind: "industry" | "concept" = "industry",
  page = 1,
  pageSize = 50,
  enabled = true,
) {
  const live = useMarketLive();
  return useQuery({
    queryKey: ["market", "sector-flow", kind, page, pageSize],
    queryFn: () =>
      apiGet<ToolResult<SectorFlowFact>>("/market/sector-flow", {
        kind,
        page,
        page_size: pageSize,
      }),
    enabled,
    refetchInterval: live && enabled ? 300_000 : false,
    staleTime: 5_000,
  });
}

/**
 * 板块资金流两端：净流入前 N / 净流出前 N。
 *
 * 后端按 `net_inflow` 降序返回（缺数据的沉底），所以「靠前」就是第一页、「靠后」就是最后一页；
 * 两页都只要 N 条（这里给尾页留 2N 的余量，好让缺资金流的行被过滤掉后仍凑得齐）。
 * `net_inflow=null` 是「上游没有这一行」，不参与排名，也绝不补成 0。
 *
 * 尾页要等首页知道总数后才算得出来，所以先 `enabled: false` 挂着——否则会先按总数未知的
 * 第 1 页拉一次（跟首页同一份数据），之后还多一个常驻轮询的空查询。
 */
export function useSectorFlowEnds(
  kind: "industry" | "concept",
  size = 6,
) {
  const head = useSectorFlow(kind, 1, size);
  const total = head.data?.fact?.count ?? 0;
  const tailSize = size * 2;
  const tailPage = Math.max(1, Math.ceil(total / tailSize));
  const tail = useSectorFlow(kind, tailPage, tailSize, total > 0);

  const inflow = (head.data?.fact?.sectors ?? [])
    .filter((row) => toNumber(row.net_inflow) !== null)
    .slice(0, size);
  const outflow = (tail.data?.fact?.sectors ?? [])
    .filter((row) => toNumber(row.net_inflow) !== null)
    .slice(-size)
    .reverse();

  return {
    fact: head.data?.fact ?? null,
    asOf: head.data?.as_of ?? null,
    inflow,
    outflow,
    isLoading: head.isLoading || tail.isLoading,
    isError: head.isError || tail.isError,
    error: head.error ?? tail.error,
    refetch: () => Promise.all([head.refetch(), tail.refetch()]),
  };
}

/* -------------------- 个股详情（现价与五档 5 秒一轮，K 线按需） -------------------- */

export function useQuote(code: string | null) {
  const live = useMarketLive();
  return useQuery({
    queryKey: ["market", "quote", code],
    queryFn: () => {
      if (!code) throw new Error("缺少股票代码");
      return apiGet<ToolResult<Quote>>(`/market/quote/${code}`);
    },
    enabled: Boolean(code),
    refetchInterval: live ? 5000 : false,
    refetchIntervalInBackground: false,
  });
}

/** 买卖五档：5 秒一轮（腾讯源内部 1s 防抖；盘后走库基本不变）。 */
export function useDepth(code: string | null) {
  const live = useMarketLive();
  return useQuery({
    queryKey: ["market", "depth", code],
    queryFn: () => {
      if (!code) throw new Error("缺少股票代码");
      return apiGet<ToolResult<Depth>>(`/market/depth/${code}`);
    },
    enabled: Boolean(code),
    refetchInterval: live ? 5000 : false,
    refetchIntervalInBackground: false,
    placeholderData: keepPreviousData,
  });
}

export function useStockKline(
  code: string | null,
  period: "1d" | "1w" | "1m" = "1d",
  count = 120,
  fullHistory = false,
) {
  const live = useMarketLive();
  return useQuery({
    queryKey: ["market", "kline", code, period, "qfq", count, fullHistory],
    queryFn: () => {
      if (!code) throw new Error("缺少股票代码");
      return apiGet<ToolResult<KlineFact>>(`/market/kline/${code}`, {
        period,
        count,
        full_history: fullHistory || undefined,
        adjust: "qfq",
      });
    },
    placeholderData: (previous, query) => query?.queryKey[2] === code && query?.queryKey[3] === period ? previous : undefined,
    enabled: Boolean(code),
    refetchInterval: live ? 30_000 : false,
    staleTime: 30_000,
  });
}

/**
 * 个股分时：不传 `tradeDate` = 当日（走实时 1 分钟线，盘中 30 秒一轮）；
 * 传历史日 = 读库（`kline_minute` 基本不变，不轮询）。
 */
export function useStockMinute(code: string | null, tradeDate?: string | null) {
  const live = useMarketLive();
  return useQuery({
    queryKey: ["market", "minute", code, tradeDate ?? "today"],
    queryFn: () => {
      if (!code) throw new Error("缺少股票代码");
      return apiGet<ToolResult<MinuteFact>>(`/market/minute/${code}`, {
        trade_date: tradeDate ?? undefined,
      });
    },
    enabled: Boolean(code),
    refetchInterval: tradeDate || !live ? false : 30_000,
    refetchIntervalInBackground: false,
    placeholderData: keepPreviousData,
  });
}

/** 个股详情聚合（行情 + 估值/资金 + 涨停/龙虎榜身份）。 */
export function useStockProfile(code: string | null) {
  const live = useMarketLive();
  return useQuery({
    queryKey: ["market", "profile", code],
    queryFn: () => {
      if (!code) throw new Error("缺少股票代码");
      return apiGet<ToolResult<StockProfileFact>>(
        `/market/stock/${code}/profile`
      );
    },
    enabled: Boolean(code),
    refetchInterval: live ? 5000 : false,
  });
}

/** 盘面情绪：盘中 3s 刷新（三池是实时快照，盘后走库）。 */
export function useBoardHistory(days = 30) {
  const live = useMarketLive();
  return useQuery({
    queryKey: ["market", "board-history", days],
    queryFn: () => apiGet<ToolResult<BoardHistoryFact>>("/market/board-history", { days }),
    refetchInterval: live ? 30_000 : false,
  });
}

export function useEmotion(tradeDate?: string) {
  const live = useMarketLive();
  return useQuery({
    queryKey: ["market", "emotion", tradeDate ?? "latest"],
    queryFn: () =>
      apiGet<ToolResult<EmotionFact>>(
        "/market/emotion",
        tradeDate ? { date: tradeDate } : undefined
      ),
    refetchInterval: tradeDate || !live ? false : 3000,
    staleTime: 3000,
  });
}

/** 板块榜（本地库）：成交额占比 + 水位 + 分位，带分页。 */
export function useSectorBoard(
  kind: string,
  page: number,
  pageSize: number,
  sort: string,
  q?: string,
) {
  const live = useMarketLive();
  return useQuery({
    queryKey: ["market", "sector-board", kind, page, pageSize, sort, q ?? ""],
    queryFn: () =>
      apiGet<ToolResult<SectorBoardFact>>("/market/sector-board", {
        kind,
        page,
        page_size: pageSize,
        sort,
        ...(q ? { q } : {}),
      }),
    refetchInterval: live ? 60000 : false,
    staleTime: 30_000,
    placeholderData: keepPreviousData,
  });
}

/** 板块资金池：最新资金流日的主力净流入/净流出榜。 */
export function useSectorPool(kind = "industry", limit = 6) {
  const live = useMarketLive();
  return useQuery({
    queryKey: ["market", "sector-pool", kind, limit],
    queryFn: () =>
      apiGet<ToolResult<SectorPoolFact>>("/market/sector-pool", { kind, limit }),
    refetchInterval: live ? 60000 : false,
  });
}

/** 板块详情：概况 + 近 N 日占比曲线 + 资金曲线 + 成分股。 */
/** 成分股批量行情（最多 50 只，交易时段 5s）。详情打开才拉，盘后直接读库里的日线字段。 */
export function useSectorMemberQuotes(codes: string[]) {
  const live = useMarketLive();
  const batch = codes.slice(0, 50);
  return useQuery({
    queryKey: ["market", "sector-member-quotes", batch.join(",")],
    queryFn: () =>
      apiGet<QuotesResult>("/market/quotes", { codes: batch.join(",") }),
    enabled: live && batch.length > 0,
    refetchInterval: 5000,
    staleTime: 3000,
  });
}

export function useSectorProfile(code: string | null, days = 60) {
  const live = useMarketLive();
  return useQuery({
    queryKey: ["market", "sector-profile", code, days],
    queryFn: () =>
      apiGet<ToolResult<SectorProfileFact>>(`/market/sector/${code}/profile`, { days }),
    enabled: Boolean(code),
    refetchInterval: live ? 60000 : false,
  });
}

/** 资讯流查询参数（url query 同名，`date` 给了就忽略 `days`）。 */
export interface NewsQuery {
  q?: string;
  source?: string;
  /** 题材名（`topics.sectors[].name`），与 source / q 是 AND。 */
  topic?: string;
  days?: number;
  date?: string;
  page?: number;
  pageSize?: number;
}

/**
 * 资讯流：三源同题去重后按发布时间倒序，60s 刷新。
 * 搜索/日期/来源/题材走后端，分页在去重结果上做（`total`/`total_pages` 跨页不重不漏）。
 */
export function useNewsList(params: NewsQuery = {}) {
  const {
    q = "",
    source = "",
    topic = "",
    days = 0,
    date = "",
    page = 1,
    pageSize = 20,
  } = params;
  const keyword = q.trim();
  const sector = topic.trim();
  return useQuery({
    queryKey: [
      "market",
      "news",
      source,
      sector,
      keyword,
      days,
      date,
      page,
      pageSize,
    ],
    queryFn: () =>
      apiGet<ToolResult<NewsFact>>("/market/news", {
        source: source || undefined,
        topic: sector || undefined,
        q: keyword || undefined,
        days,
        date: date || undefined,
        page,
        page_size: pageSize,
      }),
    refetchInterval: 60_000,
    staleTime: 30_000,
    placeholderData: keepPreviousData,
  });
}

/** 兼容旧调用（行情页资讯小卡）：最近 N 条。 */
export function useNews(source = "", limit = 100) {
  return useNewsList({ source, pageSize: limit });
}

/**
 * 资讯全量统计（原始口径，不去重）：总数 / 分源 / 分天 / 题材榜，60s 刷新。
 *
 * `source` 透传给后端，只收窄题材榜（切媒体时题材分布跟着变）；
 * 总数 / 分源 / 分天始终是全量口径，不因 `source` 归零。
 * 刻意不接受 `topic`：题材榜是聚合结果，选了题材不应把它自己筛掉。
 */
export function useNewsStats(
  params: Omit<NewsQuery, "page" | "pageSize" | "topic"> = {}
) {
  const { q = "", source = "", days = 0, date = "" } = params;
  const keyword = q.trim();
  return useQuery({
    queryKey: ["market", "news-stats", source, keyword, days, date],
    queryFn: () =>
      apiGet<ToolResult<NewsStatsFact>>("/market/news/stats", {
        source: source || undefined,
        q: keyword || undefined,
        days,
        date: date || undefined,
      }),
    refetchInterval: 60_000,
    staleTime: 30_000,
  });
}

/* ---------------- 龙头识别打分卡（analysis/candidates） ---------------- */

/**
 * 候选池：默认取最近交易日。
 *
 * 盘后 15:05 才打分，未生成时后端返回 `fact=null` + `gap` 说明（不是错误），
 * 页面照常渲染空态即可。
 */
export function useCandidates(tradeDate?: string, role?: string) {
  return useQuery({
    queryKey: ["analysis", "candidates", tradeDate ?? "latest", role ?? "all"],
    queryFn: () =>
      apiGet<ToolResult<CandidatesFact>>("/analysis/candidates", {
        trade_date: tradeDate || undefined,
        role: role || undefined,
      }),
    refetchInterval: 60_000,
    staleTime: 30_000,
    placeholderData: keepPreviousData,
  });
}

/** 单只候选的完整打分（列表已带 dims/reasons，切交易日时用它兜底）。 */
export function useCandidateDetail(code: string | null, tradeDate?: string) {
  return useQuery({
    queryKey: ["analysis", "candidate", code, tradeDate ?? "latest"],
    queryFn: () =>
      apiGet<ToolResult<Candidate>>(`/analysis/candidates/${code}`, {
        trade_date: tradeDate || undefined,
      }),
    enabled: Boolean(code),
    staleTime: 30_000,
  });
}


export function useStockFiveDayMinute(code: string | null, dates: string[]) {
  const live = useMarketLive();
  return useQuery({ queryKey: ["market", "minute-five-days", code, dates], enabled: !!code && dates.length > 0, refetchInterval: live ? 30_000 : false, queryFn: async () => {
    const responses = await Promise.all(dates.map((day) => apiGet<ToolResult<MinuteFact>>(`/market/minute/${code}`, { trade_date: day })));
    const facts = responses.flatMap((response) => response.fact ? [response.fact] : []);
    const bars = facts.flatMap((fact) => fact.bars).sort((a, b) => a.bar_time.localeCompare(b.bar_time));
    return { ...responses[responses.length - 1], fact: facts.length ? { ...facts[facts.length - 1], prev_close: facts[0].prev_close, bars } : null, gap: responses.some((response) => !response.fact?.bars.length) ? "部分交易日暂无分时数据" : null };
  } });
}
