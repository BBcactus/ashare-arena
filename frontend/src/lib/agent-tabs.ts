/**
 * agent 详情页的 tab 结构与 URL 解析（单一来源）。
 *
 * 内容 tab 包含概览、动态、工具、记忆、任务和产出，运行配置放在页头齿轮抽屉。
 * TabsTrigger、`?tab=` 白名单、旧链接重定向都从这里
 * 生成——别再在页面里手写一份数组，否则又会出现「有按钮、没白名单」的分叉。
 */

export const AGENT_TABS = [
  { value: "overview", label: "概览" },
  { value: "dynamic", label: "动态" },
  { value: "position", label: "立场" },
  { value: "subscription", label: "订阅" },
  { value: "tools", label: "工具" },
  { value: "channels", label: "渠道" },
  { value: "memory", label: "记忆" },
  { value: "tasks", label: "任务" },
  { value: "outputs", label: "产出" },
] as const;

export type AgentTab = (typeof AGENT_TABS)[number]["value"];

/** 按 docs/event-catalog.md 的事件类型筛选，与 category 维度独立。 */
export const DYNAMIC_FILTERS = [
  { value: "all", label: "全部" },
  { value: "human.directive", label: "人工指令" },
  { value: "market.*", label: "行情事件" },
  { value: "trading.*", label: "交易事件" },
  { value: "schedule.*", label: "节律事件" },
  { value: "agent.*", label: "Agent 自身事件" },
  { value: "risk.*", label: "风控事件" },
  { value: "contest.*", label: "比赛事件" },
  { value: "system.*", label: "系统事件" },
] as const;

export type DynamicFilter = (typeof DYNAMIC_FILTERS)[number]["value"];

/** 「记忆」tab 内层视图：记忆文件（原文）/ 图谱（互引网络 + 标签墙 + 列表）/ 纪律与习惯 / 会话回忆（原话 + 摘要）。 */
export const MEMORY_VIEWS = ["files", "graph", "discipline", "recall"] as const;
export type MemoryView = (typeof MEMORY_VIEWS)[number];

export function resolveMemoryView(raw: string | null | undefined): MemoryView {
  return MEMORY_VIEWS.find((value) => value === raw) ?? "files";
}

/** 图谱的状态筛选进 URL，点开主题再返回时能还原。 */
export const MEMORY_STATUS_VALUES = ["active", "archived", "outdated"] as const;
export type MemoryStatusFilter = (typeof MEMORY_STATUS_VALUES)[number];

export function resolveMemoryStatus(
  raw: string | null | undefined
): MemoryStatusFilter | null {
  return MEMORY_STATUS_VALUES.find((value) => value === raw) ?? null;
}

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
  notes: { tab: "dynamic", filter: "all" },
  calendar: { tab: "dynamic", view: "calendar" },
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
  // 旧值 notes/actions/scheduled/error 已不在 DYNAMIC_FILTERS，统一回落 all
  return match ? match.value : "all";
}
