/**
 * 用户侧交易日志只读 API（后端 `/api/v1/strategy/journal*`）。
 *
 * 写入口在 agent 侧（MCP `journal_add` / `journal_review`）；这里只读列表、
 * 详情（当时记录 + 实际事实 + 复盘）与统计归因。归属由后端按当前登录用户筛。
 */
import { apiGet } from "@/lib/api";
import type {
  JournalDetailFact,
  JournalListFact,
  JournalStatsFact,
} from "@/lib/journal-types";
import type { ToolResult } from "@/lib/types";

export function listJournals(params?: {
  agent_id?: string;
  decision?: string;
  code?: string;
  playbook_key?: string;
  setup?: string;
  limit?: number;
  offset?: number;
}): Promise<ToolResult<JournalListFact>> {
  return apiGet<ToolResult<JournalListFact>>("/strategy/journal", params);
}

export function getJournal(
  journalId: number
): Promise<ToolResult<JournalDetailFact>> {
  return apiGet<ToolResult<JournalDetailFact>>(
    `/strategy/journal/${journalId}`
  );
}

export function getJournalStats(params?: {
  by?: string;
  min_sample?: number;
  agent_id?: string;
  code?: string;
  playbook_key?: string;
}): Promise<ToolResult<JournalStatsFact>> {
  return apiGet<ToolResult<JournalStatsFact>>(
    "/strategy/journal/stats",
    params
  );
}
