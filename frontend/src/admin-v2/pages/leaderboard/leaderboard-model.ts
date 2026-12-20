/**
 * T2.4 排行榜 / 战绩页纯逻辑（parity #5，不依赖 React）。
 *
 * 行为基准：旧 `pages/admin/AdminLeaderboardPage.tsx`（221 行，只读参考）。
 * 口径不变：赛事选项按比赛状态分组；单场榜是否展示持仓/奖金由
 * `fact.visibility.others_positions_visible` 决定；跨场战绩沿用后端胜率降序。
 * v2 显式变化只在视图层：错误统一 `adminErrorMessage`、空态不显示分页、窄屏列降级。
 */
import type {
  AgentRecordLeaderboardRow,
  Contest,
  LeaderboardFact,
} from "@/lib/competition-types";
import { CONTEST_STATUS_LABEL, labelOf } from "@/lib/labels";

export const CONTEST_OPTIONS_PAGE_SIZE = 100;
export const CONTEST_OPTIONS_STALE_MS = 60_000;
export const LEADERBOARD_POLL_INTERVAL_MS = 10_000;
export const RECORD_PAGE_SIZE = 20;
export const RECORD_STALE_MS = 60_000;

export const UNGROUPED_CONTEST_GROUP = "其他";
export const NO_CONTEST_MESSAGE = "还没有比赛";
export const NO_LEADERBOARD_MESSAGE = "本轮没有排行榜";
export const NO_LEADERBOARD_AGENT_MESSAGE = "还没有参赛 agent";
export const NO_RECORD_MESSAGE = "还没有结算过的比赛";

export type ContestOptionsState = "loading" | "error" | "ready";

export interface PickerOption {
  readonly value: string;
  readonly label: string;
  readonly group: string;
}

export interface PickerOptionGroup {
  readonly group: string;
  readonly options: readonly PickerOption[];
}

/** 赛事选项：value=比赛 id；label 带 #id、名称与开赛日；按状态分组（与旧页逐字一致）。 */
export function contestOptions(items: readonly Contest[]): PickerOption[] {
  return items.map((contest) => ({
    value: String(contest.id),
    label: `#${contest.id} ${contest.name}${
      contest.start_date ? ` · ${contest.start_date}` : ""
    }`,
    group: labelOf(CONTEST_STATUS_LABEL, contest.status),
  }));
}

/** 分组保持选项首次出现顺序（与旧 OptionPicker 的 Map 行为一致）；空分组归「其他」。 */
export function groupPickerOptions(
  options: readonly PickerOption[],
): PickerOptionGroup[] {
  const groups = new Map<string, PickerOption[]>();
  for (const option of options) {
    const group = option.group.trim() || UNGROUPED_CONTEST_GROUP;
    const bucket = groups.get(group) ?? [];
    bucket.push(option);
    groups.set(group, bucket);
  }
  return Array.from(groups, ([group, grouped]) => ({
    group,
    options: grouped,
  }));
}

/** 把 OptionPicker 回传的字符串还原成比赛 id；非法值（非正整数）返回 null 不写 state。 */
export function parseContestOptionValue(value: string): number | null {
  const trimmed = value.trim();
  if (!/^\d+$/.test(trimmed)) return null;
  const parsed = Number(trimmed);
  return Number.isSafeInteger(parsed) && parsed > 0 ? parsed : null;
}

/** 未手动选择时默认展示第一场比赛（旧页 `contestId ?? items[0]?.id ?? null`）。 */
export function resolveSelectedContestId(
  pickedId: number | null,
  items: readonly Contest[],
): number | null {
  return pickedId ?? items[0]?.id ?? null;
}

/**
 * 赛事列表三态：首次加载→loading；加载失败且没有可用旧数据→error；
 * 其余（含后台刷新失败但旧选项仍在）→ready，避免把还能用的选项藏掉。
 */
export function contestOptionsStateOf(snapshot: {
  readonly data: unknown;
  readonly isLoading: boolean;
  readonly isError: boolean;
}): ContestOptionsState {
  if (snapshot.isLoading) return "loading";
  if (snapshot.isError && snapshot.data === undefined) return "error";
  return "ready";
}

export function contestPickerPlaceholder(state: ContestOptionsState): string {
  if (state === "loading") return "加载比赛…";
  if (state === "error") return "比赛列表加载失败";
  return "选择比赛";
}

/**
 * 单场榜空态文案：无 fact 用 gap /「本轮没有排行榜」；
 * 有 fact 但 0 行用 gap /「还没有参赛 agent」（与旧页两处空态一致）。
 */
export function singleLeaderboardEmptyMessage(
  fact: LeaderboardFact | null,
  gap: string | null,
): string {
  const trimmedGap = gap?.trim();
  if (fact === null) return trimmedGap || NO_LEADERBOARD_MESSAGE;
  if (fact.items.length === 0) return trimmedGap || NO_LEADERBOARD_AGENT_MESSAGE;
  return "";
}

export function recordsEmptyMessage(gap: string | null): string {
  return gap?.trim() || NO_RECORD_MESSAGE;
}

/** 名次：详情表前三名给奖牌；简表（持仓/奖金不可见）只给数字；null 永远是「—」。 */
export function leaderboardRankLabel(
  rank: number | null,
  withMedal: boolean,
): string {
  if (rank === null) return "—";
  if (!withMedal) return String(rank);
  if (rank === 1) return "🥇";
  if (rank === 2) return "🥈";
  if (rank === 3) return "🥉";
  return String(rank);
}

/** 跨场战绩 Agent 名：空名回落 #id（与旧页一致，避免空白链接）。 */
export function recordAgentName(
  row: Pick<AgentRecordLeaderboardRow, "agent_id" | "agent_name">,
): string {
  const name = row.agent_name?.trim();
  return name ? name : `#${row.agent_id}`;
}

/** `fact.gaps` 多条缺口拼成一行（旧页用全角分号连接）。 */
export function joinGaps(gaps: readonly string[] | null | undefined): string | null {
  if (!gaps || gaps.length === 0) return null;
  return gaps.join("；");
}
