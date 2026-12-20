/**
 * 比赛管理 v2 纯函数口径（T2.3，parity #4）。
 *
 * 赛制参数表单草稿 ↔ 后端 `ContestParams` 的互转、提交闸门、权限无关的状态文案与
 * URL 赛事 id 解析都收在这里，页面组件只负责渲染与调 mutation（SSR 测试直接断言本文件）。
 * 状态中文名统一走 `@/lib/labels`，不复制一份。
 */
import type { AdminContestInput } from "@/lib/admin-api";
import type { AdminContestPromptPreset } from "@/lib/admin-contest-api";
import {
  CONTEST_BOARD_OPTIONS,
  type ContestAllowedBoards,
} from "@/lib/contest-board-rules";
import type {
  Contest,
  ContestDuration,
  ContestEligibility,
  ContestParams,
  ContestStatus,
} from "@/lib/competition-types";
import { withOptionalPromptText } from "@/lib/admin-contest-prompts";
import { formatAmount } from "@/lib/format";
import { CONTEST_STATUS_LABEL, labelOf } from "@/lib/labels";
import { formatBeijingTime } from "@/lib/time";
import type { StatusTone } from "../../ui/status-badge";

/** 比赛列表/详情的轮询间隔（30s，与旧页一致）。 */
export const CONTESTS_POLL_INTERVAL_MS = 30_000;

/** 赛期选项（新建表单用旧页短标签，不改赛制枚举）。 */
export const DURATION_OPTIONS: readonly { value: ContestDuration; label: string }[] = [
  { value: "week_7", label: "7 天" },
  { value: "sprint_30", label: "30 天" },
  { value: "season_90", label: "90 天" },
  { value: "half_180", label: "180 天" },
  { value: "annual_365", label: "365 天" },
];

/** 报名资格选项。 */
export const ELIGIBILITY_OPTIONS: readonly { value: ContestEligibility; label: string }[] = [
  { value: "open", label: "开放" },
  { value: "approval", label: "审批" },
  { value: "invite", label: "邀请" },
];

/** 赛制条件表单草稿：百分比字段保留用户输入的字符串（提交时除 100）。 */
export interface ParamDraft {
  position: string;
  gross: string;
  loss: string;
  trades: string;
  bust: string;
  forbidden: string;
  allowedBoards: ContestAllowedBoards;
}

export const DEFAULT_PARAMS_DRAFT: ParamDraft = {
  position: "20",
  gross: "100",
  loss: "5",
  trades: "5",
  bust: "-90",
  forbidden: "ST, 次新",
  allowedBoards: "all",
};

/** `ContestParams` → 表单草稿（旧页同口径默认值：20% / 100% / 5% / 5 次 / -90%）。 */
export function draftFromParams(params: ContestParams): ParamDraft {
  const rules = params.account_rules;
  const mandate = rules?.mandate;
  const rawAllowedBoards = rules?.allowed_boards ?? params.allow_boards ?? "all";
  const allowedBoards = normalizeAllowedBoards(rawAllowedBoards);
  return {
    position: String((mandate?.max_position_pct ?? params.max_position_pct ?? 0.2) * 100),
    gross: String((mandate?.max_gross_pct ?? params.max_gross_pct ?? 1) * 100),
    loss: String((mandate?.max_daily_loss_pct ?? params.max_daily_loss_pct ?? 0.05) * 100),
    trades: String(mandate?.max_trades_per_day ?? params.max_trades_per_day ?? 5),
    bust: String((params.bust_threshold ?? -0.9) * 100),
    forbidden: (rules?.forbidden ?? params.forbidden ?? []).join(", "),
    allowedBoards,
  };
}

/** 表单草稿 → 提交给后端的 `ContestParams`（只写赛制条件，不含其它字段）。 */
export function payloadFromDraft(draft: ParamDraft): ContestParams {
  return {
    bust_threshold: Number(draft.bust) / 100,
    account_rules: {
      mandate: {
        max_position_pct: Number(draft.position) / 100,
        max_gross_pct: Number(draft.gross) / 100,
        max_daily_loss_pct: Number(draft.loss) / 100,
        max_trades_per_day: Number(draft.trades),
      },
      allowed_boards: draft.allowedBoards,
      allowed_playbooks: [],
      forbidden: draft.forbidden
        .split(/[,，\s]+/)
        .map((item) => item.trim())
        .filter(Boolean),
    },
  };
}

/**
 * 新建赛事表单值。草稿重置 = 用 `initialCreateFormValues()` 重新初始化，
 * 页面给表单组件 `key={contestScopedKey(...)}` 保证切走再回来不保留旧输入。
 */
export interface CreateContestFormValues {
  readonly name: string;
  readonly startDate: string;
  readonly duration: ContestDuration;
  readonly capital: string;
  readonly fee: string;
  readonly eligibility: ContestEligibility;
  readonly params: ParamDraft;
  readonly promptText: string;
}

export function initialCreateFormValues(today: string): CreateContestFormValues {
  return {
    name: "",
    startDate: today,
    duration: "season_90",
    capital: "100000",
    fee: "0",
    eligibility: "open",
    params: DEFAULT_PARAMS_DRAFT,
    promptText: "",
  };
}

export function buildCreateContestInput(values: CreateContestFormValues): AdminContestInput {
  const base: AdminContestInput = {
    name: values.name.trim(),
    start_date: values.startDate,
    duration: values.duration,
    initial_capital: Number(values.capital),
    entry_fee: Number(values.fee),
    eligibility: values.eligibility,
    params: payloadFromDraft(values.params),
  };
  return withOptionalPromptText(base, values.promptText);
}

export function createFormIsDirty(
  base: CreateContestFormValues,
  values: CreateContestFormValues,
): boolean {
  return (
    values.name !== base.name ||
    values.startDate !== base.startDate ||
    values.duration !== base.duration ||
    values.capital !== base.capital ||
    values.fee !== base.fee ||
    values.eligibility !== base.eligibility ||
    values.promptText !== base.promptText ||
    !paramDraftsEqual(values.params, base.params)
  );
}

/** 新建提交闸门（旧页口径）：名称非空、初始资金 > 0、报名费是有限数。 */
export function canSubmitCreateContest(
  values: CreateContestFormValues,
  pending: boolean,
): boolean {
  return (
    !pending &&
    values.name.trim() !== "" &&
    Number(values.capital) > 0 &&
    Number.isFinite(Number(values.fee))
  );
}

/** 编辑表单值（开赛日期与赛期在旧页不可改）。 */
export interface EditContestFormValues {
  readonly name: string;
  readonly endDate: string;
  readonly fee: string;
  readonly params: ParamDraft;
}

export function initialEditFormValues(contest: Contest): EditContestFormValues {
  return {
    name: contest.name,
    endDate: contest.end_date,
    fee: contest.entry_fee,
    params: draftFromParams(contest.params),
  };
}

/** 只有报名中（applying）才能改报名费；其它状态锁定（旧页 `feeLocked`）。 */
export function editFeeLocked(contest: Pick<Contest, "status">): boolean {
  return contest.status !== "applying";
}

/** 结算后或已取消的赛事禁用编辑按钮（旧页口径）。 */
export function editContestDisabled(
  contest: Pick<Contest, "settled_at" | "status">,
): boolean {
  return Boolean(contest.settled_at) || contest.status === "cancelled";
}

export function buildUpdateContestInput(
  contest: Pick<Contest, "status">,
  values: EditContestFormValues,
): Partial<AdminContestInput> {
  return {
    name: values.name.trim(),
    end_date: values.endDate,
    ...(editFeeLocked(contest) ? {} : { entry_fee: Number(values.fee) }),
    params: payloadFromDraft(values.params),
  };
}

export function editFormIsDirty(
  base: EditContestFormValues,
  values: EditContestFormValues,
): boolean {
  return (
    values.name !== base.name ||
    values.endDate !== base.endDate ||
    values.fee !== base.fee ||
    !paramDraftsEqual(values.params, base.params)
  );
}

export function paramDraftsEqual(a: ParamDraft, b: ParamDraft): boolean {
  const boardsEqual =
    a.allowedBoards === b.allowedBoards ||
    (Array.isArray(a.allowedBoards) &&
      Array.isArray(b.allowedBoards) &&
      a.allowedBoards.length === b.allowedBoards.length &&
      a.allowedBoards.every((board, index) => board === b.allowedBoards[index]));
  return (
    a.position === b.position &&
    a.gross === b.gross &&
    a.loss === b.loss &&
    a.trades === b.trades &&
    a.bust === b.bust &&
    a.forbidden === b.forbidden &&
    boardsEqual
  );
}

/** 比赛提示词保存闸门（旧页）：非空且与当前已存正文不同。 */
export function canSaveContestPrompt(
  savedText: string | null | undefined,
  currentText: string,
  pending: boolean,
): boolean {
  return (
    !pending &&
    currentText.trim() !== "" &&
    currentText !== (savedText ?? "")
  );
}

/** 模板保存提交体（旧页）：编辑带 key，新建不带 key。 */
export function buildPromptPresetSaveInput(
  preset: AdminContestPromptPreset | null,
  name: string,
  text: string,
): { key?: string; name: string; text: string; expected_version: number } {
  return {
    key: preset?.key || undefined,
    name: name.trim(),
    text,
    expected_version: preset?.version ?? 0,
  };
}

export function canSavePromptPreset(
  preset: AdminContestPromptPreset | null,
  name: string,
  text: string,
  pending: boolean,
): boolean {
  return (
    !pending &&
    name.trim() !== "" &&
    text.trim() !== "" &&
    !(preset?.key && name === preset.name && text === preset.text)
  );
}

/** 「另存为新模板」：保留当前正文，key 清空、名称加副本后缀。 */
export function duplicatePromptPreset(
  preset: AdminContestPromptPreset | null,
  name: string,
  text: string,
): AdminContestPromptPreset {
  const base: AdminContestPromptPreset = preset ?? {
    key: "",
    name: "",
    text: "",
    version: 0,
    builtin: false,
    customized: false,
    updated_at: null,
  };
  return {
    ...base,
    key: "",
    name: `${name} 副本`,
    text,
    version: 0,
    builtin: false,
    customized: false,
  };
}

/** 有效参赛者：状态 active 且绑定了账户（公告卡下发范围，旧页口径）。 */
export function countAnnouncementEligible(
  items: ReadonlyArray<{ entry_status: string; account_id: string | null }>,
): number {
  return items.filter((item) => item.entry_status === "active" && item.account_id).length;
}

/** 推送按钮禁用原因（title）；可推送返回 undefined。 */
export function announcementPushBlockReason(
  contest: Pick<Contest, "status" | "settled_at">,
  eligibleCount: number,
): string | undefined {
  if (contest.status !== "running" || contest.settled_at) return "仅进行中的赛事可推送";
  if (eligibleCount === 0) return "暂无有效参赛者";
  return undefined;
}

export function canPushAnnouncement(
  contest: Pick<Contest, "status" | "settled_at">,
  eligibleCount: number,
  canWrite: boolean,
): boolean {
  return canWrite && announcementPushBlockReason(contest, eligibleCount) === undefined;
}

/** 拒绝报名原因必填（旧页口径）；通过/拒绝后刷新名单与列表。 */
export function canSubmitEntryReject(reason: string, pending: boolean): boolean {
  return !pending && reason.trim() !== "";
}

/**
 * 解析路由参数 `:contestId`：
 * - 缺省/空串 → `null`（未显式选中，页面默认选第一项）；
 * - 非法值 → `NaN`（不匹配任何赛事 → `resolveContestSelection` 判 `lost`，不静默回落）；
 * - 合法正整数 → 该 id。
 */
export function parseContestIdParam(raw: string | undefined): number | null {
  if (raw === undefined) return null;
  const trimmed = raw.trim();
  if (!trimmed) return null;
  const parsed = Number(trimmed);
  if (!Number.isInteger(parsed) || parsed <= 0) return Number.NaN;
  return parsed;
}

/**
 * 切赛事重置未保存草稿：详情子组件（编辑表单/提示词/公告/报名）都以
 * `key={contestScopedKey(selected.id)}` 挂载，id 变化时 React 重建组件、丢弃草稿。
 */
export function contestScopedKey(contestId: number): string {
  return `contest-${contestId}`;
}

function normalizeAllowedBoards(
  rawAllowedBoards: ContestAllowedBoards,
): ContestAllowedBoards {
  if (rawAllowedBoards === "all") return "all";
  return CONTEST_BOARD_OPTIONS.every(({ value }) => rawAllowedBoards.includes(value))
    ? "all"
    : rawAllowedBoards;
}

/* ---------------- 展示口径 ---------------- */

const CONTEST_STATUS_TONE: Record<ContestStatus, StatusTone> = {
  draft: "neutral",
  published: "info",
  applying: "info",
  running: "running",
  settling: "warning",
  finished: "success",
  archived: "neutral",
  cancelled: "danger",
};

export function contestStatusTone(status: string | null | undefined): StatusTone {
  if (!status) return "neutral";
  return CONTEST_STATUS_TONE[status as ContestStatus] ?? "neutral";
}

const ENTRY_STATUS_TONE: Record<string, StatusTone> = {
  pending: "info",
  active: "success",
  rejected: "danger",
  eliminated: "warning",
  finished: "success",
  withdrawn: "neutral",
  cancelled: "neutral",
};

export function entryStatusTone(status: string | null | undefined): StatusTone {
  if (!status) return "neutral";
  return ENTRY_STATUS_TONE[status] ?? "neutral";
}

export function contestStatusLabel(status: ContestStatus | string): string {
  return labelOf(CONTEST_STATUS_LABEL, status);
}

/** 列表项第二行：`2026-01-01 → 2026-03-31 · 12 人`。 */
export function formatContestListMeta(contest: Pick<Contest, "start_date" | "end_date" | "entries">): string {
  return `${contest.start_date} → ${contest.end_date} · ${contest.entries ?? 0} 人`;
}

/** 详情头副标题：`起 → 止 · 奖金池 ¥… · 报名费 ¥…`。 */
export function formatContestDetailMeta(
  contest: Pick<Contest, "start_date" | "end_date" | "prize_pool" | "entry_fee">,
): string {
  return `${contest.start_date} → ${contest.end_date} · 奖金池 ¥${formatAmount(contest.prize_pool)} · 报名费 ¥${formatAmount(contest.entry_fee)}`;
}

/** 赛期标签（详情三格里的「赛期」）。 */
export function durationLabel(duration: ContestDuration | string): string {
  return DURATION_OPTIONS.find((option) => option.value === duration)?.label ?? duration;
}

/** 奖金分配：`[0.5, 0.3, 0.2]` → `50% / 30% / 20%`。 */
export function formatPrizeSplit(prizeSplit: ReadonlyArray<number>): string {
  return prizeSplit.map((part) => `${Math.round(part * 100)}%`).join(" / ");
}

/** 时间列：北京时间 `YYYY-MM-DD` + `HH:mm` 两段；空值返回 null 由调用方显示 `—`。 */
export function contestTimeParts(
  iso: string | null | undefined,
): { date: string; time: string } | null {
  if (!iso) return null;
  const formatted = formatBeijingTime(iso, { date: true });
  if (!formatted || formatted === "-") return null;
  const [date, time] = formatted.split(" ");
  return { date: date ?? "", time: time ?? "" };
}

/** 确认框里的赛事摘要文案（目标快照，不是实时选中项）。 */
export function contestTargetSummaryText(target: {
  startDate: string;
  endDate: string;
  status: ContestStatus;
}): string {
  return `${target.startDate} → ${target.endDate} · 当前状态：${labelOf(CONTEST_STATUS_LABEL, target.status)}`;
}
