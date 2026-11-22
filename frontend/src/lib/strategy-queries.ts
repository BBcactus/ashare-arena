/**
 * 角色 / 打法目录（用户侧只读）。
 *
 * 与后台 admin-api 分开：这里走用户 JWT（`apiGet` 自动带 `Authorization`），
 * 后台那套走 admin Cookie + CSRF，混用会把两个权限体系搅在一起。
 * queryKey 约定：['strategy', 'roles' | 'playbooks', 'active']。
 */
import { useQuery } from "@tanstack/react-query";

import { apiGet } from "@/lib/api";

/** 0–1 的比例（百分比展示由调用方换算）。 */
export interface StrategyMandate {
  max_position_pct: number;
  max_gross_pct: number;
  max_daily_loss_pct: number;
  max_trades_per_day: number;
}

export interface StrategyRole {
  name: string;
  mandate: StrategyMandate;
  /** `null` = 不限制；`[]` = 什么都不允许。 */
  allowed_playbooks: string[] | null;
  tags: string[];
  style: string | null;
}

export interface StrategyPlaybookSummary {
  id: number | null;
  key: string;
  name: string;
}

interface StrategyListFact<T> {
  items: T[];
}

interface StrategyEnvelope<T> {
  fact: StrategyListFact<T>;
}

function fetchStrategyRoles() {
  return apiGet<StrategyEnvelope<StrategyRole>>("/strategy/roles", {
    status: "active",
  });
}

function fetchStrategyPlaybooks() {
  return apiGet<StrategyEnvelope<StrategyPlaybookSummary>>(
    "/strategy/playbooks",
    { status: "active" }
  );
}

/** 角色目录：只在创建弹窗打开时拉，切页/重开命中缓存。 */
export function useStrategyRoles(enabled = true) {
  return useQuery({
    queryKey: ["strategy", "roles", "active"],
    queryFn: fetchStrategyRoles,
    enabled,
    staleTime: 60_000,
    retry: false,
  });
}

export function useStrategyPlaybooks(enabled = true) {
  return useQuery({
    queryKey: ["strategy", "playbooks", "active"],
    queryFn: fetchStrategyPlaybooks,
    enabled,
    staleTime: 60_000,
    retry: false,
  });
}
