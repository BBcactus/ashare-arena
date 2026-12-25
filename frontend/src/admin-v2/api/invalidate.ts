/**
 * 管理端 mutation → 需失效 Query Key 的集中映射（设计文档 §5.2）。
 *
 * 页面与 `useAdminMutation` 不再各自手写 `invalidateQueries` 列表：按 mutation 名查表，
 * 测试断言每个 mutation 都有条目、未知名字直接抛错（拼错名字在开发/测试期就暴露）。
 *
 * 映射口径：
 * - 账户类 → `accounts.*` + `overview`（绑/解绑另带 `agents.detail(agentId)`）
 * - 赛事类 → `contests.*` + `leaderboard.*` + `accounts.list`
 * - Agent 配置/权限/凭据 → 对应 tab + `agents.list` + `audit.*`
 * - 配置/风控/数据源/任务/管理员 → 对应 resource + `audit.*` + `overview`
 * - 事件重放/DLQ → `events.*` + `dlq` + `subscriptions` + `audit.*`
 */
import { qk, type QueryFilter } from "./query-keys";

export type QueryKey = readonly unknown[];

export interface AdminInvalidationContext {
  readonly accountId?: string;
  readonly agentId?: string;
  /** Agent 详情的 tab 名（如 "tools" / "credentials" / "mandate"）；缺省失效整个 detail。 */
  readonly agentTab?: string;
  readonly contestId?: number | string;
  readonly userId?: string;
  readonly adminId?: string;
  readonly configKey?: string;
  readonly eventId?: number | string;
  readonly datasourceId?: string;
  readonly taskName?: string;
  readonly roleName?: string;
  readonly playbookKey?: string;
  readonly sessionId?: string;
  readonly filter?: QueryFilter;
}

export type AdminMutationName =
  // 账户
  | "accounts.create"
  | "accounts.rename"
  | "accounts.updateRules"
  | "accounts.archive"
  | "accounts.unarchive"
  | "accounts.bind"
  | "accounts.unbind"
  | "accounts.delete"
  // 本金池
  | "capital.grant"
  // 赛事
  | "contests.create"
  | "contests.update"
  | "contests.advance"
  | "contests.cancel"
  | "contests.settle"
  | "contests.approveEntry"
  | "contests.rejectEntry"
  | "contests.updatePrompt"
  | "contests.savePromptPreset"
  | "contests.deletePromptPreset"
  | "contests.pushAnnouncement"
  // Agent 配置/权限/凭据
  | "agents.update"
  | "agents.updateStatus"
  | "agents.updateMandate"
  | "agents.setAutonomySwitch"
  | "agents.setWebAccess"
  | "agents.updateCapabilities"
  | "agents.revokeApiKey"
  | "agents.retrySessionDigest"
  // 渠道绑定（T2.7）
  | "agents.createChannelBinding"
  | "agents.updateChannelBinding"
  | "agents.deleteChannelBinding"
  // 用户
  | "users.create"
  | "users.update"
  | "users.resetPassword"
  | "users.unlock"
  | "users.delete"
  // 角色与打法
  | "roles.create"
  | "roles.update"
  | "roles.delete"
  | "playbooks.create"
  | "playbooks.update"
  | "playbooks.delete"
  // 声明式盘中策略规则（S4 紧急操作）
  | "strategyRules.pause"
  | "strategyRules.resume"
  | "strategyRules.retire"
  | "strategyRules.setAccountSwitch"
  // 配置
  | "config.update"
  | "config.rollback"
  // 风控
  | "risk.setKillSwitch"
  | "risk.clearBreaker"
  | "risk.runChecks"
  // 数据源
  | "datasources.setRouting"
  | "datasources.updateSource"
  | "datasources.updateSourceCapability"
  | "datasources.updateEndpoint"
  | "datasources.runEndpoint"
  | "datasources.probeEndpoint"
  // 数据健康
  | "dataHealth.repair"
  | "dataHealth.repairAll"
  | "dataHealth.archiveOrphanAccount"
  // 任务
  | "tasks.run"
  | "tasks.pause"
  | "tasks.resume"
  // 事件与死信
  | "events.replay"
  | "events.publish"
  | "events.requeueDeadLetter"
  | "events.discardDeadLetter"
  // 管理员
  | "admins.create"
  | "admins.update"
  | "admins.delete"
  | "admins.resetPassword"
  | "admins.forceLogout"
  | "admins.revokeSession"
  // 通知
  | "notifications.sendTest"
  | "notifications.updateChannelApp"
  | "notifications.importChannelAppEnv"
  | "notifications.testChannelApp"
  | "notifications.updateChannelIdentity"
  // 渠道连接页（T3.2）
  | "channels.updateApp"
  | "channels.importAppEnv"
  | "channels.testApp"
  | "channels.updateIdentity"
  | "channels.deleteIdentity"
  | "channels.retryDelivery";

export type InvalidationResolver = (
  context: AdminInvalidationContext,
) => readonly QueryKey[];

function accountsKeys(context: AdminInvalidationContext): QueryKey[] {
  const keys: QueryKey[] = [qk.accounts.all(), qk.overview()];
  if (context.accountId) keys.push(qk.accounts.detail(context.accountId));
  return keys;
}

function contestKeys(context: AdminInvalidationContext): QueryKey[] {
  const keys: QueryKey[] = [
    qk.contests.all(),
    qk.leaderboard.all(),
    qk.accounts.list(),
    qk.overview(),
  ];
  if (context.contestId !== undefined) keys.push(qk.contests.detail(context.contestId));
  return keys;
}

function agentTabKeys(context: AdminInvalidationContext): QueryKey[] {
  const keys: QueryKey[] = [qk.agents.list(), qk.audit.all()];
  if (context.agentId) {
    if (context.agentTab) {
      keys.push(qk.agents.tabPrefix(context.agentId, context.agentTab));
    } else {
      keys.push(qk.agents.detail(context.agentId));
    }
  } else {
    keys.push(qk.agents.all());
  }
  return keys;
}

function resourceKeys(resource: QueryKey, extra: QueryKey[] = []): QueryKey[] {
  return [resource, qk.audit.all(), qk.overview(), ...extra];
}

export const ADMIN_MUTATION_INVALIDATIONS: Readonly<
  Record<AdminMutationName, InvalidationResolver>
> = {
  "accounts.create": (context) => accountsKeys(context),
  "accounts.rename": (context) => accountsKeys(context),
  "accounts.updateRules": (context) => accountsKeys(context),
  "accounts.archive": (context) => accountsKeys(context),
  "accounts.unarchive": (context) => accountsKeys(context),
  "accounts.bind": (context) => {
    const keys = accountsKeys(context);
    if (context.agentId) keys.push(qk.agents.detail(context.agentId));
    return keys;
  },
  "accounts.unbind": (context) => {
    const keys = accountsKeys(context);
    if (context.agentId) keys.push(qk.agents.detail(context.agentId));
    return keys;
  },
  "accounts.delete": (context) => accountsKeys(context),

  "capital.grant": () => [qk.capital.all(), qk.audit.all(), qk.overview()],

  "contests.create": (context) => contestKeys(context),
  "contests.update": (context) => contestKeys(context),
  "contests.advance": (context) => contestKeys(context),
  "contests.cancel": (context) => contestKeys(context),
  "contests.settle": (context) => contestKeys(context),
  "contests.approveEntry": (context) => contestKeys(context),
  "contests.rejectEntry": (context) => contestKeys(context),
  // 提示词/模板/公告只影响比赛命名空间下的读缓存：`qk.contests.all()` 前缀已覆盖
  // list / detail / prompt / announcements / promptPresets / accountRuleOptions。
  "contests.updatePrompt": () => [qk.contests.all()],
  "contests.savePromptPreset": () => [qk.contests.all()],
  "contests.deletePromptPreset": () => [qk.contests.all()],
  "contests.pushAnnouncement": () => [qk.contests.all()],

  "agents.update": (context) => agentTabKeys(context),
  "agents.updateStatus": (context) => agentTabKeys(context),
  "agents.updateMandate": (context) => agentTabKeys(context),
  "agents.setAutonomySwitch": (context) => agentTabKeys(context),
  "agents.setWebAccess": (context) => agentTabKeys(context),
  "agents.updateCapabilities": (context) => agentTabKeys(context),
  "agents.revokeApiKey": (context) => agentTabKeys(context),
  "agents.retrySessionDigest": (context) => agentTabKeys(context),
  "agents.createChannelBinding": (context) => agentTabKeys(context),
  "agents.updateChannelBinding": (context) => agentTabKeys(context),
  "agents.deleteChannelBinding": (context) => agentTabKeys(context),

  "users.create": () => resourceKeys(qk.users.all()),
  "users.update": (context) =>
    resourceKeys(qk.users.all(), context.userId ? [qk.users.detail(context.userId)] : []),
  "users.resetPassword": (context) =>
    resourceKeys(qk.users.all(), context.userId ? [qk.users.detail(context.userId)] : []),
  "users.unlock": (context) =>
    resourceKeys(qk.users.all(), context.userId ? [qk.users.detail(context.userId)] : []),
  "users.delete": () => resourceKeys(qk.users.all()),

  // 角色/打法变了，Agent 列表与详情的 mandate/允许打法展示也要刷新。
  "roles.create": () =>
    resourceKeys(qk.strategy.all(), [qk.agents.all()]),
  "roles.update": () =>
    resourceKeys(qk.strategy.all(), [qk.agents.all()]),
  "roles.delete": () =>
    resourceKeys(qk.strategy.all(), [qk.agents.all()]),
  "playbooks.create": () =>
    resourceKeys(qk.strategy.all(), [qk.agents.all()]),
  "playbooks.update": () =>
    resourceKeys(qk.strategy.all(), [qk.agents.all()]),
  "playbooks.delete": () =>
    resourceKeys(qk.strategy.all(), [qk.agents.all()]),
  "strategyRules.pause": () => resourceKeys(qk.strategy.rules()),
  "strategyRules.resume": () => resourceKeys(qk.strategy.rules()),
  "strategyRules.retire": () => resourceKeys(qk.strategy.rules()),
  "strategyRules.setAccountSwitch": () => resourceKeys(qk.strategy.rules()),

  "config.update": (context) =>
    resourceKeys(
      qk.config.all(),
      context.configKey ? [qk.config.history(context.configKey)] : [],
    ),
  "config.rollback": (context) =>
    resourceKeys(
      qk.config.all(),
      context.configKey ? [qk.config.history(context.configKey)] : [],
    ),

  "risk.setKillSwitch": () => resourceKeys(qk.risk.all()),
  "risk.clearBreaker": () => resourceKeys(qk.risk.all()),
  "risk.runChecks": () => resourceKeys(qk.risk.all()),

  "datasources.setRouting": () => resourceKeys(qk.datasources.all()),
  "datasources.updateSource": () => resourceKeys(qk.datasources.all()),
  "datasources.updateSourceCapability": () => resourceKeys(qk.datasources.all()),
  "datasources.updateEndpoint": () => resourceKeys(qk.datasources.all()),
  "datasources.runEndpoint": () => resourceKeys(qk.datasources.all()),
  "datasources.probeEndpoint": () => resourceKeys(qk.datasources.all()),

  "dataHealth.repair": () => resourceKeys(qk.dataHealth.all()),
  "dataHealth.repairAll": () => resourceKeys(qk.dataHealth.all()),
  "dataHealth.archiveOrphanAccount": (context) => {
    const keys = resourceKeys(qk.dataHealth.all());
    if (context.accountId) keys.push(qk.accounts.all());
    return keys;
  },

  "tasks.run": () => resourceKeys(qk.tasks.all()),
  "tasks.pause": () => resourceKeys(qk.tasks.all()),
  "tasks.resume": () => resourceKeys(qk.tasks.all()),

  "events.replay": (context) => {
    const keys: QueryKey[] = [
      qk.events.all(),
      qk.dlq.all(),
      qk.subscriptions.all(),
      qk.audit.all(),
    ];
    if (context.eventId !== undefined) keys.push(qk.events.detail(context.eventId));
    return keys;
  },
  "events.publish": () => [qk.events.all(), qk.audit.all(), qk.overview()],
  "events.requeueDeadLetter": () => [
    qk.events.all(),
    qk.dlq.all(),
    qk.subscriptions.all(),
    qk.audit.all(),
  ],
  "events.discardDeadLetter": () => [
    qk.events.all(),
    qk.dlq.all(),
    qk.subscriptions.all(),
    qk.audit.all(),
  ],

  "admins.create": () => resourceKeys(qk.admins.all()),
  "admins.update": (context) =>
    resourceKeys(qk.admins.all(), [
      qk.admins.sessions(context.adminId),
    ]),
  "admins.delete": () => resourceKeys(qk.admins.all()),
  "admins.resetPassword": (context) =>
    resourceKeys(qk.admins.all(), [
      qk.admins.sessions(context.adminId),
    ]),
  "admins.forceLogout": (context) =>
    resourceKeys(qk.admins.all(), [
      qk.admins.sessions(context.adminId),
    ]),
  "admins.revokeSession": (context) =>
    resourceKeys(qk.admins.all(), [
      qk.admins.sessions(context.adminId),
    ]),

  "notifications.sendTest": () => resourceKeys(qk.notifications.all()),
  "notifications.updateChannelApp": () => resourceKeys(qk.notifications.all()),
  "notifications.importChannelAppEnv": () => resourceKeys(qk.notifications.all()),
  "notifications.testChannelApp": () => resourceKeys(qk.notifications.all()),
  "notifications.updateChannelIdentity": () => resourceKeys(qk.notifications.all()),

  // 渠道连接页（T3.2）：本页全部 key 在 qk.channels 前缀下，写操作另带审计缓存。
  "channels.updateApp": () => [qk.channels.all(), qk.audit.all()],
  "channels.importAppEnv": () => [qk.channels.all(), qk.audit.all()],
  "channels.testApp": () => [qk.channels.all(), qk.audit.all()],
  "channels.updateIdentity": () => [qk.channels.all(), qk.audit.all()],
  "channels.deleteIdentity": () => [qk.channels.all(), qk.audit.all()],
  "channels.retryDelivery": () => [qk.channels.all(), qk.audit.all()],
};

export const ADMIN_MUTATION_NAMES = Object.keys(
  ADMIN_MUTATION_INVALIDATIONS,
) as readonly AdminMutationName[];

/** 查表得到需失效的 key 列表；未知 mutation 名直接抛错，避免拼错后静默不刷新。 */
export function adminInvalidationKeys(
  name: AdminMutationName,
  context: AdminInvalidationContext = {},
): readonly QueryKey[] {
  const resolver = ADMIN_MUTATION_INVALIDATIONS[name];
  if (!resolver) {
    throw new Error(`未知的管理端 mutation：${String(name)}`);
  }
  return resolver(context);
}
