import type { AccountId, AgentId } from "@/lib/identity-ids";
/**
 * 账户详情页的交易数据作用域（账户 + 该账户绑定的 agent）。
 *
 * `/portfolio/{account,position,order,trade}` 是 **agent 通道**：后端拿 `X-Arena-Agent`
 * 定位 agent，再校验「这个 agent 有没有绑到这个 account_id」（`resolve_account`，
 * `backend/app/trading/application/orders.py`）。所以查某个账户的持仓，必须用
 * **该账户绑定的 agent**，不能用「全局选中的 agent」——用户有多个 agent 时两者经常不是同一个，
 * 用错了后端直接 404 `account.not_found`，页面表现就是持仓/委托/成交三个 tab 全读不到
 * （2026-11-24 item 154 的真因）。
 *
 * 账户没绑定 agent 时返回 null：这时没有合法的 agent 身份可用，**宁可查不了**，
 * 也不能退化成「不带 X-Arena-Agent」——后端会按 principal 的默认账户解析，
 * 返回的是**另一个账户**的数据，比报错更危险。
 */
export interface TradeScope {
  accountId: AccountId;
  agentId: AgentId;
}

export function accountTradeScope(
  account: { account_id: AccountId; bound_agent_id: AgentId | null } | null | undefined
): TradeScope | null {
  if (!account || account.bound_agent_id === null) return null;
  return { accountId: account.account_id, agentId: account.bound_agent_id };
}
