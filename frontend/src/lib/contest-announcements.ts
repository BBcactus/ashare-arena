import type { AgentId } from "@/lib/identity-ids";
/**
 * 本场提示词 + 逐人下发状态（item 173）：把接口事实整理成页面直接渲染的行。
 *
 * 事实来源是事件中枢里的 `contest.announced`——**已下发 = 事件落库**，
 * 未下发 = 这个报名没有对应事件。这里只做纯整理，不推断「为什么没发出去」：
 * 未开赛、没账户、下发失败在数据上长得一样，编一个原因就是骗人。
 *
 * 刻意不 import `lib/time`：时间格式化只有一个出口（`formatBeijingTime`），
 * 放在展示层；本模块返回值保留原始 ISO，`node --test` 才能直接跑。
 */
import type {
  Contest,
  ContestAnnouncementFact,
  ContestAnnouncementItem,
} from "@/lib/competition-types";

export interface DispatchRow {
  agentId: AgentId;
  entryStatus: ContestAnnouncementItem["entry_status"];
  announced: boolean;
  /** 下发时点（原始 ISO）；未下发为 null，页面不显示假时间。 */
  announcedAt: string | null;
  promptVersion: number | null;
}

export interface DispatchSummary {
  total: number;
  delivered: number;
  pending: number;
}

/**
 * 每人一行，**未下发在前**——这块要回答的是「谁没收到」，
 * 缺口顶到上面比按 id 排更省一次扫视；同组内按 agent_id 升序保持稳定。
 */
export function dispatchRows(fact: ContestAnnouncementFact | null): DispatchRow[] {
  if (!fact) return [];
  return fact.items
    .map((item) => ({
      agentId: item.agent_id,
      entryStatus: item.entry_status,
      announced: item.announced,
      announcedAt: item.announced_at,
      promptVersion: item.prompt_version,
    }))
    .sort((left, right) => {
      if (left.announced !== right.announced) return left.announced ? 1 : -1;
      return left.agentId.localeCompare(right.agentId);
    });
}

export function dispatchSummary(rows: DispatchRow[]): DispatchSummary {
  const delivered = rows.filter((row) => row.announced).length;
  return { total: rows.length, delivered, pending: rows.length - delivered };
}

/** 状态徽章文案。未下发不是错误，是「还没发」。 */
export function dispatchStatusText(row: DispatchRow): string {
  return row.announced ? "已下发" : "未下发";
}

export interface PromptMeta {
  /** `v1` / `v2`；本场还没绑提示词（老赛事未开赛）时为 null。 */
  version: string | null;
  /** 提示词生成（绑定）时点的原始 ISO；库里没这一列时为 null。 */
  createdAt: string | null;
}

/**
 * 提示词版本与生成时点。`prompt_version` 为空 = 老赛事还没到首次开赛的补绑时点，
 * 页面照实说「尚未生成」，不显示一个编出来的版本号。
 */
export function promptMeta(contest: Contest | null): PromptMeta {
  const version = contest?.prompt_version;
  return {
    version: version == null ? null : `v${version}`,
    createdAt: contest?.created_at ?? null,
  };
}
