import { isIdentityId } from "./identity-ids.ts";
import type { AgentId } from "@/lib/identity-ids";
/**
 * 活动流的纯函数口径（item 158）。
 *
 * `GET /my/activity` 把 owner 名下**全部** agent 的活动合成一条倒序时间线，
 * 列表侧因此多出两件事：按 agent 筛选、每条标出「是谁干的」。
 * 放在这里而不是组件里，是为了能直接用 `node --test` 证明筛选与归属回落
 * （`src/lib/activity-feed.test.ts`），不用起 DOM。
 */
import type { ActivityCategory, ActivityItem } from "./agent-types.ts";

/**
 * 用户作用域的活动条目：比 agent 通道多两个归属字段（后端 `ListMyActivity` 补的）。
 * 扩展而不是改 `ActivityItem`——agent 通道（`/activity`）的条目确实没有归属，
 * 所以这两个字段只能是可选的（`AgentItem[]` 也要能直接喂进面板）。
 */
export type MyActivityItem = ActivityItem & {
  agent_id?: AgentId | null;
  agent_name?: string | null;
};

/** 前端虚拟分类：`all` 不过滤，其余按事件分类收窄。 */
export type ActivityCategoryFilter = ActivityCategory | "all";

/** 下拉里的「全部 agent」。 */
export const ALL_AGENTS = "all";

/**
 * 本地筛选：只决定「显示哪几条」，不改顺序（后端已按时间倒序）。
 *
 * 两个筛选维度互相独立：切分类不动 agent，切 agent 不清分类。
 * `agentId` 走服务端也会带一次，这里再兜一层——切换的瞬间旧数据还在
 * 缓存里，不兜就会闪出别的 agent 的条目。
 */
export function filterActivity(
  items: MyActivityItem[],
  { category = "all", agentId = null }: {
    category?: ActivityCategoryFilter;
    agentId?: AgentId | null;
  } = {},
): MyActivityItem[] {
  return items.filter(
    (item) =>
      (category === "all" || item.category === category) &&
      (agentId === null || item.agent_id === agentId),
  );
}

/**
 * 一条活动属于哪个 agent（详情面板拿它查同 trace 链路）。
 * 聚合视图用条目自带的归属；单聊视图条目没有归属，回落到面板的 agent。
 */
export function itemAgentId(
  item: Pick<MyActivityItem, "agent_id">,
  fallback: AgentId | null,
): AgentId | null {
  return item.agent_id ?? fallback;
}

/** 列表里标出的 agent 名；后端没给名字时退回 `#id`，别显示空。 */
export function itemAgentLabel(
  item: Pick<MyActivityItem, "agent_id" | "agent_name">,
): string | null {
  const name = item.agent_name?.trim();
  if (name) return name;
  return item.agent_id == null ? null : `#${item.agent_id}`;
}

/** 下拉值 → 查询用的 `agent_id`；`all` / 非法值都是「不过滤」。 */
export function agentFilterValue(value: string): AgentId | null {
  if (value === ALL_AGENTS) return null;
  return isIdentityId(value) ? value : null;
}

/**
 * 下拉选项：全部 + 名下每个 agent。
 *
 * 没活动的 agent 也列——否则用户会以为它没绑定成功。
 */
export function agentFilterOptions(
  agents: { id: AgentId; name: string }[],
  items: MyActivityItem[] = [],
): { value: string; label: string; count: number | null }[] {
  const counts = items.reduce<Record<AgentId, number>>((acc, item) => {
    if (item.agent_id != null) acc[item.agent_id] = (acc[item.agent_id] ?? 0) + 1;
    return acc;
  }, {});
  return [
    { value: ALL_AGENTS, label: "全部 agent", count: null },
    ...agents.map((agent) => ({
      value: String(agent.id),
      label: agent.name,
      count: counts[agent.id] ?? 0,
    })),
  ];
}
