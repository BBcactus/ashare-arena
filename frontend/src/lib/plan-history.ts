/** 计划状态历史的前端口径：后端按时间升序给，UI 只管翻译成一眼能看懂的一行。
 *
 * 后端来源是 `audit_log`（`docs/observability.md`），`from` 为空表示创建。
 * 「最近变过」用于列表项上的小圆点：24 小时内有过状态变更。
 */
import type { AgentPlanHistoryEntry } from "@/lib/user-auth";

export interface PlanHistoryRow {
  at: string;
  from: string | null;
  to: string;
  reason: string | null;
  /** 谁触发的：到期任务 / 唤醒轮次 / agent 主动改 */
  source: string;
  /** 24 小时内变过 */
  recent: boolean;
}

const RECENT_MS = 24 * 60 * 60 * 1000;

function sourceOf(entry: AgentPlanHistoryEntry): string {
  if (entry.actor_type === "system") return "到期任务";
  if (entry.run) return "唤醒轮次";
  return "agent";
}

function isRecent(at: string, now: number): boolean {
  const ts = Date.parse(at);
  if (!Number.isFinite(ts)) return false;
  return ts <= now + 5 * 60 * 1000 && now - ts <= RECENT_MS;
}

/** 历史按时间升序保留；空数组照常返回空。 */
export function planHistoryRows(
  history: AgentPlanHistoryEntry[],
  now: number = Date.now()
): PlanHistoryRow[] {
  return history.map((entry) => ({
    at: entry.at,
    from: entry.from,
    to: entry.to,
    reason: entry.reason,
    source: sourceOf(entry),
    recent: isRecent(entry.at, now),
  }));
}

/** 列表项是否加「刚变过」标记：看最后一次变更时间。 */
export function planRecentlyChanged(
  history: AgentPlanHistoryEntry[],
  now: number = Date.now()
): boolean {
  const last = history[history.length - 1];
  return last ? isRecent(last.at, now) : false;
}
