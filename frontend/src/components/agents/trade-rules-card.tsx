import type { AgentId } from "@/lib/identity-ids";
import { ShieldCheck } from "lucide-react";

import { EmptyState } from "@/components/market/data-state";
import { Badge } from "@/components/ui/badge";
import {
  Card,
  CardContent,
  CardHeaderRow,
  CardTitle,
} from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";
import { describeRule, useAgentTradeRules } from "@/lib/trade-rules";

/**
 * 「交易规则」只读卡：agent 复盘后给自己加的硬约束（后端 `trade_rule`）。
 *
 * 只读是刻意的——写入口只有 agent 自己的 `rule_add` / `rule_remove`，
 * owner 的鼠标不该改掉它复盘出来的纪律。所以这里不放进设置抽屉，直接摊在概览里。
 */
export function TradeRulesCard({ agentId }: { agentId: AgentId }) {
  const query = useAgentTradeRules(agentId);
  const rules = query.data?.rules ?? [];

  return (
    <Card>
      <CardHeaderRow>
        <CardTitle className="text-sm">交易规则</CardTitle>
        {rules.length > 0 && (
          <span className="text-[11px] text-muted-foreground">
            {query.data?.enabled_count ?? 0}/{rules.length} 生效
          </span>
        )}
      </CardHeaderRow>
      <CardContent className="space-y-2">
        {query.isLoading ? (
          <Skeleton className="h-12 w-full" />
        ) : query.error ? (
          <p className="text-xs text-destructive">
            {(query.error as Error).message}
          </p>
        ) : rules.length === 0 ? (
          <EmptyState
            inline
            message="还没有规则；复盘出可量化的教训后，用 rule_add 立一条。"
          />
        ) : (
          <ul className="space-y-2">
            {rules.map((rule) => (
              <li key={`${rule.rule_type}-${rule.id ?? 0}`} className="space-y-0.5">
                <div className="flex items-center justify-between gap-2">
                  <span className="flex items-center gap-1.5 text-sm">
                    <ShieldCheck className="size-3.5 text-muted-foreground" />
                    {rule.label}
                  </span>
                  {!rule.enabled && (
                    <Badge variant="outline" className="text-[10px]">
                      已停用
                    </Badge>
                  )}
                </div>
                <p className="text-xs tabular-nums text-muted-foreground">
                  {describeRule(rule)}
                </p>
                {rule.note && (
                  <p className="text-[11px] text-muted-foreground">{rule.note}</p>
                )}
              </li>
            ))}
          </ul>
        )}
      </CardContent>
    </Card>
  );
}
