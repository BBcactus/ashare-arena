/**
 * agent 详情页的 tab 结构与 URL 解析（单一来源）。
 *
 * item 126 把内容 tab 从 8 个收到 3 个（概览 / 动态 / 记忆），item 111 加回「任务」，订阅、接入、边界、
 * 危险操作搬进页头齿轮抽屉。TabsTrigger、`?tab=` 白名单、旧链接重定向都从这里
 * 生成——别再在页面里手写一份数组，否则又会出现「有按钮、没白名单」的分叉。
 */

export const AGENT_TABS = [
  { value: "overview", label: "概览" },
  { value: "dynamic", label: "动态" },
  { value: "memory", label: "记忆" },
  { value: "tasks", label: "任务" },
  { value: "outputs", label: "产出" },
] as const;

export type AgentTab = (typeof AGENT_TABS)[number]["value"];

/** 「动态」的筛选：一行是一轮唤醒，按这一轮做了什么收窄。 */
export const DYNAMIC_FILTERS = [
  { value: "all", label: "全部" },
  { value: "notes", label: "有判断" },
  { value: "actions", label: "有动手" },
  { value: "scheduled", label: "有排程" },
  { value: "error", label: "异常" },
] as const;

export type DynamicFilter = (typeof DYNAMIC_FILTERS)[number]["value"];

export const DYNAMIC_VIEWS = ["list", "calendar"] as const;
export type DynamicView = (typeof DYNAMIC_VIEWS)[number];

/** 旧 tab 的新落点；`openSettings` 表示顺手拉开齿轮抽屉，不让旧书签失灵。 */
export interface LegacyAgentTab {
  tab: AgentTab;
  view?: DynamicView;
  filter?: DynamicFilter;
  openSettings?: boolean;
}

const LEGACY_AGENT_TABS: Record<string, LegacyAgentTab> = {
  events: { tab: "dynamic" },
  actions: { tab: "dynamic" },
  notes: { tab: "dynamic", filter: "notes" },
  calendar: { tab: "dynamic", view: "calendar" },
  subscription: { tab: "overview", openSettings: true },
  manage: { tab: "overview", openSettings: true },
};

export function resolveAgentTab(raw: string | null | undefined): AgentTab {
  const match = AGENT_TABS.find((item) => item.value === raw);
  if (match) return match.value;
  return raw ? LEGACY_AGENT_TABS[raw]?.tab ?? "overview" : "overview";
}

/** 旧链接需要改写 URL 时返回落点；已经是新结构则返回 null（不再碰历史）。 */
export function legacyAgentTabRedirect(
  raw: string | null | undefined
): LegacyAgentTab | null {
  return raw ? LEGACY_AGENT_TABS[raw] ?? null : null;
}

/**
 * 旧链接 → 新 search params。调用方 `setSearchParams(next, { replace: true })`，
 * 不往历史里塞一跳；`tab=overview` 时删掉 tab，保持概览链接干净。
 */
export function legacyAgentSearchParams(
  current: URLSearchParams,
  legacy: LegacyAgentTab
): URLSearchParams {
  const next = new URLSearchParams(current);
  if (legacy.tab === "overview") next.delete("tab");
  else next.set("tab", legacy.tab);
  if (legacy.view) next.set("view", legacy.view);
  else next.delete("view");
  if (legacy.filter) next.set("filter", legacy.filter);
  else next.delete("filter");
  return next;
}

export function resolveDynamicView(
  raw: string | null | undefined
): DynamicView {
  return raw === "calendar" ? "calendar" : "list";
}

export function resolveDynamicFilter(
  raw: string | null | undefined
): DynamicFilter {
  const match = DYNAMIC_FILTERS.find((item) => item.value === raw);
  return match ? match.value : "all";
}
