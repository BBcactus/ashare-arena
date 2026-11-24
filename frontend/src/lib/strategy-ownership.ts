/**
 * 角色 / 打法的「归属」口径（item 78）。
 *
 * 三处都在判断同一条角色或打法是平台的、我的、还是别人的：`RolesPage` 的
 * 「归属」列、`PlaybooksPage` 的「来源」列、`MePage` 的「预设 / 我建的」计数。
 * 原来各写各的，`MePage` 甚至把 `source === "agent"` 当成「我建的」——但网页
 * 建的是 `source="user"`，只有 agent 经 MCP 建的才记 `agent`，于是自己建的
 * 角色有一半不计入。归属只认后端按 `user_id` 算好的 `can_edit`，`source` 只用来
 * 识别预设；`agent_id` 是「经由哪个 agent 创建」的来源标记，与归属无关。
 */
import type { StrategySource } from "./strategy-types";

export type StrategyOwnership = "preset" | "mine" | "other";

/** 判定归属只需要这两个字段；`StrategyRole` / `StrategyPlaybookSummary` 都满足。 */
export interface OwnedStrategyItem {
  source: StrategySource;
  can_edit: boolean;
}

export const STRATEGY_OWNERSHIP_LABEL: Record<StrategyOwnership, string> = {
  preset: "预设",
  mine: "我的",
  other: "他人",
};

export function strategyOwnership(item: OwnedStrategyItem): StrategyOwnership {
  if (item.source === "preset") return "preset";
  return item.can_edit ? "mine" : "other";
}

export function strategyOwnershipLabel(item: OwnedStrategyItem): string {
  return STRATEGY_OWNERSHIP_LABEL[strategyOwnership(item)];
}

/** 「我建的」= 后端允许我改的非预设条目；管理员对预设可改也不算他建的。 */
export function isOwnStrategy(item: OwnedStrategyItem): boolean {
  return strategyOwnership(item) === "mine";
}
