import type { ComponentType } from "react";
import type { AdminRouteName } from "./routes";

export interface AdminPageModule {
  default: ComponentType;
}

export type AdminPageLoader = () => Promise<AdminPageModule>;

/**
 * 页面加载器注册表。每个页面 PR 只加自己那一行，例如：
 *   "accounts": () => import("./pages/accounts/AccountsPage"),
 * 同时把 `routes.tsx` 中该页的 `implemented` 改为 `true`。
 * T0.3 注册壳外的登录页与 403 页。
 */
export const ADMIN_PAGE_REGISTRY: Readonly<
  Partial<Record<AdminRouteName, AdminPageLoader>>
> = {
  login: () => import("./pages/login/LoginPage"),
  forbidden: () => import("./pages/errors/ForbiddenPage"),
  overview: () => import("./pages/overview/OverviewPage"),
  risk: () => import("./pages/risk/RiskPage"),
  capital: () => import("./pages/capital/CapitalPage"),
  config: () => import("./pages/config/ConfigPage"),
  events: () => import("./pages/events/EventsPage"),
  datasources: () => import("./pages/datasources/DatasourcesPage"),
  "data-health": () => import("./pages/data-health/DataHealthPage"),
  leaderboard: () => import("./pages/leaderboard/LeaderboardPage"),
  users: () => import("./pages/users/UsersPage"),
  "agent-tasks": () => import("./pages/agent-tasks/AgentTasksPage"),
  strategy: () => import("./pages/strategy/StrategyPage"),
  accounts: () => import("./pages/accounts/AccountsPage"),
  contests: () => import("./pages/contests/ContestsPage"),
  tasks: () => import("./pages/tasks/TasksPage"),
  agents: () => import("./pages/agents/AgentsPage"),
  "agent-detail": () => import("./pages/agents/AgentDetailPage"),
  admins: () => import("./pages/admins/AdminsPage"),
  audit: () => import("./pages/audit/AuditPage"),
  "context-session": () => import("./pages/agents/ContextSessionPage"),
  "memory-topic": () => import("./pages/agents/MemoryTopicWrapper"),
  notifications: () => import("./pages/notifications/NotificationsPage"),
  channels: () => import("./pages/channels/ChannelsPage"),
};

export async function loadAdminPage(name: AdminRouteName): Promise<AdminPageModule> {
  const loader = ADMIN_PAGE_REGISTRY[name];
  if (!loader) throw new Error(`admin-v2 页面尚未注册：${name}`);
  return loader();
}
