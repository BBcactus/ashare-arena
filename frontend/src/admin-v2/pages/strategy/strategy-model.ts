/**
 * 策略管理页纯模型（T2.9，parity #15）：表单默认值/回填、校验、payload、JSON 定位与展示口径。
 *
 * 与旧 `AdminStrategyPage.tsx` 保持同一提交语义：
 * - 角色 mandate 四个数字字段任一非法 → `mandate 四个字段都要填数字`（先于角色名校验）；
 * - 角色更新仅当名称变化时才带 `name`，不传 `source`；
 * - 打法创建先解析 template 再校验 key/名称（`key 与名称都要填`）；
 * - 打法更新先校验名称（`名称不能为空`）再解析 template，body 不含 key/source；
 * - template 解析失败额外给出行/列与等宽错误片段（T2.9 增强，不改数据结构）。
 */
import type {
  StrategyBrief,
  StrategyMandate,
  StrategyPlaybook,
  StrategyPlaybookCreateInput,
  StrategyPlaybookUpdateInput,
  StrategyRole,
  StrategyRoleCreateInput,
  StrategyRoleUpdateInput,
  StrategySource,
  StrategyStatus,
} from "@/lib/admin-api";
import { adminErrorMessage } from "@/lib/admin-errors";

/* ---------------- 长文本说明（5 固定区块） ---------------- */

export type BriefForm = Required<StrategyBrief>;

export const EMPTY_BRIEF: BriefForm = {
  persona: "",
  buy_logic: "",
  sell_logic: "",
  risk_discipline: "",
  notes: "",
};

export const BRIEF_FIELDS: readonly {
  readonly key: keyof BriefForm;
  readonly label: string;
  readonly placeholder: string;
}[] = [
  { key: "persona", label: "人设", placeholder: "角色设定、说话与决策风格" },
  { key: "buy_logic", label: "买入逻辑", placeholder: "什么条件下买" },
  { key: "sell_logic", label: "卖出逻辑", placeholder: "止盈 / 止损 / 离场" },
  { key: "risk_discipline", label: "风控纪律", placeholder: "不可逾越的红线" },
  { key: "notes", label: "注意事项", placeholder: "其他补充" },
];

/** 表单 → brief：空串剔除；全空返回 null（后端存 NULL）。 */
export function buildBrief(brief: BriefForm): StrategyBrief | null {
  const entries = Object.entries(brief)
    .map(([key, value]) => [key, value.trim()] as const)
    .filter(([, value]) => value.length > 0);
  return entries.length ? Object.fromEntries(entries) : null;
}

export function briefToForm(brief: StrategyBrief | null | undefined): BriefForm {
  return { ...EMPTY_BRIEF, ...(brief ?? {}) };
}

/* ---------------- 角色表单 ---------------- */

export interface RoleForm {
  name: string;
  /** 以下四个是百分数输入（20 表示 20%），提交时除以 100。 */
  max_position_pct: string;
  max_gross_pct: string;
  max_daily_loss_pct: string;
  max_trades_per_day: string;
  allowed_playbooks: string[];
  forbidden: string;
  /** 分类标签（游资 / 基金经理 / 短线…），逗号分隔，展示用，不参与风控。 */
  tags: string;
  style: string;
  horizon: string;
  brief: BriefForm;
  source: StrategySource;
  status: StrategyStatus;
  /** 启动模板 key（apprentice / self_created / hybrid），空表示未用模板。 */
  template_key: string;
  /** evaluation_contract JSON 文本；空表示沿用/不设置。 */
  evaluation_contract: string;
}

export const EMPTY_ROLE_FORM: RoleForm = {
  name: "",
  max_position_pct: "20",
  max_gross_pct: "80",
  max_daily_loss_pct: "3",
  max_trades_per_day: "5",
  allowed_playbooks: [],
  forbidden: "",
  tags: "",
  style: "",
  horizon: "",
  brief: { ...EMPTY_BRIEF },
  source: "user",
  status: "active",
  template_key: "",
  evaluation_contract: "",
};

export const MANDATE_ERROR = "mandate 四个字段都要填数字";
export const ROLE_NAME_ERROR = "角色名不能为空";

export const STRATEGY_TABS = [
  { value: "roles", label: "角色" },
  { value: "playbooks", label: "打法" },
  { value: "journal", label: "交易日志" },
  { value: "trial-budgets", label: "试验预算" },
  { value: "rules", label: "策略规则" },
] as const;

export const ROLE_FORM_COPY = {
  createTitle: "新建角色",
  createSubmitLabel: "创建",
  createDescription: "mandate 是交易风控的硬约束，越权直接拒单。",
  editDescription: "改动下一次风控判定就生效，正在持仓的仓位不会被强平。",
  editSubmitLabel: "保存",
} as const;

export const PLAYBOOK_FORM_COPY = {
  createTitle: "新建打法",
  createSubmitLabel: "创建",
  createDescription: "模板里的 mode / sizing_pct / stop_loss_pct 是必填键。",
  editDescription: "保存后 version 自增，模板演进可追溯。",
  editSubmitLabel: "保存",
} as const;

/** 删除角色的后果说明（旧页 parity 原文）。 */
export const ROLE_DELETE_IMPACT =
  "角色模板删除后不可恢复；已绑定它的 agent 会退回无 mandate 状态。";

export function toNumberOrNull(value: string): number | null {
  const trimmed = value.trim();
  if (!trimmed) return null;
  const num = Number(trimmed);
  return Number.isFinite(num) ? num : null;
}

export function pctText(ratio: number | null | undefined): string {
  if (ratio === null || ratio === undefined) return "—";
  const pct = ratio * 100;
  return `${Number.isInteger(pct) ? pct.toFixed(0) : pct.toFixed(1)}%`;
}

/** 列表「mandate」列口径：单票 / 总仓 / 日止损 / 日交易笔数，缺数据用 —。 */
export function mandateSummary(mandate: StrategyMandate | null | undefined): string {
  if (!mandate) return "—";
  return [
    `单票 ${pctText(mandate.max_position_pct)}`,
    `总仓 ${pctText(mandate.max_gross_pct)}`,
    `日止损 ${pctText(mandate.max_daily_loss_pct)}`,
    `日交易 ${mandate.max_trades_per_day} 笔`,
  ].join(" · ");
}

export function splitList(value: string): string[] {
  return value
    .split(/[,，\s]+/)
    .map((item) => item.trim())
    .filter(Boolean);
}

/** 表单 → mandate；任一字段非法时返回错误文案（不静默兜 0）。 */
export function buildMandate(form: RoleForm): StrategyMandate | string {
  const position = toNumberOrNull(form.max_position_pct);
  const gross = toNumberOrNull(form.max_gross_pct);
  const daily = toNumberOrNull(form.max_daily_loss_pct);
  const trades = toNumberOrNull(form.max_trades_per_day);
  if (position === null || gross === null || daily === null || trades === null) {
    return MANDATE_ERROR;
  }
  return {
    max_position_pct: position / 100,
    max_gross_pct: gross / 100,
    max_daily_loss_pct: daily / 100,
    max_trades_per_day: Math.trunc(trades),
  };
}

export interface RoleFormFieldErrors {
  readonly name?: string;
  readonly max_position_pct?: string;
  readonly max_gross_pct?: string;
  readonly max_daily_loss_pct?: string;
  readonly max_trades_per_day?: string;
  readonly template_key?: string;
  readonly evaluation_contract?: string;
  /** footer 汇总错误（与旧页同序：mandate 先于角色名）。 */
  readonly form?: string;
}

function requiredNumberError(value: string): string | undefined {
  const trimmed = value.trim();
  if (!trimmed) return "请填数字";
  return Number.isFinite(Number(trimmed)) ? undefined : "请填数字";
}

export function validateRoleForm(form: RoleForm): RoleFormFieldErrors {
  const position = requiredNumberError(form.max_position_pct);
  const gross = requiredNumberError(form.max_gross_pct);
  const daily = requiredNumberError(form.max_daily_loss_pct);
  const trades = requiredNumberError(form.max_trades_per_day);
  const name = form.name.trim() ? undefined : ROLE_NAME_ERROR;
  const contractText = form.evaluation_contract.trim();
  let contractError: string | undefined;
  if (contractText) {
    const parsed = parseTemplateText(contractText);
    if (!parsed.ok) contractError = `评估契约：${parsed.message}`;
  }
  const mandateInvalid = Boolean(position || gross || daily || trades);
  const formError = mandateInvalid
    ? MANDATE_ERROR
    : name
      ? ROLE_NAME_ERROR
      : contractError;
  return {
    ...(name ? { name } : {}),
    ...(position ? { max_position_pct: position } : {}),
    ...(gross ? { max_gross_pct: gross } : {}),
    ...(daily ? { max_daily_loss_pct: daily } : {}),
    ...(trades ? { max_trades_per_day: trades } : {}),
    ...(contractError ? { evaluation_contract: contractError } : {}),
    ...(formError ? { form: formError } : {}),
  };
}

export interface RolePayloadFields {
  readonly name: string;
  readonly mandate: StrategyMandate;
  readonly allowed_playbooks: string[];
  readonly forbidden: string[];
  readonly tags: string[];
  readonly style: string | null;
  readonly horizon: string | null;
  readonly brief: StrategyBrief | null;
  readonly status: StrategyStatus;
  readonly template_key?: string | null;
  readonly evaluation_contract?: Record<string, unknown>;
}

export type FormPayloadResult<T> =
  | { readonly ok: true; readonly input: T }
  | { readonly ok: false; readonly error: string };

function buildRolePayloadFields(
  form: RoleForm,
): FormPayloadResult<RolePayloadFields> {
  const mandate = buildMandate(form);
  if (typeof mandate === "string") return { ok: false, error: mandate };
  const name = form.name.trim();
  if (!name) return { ok: false, error: ROLE_NAME_ERROR };
  const templateKey = form.template_key.trim();
  const contractText = form.evaluation_contract.trim();
  const extra: {
    template_key?: string | null;
    evaluation_contract?: Record<string, unknown>;
  } = {};
  if (templateKey) extra.template_key = templateKey;
  if (contractText) {
    const parsed = parseTemplateText(contractText);
    if (!parsed.ok) {
      return { ok: false, error: `评估契约：${parsed.message}` };
    }
    extra.evaluation_contract = parsed.value;
  }
  return {
    ok: true,
    input: {
      name,
      mandate,
      allowed_playbooks: form.allowed_playbooks,
      forbidden: splitList(form.forbidden),
      tags: splitList(form.tags),
      style: form.style.trim() || null,
      horizon: form.horizon.trim() || null,
      brief: buildBrief(form.brief),
      status: form.status,
      ...extra,
    },
  };
}

export function buildRoleCreateInput(
  form: RoleForm,
): FormPayloadResult<StrategyRoleCreateInput> {
  const built = buildRolePayloadFields(form);
  if (!built.ok) return built;
  return { ok: true, input: { ...built.input, source: form.source } };
}

/** 更新仅当名称变化时才带 `name`，不传 `source`（旧页 parity）。 */
export function buildRoleUpdateInput(
  form: RoleForm,
  originalName: string,
): FormPayloadResult<StrategyRoleUpdateInput> {
  const built = buildRolePayloadFields(form);
  if (!built.ok) return built;
  const { name, ...rest } = built.input;
  const body: StrategyRoleUpdateInput = {
    mandate: rest.mandate,
    allowed_playbooks: rest.allowed_playbooks,
    forbidden: rest.forbidden,
    tags: rest.tags,
    style: rest.style,
    horizon: rest.horizon,
    brief: rest.brief,
    status: rest.status,
  };
  if (rest.template_key !== undefined) body.template_key = rest.template_key;
  if (rest.evaluation_contract !== undefined) {
    body.evaluation_contract = rest.evaluation_contract;
  }
  if (name !== originalName) body.name = name;
  return { ok: true, input: body };
}

/** 比例 → 百分数输入框文本；去掉浮点尾差（0.03 × 100 不写成 3.0000000000000004）。 */
export function percentInputText(ratio: number): string {
  if (!Number.isFinite(ratio)) return "";
  return String(Number((ratio * 100).toFixed(4)));
}

export function roleFormFromRole(role: StrategyRole): RoleForm {
  return {
    name: role.name,
    max_position_pct: percentInputText(role.mandate.max_position_pct),
    max_gross_pct: percentInputText(role.mandate.max_gross_pct),
    max_daily_loss_pct: percentInputText(role.mandate.max_daily_loss_pct),
    max_trades_per_day: String(role.mandate.max_trades_per_day),
    allowed_playbooks: [...role.allowed_playbooks],
    forbidden: role.forbidden.join(", "),
    tags: role.tags.join(", "),
    style: role.style ?? "",
    horizon: role.horizon ?? "",
    brief: briefToForm(role.brief),
    source: role.source,
    status: role.status,
    template_key: role.template_key ?? "",
    evaluation_contract:
      role.evaluation_contract && Object.keys(role.evaluation_contract).length
        ? JSON.stringify(role.evaluation_contract, null, 2)
        : "",
  };
}

function briefEquals(a: BriefForm, b: BriefForm): boolean {
  return (Object.keys(EMPTY_BRIEF) as (keyof BriefForm)[]).every(
    (key) => a[key] === b[key],
  );
}

export function roleFormIsDirty(form: RoleForm, base: RoleForm): boolean {
  return (
    form.name !== base.name ||
    form.max_position_pct !== base.max_position_pct ||
    form.max_gross_pct !== base.max_gross_pct ||
    form.max_daily_loss_pct !== base.max_daily_loss_pct ||
    form.max_trades_per_day !== base.max_trades_per_day ||
    form.allowed_playbooks.length !== base.allowed_playbooks.length ||
    form.allowed_playbooks.some(
      (key, index) => key !== base.allowed_playbooks[index],
    ) ||
    form.forbidden !== base.forbidden ||
    form.tags !== base.tags ||
    form.style !== base.style ||
    form.horizon !== base.horizon ||
    !briefEquals(form.brief, base.brief) ||
    form.source !== base.source ||
    form.status !== base.status ||
    form.template_key !== base.template_key ||
    form.evaluation_contract !== base.evaluation_contract
  );
}

/* ---------------- 打法表单 ---------------- */

export interface PlaybookForm {
  key: string;
  name: string;
  description: string;
  status: StrategyStatus;
  source: StrategySource;
  template: string;
}

export const DEFAULT_PLAYBOOK_TEMPLATE = `{
  "mode": "daban",
  "sizing_pct": 20,
  "stop_loss_pct": -5
}`;

export const EMPTY_PLAYBOOK_FORM: PlaybookForm = {
  key: "",
  name: "",
  description: "",
  status: "active",
  source: "user",
  template: DEFAULT_PLAYBOOK_TEMPLATE,
};

export function playbookFormFromPlaybook(playbook: StrategyPlaybook): PlaybookForm {
  return {
    key: playbook.key,
    name: playbook.name,
    description: playbook.description ?? "",
    status: playbook.status,
    source: playbook.source,
    template: JSON.stringify(playbook.template ?? {}, null, 2),
  };
}

export function playbookFormIsDirty(
  form: PlaybookForm,
  base: PlaybookForm,
): boolean {
  return (
    form.key !== base.key ||
    form.name !== base.name ||
    form.description !== base.description ||
    form.status !== base.status ||
    form.source !== base.source ||
    form.template !== base.template
  );
}

/* ---------------- template JSON 解析与错误定位 ---------------- */

export interface JsonErrorLocation {
  readonly line: number;
  readonly column: number;
}

function clampPosition(text: string, position: number | null): number {
  if (position === null || !Number.isFinite(position)) return text.length;
  return Math.min(Math.max(Math.trunc(position), 0), text.length);
}

/**
 * 把字符偏移量换算成 1-based 行/列。
 * 无 position（如 `Unexpected end of JSON input`）时按文本末尾定位。
 */
export function locateJsonError(
  text: string,
  position: number | null,
): JsonErrorLocation {
  const clamped = clampPosition(text, position);
  const before = text.slice(0, clamped);
  const lines = before.split("\n");
  const last = lines[lines.length - 1] ?? "";
  return { line: lines.length, column: Array.from(last).length + 1 };
}

function jsonErrorPosition(message: string): number | null {
  const match = /at position (\d+)/.exec(message);
  return match ? Number(match[1]) : null;
}

function jsonErrorReportedLocation(message: string): JsonErrorLocation | null {
  const match = /line (\d+) column (\d+)/.exec(message);
  if (!match) return null;
  return { line: Number(match[1]), column: Number(match[2]) };
}

/*
 * V8 不同版本 `JSON.parse` 的错误文案不一致：有的带 `at position N`，有的（Node 24）
 * 只给一段上下文摘录、不给位置。原生消息拿不到位置时用最小 JSON 扫描器定位首个
 * 语法错误的下标（只用于报告 行/列，不替代 `JSON.parse` 的判定）。
 */
type JsonScanResult =
  | { readonly ok: true; readonly next: number }
  | { readonly ok: false; readonly at: number };

function skipJsonWhitespace(text: string, start: number): number {
  let index = start;
  while (index < text.length) {
    const ch = text[index];
    if (ch === " " || ch === "\t" || ch === "\n" || ch === "\r") index += 1;
    else break;
  }
  return index;
}

function scanJsonString(text: string, start: number): JsonScanResult {
  let index = start;
  while (index < text.length) {
    const ch = text[index];
    if (ch === '"') return { ok: true, next: index + 1 };
    if (ch === "\\") {
      const escape = text[index + 1];
      if (escape === undefined) return { ok: false, at: text.length };
      if (escape === "u") {
        if (!/^[0-9a-fA-F]{4}$/.test(text.slice(index + 2, index + 6))) {
          return { ok: false, at: index };
        }
        index += 6;
        continue;
      }
      if (!'"\\/bfnrt'.includes(escape)) return { ok: false, at: index };
      index += 2;
      continue;
    }
    if (ch.charCodeAt(0) < 0x20) return { ok: false, at: index };
    index += 1;
  }
  return { ok: false, at: text.length };
}

function scanJsonNumber(text: string, start: number): JsonScanResult {
  const match = /^-?(?:0|[1-9]\d*)(?:\.\d+)?(?:[eE][+-]?\d+)?/.exec(
    text.slice(start),
  );
  if (!match || match[0] === "-") return { ok: false, at: start };
  return { ok: true, next: start + match[0].length };
}

function scanJsonValue(text: string, start: number): JsonScanResult {
  const index = skipJsonWhitespace(text, start);
  if (index >= text.length) return { ok: false, at: index };
  const ch = text[index];
  if (ch === "{") return scanJsonObject(text, index + 1);
  if (ch === "[") return scanJsonArray(text, index + 1);
  if (ch === '"') return scanJsonString(text, index + 1);
  if (ch === "-" || (ch >= "0" && ch <= "9")) return scanJsonNumber(text, index);
  for (const literal of ["true", "false", "null"]) {
    if (text.startsWith(literal, index)) {
      return { ok: true, next: index + literal.length };
    }
  }
  return { ok: false, at: index };
}

function scanJsonObject(text: string, start: number): JsonScanResult {
  let index = skipJsonWhitespace(text, start);
  if (text[index] === "}") return { ok: true, next: index + 1 };
  for (;;) {
    index = skipJsonWhitespace(text, index);
    if (text[index] !== '"') return { ok: false, at: index };
    const key = scanJsonString(text, index + 1);
    if (!key.ok) return key;
    index = skipJsonWhitespace(text, key.next);
    if (text[index] !== ":") return { ok: false, at: index };
    const value = scanJsonValue(text, index + 1);
    if (!value.ok) return value;
    index = skipJsonWhitespace(text, value.next);
    if (text[index] === ",") {
      index += 1;
      continue;
    }
    if (text[index] === "}") return { ok: true, next: index + 1 };
    return { ok: false, at: index };
  }
}

function scanJsonArray(text: string, start: number): JsonScanResult {
  let index = skipJsonWhitespace(text, start);
  if (text[index] === "]") return { ok: true, next: index + 1 };
  for (;;) {
    const value = scanJsonValue(text, index);
    if (!value.ok) return value;
    index = skipJsonWhitespace(text, value.next);
    if (text[index] === ",") {
      index += 1;
      continue;
    }
    if (text[index] === "]") return { ok: true, next: index + 1 };
    return { ok: false, at: index };
  }
}

/** 扫描器定位的首个语法错误下标；扫描通过返回 null。 */
export function scanJsonSyntaxError(text: string): number | null {
  const result = scanJsonValue(text, 0);
  if (!result.ok) return result.at;
  const end = skipJsonWhitespace(text, result.next);
  return end < text.length ? end : null;
}

/** 等宽错误片段：出错行带行号 + 下方 ^ 指向列（1 行出错 + 1 行 caret）。 */
export function templateErrorExcerpt(
  text: string,
  line: number,
  column: number,
): string {
  const sourceLine = text.split("\n")[line - 1] ?? "";
  const gutter = String(line);
  const pad = " ".repeat(Math.max(0, column - 1));
  return `${gutter} | ${sourceLine}\n${" ".repeat(gutter.length)} | ${pad}^`;
}

export type TemplateParseResult =
  | { readonly ok: true; readonly value: Record<string, unknown> }
  | {
      readonly ok: false;
      readonly message: string;
      readonly line?: number;
      readonly column?: number;
      readonly excerpt?: string;
    };

/** template 是 JSON textarea：非对象/数组单独报；语法错给出行/列 + 等宽片段。 */
export function parseTemplateText(text: string): TemplateParseResult {
  let parsed: unknown;
  try {
    parsed = JSON.parse(text) as unknown;
  } catch (error) {
    const raw = error instanceof Error ? error.message : String(error);
    const position = jsonErrorPosition(raw);
    const scanned = scanJsonSyntaxError(text);
    const location =
      position !== null
        ? locateJsonError(text, position)
        : (jsonErrorReportedLocation(raw) ??
          locateJsonError(text, scanned));
    return {
      ok: false,
      message: `template 不是合法 JSON：第 ${location.line} 行第 ${location.column} 列（${raw}）`,
      line: location.line,
      column: location.column,
      excerpt: templateErrorExcerpt(text, location.line, location.column),
    };
  }
  if (parsed === null || typeof parsed !== "object" || Array.isArray(parsed)) {
    return { ok: false, message: "template 必须是 JSON 对象" };
  }
  return { ok: true, value: parsed as Record<string, unknown> };
}

export interface PlaybookFormErrors {
  readonly key?: string;
  readonly name?: string;
  readonly template?: string;
  /** 仅当 template 语法错且定位成功时有值：等宽错误片段。 */
  readonly templateExcerpt?: string;
  /** footer 汇总错误（与旧页同序）。 */
  readonly form?: string;
}

export interface PlaybookValidation {
  readonly errors: PlaybookFormErrors;
  readonly template: Record<string, unknown> | null;
}

export const PLAYBOOK_KEY_NAME_ERROR = "key 与名称都要填";
export const PLAYBOOK_NAME_ERROR = "名称不能为空";

export function validatePlaybookForm(
  form: PlaybookForm,
  mode: "create" | "edit",
): PlaybookValidation {
  const parsed = parseTemplateText(form.template);
  const keyMissing = mode === "create" && !form.key.trim();
  const nameMissing = !form.name.trim();
  const errors: {
    key?: string;
    name?: string;
    template?: string;
    templateExcerpt?: string;
    form?: string;
  } = {};
  if (keyMissing) errors.key = "请填写 key";
  if (nameMissing) {
    errors.name = mode === "create" ? "请填写名称" : PLAYBOOK_NAME_ERROR;
  }
  if (!parsed.ok) {
    errors.template = parsed.message;
    if (parsed.excerpt) errors.templateExcerpt = parsed.excerpt;
  }
  if (mode === "create") {
    if (!parsed.ok) errors.form = parsed.message;
    else if (keyMissing || nameMissing) errors.form = PLAYBOOK_KEY_NAME_ERROR;
  } else {
    if (nameMissing) errors.form = PLAYBOOK_NAME_ERROR;
    else if (!parsed.ok) errors.form = parsed.message;
  }
  return { errors, template: parsed.ok ? parsed.value : null };
}

export function buildPlaybookCreateInput(
  form: PlaybookForm,
): FormPayloadResult<StrategyPlaybookCreateInput> {
  const { errors, template } = validatePlaybookForm(form, "create");
  if (!template) return { ok: false, error: errors.form ?? "template 不合法" };
  if (errors.key || errors.name) {
    return { ok: false, error: PLAYBOOK_KEY_NAME_ERROR };
  }
  return {
    ok: true,
    input: {
      key: form.key.trim(),
      name: form.name.trim(),
      template,
      description: form.description.trim() || null,
      source: form.source,
      status: form.status,
    },
  };
}

export function buildPlaybookUpdateInput(
  form: PlaybookForm,
): FormPayloadResult<StrategyPlaybookUpdateInput> {
  const { errors, template } = validatePlaybookForm(form, "edit");
  const name = form.name.trim();
  if (!name) return { ok: false, error: PLAYBOOK_NAME_ERROR };
  if (!template) return { ok: false, error: errors.form ?? "template 不合法" };
  return {
    ok: true,
    input: {
      template,
      name,
      description: form.description.trim() || null,
      status: form.status,
    },
  };
}

/* ---------------- 提示文案与列表展示辅助 ---------------- */

export function joinWarnings(warnings: readonly string[] | null | undefined): string {
  return (warnings ?? []).join("；");
}

export function roleSavedToast(
  action: "create" | "update",
  name: string,
  warnings: readonly string[] = [],
): string {
  const base = `${action === "create" ? "已创建" : "已保存"}角色「${name}」`;
  const tail = joinWarnings(warnings);
  return tail ? `${base}：${tail}` : base;
}

export function roleDeletedToast(name: string): string {
  return `已删除角色「${name}」`;
}

export function playbookSavedToast(
  action: "create" | "update",
  key: string,
): string {
  return `${action === "create" ? "已创建" : "已保存"}打法「${key}」`;
}

/** 刷新失败时保留旧数据，文案统一经 `adminErrorMessage` 转译。 */
export function strategyRefreshFailureMessage(error: unknown): string {
  return `刷新失败，下面仍是上次的结果：${adminErrorMessage(error)}`;
}
