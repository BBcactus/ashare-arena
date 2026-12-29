/**
 * 选股条件的人读渲染与工程换算（纯函数，不 import react/query，`node --test` 可直测）。
 *
 * 三件事必须只有一份实现，否则前端各页面口径会漂移：
 * 1. **单位换算**：引擎存 `ratio` 小数（0.05）、`multiple` 倍数（2.34）、`yuan` 元；
 *    界面按人读口径显示/输入（%, 倍, 亿），`editableNumber` / `numberFromEditable` 互为逆运算。
 * 2. **条件文本**：`量比 ≥ 2 倍` 这种口径只在这里拼，条件区、结果表摘要、空态提示共用。
 * 3. **where 重建**：design §6.5 明确「前端修改条件后重新生成 where，不直接改 agent 返回的 query」。
 *
 * 字段名/算子/枚举值一律来自 `/screen/fields` 目录（`ScreenFieldSpec`），这里只做展示映射；
 * 唯一写死的映射是交易板块代码 → 中文标签（引擎 `board` 枚举是 main/gem/star/bj）。
 */
import type {
  ScreenCondition,
  ScreenFieldSpec,
  ScreenLeaf,
  ScreenNode,
  ScreenOrderBy,
  ScreenQueryDsl,
  ScreenUnit,
} from "@/lib/screen-types";

/** 引擎算子 → 符号（`in`/`between` 保持中文，避免符号歧义）。 */
export const OP_LABEL: Record<string, string> = {
  "=": "=",
  "!=": "≠",
  ">": ">",
  ">=": "≥",
  "<": "<",
  "<=": "≤",
  in: "属于",
  not_in: "不属于",
  between: "介于",
  contains: "包含",
};

/** 字段对字段比较（`expr`）只支持有序比较，与引擎 `_EXPR_OPS` 一致。 */
export const EXPR_OPS: readonly string[] = ["=", "!=", ">", ">=", "<", "<="];

/** 交易板块：`screen` 字段目录的 `board` 枚举（北交所在引擎里叫 `bj`，不是 securities.board）。 */
export const BOARD_LABEL: Record<string, string> = {
  main: "主板",
  gem: "创业板",
  star: "科创板",
  bj: "北交所",
};

/**
 * 输入框值 = 引擎值 × 因子。**只有 ratio 乘 100**（0.05 显示成 5）。
 * 金额/股本不改写：`yuan` 字段里既有「收盘价 9.88」也有「成交额 5e9」，
 * 一律按亿换算会把股价显示成 0.0000001 亿；缩写只发生在展示层（`formatConditionValue`）。
 */
const UNIT_FACTOR: Record<ScreenUnit, number> = {
  ratio: 100,
  multiple: 1,
  yuan: 1,
  shares: 1,
  days: 1,
  count: 1,
  time: 1,
  none: 1,
};

const UNIT_SUFFIX: Record<ScreenUnit, string> = {
  ratio: "%",
  multiple: "倍",
  yuan: "元",
  shares: "股",
  days: "天",
  count: "",
  time: "",
  none: "",
};

/** 输入框单位后缀（金额「元」、股本「股」）：输入永远是引擎原值口径，不缩写成亿。 */
export function unitSuffix(spec: ScreenFieldSpec | undefined): string {
  return spec ? UNIT_SUFFIX[spec.unit] ?? "" : "";
}

/** 金额/股本展示缩写：≥1 亿 用亿，≥1 万 用万，其余用元/股（只用于条件文本，不用于输入）。 */
function abbreviate(raw: number, unit: "yuan" | "shares"): string {
  const base = unit === "yuan" ? "元" : "股";
  const scale = 1e8;
  if (Math.abs(raw) >= scale) {
    return `${trimNumber(raw / scale)} 亿${base}`;
  }
  if (Math.abs(raw) >= 1e4) {
    return `${trimNumber(raw / 1e4)} 万${base}`;
  }
  return `${trimNumber(raw)} ${base}`;
}

/** 展示用数字：最多 4 位小数，去掉尾随 0。 */
export function trimNumber(value: number): string {
  if (!Number.isFinite(value)) return "—";
  return String(Number(value.toFixed(4)));
}

/** 引擎原值 → 输入框文本（`ratio 0.05` → `"5"`，`yuan 5e9` → `"50"`）。 */
export function editableNumber(unit: ScreenUnit | undefined, value: unknown): string {
  if (value === null || value === undefined) return "";
  const raw = Number(value);
  if (!Number.isFinite(raw)) return "";
  return trimNumber(raw * (unit ? UNIT_FACTOR[unit] ?? 1 : 1));
}

/** 输入框文本 → 引擎原值（`"5"` → `ratio 0.05`，`"50"` → `yuan 5e9`）；空/非法返回 null。 */
export function numberFromEditable(
  unit: ScreenUnit | undefined,
  text: string,
): number | null {
  const cleaned = text.replace(/[,，\s]/g, "");
  if (cleaned === "") return null;
  const raw = Number(cleaned);
  if (!Number.isFinite(raw)) return null;
  return raw / (unit ? UNIT_FACTOR[unit] ?? 1 : 1);
}

export function boardLabel(code: unknown): string {
  const key = String(code ?? "");
  return BOARD_LABEL[key] ?? key;
}

/**
 * 枚举人读标签 → 引擎值（`主板` → `main`）。用户手输/编辑多选值时用；
 * 字段目录给了 `params.enum` 才需要，动态枚举（industry/concept）原样返回。
 */
export function enumValueFromLabel(
  spec: ScreenFieldSpec | undefined,
  text: string,
): string {
  const options = spec?.params?.enum ?? [];
  if (!spec || options.length === 0) return text;
  const match = options.find(
    (option) => option === text || formatConditionValue(spec, option) === text,
  );
  return match ?? text;
}

/** 条件的值文本（含单位/枚举标签）；`null` 显示 `—`，数组用顿号连接。 */
export function formatConditionValue(
  spec: ScreenFieldSpec | undefined,
  value: unknown,
): string {
  if (value === null || value === undefined) return "—";
  if (spec?.type === "bool") return value ? "是" : "否";
  if (spec?.name === "board") {
    return Array.isArray(value)
      ? value.map((entry) => boardLabel(entry)).join("、")
      : boardLabel(value);
  }
  if (Array.isArray(value)) {
    return value.map((entry) => formatConditionValue(spec, entry)).join("、");
  }
  if (spec?.type === "string" || spec?.type === "time" || spec?.type === "enum") {
    return String(value);
  }
  const raw = Number(value);
  if (!Number.isFinite(raw)) return String(value);
  if (spec?.unit === "yuan" || spec?.unit === "shares") {
    return abbreviate(raw, spec.unit);
  }
  const suffix = unitSuffix(spec);
  if (!suffix) return trimNumber(raw);
  const scaled = trimNumber(raw * (spec ? UNIT_FACTOR[spec.unit] ?? 1 : 1));
  // 百分号紧跟数字（5%），其余单位用空格（2.34 倍、5 天）。
  return spec?.unit === "ratio" ? `${scaled}${suffix}` : `${scaled} ${suffix}`;
}

/** 箱体振幅上限的人读后缀（0.12 → `（振幅上限 12%）`）。 */
function ampCapText(ampCap: number | null | undefined): string {
  if (ampCap === null || ampCap === undefined) return "";
  return `（振幅上限 ${trimNumber(ampCap * 100)}%）`;
}

/**
 * 条件的人读文本：`量比 ≥ 2 倍`、`收盘价 ≥ 5日均线`、`成交量 ≤ 5日均量 × 0.6`。
 * 字段 label 优先取目录，目录里没有时退回回调里的 label；右值字段从 `fields` 查。
 */
export function conditionText(
  spec: ScreenFieldSpec | undefined,
  condition: ScreenCondition,
  fields?: Map<string, ScreenFieldSpec>,
): string {
  const label = spec?.label ?? condition.label ?? condition.field;
  const op = condition.op ?? "=";
  const opText = OP_LABEL[op] ?? op;
  if (condition.expr) {
    const rhsLabel = fields?.get(condition.expr)?.label ?? condition.expr;
    const multiplier = Number(condition.value ?? 1);
    const factor =
      Number.isFinite(multiplier) && multiplier !== 1 ? ` × ${trimNumber(multiplier)}` : "";
    return `${label} ${opText} ${rhsLabel}${factor}${ampCapText(condition.amp_cap)}`;
  }
  return `${label} ${opText} ${formatConditionValue(spec, condition.value)}${ampCapText(condition.amp_cap)}`;
}

/** 字段能否被选来组条件：`null` = 可选；否则是人读原因（P2 未上线、不可筛选）。 */
export function fieldUnavailableReason(spec: ScreenFieldSpec): string | null {
  // P1 字段（S8 指标 / S9 板块 / S10 龙虎榜）已上线且可查询，只有 P2 与不可筛选才置灰。
  if (spec.phase === "P2") return "P2 暂不可用";
  if (!spec.queryable) return "不可筛选";
  return null;
}

/** 条件是否可用：返回人读原因（`null` = 可查询）。P2/目录外字段在这里被明确拒绝。 */
export function conditionIssue(
  spec: ScreenFieldSpec | undefined,
  condition: ScreenCondition,
): string | null {
  if (!spec) return `目录里没有字段 ${condition.field}`;
  if (fieldUnavailableReason(spec) !== null) return `${spec.label} 暂不可筛选`;
  if (condition.expr) {
    if (!EXPR_OPS.includes(condition.op)) {
      return `${spec.label} 与字段比较只支持 ${EXPR_OPS.join(" ")}`;
    }
    if (typeof condition.expr !== "string" || !condition.expr) return `${spec.label} 的右值字段无效`;
    const multiplier = Number(condition.value ?? 1);
    if (!Number.isFinite(multiplier) || multiplier <= 0) {
      return `${spec.label} 的右值系数必须大于 0`;
    }
    return ampCapIssue(spec, condition);
  }
  if (condition.amp_cap !== null && condition.amp_cap !== undefined) {
    const capIssue = ampCapIssue(spec, condition);
    if (capIssue) return capIssue;
  }
  if (!spec.ops.includes(condition.op)) return `${spec.label} 不支持算子 ${condition.op}`;
  const value = condition.value;
  if (value === null || value === undefined) return `${spec.label} 缺少参数`;
  if (condition.op === "between") {
    if (!Array.isArray(value) || value.length !== 2) return `${spec.label} 需要区间两端的值`;
    if (value.some((entry) => !Number.isFinite(Number(entry)))) {
      return `${spec.label} 的区间必须是数字`;
    }
    return null;
  }
  if (condition.op === "in" || condition.op === "not_in") {
    if (!Array.isArray(value) || value.length === 0) return `${spec.label} 需要至少一个取值`;
    return null;
  }
  if (spec.type === "bool") {
    return typeof value === "boolean" ? null : `${spec.label} 只能是是/否`;
  }
  if (spec.type === "number" || spec.type === "ratio" || spec.type === "money" || spec.type === "int") {
    return Number.isFinite(Number(value)) ? null : `${spec.label} 需要数字`;
  }
  return null;
}

/** 振幅上限只有 `box_days_*` 支持；目录里的 `params.amp_cap` 是默认值。 */
function ampCapIssue(spec: ScreenFieldSpec, condition: ScreenCondition): string | null {
  const cap = condition.amp_cap;
  if (cap === null || cap === undefined) return null;
  if (spec.params?.amp_cap === undefined) return `${spec.label} 不支持振幅上限`;
  if (!Number.isFinite(cap) || cap <= 0 || cap > 1) return `${spec.label} 的振幅上限要在 0–100% 之间`;
  return null;
}

/** 条件 → 叶子（去掉人读字段，只留 DSL 允许的键；expr/amp_cap 原样带回去）。 */
export function conditionsToLeaves(conditions: ScreenCondition[]): ScreenLeaf[] {
  return conditions.map((condition) => ({
    field: condition.field,
    op: condition.op,
    // 字段对字段时 value 是系数（引擎缺省 1），空值不能当 null 发过去。
    value: condition.expr && (condition.value === null || condition.value === undefined)
      ? 1
      : condition.value,
    ...(condition.expr ? { expr: condition.expr } : {}),
    ...(condition.amp_cap !== null && condition.amp_cap !== undefined
      ? { amp_cap: condition.amp_cap }
      : {}),
  }));
}

/** 修改后的条件重建 `where`（design §6.5：不直接改 agent 返回的 query）。 */
export function conditionsToWhere(
  conditions: ScreenCondition[],
  logic: "and" | "or" = "and",
): ScreenNode {
  const leaves = conditionsToLeaves(conditions);
  // 空组仍发 `and: []`：DSL 里空数组是合法恒真条件，`or: []` 的语义容易变。
  if (logic === "or") return { or: leaves };
  return { and: leaves };
}

/** 条件排序：把第 `index` 行上/下移一位；越界返回原数组（React 侧不用再判边界）。 */
export function moveCondition(
  conditions: ScreenCondition[],
  index: number,
  delta: -1 | 1,
): ScreenCondition[] {
  const target = index + delta;
  if (index < 0 || index >= conditions.length || target < 0 || target >= conditions.length) {
    return conditions;
  }
  const next = [...conditions];
  [next[index], next[target]] = [next[target], next[index]];
  return next;
}

/**
 * 用编辑后的条件重建查询：保留 agent 给的 `trade_date`/`order_by`/`limit`/`include`，
 * 只替换 `where`。`limit` 缺省按引擎默认 50。
 */
export function buildScreenQuery(
  base: ScreenQueryDsl | null | undefined,
  conditions: ScreenCondition[],
  logic: "and" | "or" = "and",
  sectorKind?: "concept" | "industry",
): ScreenQueryDsl {
  const rest: ScreenQueryDsl = { ...(base ?? {}) };
  delete rest.where;
  delete rest.sector_kind;
  return {
    ...rest,
    limit: rest.limit ?? 50,
    where: conditionsToWhere(conditions, logic),
    ...(sectorKind ? { sector_kind: sectorKind } : {}),
  };
}

/** 结果表当前排序（只看首条 `order_by`；多键排序留给 S11 的排序编辑）。 */
export function currentSort(query: ScreenQueryDsl | null | undefined): {
  column: string;
  direction: "asc" | "desc";
} | null {
  const first = query?.order_by?.[0];
  return first ? { column: first[0], direction: first[1] } : null;
}

/** 点列头：同列切换升/降序，换列从降序起（选股默认看大的）。 */
export function toggleSort(
  query: ScreenQueryDsl,
  column: string,
): ScreenOrderBy {
  const current = currentSort(query);
  const direction =
    current?.column === column && current.direction === "desc" ? "asc" : "desc";
  return [[column, direction]];
}

/** 空结果的文案：后端 `empty_reason` 是错误码，不能原样摊给用户，也不能说「0 只」。 */
export function emptyReasonText(reason: string | null | undefined): string {
  switch (reason) {
    case "filter.too_strict":
      return "没有股票满足全部条件";
    case "data.not_ready":
      return "当日行情还没就绪，稍后再查";
    case "universe.empty":
      return "当日没有可筛选的股票";
    case "account_constraint.excluded":
      return "候选被当前账户规则排除";
    case null:
    case undefined:
    case "":
      return "没有命中的股票";
    default:
      return `没有命中的股票（${reason}）`;
  }
}

function escapeRegExp(text: string): string {
  return text.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

/**
 * `screen.explain` 的放宽建议是引擎拼的英文串（`放宽 volume_ratio：当前 volume_ratio >= 3 …`）。
 * 展示前把字段名换成目录里的中文 label、算子换成符号；目录里没有的名字原样保留（比瞎猜好）。
 *
 * 边界用 `(?<![A-Za-z0-9_])`：避免 `vol_mult_5` 误伤 `vol_mult_20`、`close` 误伤 `pre_close`。
 */
export function localizeRelaxation(
  text: string,
  specs: Iterable<ScreenFieldSpec>,
): string {
  let localized = text;
  const ordered = [...specs].sort((left, right) => right.name.length - left.name.length);
  for (const spec of ordered) {
    if (!spec.name || spec.name === spec.label) continue;
    const pattern = new RegExp(
      `(?<![A-Za-z0-9_])${escapeRegExp(spec.name)}(?![A-Za-z0-9_])`,
      "g",
    );
    localized = localized.replace(pattern, spec.label);
  }
  return localized
    .replace(/\s*(?:>=|<=|!=|==)\s*/g, (operator) => {
      const token = operator.trim();
      const key = token === "==" ? "=" : token;
      return ` ${OP_LABEL[key] ?? token} `;
    })
    .replace(/\s*=(?!=)\s*/g, " = ")
    .replace(/ {2,}/g, " ")
    .trim();
}
