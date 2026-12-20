import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import type { AdminAgentDetail } from "@/lib/admin-api";
import { changeClass, formatAmount, formatSignedAmount } from "@/lib/format";
import { EmptyState } from "../../../ui/states";
import { KeyValueList } from "../../../ui/key-value-list";
import { StatusBadge, statusToneOf } from "../../../ui/status-badge";
import {
  AUTO_LEVEL_RETIRED_HINT,
  agentMandateDisplay,
  agentPermissionModeLabel,
  agentPlaybookText,
  agentStatusLabel,
} from "../agent-model";
import { useStrategyOptions } from "../use-strategy-options";

/**
 * 概览（parity #8）：归属 / 角色 / 打法 / 权限档位 / 生命周期 / 在赛，
 * 绑定账户的资产与今日盈亏，以及当前权限边界四条上限。
 */
export function OverviewTab({ detail }: { readonly detail: AdminAgentDetail }) {
  const { playbookNameById } = useStrategyOptions();
  const mandate = agentMandateDisplay(detail.mandate);
  const account = detail.account;

  return (
    <div className="grid gap-4 lg:grid-cols-2" data-slot="agent-overview-tab">
      <Card>
        <CardHeader>
          <CardTitle>基本</CardTitle>
        </CardHeader>
        <CardContent>
          <KeyValueList
            items={[
              { label: "Agent ID", value: detail.id, mono: true },
              { label: "归属", value: detail.owner_username ?? "平台" },
              { label: "角色", value: detail.role || "—" },
              {
                label: "打法",
                value: agentPlaybookText(detail.playbook_id, playbookNameById),
              },
              { label: "执行端", value: detail.engine ?? "未绑定" },
              {
                label: "权限档位",
                value: agentPermissionModeLabel(detail.permission_mode),
              },
              {
                label: "自动档",
                value: (
                  <span title={AUTO_LEVEL_RETIRED_HINT}>
                    {detail.auto_level}（已退役）
                  </span>
                ),
              },
              {
                label: "生命周期",
                value: (
                  <StatusBadge tone={statusToneOf(detail.status)}>
                    {agentStatusLabel(detail.status)}
                  </StatusBadge>
                ),
              },
              { label: "在赛", value: detail.contest ? detail.contest.name : "—" },
            ]}
          />
        </CardContent>
      </Card>

      <div className="space-y-4">
        <Card>
          <CardHeader>
            <CardTitle>资产</CardTitle>
          </CardHeader>
          <CardContent>
            {account ? (
              <KeyValueList
                items={[
                  { label: "资金账户", value: account.name },
                  { label: "总资产", value: formatAmount(account.equity) },
                  { label: "可用现金", value: formatAmount(account.cash) },
                  { label: "持仓市值", value: formatAmount(account.market_value) },
                  {
                    label: "今日盈亏",
                    value:
                      account.day_pnl === null ? (
                        "—"
                      ) : (
                        <span
                          className={`tabular-nums ${changeClass(account.day_pnl)}`}
                        >
                          {formatSignedAmount(account.day_pnl)}
                        </span>
                      ),
                  },
                  ...(account.unpriced > 0
                    ? [{ label: "缺价持仓", value: `${account.unpriced} 只` }]
                    : []),
                ]}
              />
            ) : (
              <EmptyState inline message="未绑定账户" />
            )}
          </CardContent>
        </Card>

        <Card>
          <CardHeader>
            <CardTitle>权限边界</CardTitle>
          </CardHeader>
          <CardContent>
            <KeyValueList
              items={[
                { label: "单票上限", value: mandate.position },
                { label: "总仓位上限", value: mandate.gross },
                { label: "日亏损上限", value: mandate.dailyLoss },
                { label: "每日最多交易", value: mandate.trades },
                ...(detail.mandate.autoexec_enabled !== undefined
                  ? [
                      {
                        label: "自动执行",
                        value: detail.mandate.autoexec_enabled ? "开启" : "关闭",
                      },
                    ]
                  : []),
              ]}
            />
          </CardContent>
        </Card>
      </div>
    </div>
  );
}
