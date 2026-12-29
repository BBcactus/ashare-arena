/**
 * 风控拒单集中视图的数据口径。
 *
 * 数据只来自 `/my/activity`（用户通道，跨 agent 聚合）里的 `trading.order_rejected`
 * 唤醒项：事件 payload 由后端 `trading/application/events.py: rejected_event` 一次写全，
 * 前端只做提取与筛选，不重算拒因。
 *
 * 不走 `oms_order_reject` 表：那张表目前没有业务写入口（`add_rejection` 全仓无调用），
 * 读它只会得到空列表。
 */
import type { MyActivityItem } from "@/lib/activity-feed";
import type { AgentId } from "@/lib/identity-ids";
import type { OrderSide } from "@/lib/labels";

export const REJECTION_EVENT_TYPE = "trading.order_rejected";

/** 与后端 `trading/domain/rejections.py` 的 RejectionScope 同口径。 */
export type RejectionScope = "platform" | "broker" | "market" | "unknown";

export const REJECTION_SCOPE_LABEL: Record<RejectionScope, string> = {
  platform: "平台未授权",
  broker: "券商未接受",
  market: "市场不可成交",
  unknown: "未分层",
};

/** 委托来源（后端 `trading/domain/models.py` 的 `origin`）。 */
export const REJECTION_ORIGIN_LABEL: Record<string, string> = {
  agent: "agent 自主",
  risk_trigger: "保护子单",
  conditional: "条件单",
  replace: "改单",
  admin: "管理员",
  liquidation: "清仓",
};

export interface OrderRejection {
  /** 稳定 key：同一事件在聚合视图里只出现一次。 */
  key: string;
  at: string;
  agentId: AgentId | null;
  agentName: string | null;
  accountId: string | null;
  stockCode: string;
  side: OrderSide | null;
  qty: number | null;
  price: string | null;
  scope: RejectionScope;
  reasonCode: string;
  message: string;
  origin: string | null;
  eventId: number | null;
}

export function rejectionScope(value: unknown): RejectionScope {
  return value === "platform" || value === "broker" || value === "market"
    ? value
    : "unknown";
}

function str(value: unknown): string | null {
  return typeof value === "string" && value.trim().length > 0 ? value : null;
}

function int(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

function record(value: unknown): Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : {};
}

/**
 * 从一条活动里取拒单；不是拒单 / 缺拒因码时返回 `null`。
 *
 * `rejection` 是 S5 结构化前的兼容段（`rejection_payload`），顶层字段缺失时回落到它，
 * 这样老事件不会因为字段位置不同就整条消失。`message` 再缺就显示拒因码本身：
 * 宁可显示码，也不显示空白。
 */
export function rejectionOf(item: MyActivityItem): OrderRejection | null {
  if (item.event_type !== REJECTION_EVENT_TYPE) return null;
  const payload = record(item.detail?.payload);
  const nested = record(payload.rejection);
  const reasonCode = str(payload.reason_code) ?? str(nested.code);
  if (reasonCode === null) return null;

  const rawSide = str(payload.side);
  const side: OrderSide | null =
    rawSide === "buy" || rawSide === "sell" ? rawSide : null;
  const rawAgentId = str(payload.agent_id);
  const agentId = item.agent_id ?? rawAgentId;
  const stockCode =
    str(payload.code) ??
    (item.subject?.type === "stock" ? item.subject.id : null) ??
    "—";

  return {
    key: `${item.event_id ?? item.at}-${agentId ?? "none"}`,
    at: item.at,
    agentId,
    agentName: item.agent_name ?? null,
    accountId: str(payload.account_id),
    stockCode,
    side,
    qty: int(payload.qty),
    price: str(payload.price),
    scope: rejectionScope(str(payload.scope) ?? nested.scope),
    reasonCode,
    message: str(payload.message) ?? str(nested.message) ?? reasonCode,
    origin: str(payload.origin),
    eventId: item.event_id ?? null,
  };
}

export interface RejectionFilter {
  agentId?: AgentId | null;
  scope?: RejectionScope | "all";
}

/** 本地筛选：只决定显示哪几条，不改顺序（后端已按时间倒序）。 */
export function filterRejections(
  items: MyActivityItem[],
  { agentId = null, scope = "all" }: RejectionFilter = {},
): OrderRejection[] {
  return items
    .map(rejectionOf)
    .filter((row): row is OrderRejection => row !== null)
    .filter(
      (row) =>
        (agentId === null || row.agentId === agentId) &&
        (scope === "all" || row.scope === scope),
    );
}

/** 各层级条数：给筛选器显示计数，也让「全是平台拒」这种情况一眼看出来。 */
export function scopeCounts(
  rows: OrderRejection[],
): Record<RejectionScope, number> {
  const counts: Record<RejectionScope, number> = {
    platform: 0,
    broker: 0,
    market: 0,
    unknown: 0,
  };
  for (const row of rows) counts[row.scope] += 1;
  return counts;
}
