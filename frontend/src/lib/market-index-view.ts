import type {
  MarketIndexGroup,
  MarketIndexItem,
  MarketIndexMinuteFact,
} from "@/lib/market-index-api";

const GROUP_ORDER = ["cn", "hk", "global", "futures_fx"] as const;
const GROUP_LABELS: Record<(typeof GROUP_ORDER)[number], string> = {
  cn: "中国指数",
  hk: "港股指数",
  global: "海外指数",
  futures_fx: "期货·汇率",
};

export function orderedIndexGroups(groups: MarketIndexGroup[]): MarketIndexGroup[] {
  return GROUP_ORDER.flatMap((key) => {
    const group = groups.find((candidate) => candidate.group === key);
    return group ? [{ ...group, label: GROUP_LABELS[key] }] : [];
  });
}

export function indexQuote(item: MarketIndexItem): {
  price: number | null;
  change: number | null;
  changePct: number | null;
} {
  return item.available
    ? { price: item.price, change: item.change, changePct: item.change_pct }
    : { price: null, change: null, changePct: null };
}

export function minuteUnavailableMessage(
  fact: MarketIndexMinuteFact | null | undefined,
  gap: string | null | undefined,
  chart: string | undefined
): string | null {
  if (fact?.bars.length) return null;
  if (gap?.includes("只提供日线") || chart === "daily") return "该品类只提供日线";
  return gap || "暂无该指数分时数据";
}
