import {
  ArrowRight,
  Bell,
  Bot,
  CalendarClock,
  Coins,
  Database,
  HeartPulse,
  LayoutDashboard,
  Link2,
  Medal,
  Radio,
  ScrollText,
  ShieldAlert,
  SlidersHorizontal,
  Target,
  Trophy,
  UserCog,
  Users,
  Wallet,
  type LucideIcon,
} from "lucide-react";
import { loadAdminPage, type AdminPageModule } from "./page-registry";
import { can, type AdminPermissionPrincipal } from "./api/permissions";

export const ADMIN_GROUPS = [
  { id: "overview", label: "总览" },
  { id: "operations", label: "运营" },
  { id: "agents", label: "Agent" },
  { id: "platform", label: "平台" },
  { id: "messaging", label: "消息与事件" },
  { id: "governance", label: "治理" },
] as const;

export type AdminGroupId = (typeof ADMIN_GROUPS)[number]["id"];

export type AdminBadge =
  | "attention"
  | "pendingEntries"
  | "breakers"
  | "dataHealth"
  | "failedTasks"
  | "dlq";

interface AdminRouteFields {
  /** 相对 `/admin-v2` 的路径；空串 = 运行总览 `/admin-v2`。 */
  readonly path: string;
  /** 同页详情路径：不单列为路由元数据（parity 24 行），但 v2Path 和 path 唯一性校验都要覆盖。 */
  readonly detailPath?: string;
  readonly group: AdminGroupId;
  readonly label: string;
  /** 仅侧栏项有图标。 */
  readonly icon?: LucideIcon;
  /** 路由级权限点（抄录自 backend require_admin，见 api/permissions.ts）；缺省 = 登录即可。 */
  readonly permission?: string;
  readonly badge?: AdminBadge;
  readonly hidden?: boolean;
  readonly live?: number;
}

export interface AdminRouteMeta extends AdminRouteFields {
  /** 唯一 key；v2Path / page-registry / 面包屑都用它。 */
  readonly name: AdminRouteName;
  readonly parent?: AdminRouteName;
  /** 页面加载器；通过 page-registry 解析，routes.tsx 不内联页面 import。 */
  readonly element: () => Promise<AdminPageModule>;
  /** 页面是否已注册到 page-registry（未实现的页面不进侧栏/命令面板）。 */
  readonly implemented: boolean;
}

type AdminRouteDefinition = AdminRouteFields & {
  readonly name: string;
  readonly parent?: string;
  readonly implemented: boolean;
};

const ROUTE_DEFINITIONS = [
  {
    name: "overview",
    path: "",
    group: "overview",
    label: "运行总览",
    icon: LayoutDashboard,
    badge: "attention",
    implemented: true,
  },
  {
    name: "accounts",
    path: "accounts",
    group: "operations",
    label: "账户管理",
    icon: Wallet,
    permission: "account:account:read",
    implemented: false,
  },
  {
    name: "capital",
    path: "capital",
    group: "operations",
    label: "本金池",
    icon: Coins,
    // 后端 /admin/capital 读接口用 account:account:read（写 grant 用 account:account:write），无独立 capital:* 权限点。
    permission: "account:account:read",
    implemented: false,
  },
  {
    name: "contests",
    path: "contests",
    detailPath: "contests/:contestId",
    group: "operations",
    label: "比赛管理",
    icon: Trophy,
    permission: "contest:contest:read",
    badge: "pendingEntries",
    implemented: false,
  },
  {
    name: "leaderboard",
    path: "leaderboard",
    group: "operations",
    label: "排行榜",
    icon: Medal,
    // 后端排行榜/跨场战绩接口未挂 require_admin，登录管理员即可读。
    implemented: false,
  },
  {
    name: "users",
    path: "users",
    group: "operations",
    label: "用户管理",
    icon: Users,
    permission: "identity:user:read",
    implemented: false,
  },
  {
    name: "agents",
    path: "agents",
    group: "agents",
    label: "Agent 管理",
    icon: Bot,
    permission: "agent:agent:read",
    implemented: false,
  },
  {
    name: "strategy",
    path: "strategy",
    group: "agents",
    label: "策略管理",
    icon: Target,
    // 后端 strategy 管理路由只认管理员会话，未挂 require_admin。
    implemented: false,
  },
  {
    name: "agent-tasks",
    path: "agent-tasks",
    group: "agents",
    label: "Agent 任务",
    icon: ArrowRight,
    // 后端 agent tasks 列表用 agent:agent:read（无 agent:task:read 权限点）。
    permission: "agent:agent:read",
    implemented: false,
  },
  {
    name: "config",
    path: "config",
    group: "platform",
    label: "配置中心",
    icon: SlidersHorizontal,
    permission: "config:param:read",
    implemented: true,
  },
  {
    name: "risk",
    path: "risk",
    group: "platform",
    label: "风控与运维",
    icon: ShieldAlert,
    // 后端风控读接口（熔断/告警/规则）用 risk:param:write，未设独立的 risk:...:read 权限点。
    permission: "risk:param:write",
    badge: "breakers",
    implemented: true,
  },
  {
    name: "datasources",
    path: "datasources",
    group: "platform",
    label: "数据接口",
    icon: Database,
    permission: "datasource:endpoint:read",
    implemented: false,
  },
  {
    name: "data-health",
    path: "data-health",
    group: "platform",
    label: "数据健康",
    icon: HeartPulse,
    // 后端 data_health 读接口复用 config:param:read。
    permission: "config:param:read",
    badge: "dataHealth",
    implemented: false,
  },
  {
    name: "tasks",
    path: "tasks",
    group: "platform",
    label: "任务管理",
    icon: CalendarClock,
    permission: "task:job:read",
    badge: "failedTasks",
    implemented: false,
  },
  {
    name: "events",
    path: "events",
    group: "messaging",
    label: "事件管理",
    icon: Radio,
    permission: "event:stream:read",
    badge: "dlq",
    implemented: false,
  },
  {
    name: "notifications",
    path: "notifications",
    group: "messaging",
    label: "通知通道",
    icon: Bell,
    permission: "notification:notification:read",
    implemented: false,
  },
  {
    name: "channels",
    path: "channels",
    group: "messaging",
    label: "渠道连接",
    icon: Link2,
    // 渠道读接口用 notification:notification:read；写平台凭据需 notification:*（页内按钮按权限收紧）。
    permission: "notification:notification:read",
    implemented: false,
  },
  {
    name: "audit",
    path: "audit",
    group: "governance",
    label: "审计日志",
    icon: ScrollText,
    permission: "audit:log:read",
    implemented: false,
  },
  {
    name: "admins",
    path: "admins",
    group: "governance",
    label: "管理员账号",
    icon: UserCog,
    // 后端管理员账号路由全部挂 SuperAdminDep = require_admin("*")。
    permission: "*",
    implemented: false,
  },
  {
    name: "agent-detail",
    path: "agents/:agentId",
    group: "agents",
    label: "Agent 详情",
    permission: "agent:agent:read",
    hidden: true,
    parent: "agents",
    implemented: false,
  },
  {
    name: "context-session",
    path: "agents/:agentId/context/:sessionKey",
    group: "agents",
    label: "上下文会话",
    permission: "agent:prompt:read",
    hidden: true,
    parent: "agent-detail",
    implemented: false,
  },
  {
    name: "memory-topic",
    path: "agents/:agentId/memory/topic/:slug",
    group: "agents",
    label: "记忆主题详情",
    permission: "agent:agent:read",
    hidden: true,
    parent: "agent-detail",
    implemented: false,
  },
  {
    name: "forbidden",
    path: "403",
    group: "overview",
    label: "无权限",
    hidden: true,
    implemented: true,
  },
  {
    name: "login",
    path: "login",
    group: "overview",
    label: "管理员登录",
    hidden: true,
    implemented: true,
  },
] as const satisfies readonly AdminRouteDefinition[];

export type AdminRouteName = (typeof ROUTE_DEFINITIONS)[number]["name"];

export interface AdminRoute extends AdminRouteMeta {
  readonly name: AdminRouteName;
  readonly parent?: AdminRouteName;
}

export const ADMIN_ROUTES: readonly AdminRoute[] = ROUTE_DEFINITIONS.map((route) => ({
  ...route,
  element: () => loadAdminPage(route.name),
}));

const ROUTE_BY_NAME: ReadonlyMap<string, AdminRoute> = new Map(
  ADMIN_ROUTES.map((route) => [route.name, route]),
);

export function findAdminRouteByName(name: string): AdminRoute | undefined {
  return ROUTE_BY_NAME.get(name);
}

export interface AdminNavGroup {
  readonly id: AdminGroupId;
  readonly label: string;
  readonly routes: readonly AdminRoute[];
}

function navGroupsFrom(routes: readonly AdminRoute[]): readonly AdminNavGroup[] {
  const navRoutes = routes.filter((route) => route.implemented && !route.hidden && route.icon);
  return ADMIN_GROUPS.flatMap((group) => {
    const grouped = navRoutes.filter((route) => route.group === group.id);
    return grouped.length > 0 ? [{ id: group.id, label: group.label, routes: grouped }] : [];
  });
}

/**
 * 规划中的 19 个侧栏项按 6 组归类（不按 `implemented` 过滤），
 * 用于设计对照和契约测试；实际渲染只用下面的 `ADMIN_NAV_GROUPS`。
 */
export const ADMIN_PLANNED_NAV_GROUPS: readonly AdminNavGroup[] = ADMIN_GROUPS.flatMap(
  (group) => {
    const grouped = ADMIN_ROUTES.filter(
      (route) => !route.hidden && route.icon && route.group === group.id,
    );
    return grouped.length > 0 ? [{ id: group.id, label: group.label, routes: grouped }] : [];
  },
);

/** 侧栏可见分组：只包含 `implemented: true` 且非 hidden 的页面；T0.1 为空。 */
export const ADMIN_NAV_GROUPS: readonly AdminNavGroup[] = navGroupsFrom(ADMIN_ROUTES);

/** 按当前管理员权限过滤侧栏分组；缺省权限的页面（登录即可）始终保留。 */
export function adminNavGroupsFor(
  principal: AdminPermissionPrincipal | null | undefined,
  routes: readonly AdminRoute[] = ADMIN_ROUTES,
): readonly AdminNavGroup[] {
  return navGroupsFrom(routes).flatMap((group) => {
    const routesForPrincipal = group.routes.filter((route) =>
      can(principal, route.permission),
    );
    return routesForPrincipal.length > 0
      ? [{ ...group, routes: routesForPrincipal }]
      : [];
  });
}

/** 每个路由的面包屑链（根 → 当前页），沿 parent 上溯。 */
export function buildAdminBreadcrumbs(
  name: AdminRouteName,
): readonly AdminRoute[] {
  const chain: AdminRoute[] = [];
  const seen = new Set<string>();
  let current = findAdminRouteByName(name);
  while (current && !seen.has(current.name)) {
    seen.add(current.name);
    chain.unshift(current);
    current = current.parent ? findAdminRouteByName(current.parent) : undefined;
  }
  return chain;
}

export const ADMIN_BREADCRUMBS: Readonly<
  Record<AdminRouteName, readonly AdminRoute[]>
> = Object.fromEntries(
  ADMIN_ROUTES.map((route) => [route.name, buildAdminBreadcrumbs(route.name)]),
) as Record<AdminRouteName, readonly AdminRoute[]>;

export interface AdminCommand {
  readonly id: AdminRouteName;
  readonly label: string;
  readonly group: AdminGroupId;
  readonly keywords: readonly string[];
}

/** 命令面板可跳转页面：与侧栏一致，只列已实现的页面。 */
export const ADMIN_COMMANDS: readonly AdminCommand[] = ADMIN_ROUTES.filter(
  (route) => route.implemented && !route.hidden,
).map((route) => ({
  id: route.name,
  label: route.label,
  group: route.group,
  keywords: [route.name, route.path, ADMIN_GROUPS.find((g) => g.id === route.group)?.label ?? ""],
}));
