/**
 * 管理端权限点抄录快照（T0.1）。
 *
 * 权限码的唯一事实来源是后端 `require_admin("…")` 调用及其常量定义（见每条 sources）。
 * 这里只做**快照**，不重新定义权限语义：后端加/删权限点时，重跑 grep 并同步更新：
 *
 *   grep -rn "require_admin(" backend/app
 *   grep -rn '[A-Z_]*PERMISSION\s*=\s*"' backend/app
 *
 * `admin-v2` 路由元数据里的 `permission` 必须是本快照的成员；
 * `__tests__/routes-contract.test.ts` 会对照测试内置的抄录表拦截拼错或自造的权限码。
 */
import { hasAdminPermission, isSuperAdmin } from "@/lib/admin-permissions";

export interface AdminPermissionPrincipal {
  role: { name: string };
  permissions: readonly string[];
}

export interface BackendAdminPermissionSource {
  /** 后端 `require_admin("…")` 的字面量（含 `*`、`notification:*` 通配）。 */
  readonly permission: string;
  /** 取值出处（`backend/...:行号`）；常量同时列出定义行与 `require_admin` 使用行。 */
  readonly sources: readonly string[];
}

export const BACKEND_ADMIN_PERMISSION_SNAPSHOT = [
  {
    permission: "account:account:read",
    sources: ["backend/app/trading/api/admin_account_routes.py:43"],
  },
  {
    permission: "account:account:write",
    sources: ["backend/app/trading/api/admin_account_routes.py:44"],
  },
  {
    permission: "agent:agent:read",
    sources: [
      "backend/app/agent/api/admin_agent_routes.py:127",
      "backend/app/trading/api/admin_account_routes.py:45",
      "backend/app/agent/api/admin_memory_routes.py:43",
    ],
  },
  {
    permission: "agent:agent:write",
    sources: ["backend/app/agent/api/admin_agent_routes.py:128"],
  },
  {
    permission: "agent:agent:freeze",
    sources: ["backend/app/agent/api/admin_agent_routes.py:129"],
  },
  {
    permission: "risk:mandate:write",
    sources: ["backend/app/agent/api/admin_agent_routes.py:130"],
  },
  {
    permission: "agent:credential:rotate",
    sources: ["backend/app/agent/api/admin_agent_routes.py:131"],
  },
  {
    permission: "audit:log:read",
    sources: [
      "backend/app/agent/api/admin_agent_routes.py:132",
      "backend/app/system/api/admin_audit_routes.py:63",
      "backend/app/system/api/admin_audit_routes.py:66",
    ],
  },
  {
    permission: "agent:prompt:read",
    sources: [
      "backend/app/agent/api/admin_context_routes.py:56",
      "backend/app/agent/api/admin_prompt_routes.py:42",
    ],
  },
  {
    permission: "task:job:run",
    sources: [
      "backend/app/agent/api/admin_memory_routes.py:44",
      "backend/app/system/domain/task.py:37",
      "backend/app/system/api/admin_tasks_routes.py:55",
    ],
  },
  {
    permission: "contest:contest:read",
    sources: ["backend/app/competition/api/admin_routes.py:60"],
  },
  {
    permission: "contest:contest:write",
    sources: ["backend/app/competition/api/admin_routes.py:61"],
  },
  {
    permission: "contest:settle:write",
    sources: ["backend/app/competition/api/admin_routes.py:62"],
  },
  {
    permission: "identity:user:read",
    sources: ["backend/app/identity/api/admin_user_routes.py:59"],
  },
  {
    permission: "identity:user:write",
    sources: ["backend/app/identity/api/admin_user_routes.py:60"],
  },
  {
    permission: "notification:notification:read",
    sources: [
      "backend/app/notification/api/admin_routes.py:51",
      "backend/app/notification/api/admin_routes.py:54",
      "backend/app/notification/api/channel_admin_routes.py:58",
      "backend/app/notification/api/channel_admin_routes.py:64",
      "backend/app/notification/api/channel_agent_routes.py:56",
      "backend/app/notification/api/channel_agent_routes.py:59",
    ],
  },
  {
    permission: "notification:notification:write",
    sources: [
      "backend/app/notification/api/admin_routes.py:52",
      "backend/app/notification/api/admin_routes.py:55",
      "backend/app/notification/api/channel_admin_routes.py:61",
      "backend/app/notification/api/channel_admin_routes.py:66",
      "backend/app/notification/api/channel_admin_routes.py:69",
      "backend/app/notification/api/channel_agent_routes.py:57",
      "backend/app/notification/api/channel_agent_routes.py:60",
    ],
  },
  {
    permission: "notification:*",
    sources: [
      "backend/app/notification/api/channel_admin_routes.py:333",
      "backend/app/notification/api/channel_admin_routes.py:335",
    ],
  },
  {
    permission: "event:stream:read",
    sources: [
      "backend/app/shared/events/api/admin_events_routes.py:60",
      "backend/app/shared/events/api/admin_events_routes.py:66",
    ],
  },
  {
    permission: "event:stream:replay",
    sources: [
      "backend/app/shared/events/api/admin_events_routes.py:61",
      "backend/app/shared/events/api/admin_events_routes.py:68",
    ],
  },
  {
    permission: "event:dlq:write",
    sources: [
      "backend/app/shared/events/api/admin_events_routes.py:62",
      "backend/app/shared/events/api/admin_events_routes.py:70",
    ],
  },
  {
    permission: "audit:log:export",
    sources: [
      "backend/app/system/api/admin_audit_routes.py:64",
      "backend/app/system/api/admin_audit_routes.py:68",
    ],
  },
  {
    permission: "config:param:read",
    sources: [
      "backend/app/system/domain/config.py:27",
      "backend/app/system/api/admin_config_routes.py:44",
      "backend/app/system/domain/data_health.py:33",
      "backend/app/system/api/admin_data_health_routes.py:44",
    ],
  },
  {
    permission: "config:param:write",
    sources: [
      "backend/app/system/domain/config.py:28",
      "backend/app/system/api/admin_config_routes.py:45",
      "backend/app/system/api/admin_data_health_routes.py:45",
    ],
  },
  {
    permission: "config:param:rollback",
    sources: [
      "backend/app/system/domain/config.py:29",
      "backend/app/system/api/admin_config_routes.py:46",
    ],
  },
  {
    permission: "datasource:endpoint:read",
    sources: [
      "backend/app/system/domain/datasource.py:34",
      "backend/app/system/api/admin_datasource_routes.py:56",
    ],
  },
  {
    permission: "datasource:endpoint:write",
    sources: [
      "backend/app/system/domain/datasource.py:35",
      "backend/app/system/api/admin_datasource_routes.py:57",
    ],
  },
  {
    permission: "datasource:task:run",
    sources: [
      "backend/app/system/domain/datasource.py:36",
      "backend/app/system/api/admin_datasource_routes.py:58",
    ],
  },
  {
    permission: "task:job:read",
    sources: [
      "backend/app/system/domain/task.py:36",
      "backend/app/system/api/admin_tasks_routes.py:54",
    ],
  },
  {
    permission: "task:job:pause",
    sources: [
      "backend/app/system/domain/task.py:38",
      "backend/app/system/api/admin_tasks_routes.py:56",
    ],
  },
  {
    permission: "risk:param:write",
    sources: [
      "backend/app/trading/api/admin_risk_routes.py:44",
      "backend/app/trading/api/admin_risk_routes.py:47",
    ],
  },
  {
    permission: "risk:killswitch:write",
    sources: [
      "backend/app/trading/api/admin_risk_routes.py:45",
      "backend/app/trading/api/admin_risk_routes.py:48",
    ],
  },
  {
    permission: "*",
    sources: ["backend/app/identity/api/admin_deps.py:116"],
  },
] as const satisfies readonly BackendAdminPermissionSource[];

export const BACKEND_ADMIN_PERMISSIONS: ReadonlySet<string> = new Set(
  BACKEND_ADMIN_PERMISSION_SNAPSHOT.map((entry) => entry.permission),
);

/**
 * 路由级权限判断薄封装：`permission` 缺省 = 登录即可；`*`、精确码、
 * `域:*` 段级通配的判定复用旧 admin 的 `@/lib/admin-permissions`，不另写一套。
 */
export function can(
  principal: AdminPermissionPrincipal | null | undefined,
  permission: string | undefined,
): boolean {
  if (!permission) return true;
  if (!principal) return false;
  return hasAdminPermission(principal.permissions, permission);
}

export function isSuperAdminPrincipal(
  principal: AdminPermissionPrincipal | null | undefined,
): boolean {
  return principal ? isSuperAdmin(principal) : false;
}

/**
 * 权限点中文标签（供命令面板匹配与 403 文案使用）。
 *
 * 键集合必须与 `BACKEND_ADMIN_PERMISSIONS` 一一对应，由
 * `__tests__/shell-model.test.ts` 校验；新增权限点时先更新快照再补标签。
 */
export const ADMIN_PERMISSION_LABELS: Readonly<Record<string, string>> = {
  "account:account:read": "账户读取",
  "account:account:write": "账户写入",
  "agent:agent:read": "Agent 读取",
  "agent:agent:write": "Agent 写入",
  "agent:agent:freeze": "Agent 冻结",
  "risk:mandate:write": "授权额度写入",
  "agent:credential:rotate": "凭据轮换",
  "audit:log:read": "审计日志读取",
  "agent:prompt:read": "提示词读取",
  "task:job:run": "任务执行",
  "contest:contest:read": "比赛读取",
  "contest:contest:write": "比赛写入",
  "contest:settle:write": "结算写入",
  "identity:user:read": "用户读取",
  "identity:user:write": "用户写入",
  "notification:notification:read": "通知读取",
  "notification:notification:write": "通知写入",
  "notification:*": "通知全部",
  "event:stream:read": "事件流读取",
  "event:stream:replay": "事件重放",
  "event:dlq:write": "死信处理",
  "audit:log:export": "审计导出",
  "config:param:read": "配置读取",
  "config:param:write": "配置写入",
  "config:param:rollback": "配置回滚",
  "datasource:endpoint:read": "数据接口读取",
  "datasource:endpoint:write": "数据接口写入",
  "datasource:task:run": "采集任务执行",
  "task:job:read": "任务读取",
  "task:job:pause": "任务暂停",
  "risk:param:write": "风控参数写入",
  "risk:killswitch:write": "熔断开关写入",
  "*": "全部权限",
};

export function adminPermissionLabel(permission: string | undefined): string {
  if (!permission) return "登录即可";
  return ADMIN_PERMISSION_LABELS[permission] ?? permission;
}
