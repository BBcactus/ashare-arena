/**
 * 账户管理页的纯函数模型（T2.1）：筛选/搜索/分页、规则表单校验与换算、
 * 可搜索选择器的匹配、明细分页条件文案、以及各动作的禁用原因与影响面文案。
 *
 * 不 import react / query，node --test 可直测；组件只负责把它们接到 UI 上。
 * 口径对齐旧 `AdminAccountsPage.tsx` 与 `admin-account-rules-dialog.tsx`，
 * 差异按 plan §3 parity #2：筛选/分页进 URL、可搜索选择、禁用原因可见、错误统一。
 */
import type {
  AdminAccount,
  AdminAgentOption,
  AdminPrincipalOption,
  AdminAccountRulesInput,
  PlatformUser,
} from "@/lib/admin-api";
import { isContestAccount } from "@/lib/account-status";
import { formatPrice } from "@/lib/format";
import { BOARD_LABEL } from "@/lib/trade-rule-format";
import type { TriggerItem } from "@/lib/types";

/* ---------------- 列表筛选 / 搜索 / 分页 ---------------- */

export const ACCOUNT_FILTERS = ["all", "personal", "contest", "archived"] as const;
export type AccountFilter = (typeof ACCOUNT_FILTERS)[number];

export const ACCOUNT_FILTER_LABEL: Record<AccountFilter, string> = {
  all: "全部",
  personal: "个人",
  contest: "比赛",
  archived: "已归档",
};

export const ACCOUNTS_PAGE_SIZE = 20;

/** URL `?status=` → 合法筛选项；非法/缺失回落「全部」。默认值不进 URL 由 useUrlListState 保证。 */
export function normalizeAccountFilter(raw: unknown): AccountFilter {
  return typeof raw === "string" && (ACCOUNT_FILTERS as readonly string[]).includes(raw)
    ? (raw as AccountFilter)
    : "all";
}

/** principal_id → 归属人展示名：个人主体用用户名，agent 主体用 agent 名（旧页同口径）。 */
export function accountOwnerMap(
  users: readonly PlatformUser[],
  agents: readonly AdminAgentOption[],
): Map<string, string> {
  const map = new Map<string, string>();
  for (const user of users) map.set(user.principal_id, user.username);
  for (const agent of agents) map.set(agent.principal_id, agent.name);
  return map;
}

export function ownerLabel(
  principalId: string,
  owners: ReadonlyMap<string, string>,
): string {
  return owners.get(principalId) ?? `#${principalId.slice(0, 8)}`;
}

export function boundAgentNames(
  account: Pick<AdminAccount, "bound_agent_ids">,
  agents: readonly Pick<AdminAgentOption, "agent_id" | "name">[],
): string[] {
  const byId = new Map(agents.map((agent) => [agent.agent_id, agent.name]));
  return account.bound_agent_ids.map((id) => byId.get(id) ?? id.slice(0, 8));
}

export function boundAgentText(
  account: Pick<AdminAccount, "bound_agent_ids">,
  agents: readonly Pick<AdminAgentOption, "agent_id" | "name">[],
): string {
  const names = boundAgentNames(account, agents);
  return names.length > 0 ? names.join("、") : "未绑定 Agent";
}

export function accountKind(account: Pick<AdminAccount, "contest_id" | "source">): string {
  return isContestAccount(account) ? "比赛" : "个人";
}

/** 板块列表压成一行：全开/全禁比列四个更好读，部分放开才逐项列（旧页同口径）。 */
export function boardsText(boards: readonly string[]): string {
  if (boards.length === 0) return "禁止买入";
  if (boards.length >= Object.keys(BOARD_LABEL).length) return "全部";
  return boards.map((key) => BOARD_LABEL[key] ?? key).join("、");
}

export interface AccountListQuery {
  readonly keyword: string;
  readonly status: AccountFilter;
  readonly owners: ReadonlyMap<string, string>;
}

/**
 * 关键词 + 账户类别筛选：
 * - 关键词匹配账户名 / account_id / 归属人名 / 已绑定 agent id（大小写不敏感）；
 * - 「已归档」只看归档；其余筛选先排除归档，再按是否比赛账户分「个人 / 比赛」，「全部」= 全部未归档。
 */
export function filterAccounts(
  accounts: readonly AdminAccount[],
  query: AccountListQuery,
): AdminAccount[] {
  const key = query.keyword.trim().toLowerCase();
  return accounts.filter((account) => {
    if (key) {
      const haystack = [
        account.name,
        account.account_id,
        query.owners.get(account.principal_id) ?? "",
        ...account.bound_agent_ids,
      ];
      if (!haystack.some((value) => value.toLowerCase().includes(key))) return false;
    }
    if (query.status === "archived") return account.archived;
    if (account.archived) return false;
    if (query.status === "contest") return isContestAccount(account);
    if (query.status === "personal") return !isContestAccount(account);
    return true;
  });
}

export interface PagedAccounts<T = AdminAccount> {
  readonly items: T[];
  readonly page: number;
  readonly pageCount: number;
  readonly total: number;
}

/** 客户端分页：页码越界（如删到最后一页空了）回落到最后一页，不渲染空页。 */
export function paginateAccounts<T>(
  items: readonly T[],
  page: number,
  pageSize: number = ACCOUNTS_PAGE_SIZE,
): PagedAccounts<T> {
  const total = items.length;
  const pageCount = Math.max(1, Math.ceil(total / pageSize));
  const safePage = Math.min(Math.max(1, Math.trunc(page) || 1), pageCount);
  const start = (safePage - 1) * pageSize;
  return {
    items: items.slice(start, start + pageSize),
    page: safePage,
    pageCount,
    total,
  };
}

/* ---------------- 动作禁用原因（可见，不只 title） ---------------- */

export const CONTEST_RULES_REASON = "比赛账户的交易规则由赛制指定";
export const CONTEST_ARCHIVE_REASON = "比赛账户由赛制统一管理，不能归档、恢复或删除";
export const CONTEST_DELETE_REASON = CONTEST_ARCHIVE_REASON;
export const ARCHIVED_BIND_REASON = "已归档账户不能绑定 Agent";
export const ARCHIVED_RULES_NOTE = "已归档账户的规则不参与下单";

export interface ActionAvailability {
  readonly allowed: boolean;
  readonly reason: string | null;
}

function decide(reason: string | null): ActionAvailability {
  return reason ? { allowed: false, reason } : { allowed: true, reason: null };
}

export function canEditRules(account: AdminAccount): ActionAvailability {
  return decide(isContestAccount(account) ? CONTEST_RULES_REASON : null);
}

export function canArchiveOrRestore(account: AdminAccount): ActionAvailability {
  return decide(isContestAccount(account) ? CONTEST_ARCHIVE_REASON : null);
}

export function canDeleteAccount(account: AdminAccount): ActionAvailability {
  return decide(isContestAccount(account) ? CONTEST_DELETE_REASON : null);
}

/**
 * 绑定：只有已归档账户被拦（旧页 `disabled={account.archived}`）。
 * 一个账户可以依次绑多个 Agent（`bound_agent_ids` 是数组，第一个是默认）；
 * 已绑定的 Agent 在弹窗里单独置灰，不在这里挡掉整个入口。
 */
export function canBindAgent(account: AdminAccount): ActionAvailability {
  if (account.archived) return decide(ARCHIVED_BIND_REASON);
  return decide(null);
}

export function canUnbindAgent(account: AdminAccount): ActionAvailability {
  if (account.bound_agent_ids.length === 0) return decide("这个账户还没有绑定 Agent");
  return decide(null);
}

/* ---------------- 新建 / 改名表单校验 ---------------- */

export const ACCOUNT_NAME_MAX_LENGTH = 32;
export const DEFAULT_INITIAL_CAPITAL = "1000000";

export interface NewAccountForm {
  readonly principalId: string | null;
  readonly name: string;
  readonly capital: string;
}

export interface NewAccountValidation {
  readonly ok: boolean;
  readonly field?: "principal" | "name" | "capital";
  readonly error?: string;
  readonly value?: { principal_id: string; name?: string; initial_capital: number };
}

export const NEW_ACCOUNT_FIELD_ERROR = {
  principal: "请选择归属人",
  name: `账户名最多 ${ACCOUNT_NAME_MAX_LENGTH} 个字符`,
  capital: "初始本金要不少于 1 元",
} as const;

/** 本金：≥1 元的有限数字（元）；账户名可留空（后端自动编号），填了则 ≤32 字。 */
export function validateNewAccount(form: NewAccountForm): NewAccountValidation {
  if (!form.principalId) {
    return { ok: false, field: "principal", error: NEW_ACCOUNT_FIELD_ERROR.principal };
  }
  const name = form.name.trim();
  if (name.length > ACCOUNT_NAME_MAX_LENGTH) {
    return { ok: false, field: "name", error: NEW_ACCOUNT_FIELD_ERROR.name };
  }
  const capitalText = form.capital.trim();
  const capital = Number(capitalText);
  if (capitalText === "" || !Number.isFinite(capital) || capital < 1) {
    return { ok: false, field: "capital", error: NEW_ACCOUNT_FIELD_ERROR.capital };
  }
  return {
    ok: true,
    value: {
      principal_id: form.principalId,
      ...(name ? { name } : {}),
      initial_capital: capital,
    },
  };
}

export const RENAME_EMPTY_ERROR = "账户名不能为空";

export function validateRename(name: string): { ok: boolean; value?: string; error?: string } {
  const value = name.trim();
  if (!value) return { ok: false, error: RENAME_EMPTY_ERROR };
  if (value.length > ACCOUNT_NAME_MAX_LENGTH) {
    return { ok: false, error: NEW_ACCOUNT_FIELD_ERROR.name };
  }
  return { ok: true, value };
}

/* ---------------- 可搜索选择器 ---------------- */

export function filterPrincipals(
  principals: readonly AdminPrincipalOption[],
  keyword: string,
): AdminPrincipalOption[] {
  const key = keyword.trim().toLowerCase();
  if (!key) return [...principals];
  return principals.filter((principal) =>
    [principal.display_name, principal.principal_id, principal.kind].some((value) =>
      value.toLowerCase().includes(key),
    ),
  );
}

export function principalOptionLabel(principal: AdminPrincipalOption): string {
  return principal.display_name || `#${principal.principal_id}`;
}

export function filterAgents(
  agents: readonly AdminAgentOption[],
  keyword: string,
  statusLabel: (agent: AdminAgentOption) => string,
): AdminAgentOption[] {
  const key = keyword.trim().toLowerCase();
  if (!key) return [...agents];
  return agents.filter((agent) =>
    [agent.name, agent.agent_id, agent.status, statusLabel(agent)].some((value) =>
      value.toLowerCase().includes(key),
    ),
  );
}

export const SELECT_PRINCIPAL_ERROR = "请选择归属人";
export const SELECT_AGENT_ERROR = "请选择要绑定的 Agent";
export const SELECT_UNBIND_AGENT_ERROR = "请选择要解绑的 Agent";

/* ---------------- 确认框影响面（写清保留/失去） ---------------- */

export function unbindImpact(account: AdminAccount, agentName: string): string {
  return `「${account.name}」解绑 ${agentName} 后，该 agent 不能再操作这个账户；账户资金、持仓与流水保留。之后可重新绑定。`;
}

export function archiveImpact(account: AdminAccount): string {
  return `归档「${account.name}」后不能再下单、绑定 Agent 或修改规则；现金、持仓与流水保留，可随时恢复。`;
}

export function restoreImpact(account: AdminAccount): string {
  return `恢复「${account.name}」后可重新下单与绑定 Agent；恢复的账户回到未归档列表。`;
}

export function deleteImpact(account: AdminAccount): string {
  return `「${account.name}」删除后不可恢复；有交易记录的账户只能归档。`;
}

export function createSuccessToast(name: string): string {
  return name ? `已创建账户「${name}」` : "已创建账户";
}

export function renameSuccessToast(name: string): string {
  return `已改名为「${name}」`;
}

export function archiveSuccessToast(name: string): string {
  return `已归档「${name}」`;
}

export function restoreSuccessToast(name: string): string {
  return `已恢复「${name}」`;
}

export function deleteSuccessToast(name: string): string {
  return `已删除「${name}」`;
}

export function bindSuccessToast(agentName: string): string {
  return `已绑定 Agent「${agentName}」`;
}

export function unbindSuccessToast(agentName: string): string {
  return `已解绑 Agent「${agentName}」`;
}

export function rulesSuccessToast(name: string): string {
  return `已更新「${name}」的执行边界`;
}

/* ---------------- 执行边界（规则）表单 ---------------- */

export const PCT_ERROR = "百分比要在 0 到 100 之间";
export const TRADES_PER_DAY_ERROR = "每日笔数要在 0 到 1000 之间";

export const BUY_BOARDS: ReadonlyArray<readonly [string, string]> = Object.entries(BOARD_LABEL);

export function boardsHint(selected: readonly string[]): string {
  return selected.length === 0
    ? "未选任何板块：禁止全部板块买入。"
    : "只允许买入选中板块，卖出不受限。";
}

export interface AccountRulesForm {
  readonly maxPositionPct: string;
  readonly maxGrossPct: string;
  readonly maxDailyLossPct: string;
  readonly maxTradesPerDay: string;
  readonly allowedBoards: string[];
  readonly allowedPlaybooks: string;
  readonly forbidden: string;
}

function pctText(ratio: unknown): string {
  const value = typeof ratio === "number" ? ratio : Number(ratio);
  if (!Number.isFinite(value)) return "";
  return String(Number((value * 100).toFixed(2)));
}

function intText(value: unknown): string {
  const n = typeof value === "number" ? value : Number(value);
  return Number.isFinite(n) ? String(Math.trunc(n)) : "";
}

export function rulesFormFromAccount(account: Pick<AdminAccount, "rules">): AccountRulesForm {
  const mandate = account.rules?.mandate;
  return {
    maxPositionPct: pctText(mandate?.max_position_pct),
    maxGrossPct: pctText(mandate?.max_gross_pct),
    maxDailyLossPct: pctText(mandate?.max_daily_loss_pct),
    maxTradesPerDay: intText(mandate?.max_trades_per_day),
    allowedBoards: [...(account.rules?.allowed_boards ?? [])],
    allowedPlaybooks: (account.rules?.allowed_playbooks ?? []).join(", "),
    forbidden: (account.rules?.forbidden ?? []).join(", "),
  };
}

export function rulesFormIsDirty(account: AdminAccount, form: AccountRulesForm): boolean {
  const initial = rulesFormFromAccount(account);
  return (
    initial.maxPositionPct !== form.maxPositionPct ||
    initial.maxGrossPct !== form.maxGrossPct ||
    initial.maxDailyLossPct !== form.maxDailyLossPct ||
    initial.maxTradesPerDay !== form.maxTradesPerDay ||
    initial.allowedBoards.join(",") !== form.allowedBoards.join(",") ||
    initial.allowedPlaybooks !== form.allowedPlaybooks ||
    initial.forbidden !== form.forbidden
  );
}

/** 打法 key：逗号（中英文）或空白分隔，去空项。 */
export function splitRuleKeys(text: string): string[] {
  return text
    .split(/[,，\s]+/)
    .map((item) => item.trim())
    .filter(Boolean);
}

export interface RulesValidation {
  readonly ok: boolean;
  readonly field?: "maxPositionPct" | "maxGrossPct" | "maxDailyLossPct" | "maxTradesPerDay";
  readonly error?: string;
  readonly value?: AdminAccountRulesInput;
}

function parsePct(text: string): number | null {
  const raw = text.trim();
  if (raw === "") return null;
  const value = Number(raw);
  if (!Number.isFinite(value) || value <= 0 || value > 100) return null;
  return value;
}

export function validateRulesForm(form: AccountRulesForm): RulesValidation {
  const position = parsePct(form.maxPositionPct);
  if (position === null) {
    return { ok: false, field: "maxPositionPct", error: PCT_ERROR };
  }
  const gross = parsePct(form.maxGrossPct);
  if (gross === null) {
    return { ok: false, field: "maxGrossPct", error: PCT_ERROR };
  }
  const dailyLoss = parsePct(form.maxDailyLossPct);
  if (dailyLoss === null) {
    return { ok: false, field: "maxDailyLossPct", error: PCT_ERROR };
  }
  const tradesRaw = form.maxTradesPerDay.trim();
  const trades = Number(tradesRaw);
  if (
    tradesRaw === "" ||
    !Number.isFinite(trades) ||
    !Number.isInteger(trades) ||
    trades < 0 ||
    trades > 1000
  ) {
    return { ok: false, field: "maxTradesPerDay", error: TRADES_PER_DAY_ERROR };
  }
  return {
    ok: true,
    value: {
      max_position_pct: position / 100,
      max_gross_pct: gross / 100,
      max_daily_loss_pct: dailyLoss / 100,
      max_trades_per_day: trades,
      allowed_boards: [...form.allowedBoards],
      allowed_playbooks: splitRuleKeys(form.allowedPlaybooks),
      forbidden: splitRuleKeys(form.forbidden),
    },
  };
}

/* ---------------- 交易明细抽屉 ---------------- */

export const ACCOUNT_DETAIL_TABS = ["positions", "orders", "trades", "triggers", "ledger"] as const;
export type AccountDetailTab = (typeof ACCOUNT_DETAIL_TABS)[number];

export const ACCOUNT_DETAIL_TAB_LABEL: Record<AccountDetailTab, string> = {
  positions: "持仓",
  orders: "委托",
  trades: "成交",
  triggers: "条件单",
  ledger: "流水",
};

export const TRIGGER_VALIDITY_SAME_DAY = "当日";
export const LEDGER_EMPTY_CELL = "—";

/** 条件单触发条件文案（对齐旧 `triggers-table.tsx#triggerConditionText`）。 */
export function triggerConditionText(
  row: Pick<TriggerItem, "stop_price" | "take_profit_price" | "trigger_price">,
): string {
  if (row.stop_price != null) return `≤ ${formatPrice(row.stop_price)}`;
  if (row.take_profit_price != null) return `≥ ${formatPrice(row.take_profit_price)}`;
  if (row.trigger_price != null) return `触及 ${formatPrice(row.trigger_price)}`;
  return "—";
}

export function ledgerQtyText(deltaQty: number): string {
  return deltaQty === 0 ? LEDGER_EMPTY_CELL : String(deltaQty);
}
