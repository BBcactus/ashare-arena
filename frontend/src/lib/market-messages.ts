/**
 * 行情类 gap / 请求错误的人话翻译（I20）。
 *
 * 后端 gap 是给开发看的诊断文本（接口名、来源、读取失败原因都在里面），
 * 直接贴到页面上既看不懂又泄露实现细节。这里只保留用户需要判断的两件事：
 * - 是没有数据（停牌 / 未开盘 / 数据还没生成），
 * - 还是这次没取到（服务暂时不可用，可以稍后手动刷新）。
 *
 * 约定：这里不承诺自动恢复、不显示倒计时，也不把失败说成「暂无数据」。
 */
export type MarketDataKind =
  | "quote"
  | "stock-list"
  | "depth"
  | "kline"
  | "minute"
  | "profile"
  | "index"
  | "sector"
  | "sector-flow"
  | "flow"
  | "overseas"
  | "relative-strength"
  | "emotion"
  | "candidates"
  | "news"
  | "dragon-tiger"
  | "watchlist"
  | "screen"
  | "screen-live";

const LABEL: Record<MarketDataKind, string> = {
  quote: "行情",
  "stock-list": "个股行情",
  depth: "五档",
  kline: "K 线",
  minute: "分时",
  profile: "资料",
  index: "指数",
  sector: "板块",
  "sector-flow": "板块资金流",
  flow: "资金流",
  overseas: "外盘",
  "relative-strength": "相对强度",
  emotion: "情绪",
  candidates: "候选池",
  news: "资讯",
  "dragon-tiger": "龙虎榜",
  watchlist: "自选",
  screen: "选股结果",
  "screen-live": "盘中突破",
};

const NO_DATA: Record<MarketDataKind, string> = {
  quote: "暂无行情（可能停牌或未开盘）",
  "stock-list": "暂无个股行情",
  depth: "暂无五档盘口（可能停牌或未开盘）",
  kline: "暂无 K 线数据",
  minute: "暂无分时数据",
  profile: "暂无公司资料",
  index: "暂无指数数据",
  sector: "暂无板块数据",
  "sector-flow": "暂无板块资金流数据",
  flow: "暂无板块资金流数据",
  overseas: "暂无外盘数据",
  "relative-strength": "暂无相对强度数据",
  emotion: "暂无情绪数据",
  candidates: "暂无候选，等待盘后打分",
  news: "暂无资讯",
  "dragon-tiger": "暂无龙虎榜数据",
  watchlist: "自选里还没有股票",
  screen: "还没有选股结果",
  "screen-live": "今天还没有盘中突破",
};

/** 有旧数据、只缺一部分时用；不解释缺了哪几行，避免把诊断文本带回页面。 */
const PARTIAL: Record<MarketDataKind, string> = {
  quote: "部分行情暂未更新",
  "stock-list": "部分个股行情暂未更新",
  depth: "部分五档暂未更新",
  kline: "部分 K 线暂未更新",
  minute: "部分分时暂未更新",
  profile: "部分资料暂未更新",
  index: "部分指数暂未更新",
  sector: "部分板块暂未更新",
  "sector-flow": "部分资金流暂未更新",
  flow: "部分资金流暂未更新",
  overseas: "部分外盘暂未更新",
  "relative-strength": "部分相对强度暂未更新",
  emotion: "部分情绪数据暂未更新",
  candidates: "部分候选数据暂未更新",
  news: "部分资讯暂未更新",
  "dragon-tiger": "部分龙虎榜数据暂未更新",
  watchlist: "部分自选股暂未更新",
  screen: "部分选股结果暂未更新",
  "screen-live": "部分盘中突破数据暂未更新",
};

/** 明确是「没有这类数据」的 gap，不当成服务故障。 */
const NO_DATA_GAP =
  /停牌|未开盘|集合竞价|为空|没有实时价|暂无|未发布|未生成|数据不足|覆盖|无\s*[A-Za-z0-9 ]*数据/;
/** 明确是「这次没取到」的 gap。 */
const UNAVAILABLE_GAP =
  /失败|异常|未接线|超时|连接|读取|数据源|不可用|网络|接口/;

export type MarketGapKind = "empty" | "no-data" | "unavailable";

export function classifyMarketGap(gap?: string | null): MarketGapKind {
  if (!gap) return "empty";
  if (NO_DATA_GAP.test(gap)) return "no-data";
  if (UNAVAILABLE_GAP.test(gap)) return "unavailable";
  return "no-data";
}

/** 请求本身失败（HTTP / 网络 / 超时）。不要传原始 error.message。 */
export function marketLoadErrorMessage(kind: MarketDataKind): string {
  return `${LABEL[kind]}加载失败，请稍后重试`;
}

/**
 * 空态文案：有 gap 就按 gap 分类，没有 gap 用该视图的默认空态。
 * `fallback` 用于「筛掉了」这类比「没有数据」更准确的口径（如搜索无匹配）。
 */
export function marketGapMessage(
  kind: MarketDataKind,
  gap?: string | null,
  fallback?: string,
): string {
  if (!gap) return fallback ?? NO_DATA[kind];
  if (classifyMarketGap(gap) === "unavailable") {
    return `${LABEL[kind]}暂时不可用，请稍后重试`;
  }
  return fallback ?? NO_DATA[kind];
}

/** 已经有可渲染的数据、只缺一部分时的轻提示。 */
export function marketPartialMessage(kind: MarketDataKind): string {
  return PARTIAL[kind];
}
