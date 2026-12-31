/**
 * Agent 列表 / 详情壳的纯逻辑（T2.6，parity #7 / #8）。
 *
 * 不依赖 React，Node 可直接单测：15 个 tab 的 6 组归属、旧 `?tab=` 值兼容、
 * 绑定 / 停用 / 权限边界表单的取值与回退、空态与 toast 文案。
 */
import type {
  AdminAgentBindingInput,
  AdminAgentChannelBindingInput,
  AdminAgentDetail,
  AdminAgentMandate,
  AdminAgentMandateInput,
  AdminAgentPermissionMode,
  AdminAgentRow,
  AdminAgentStatus,
  AdminAutonomyCategoryRow,
  AdminAutonomySwitch,
} from "@/lib/admin-api";
import { adminErrorMessage } from "@/lib/admin-errors";
import type { CommitmentView } from "@/lib/commitment-api";
import { commitmentCadenceText } from "@/lib/commitment-display";
import { AGENT_STATUS_LABEL, LIVENESS_LABEL } from "@/lib/labels";
import { formatBeijingDate, formatBeijingTime } from "@/lib/time";

export const AGENT_LIST_PAGE_SIZE = 20;

/** 自动档位已退役，列表 / 概览都带同一句 title，避免误以为它还在约束下单。 */
export const AUTO_LEVEL_RETIRED_HINT =
  "自 item 480 起该档位仅展示，不再约束下单；真实闸门是账户 mandate 与自动执行开关";

/** 列表状态筛选：值与后端 `liveness` 推导字段对齐（online / idle / offline）。 */
export const AGENT_LIVENESS_FILTERS = [
  { value: "", label: "全部" },
  { value: "online", label: "在线" },
  { value: "idle", label: "空闲" },
  { value: "offline", label: "离线" },
] as const;

export type AgentLivenessFilter = (typeof AGENT_LIVENESS_FILTERS)[number]["value"];

/* ---------------- 详情 15 tab → 6 组 ---------------- */

export type AgentDetailTabValue =
  | "overview"
  | "mandate"
  | "tools"
  | "rules"
  | "autonomy"
  | "subscriptions"
  | "outputs"
  | "commitments"
  | "style"
  | "channels"
  | "apikeys"
  | "runs"
  | "cost"
  | "context"
  | "memory"
  | "audit";

export interface AgentDetailLeaf {
  readonly value: AgentDetailTabValue;
  readonly label: string;
  /** 已迁的 tab（T2.6 迁 5 个 + T2.7 迁 6 个配置类 tab）；其余显示「该分区尚未迁移」。 */
  readonly migrated: boolean;
}

export type AgentDetailGroupKey =
  | "overview"
  | "config"
  | "assets"
  | "messaging"
  | "credentials"
  | "audit";

export interface AgentDetailGroup {
  readonly key: AgentDetailGroupKey;
  readonly label: string;
  readonly leaves: readonly AgentDetailLeaf[];
}

/**
 * 设计文档 §5.4：概览｜配置（风控·工具·规则·自主活动）｜资产（订阅·产出·承诺）｜
 * 消息（渠道）｜凭据与账单（凭据·运行账·成本·上下文·记忆）｜审计。
 * `?tab=<leaf>` 保持旧值，旧集合 15 个全部保留。
 */
export const AGENT_DETAIL_GROUPS: readonly AgentDetailGroup[] = [
  {
    key: "overview",
    label: "概览",
    leaves: [{ value: "overview", label: "概览", migrated: true }],
  },
  {
    key: "config",
    label: "配置",
    leaves: [
      { value: "mandate", label: "风控", migrated: true },
      { value: "tools", label: "工具", migrated: true },
      { value: "rules", label: "规则", migrated: true },
      { value: "autonomy", label: "自主活动", migrated: true },
    ],
  },
  {
    key: "assets",
    label: "资产",
    leaves: [
      { value: "subscriptions", label: "订阅", migrated: true },
      { value: "outputs", label: "产出", migrated: true },
      { value: "commitments", label: "承诺", migrated: true },
      { value: "style", label: "风格评估", migrated: true },
    ],
  },
  {
    key: "messaging",
    label: "消息",
    leaves: [{ value: "channels", label: "渠道", migrated: true }],
  },
  {
    key: "credentials",
    label: "凭据与账单",
    leaves: [
      { value: "apikeys", label: "凭据", migrated: true },
      { value: "runs", label: "运行账", migrated: true },
      { value: "cost", label: "成本", migrated: true },
      { value: "context", label: "上下文", migrated: true },
      { value: "memory", label: "记忆", migrated: true },
    ],
  },
  {
    key: "audit",
    label: "审计",
    leaves: [{ value: "audit", label: "审计", migrated: true }],
  },
];

export const AGENT_DETAIL_TABS: readonly AgentDetailLeaf[] =
  AGENT_DETAIL_GROUPS.flatMap((group) => group.leaves);

/** 旧 `?tab=prompts` 指向提示词 → 合并进上下文 tab。 */
export const LEGACY_AGENT_TAB_ALIASES: Readonly<Record<string, AgentDetailTabValue>> = {
  prompts: "context",
};

export interface ResolvedAgentDetailTab {
  /** URL 里的原始值（已 trim；未给为 null）。 */
  readonly raw: string | null;
  /** 归一化后的 leaf；未知值回落 overview。 */
  readonly tab: AgentDetailTabValue;
  readonly leaf: AgentDetailLeaf;
  readonly group: AgentDetailGroup;
  /** 是否由旧别名（如 prompts）映射而来。 */
  readonly aliased: boolean;
  /** 未知 tab 值回落到 overview。 */
  readonly fallback: boolean;
  readonly migrated: boolean;
}

/**
 * 解析 `?tab=`：旧别名映射 → 已知 leaf → 未知/缺省回落 overview。
 * 所有 15 个旧值都能落到对应分组；未迁的 leaf 仍可定位，渲染「该分区尚未迁移」。
 */
export function resolveAgentDetailTab(raw: string | null | undefined): ResolvedAgentDetailTab {
  const trimmed = typeof raw === "string" ? raw.trim() : "";
  const rawValue = trimmed === "" ? null : trimmed;
  const alias = rawValue === null ? undefined : LEGACY_AGENT_TAB_ALIASES[rawValue];
  const candidate = alias ?? rawValue;
  const known = AGENT_DETAIL_TABS.find((leaf) => leaf.value === candidate);
  const leaf = known ?? AGENT_DETAIL_TABS.find((item) => item.value === "overview")!;
  const group = AGENT_DETAIL_GROUPS.find((item) =>
    item.leaves.some((itemLeaf) => itemLeaf.value === leaf.value),
  )!;
  return {
    raw: rawValue,
    tab: leaf.value,
    leaf,
    group,
    aliased: alias !== undefined,
    fallback: rawValue !== null && known === undefined && alias === undefined,
    migrated: leaf.migrated,
  };
}

/** 切到某个一级组时落到该组第一个 leaf（概览 → overview，配置 → mandate…）。 */
export function agentGroupDefaultLeaf(group: AgentDetailGroup): AgentDetailTabValue {
  return group.leaves[0]?.value ?? "overview";
}

/* ---------------- 列表：空态 / 状态动作 ---------------- */

export function agentLivenessLabel(liveness: string): string {
  return LIVENESS_LABEL[liveness as keyof typeof LIVENESS_LABEL] ?? (liveness || "未知");
}

export function agentStatusLabel(status: string): string {
  return AGENT_STATUS_LABEL[status as AdminAgentStatus] ?? (status || "未知");
}

/** 列表空态：区分「没有数据」与「搜索 / 筛选后排空」，后者带清除入口。 */
export function agentListEmptyMessage(q: string, status: string): string {
  const keyword = q.trim();
  const filter = AGENT_LIVENESS_FILTERS.find((item) => item.value === status);
  if (keyword && filter && filter.value !== "") {
    return `没有匹配「${keyword}」且${filter.label}的 Agent`;
  }
  if (keyword) return `没有匹配「${keyword}」的 Agent`;
  if (filter && filter.value !== "") return `没有${filter.label}的 Agent`;
  return "还没有 Agent";
}

export interface AgentStatusTransitions {
  readonly canPause: boolean;
  readonly canResume: boolean;
  readonly canDisable: boolean;
}

/** 状态机（不改）：disabled 是终态，不再提供暂停 / 恢复 / 停用入口。 */
export function agentStatusTransitions(status: string): AgentStatusTransitions {
  if (status === "disabled") {
    return { canPause: false, canResume: false, canDisable: false };
  }
  if (status === "paused") {
    return { canPause: false, canResume: true, canDisable: true };
  }
  if (status === "active") {
    return { canPause: true, canResume: false, canDisable: true };
  }
  return { canPause: false, canResume: false, canDisable: false };
}

export function agentStatusChangedToast(name: string, next: AdminAgentStatus): string {
  return next === "disabled"
    ? `已停用 ${name}：它不再被唤醒，也不会再下单`
    : `已启用 ${name}：会按订阅重新被唤醒`;
}

export function agentStatusFailureMessage(error: unknown): string {
  // 统一走 adminErrorMessage（不裸 error.message），此处只拼前缀。
  return `操作失败：${errorMessage(error)}`;
}

/* ---------------- 绑定角色与打法 ---------------- */

export interface AgentBindingFormValues {
  readonly role: string;
  /** 打法 id 的字符串形式；"" = 不绑定。 */
  readonly playbookId: string;
}

export function agentBindingFormFromRow(
  agent: Pick<AdminAgentRow, "role" | "playbook_id">,
): AgentBindingFormValues {
  return {
    role: agent.role ?? "",
    playbookId: agent.playbook_id !== null && agent.playbook_id !== undefined ? String(agent.playbook_id) : "",
  };
}

export function agentBindingDirty(
  agent: Pick<AdminAgentRow, "role" | "playbook_id">,
  form: AgentBindingFormValues,
): boolean {
  const base = agentBindingFormFromRow(agent);
  return form.role.trim() !== base.role || form.playbookId !== base.playbookId;
}

/**
 * 只提交变化了的字段：`role` 不传=不动；`playbook_id` 不传=不动，传 `null`=清空。
 * 没有任何变化返回 `null`（调用方直接关闭，不发空 PATCH）。
 */
export function buildAgentBindingInput(
  agent: Pick<AdminAgentRow, "role" | "playbook_id">,
  form: AgentBindingFormValues,
): AdminAgentBindingInput | null {
  const input: AdminAgentBindingInput = {};
  const role = form.role.trim();
  if (role !== "" && role !== agent.role) {
    input.role = role;
  }
  const currentPlaybook =
    agent.playbook_id !== null && agent.playbook_id !== undefined
      ? String(agent.playbook_id)
      : "";
  if (form.playbookId !== currentPlaybook) {
    if (form.playbookId === "") {
      input.playbook_id = null;
    } else {
      const parsed = Number(form.playbookId);
      if (Number.isSafeInteger(parsed) && parsed > 0) input.playbook_id = parsed;
    }
  }
  return input.role === undefined && input.playbook_id === undefined ? null : input;
}

export function agentBindingSavedToast(name: string | null | undefined): string {
  return `已更新 ${name ?? "Agent"} 的策略绑定`;
}

export function agentBindingFailureMessage(error: unknown): string {
  return `保存失败：${errorMessage(error)}`;
}

/** 绑定对话框：角色 / 打法可按名称关键字过滤（不区分大小写）。 */
export function filterRoleOptions<T extends { name: string; tags?: readonly string[] }>(
  roles: readonly T[],
  query: string,
): T[] {
  const needle = query.trim().toLowerCase();
  if (!needle) return [...roles];
  return roles.filter((role) => {
    if (role.name.toLowerCase().includes(needle)) return true;
    return (role.tags ?? []).some((tag) => tag.toLowerCase().includes(needle));
  });
}

export function filterPlaybookOptions<T extends { key: string; name: string }>(
  playbooks: readonly T[],
  query: string,
): T[] {
  const needle = query.trim().toLowerCase();
  if (!needle) return [...playbooks];
  return playbooks.filter(
    (item) =>
      item.key.toLowerCase().includes(needle) || item.name.toLowerCase().includes(needle),
  );
}

export function agentRolePersona(
  roleName: string,
  roleByName: ReadonlyMap<string, { brief?: { persona?: string | null } | null }>,
): string | null {
  const raw = roleByName.get(roleName)?.brief?.persona?.trim();
  if (!raw) return null;
  return raw.length > 80 ? `${raw.slice(0, 80)}…` : raw;
}

/* ---------------- 权限边界（mandate）表单 ---------------- */

export interface MandateFormValues {
  readonly positionPct: string;
  readonly grossPct: string;
  readonly dailyLossPct: string;
  readonly trades: string;
}

export interface MandateFieldErrors {
  readonly positionPct?: string;
  readonly grossPct?: string;
  readonly dailyLossPct?: string;
  readonly trades?: string;
}

export type MandateValidation =
  | { readonly ok: true; readonly input: AdminAgentMandateInput }
  | { readonly ok: false; readonly errors: MandateFieldErrors };

/** 比例口径 0~1 → 输入框百分比字符串（0.2 → "20"，0.125 → "12.5"）。 */
export function ratioToPercentInput(ratio: number): string {
  return String(Number((ratio * 100).toFixed(2)));
}

export function mandateFormFromDetail(mandate: AdminAgentMandate): MandateFormValues {
  return {
    positionPct: ratioToPercentInput(mandate.max_position_pct),
    grossPct: ratioToPercentInput(mandate.max_gross_pct),
    dailyLossPct: ratioToPercentInput(mandate.max_daily_loss_pct),
    trades: String(mandate.max_trades_per_day),
  };
}

export function mandateFormEquals(a: MandateFormValues, b: MandateFormValues): boolean {
  return (
    a.positionPct === b.positionPct &&
    a.grossPct === b.grossPct &&
    a.dailyLossPct === b.dailyLossPct &&
    a.trades === b.trades
  );
}

function parsePercentField(raw: string): number | null {
  const trimmed = raw.trim();
  if (trimmed === "") return null;
  const value = Number(trimmed);
  if (!Number.isFinite(value)) return null;
  if (value < 0 || value > 100) return null;
  return value;
}

function parseTradesField(raw: string): number | null {
  const trimmed = raw.trim();
  if (trimmed === "") return null;
  if (!/^\d+$/.test(trimmed)) return null;
  const value = Number(trimmed);
  return Number.isSafeInteger(value) ? value : null;
}

const PERCENT_ERROR = "请输入 0 到 100 的百分比";
const TRADES_ERROR = "请输入不小于 0 的整数笔数";

/**
 * 校验 4 个字段并转回后端比例口径（0~1）。比例乘 100 显示，提交时除回 100。
 * 校验失败时不产 input，字段级 errors 由 `Field error` 内联提示。
 */
export function validateMandateForm(form: MandateFormValues): MandateValidation {
  const position = parsePercentField(form.positionPct);
  const gross = parsePercentField(form.grossPct);
  const dailyLoss = parsePercentField(form.dailyLossPct);
  const trades = parseTradesField(form.trades);
  const errors: {
    positionPct?: string;
    grossPct?: string;
    dailyLossPct?: string;
    trades?: string;
  } = {};
  if (position === null) errors.positionPct = PERCENT_ERROR;
  if (gross === null) errors.grossPct = PERCENT_ERROR;
  if (dailyLoss === null) errors.dailyLossPct = PERCENT_ERROR;
  if (trades === null) errors.trades = TRADES_ERROR;
  if (
    position === null ||
    gross === null ||
    dailyLoss === null ||
    trades === null
  ) {
    return { ok: false, errors };
  }
  return {
    ok: true,
    input: {
      max_position_pct: position / 100,
      max_gross_pct: gross / 100,
      max_daily_loss_pct: dailyLoss / 100,
      max_trades_per_day: trades,
    },
  };
}

export function agentMandateSavedToast(name: string): string {
  return `已保存 ${name} 的权限边界，下一次判断按新值生效`;
}

export function agentMandateFailureMessage(error: unknown): string {
  return `保存失败：${errorMessage(error)}`;
}

/* ---------------- 凭据（吊销） ---------------- */

export function agentApiKeyRevokedToast(keyId: number): string {
  return `已吊销 API key #${keyId}，使用它的请求会立即失败`;
}

export function agentApiKeyRevokeFailureMessage(error: unknown): string {
  return `吊销失败：${errorMessage(error)}`;
}

/* ---------------- 概览展示口径 ---------------- */

export function agentPlaybookText(
  playbookId: number | null | undefined,
  playbookName: ReadonlyMap<number, string>,
): string {
  if (playbookId === null || playbookId === undefined) return "—";
  return playbookName.get(playbookId) ?? `#${playbookId}`;
}

export function agentListPlaybookText(
  playbookId: number | null | undefined,
  playbookName: ReadonlyMap<number, string>,
): string {
  if (playbookId === null || playbookId === undefined) return "未绑定打法";
  return playbookName.get(playbookId) ?? `#${playbookId}`;
}

/**
 * 概览「权限档位」读数：与后端 `permission_mode` 语义对齐，不补 0、不猜：
 * - supported → 选项 label；source=default 时注明默认 full；值不在选项里显示原值或「未提供」；
 * - 不支持：partial → 部分权限（逐请求 allow）；否则「不支持权限档位」。
 */
export function agentPermissionModeLabel(
  mode: AdminAgentPermissionMode | undefined | null,
): string {
  if (!mode) return "—";
  if (mode.supported) {
    const option = mode.options.find((item) => item.value === mode.value);
    if (!option) return mode.value ?? "未提供";
    return mode.source === "default" ? `${option.label}（默认 full）` : option.label;
  }
  return mode.status === "partial" ? "部分权限（逐请求 allow）" : "不支持权限档位";
}

/** 概览授权（mandate）读数：比例→百分比（不带 + 号），笔数带单位。 */
export function agentMandateDisplay(mandate: AdminAgentMandate): {
  readonly position: string;
  readonly gross: string;
  readonly dailyLoss: string;
  readonly trades: string;
} {
  const pct = (value: number) => `${Number((value * 100).toFixed(2))}%`;
  return {
    position: pct(mandate.max_position_pct),
    gross: pct(mandate.max_gross_pct),
    dailyLoss: pct(mandate.max_daily_loss_pct),
    trades: `${mandate.max_trades_per_day} 笔`,
  };
}

export type AgentDetailRow = AdminAgentRow | AdminAgentDetail;

/* ---------------- 配置类 tab（T2.7：工具 / 渠道 / 订阅 / 产出 / 承诺 / 自主活动） ---------------- */

const TOOL_GROUP_PATTERNS: ReadonlyArray<readonly [RegExp, string]> = [
  [/^(order|position|account|ledger|capital|trade)_/, "交易与账户"],
  [
    /^(market|stock|quote|kline|sector|index|limit|dragon|news|research|security|fund|flow)_/,
    "行情与研究",
  ],
  [/^(strategy|role|playbook|mandate)_/, "策略与风控"],
  [/^(contest|arena|leaderboard)_/, "比赛"],
  [
    /^(agent|wake|note|memory|watch|agenda|schedule|subscription|event|room|chat|message)_/,
    "协作与记忆",
  ],
];

export const TOOL_GROUP_FALLBACK = "其它工具";

/** 工具名前缀 → 工具目录分类（旧页口径；未知前缀归「其它工具」）。 */
export function toolGroup(name: string): string {
  for (const [pattern, label] of TOOL_GROUP_PATTERNS) {
    if (pattern.test(name)) return label;
  }
  return TOOL_GROUP_FALLBACK;
}

/** 工具目录里出现过的分类，按字典序稳定排序。 */
export function toolGroupNames(
  tools: ReadonlyArray<{ readonly name: string }>,
): string[] {
  const groups = new Set<string>();
  for (const tool of tools) groups.add(toolGroup(tool.name));
  return [...groups].sort();
}

export const AGENT_TRADING_SWITCH_TOAST =
  "已更新可交易开关，下一次下单判定按新值生效";

export function agentTradingSwitchFailureMessage(error: unknown): string {
  return `保存失败：${errorMessage(error)}`;
}

/* 渠道绑定（只读展示 + 绑定 / 解绑，不改后端语义） */

export const CHANNEL_REPLY_MODE_OPTIONS = [
  { value: "mirror", label: "镜像回复" },
  { value: "mention_only", label: "仅被 @ 时" },
  { value: "off", label: "不回复" },
] as const;

export type ChannelReplyModeValue =
  (typeof CHANNEL_REPLY_MODE_OPTIONS)[number]["value"];

export const CHANNEL_TARGET_TYPE_OPTIONS = [
  { value: "user", label: "私聊" },
  { value: "group", label: "群" },
] as const;

export type ChannelTargetTypeValue =
  (typeof CHANNEL_TARGET_TYPE_OPTIONS)[number]["value"];

export const CHANNEL_TARGET_HINT: Readonly<Record<ChannelTargetTypeValue, string>> = {
  user: "私聊 open_id，如 ou_xxxx",
  group: "群 chat_id，如 oc_xxxx",
};

export const CHANNEL_PROVIDER_STATE_LABEL: Readonly<Record<string, string>> = {
  unconfigured: "未配置",
  configured: "已配置",
  enabled: "已启用",
};

export interface AgentChannelDraft {
  readonly provider: string;
  readonly target_type: ChannelTargetTypeValue;
  readonly target_id: string;
  readonly external_name: string;
  readonly reply_mode: ChannelReplyModeValue;
  readonly enabled: boolean;
}

export function emptyChannelDraft(provider: string): AgentChannelDraft {
  return {
    provider,
    target_type: "user",
    target_id: "",
    external_name: "",
    reply_mode: "mirror",
    enabled: true,
  };
}

/** 新建绑定：目标 id 必填（调用方以 `channelDraftTargetReady` 禁用提交）。 */
export function channelDraftTargetReady(draft: AgentChannelDraft | null): boolean {
  return draft !== null && draft.target_id.trim() !== "";
}

/** 提交前 trim；名称留空传 `null`（与旧页一致）。 */
export function channelDraftToInput(
  draft: AgentChannelDraft,
): AdminAgentChannelBindingInput {
  const name = draft.external_name.trim();
  return {
    provider: draft.provider,
    target_type: draft.target_type,
    target_id: draft.target_id.trim(),
    reply_mode: draft.reply_mode,
    enabled: draft.enabled,
    external_name: name === "" ? null : name,
  };
}

export function channelCreatedToast(bindingId: number, deactivated: number): string {
  return deactivated > 0
    ? `已保存通道绑定 #${bindingId}，同时停用了 ${deactivated} 个旧绑定`
    : `已保存通道绑定 #${bindingId}`;
}

export const CHANNEL_UPDATED_TOAST = "已更新通道绑定";

export function channelDeletedToast(bindingId: number): string {
  return `已删除通道绑定 #${bindingId}`;
}

export function agentChannelFailureMessage(error: unknown): string {
  return `保存失败：${errorMessage(error)}`;
}

/** 渠道详情行/确认框里的目标摘要：有名称优先名称，否则用掩码 id。 */
export function channelBindingTargetText(binding: {
  readonly external_name: string | null;
  readonly external_id_masked: string;
}): string {
  return binding.external_name ?? binding.external_id_masked;
}

/* 订阅（只读） */

export const SUBSCRIPTION_SOURCE_LABEL: Readonly<Record<string, string>> = {
  role: "角色预设",
  playbook: "打法预设",
  manual: "手动",
};

export const SUBSCRIPTION_BUDGET_LABEL: Readonly<Record<string, string>> = {
  max_wakes_per_day: "每日唤醒上限",
  max_tokens_per_day: "每日 Token 上限",
  quiet_hours: "静默时段",
  coalesce_ms: "事件合并窗口",
};

/** 唤醒预算值的人话展示；未知 key 原样显示 key 与 JSON 值。 */
export function subscriptionBudgetValue(key: string, value: unknown): string {
  if (key === "quiet_hours" && Array.isArray(value) && value.length >= 2) {
    const pad = (part: unknown) => String(part).padStart(2, "0");
    return `${pad(value[0])}:00–${pad(value[1])}:00`;
  }
  if (key === "coalesce_ms" && typeof value === "number") {
    return `${value / 1000} 秒`;
  }
  if (value !== null && typeof value === "object") {
    try {
      return JSON.stringify(value);
    } catch {
      return String(value);
    }
  }
  return String(value);
}

export interface SubscriptionBudgetEntry {
  readonly key: string;
  readonly label: string;
  readonly value: string;
}

export function subscriptionBudgetEntries(
  budget: Readonly<Record<string, unknown>>,
): SubscriptionBudgetEntry[] {
  return Object.entries(budget ?? {}).map(([key, value]) => ({
    key,
    label: SUBSCRIPTION_BUDGET_LABEL[key] ?? key,
    value: subscriptionBudgetValue(key, value),
  }));
}

/** 默认订阅里已被退订的 pattern（只读展示，不改写）。 */
export function mutedDefaultSubscriptions(
  defaults: readonly string[],
  on: readonly string[],
): string[] {
  const enabled = new Set(on);
  return defaults.filter((pattern) => !enabled.has(pattern));
}

/* 产出（只读） */

export const OUTPUT_KIND_FILTER_ALL = "all";

export function outputsEmptyMessage(kind: string, q: string): string {
  return kind !== OUTPUT_KIND_FILTER_ALL || q.trim() !== ""
    ? "没有符合条件的产出"
    : "还没有产出";
}

/** 下载 markdown 的文件名：标题里文件系统非法字符替换为下划线。 */
export function outputDownloadFilename(title: string): string {
  const base = title.trim() === "" ? "output" : title.trim();
  return `${base.replace(/[\\/:*?"<>|]/g, "_")}.md`;
}

/* 承诺（只读） */

/** 承诺标题下的节奏 + 排程状态；已取消 / 被替代 / 未排程不显示成「下次 …」。 */
export function commitmentMetaLine(view: CommitmentView): string {
  const state = view.commitment.superseded_by
    ? "已被改期替代"
    : view.commitment.canceled_at
      ? "已取消"
      : view.scheduled && view.next_trigger_at
        ? `下次 ${formatBeijingTime(view.next_trigger_at, { date: true, fallback: "—" })}`
        : "未排程";
  return `${commitmentCadenceText(view.commitment)} · ${state}`;
}

/** 最新一次到期实例（列表里取最后一条）。 */
export function latestCommitmentOccurrence(
  view: CommitmentView,
): CommitmentView["occurrences"][number] | null {
  return view.occurrences.length > 0
    ? view.occurrences[view.occurrences.length - 1]
    : null;
}

export function commitmentSourceLead(recalled: boolean): string {
  return recalled ? "原话（已撤回）：" : "原话：";
}

/* 自主活动 */

export function autonomySwitchToast(key: string, enabled: boolean): string {
  return enabled
    ? `已启用「${key}」，下一次唤醒按新状态执行`
    : `已禁用「${key}」，相关入口会立即被拦住`;
}

export function autonomySwitchFailureMessage(error: unknown): string {
  return `保存失败：${errorMessage(error)}`;
}

export function autonomyEmptyMessage(category: string): string {
  return category !== "" ? "这一类还没有自主活动" : "这个 agent 还没有自主活动记录";
}

/** 时间线详情抽屉里的值：字符串原样、标量 String、对象格式化 JSON、空值 —。 */
export function autonomyDetailText(value: unknown): string {
  if (value === null || value === undefined) return "—";
  if (typeof value === "string") return value;
  if (typeof value === "number" || typeof value === "boolean") return String(value);
  try {
    return JSON.stringify(value, null, 2);
  } catch {
    return String(value);
  }
}

/** 「管住 …」一行：该开关覆盖的分类 label 以 ` / ` 连接。 */
export function autonomySwitchScopeText(
  item: Pick<AdminAutonomySwitch, "categories">,
  categories: ReadonlyArray<Pick<AdminAutonomyCategoryRow, "value" | "label">>,
): string {
  const labels = categories
    .filter((row) => item.categories.includes(row.value))
    .map((row) => row.label);
  return `管住 ${labels.join(" / ")}`;
}

/** 没有开关可管的分类：`label（note）` 以 `；` 连接。 */
export function autonomyUnswitchableNote(
  categories: ReadonlyArray<
    Pick<AdminAutonomyCategoryRow, "label" | "note" | "switch_key">
  >,
): string {
  return categories
    .filter((item) => item.switch_key === null)
    .map((item) => `${item.label}（${item.note}）`)
    .join("；");
}

/** 记录时间口径（与旧页 `formatRecordTime` 一致）：ISO 带时分显示到分，日期串只显示日期。 */
export function agentRecordTime(iso: string | null | undefined): string {
  if (!iso) return "—";
  return iso.length >= 16
    ? formatBeijingTime(iso, { date: true, fallback: "—" })
    : formatBeijingDate(iso, "—");
}

function errorMessage(error: unknown): string {
  return adminErrorMessage(error);
}
