/**
 * Agent 列表 / 详情壳的纯逻辑（T2.6，parity #7 / #8）。
 *
 * 不依赖 React，Node 可直接单测：15 个 tab 的 6 组归属、旧 `?tab=` 值兼容、
 * 绑定 / 停用 / 权限边界表单的取值与回退、空态与 toast 文案。
 */
import type {
  AdminAgentBindingInput,
  AdminAgentDetail,
  AdminAgentMandate,
  AdminAgentMandateInput,
  AdminAgentPermissionMode,
  AdminAgentRow,
  AdminAgentStatus,
} from "@/lib/admin-api";
import { adminErrorMessage } from "@/lib/admin-errors";
import { AGENT_STATUS_LABEL, LIVENESS_LABEL } from "@/lib/labels";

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
  /** 本任务（T2.6）已迁的 5 个 tab；其余显示「该分区尚未迁移」。 */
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
      { value: "tools", label: "工具", migrated: false },
      { value: "rules", label: "规则", migrated: true },
      { value: "autonomy", label: "自主活动", migrated: false },
    ],
  },
  {
    key: "assets",
    label: "资产",
    leaves: [
      { value: "subscriptions", label: "订阅", migrated: false },
      { value: "outputs", label: "产出", migrated: false },
      { value: "commitments", label: "承诺", migrated: false },
    ],
  },
  {
    key: "messaging",
    label: "消息",
    leaves: [{ value: "channels", label: "渠道", migrated: false }],
  },
  {
    key: "credentials",
    label: "凭据与账单",
    leaves: [
      { value: "apikeys", label: "凭据", migrated: true },
      { value: "runs", label: "运行账", migrated: false },
      { value: "cost", label: "成本", migrated: false },
      { value: "context", label: "上下文", migrated: false },
      { value: "memory", label: "记忆", migrated: false },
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

function errorMessage(error: unknown): string {
  return adminErrorMessage(error);
}
