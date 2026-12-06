import type { AccountRules } from "@/lib/account-types";
import { ShieldCheck } from "lucide-react";

import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
  CardHeaderRow,
  CardTitle,
} from "@/components/ui/card";
import { formatRatioPct } from "@/lib/format";
import { useStrategyPlaybooks } from "@/lib/strategy-queries";
import { BOARD_LABEL } from "@/lib/trade-rule-format";

/**
 * 账户执行边界（只读展示）：板块 / 仓位 / 日亏 / 笔数 / 打法白名单 / 禁买。
 *
 * 下单被拒 `risk.mandate.*` 时，用户需要一眼看到「是这条线拦的」，而编辑入口在
 * 设置抽屉里；这里只摊开现值，右上角一个「调整」把人带过去，不做第二份表单。
 */
export function AccountRulesSummary({
  rules,
  onAdjust,
}: {
  rules: AccountRules;
  onAdjust?: () => void;
}) {
  const playbooks = useStrategyPlaybooks();
  const names = new Map(
    (playbooks.data?.fact?.items ?? []).map((item) => [item.key, item.name]),
  );
  const boards = rules.allowed_boards.length
    ? rules.allowed_boards.map((key) => BOARD_LABEL[key] ?? key).join("、")
    : "全部禁止";
  const playbookText = rules.allowed_playbooks.length
    ? rules.allowed_playbooks
        .map((key) => names.get(key) ?? key)
        .join("、")
    : "不限";

  return (
    <Card>
      <CardHeaderRow>
        <CardTitle className="flex items-center gap-1.5 text-sm">
          <ShieldCheck className="size-4 text-muted-foreground" />
          执行边界
        </CardTitle>
        {onAdjust && (
          <Button
            type="button"
            variant="ghost"
            size="sm"
            className="h-7 px-2 text-[11px]"
            onClick={onAdjust}
          >
            调整
          </Button>
        )}
      </CardHeaderRow>
      <CardContent className="space-y-3">
        <div className="grid grid-cols-2 gap-4 sm:grid-cols-4">
          {[
            ["单票上限", formatRatioPct(rules.mandate.max_position_pct, 0, false)],
            ["总仓上限", formatRatioPct(rules.mandate.max_gross_pct, 0, false)],
            ["日亏熔断", formatRatioPct(rules.mandate.max_daily_loss_pct, 0, false)],
            ["每日笔数", `${rules.mandate.max_trades_per_day} 笔`],
          ].map(([label, value]) => (
            <div key={label}>
              <div className="text-[11px] text-muted-foreground">{label}</div>
              <div className="text-sm font-medium tabular-nums">{value}</div>
            </div>
          ))}
        </div>
        <div className="grid gap-1.5 text-xs sm:grid-cols-3">
          <div className="flex gap-1.5">
            <span className="shrink-0 text-muted-foreground">可买板块</span>
            <span>{boards}</span>
          </div>
          <div className="flex gap-1.5">
            <span className="shrink-0 text-muted-foreground">允许打法</span>
            <span>{playbookText}</span>
          </div>
          <div className="flex gap-1.5">
            <span className="shrink-0 text-muted-foreground">禁买</span>
            <span>{rules.forbidden.length ? rules.forbidden.join("、") : "无"}</span>
          </div>
        </div>
      </CardContent>
    </Card>
  );
}
