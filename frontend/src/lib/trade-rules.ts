import type { AgentId } from "@/lib/identity-ids";
/**
 * agent 自设的交易规则（后端 `trade_rule`）——**只读**数据入口。
 *
 * 写入口只有 agent 自己的 `rule_add` / `rule_remove`：谁定纪律谁负责，owner 的鼠标
 * 不该改掉 agent 复盘出来的约束。这里只把「它给自己立了什么规矩」拉回来，
 * 好在被拒单（`rule.*`）时能对上号。展示口径在 `trade-rule-format.ts`。
 */
import { useQuery } from "@tanstack/react-query";

import { apiGet } from "@/lib/api";
import type { TradeRulesPayload } from "@/lib/trade-rule-format";
import { useSession } from "@/lib/user-queries";

export type { TradeRule, TradeRulesPayload } from "@/lib/trade-rule-format";
export {
  BOARD_LABEL,
  RULE_TYPE_LABEL,
  describeRule,
} from "@/lib/trade-rule-format";

export function useAgentTradeRules(agentId: AgentId | null) {
  const token = useSession();
  return useQuery({
    queryKey: ["user", "agent", agentId, "rules"],
    queryFn: () => apiGet<TradeRulesPayload>(`/my/agents/${agentId}/rules`),
    enabled: Boolean(token) && agentId != null,
    retry: false,
    staleTime: 60_000,
  });
}
