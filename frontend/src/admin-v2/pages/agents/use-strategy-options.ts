/**
 * 策略角色 / 打法选项（列表绑定对话框与概览共用）。
 *
 * 只读两个管理员会话接口；缓存 60 秒，不轮询。角色 / 打法列表失败时静默回落空数组，
 * 页面仍能显示 Agent 本身（缺名称时绑定格显示 `#id` 或「未绑定打法」，不补假数据）。
 */
import { useQuery } from "@tanstack/react-query";
import {
  listAdminPlaybooks,
  listAdminRoles,
  type StrategyRole,
} from "@/lib/admin-api";
import { qk } from "../../api/query-keys";

const STRATEGY_OPTIONS_STALE_MS = 60_000;

export interface StrategyPlaybookOption {
  readonly id: number;
  readonly key: string;
  readonly name: string;
  readonly label: string;
}

export interface StrategyOptions {
  readonly rolesLoading: boolean;
  readonly playbooksLoading: boolean;
  readonly roleNames: readonly string[];
  readonly roleByName: ReadonlyMap<string, StrategyRole>;
  readonly playbookOptions: readonly StrategyPlaybookOption[];
  readonly playbookNameById: ReadonlyMap<number, string>;
}

export function useStrategyOptions(): StrategyOptions {
  const roles = useQuery({
    queryKey: qk.strategy.roles(),
    queryFn: listAdminRoles,
    staleTime: STRATEGY_OPTIONS_STALE_MS,
    retry: false,
  });
  const playbooks = useQuery({
    queryKey: qk.strategy.playbooks(),
    queryFn: listAdminPlaybooks,
    staleTime: STRATEGY_OPTIONS_STALE_MS,
    retry: false,
  });

  const roleItems = roles.data?.fact?.items ?? [];
  const playbookItems = playbooks.data?.fact?.items ?? [];

  const roleNames: string[] = [];
  const roleByName = new Map<string, StrategyRole>();
  for (const role of roleItems) {
    if (!role.name) continue;
    roleNames.push(role.name);
    roleByName.set(role.name, role);
  }

  const playbookOptions: StrategyPlaybookOption[] = [];
  const playbookNameById = new Map<number, string>();
  for (const item of playbookItems) {
    if (item.id === null || item.id === undefined) continue;
    playbookOptions.push({
      id: item.id,
      key: item.key,
      name: item.name,
      label: `${item.key} — ${item.name}`,
    });
    playbookNameById.set(item.id, item.name);
  }

  return {
    rolesLoading: roles.isLoading,
    playbooksLoading: playbooks.isLoading,
    roleNames,
    roleByName,
    playbookOptions,
    playbookNameById,
  };
}
