import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";
import { changeClass, formatAmount, formatRatioPct } from "@/lib/format";
import type { AccountFact } from "@/lib/types";
import { cn } from "@/lib/utils";

interface AccountSummaryProps {
  account: AccountFact | null | undefined;
  loading: boolean;
  error: string | null;
  gap: string | null;
}

interface Metric {
  label: string;
  value: string;
  hint?: string;
  className?: string;
}

/** 账户资金三态：现金 / 冻结 / 可用 + 市值 / 总资产 / 盈亏。 */
export function AccountSummary({
  account,
  loading,
  error,
  gap,
}: AccountSummaryProps) {
  const metrics: Metric[] = [
    {
      label: "总资产",
      value: formatAmount(account?.equity),
      hint: "现金 + 持仓市值",
    },
    {
      label: "可用资金",
      value: formatAmount(account?.available_cash),
      hint: "可用于买入",
    },
    {
      label: "持仓市值",
      value: formatAmount(account?.market_value),
    },
    {
      label: "冻结资金",
      value: formatAmount(account?.frozen_cash),
      hint: "挂单占用",
    },
    {
      label: "可取资金",
      value: formatAmount(account?.withdrawable_cash),
      hint: "T+1 可取",
    },
    {
      label: "累计盈亏",
      value: formatAmount(account?.total_pnl),
      hint: "相对初始本金",
      className: changeClass(account?.total_pnl),
    },
  ];

  return (
    <Card>
      <CardHeader className="pb-3">
        <CardTitle className="flex items-baseline gap-2">
          账户
          {account ? (
            <span
              className={cn(
                "text-sm font-medium",
                changeClass(account.total_pnl)
              )}
            >
              {formatRatioPct(
                Number(account.total_pnl) / Number(account.initial_capital)
              )}
            </span>
          ) : null}
        </CardTitle>
        <CardDescription>
          初始本金 {formatAmount(account?.initial_capital)} · 资金为记账值，
          市值按实时行情重估
        </CardDescription>
      </CardHeader>
      <CardContent>
        {error ? (
          <p className="text-sm text-destructive">账户加载失败：{error}</p>
        ) : loading || !account ? (
          <div className="grid grid-cols-2 gap-3 sm:grid-cols-3">
            {Array.from({ length: 6 }).map((_, index) => (
              <Skeleton key={index} className="h-14 w-full" />
            ))}
          </div>
        ) : (
          <div className="grid grid-cols-2 gap-3 sm:grid-cols-3">
            {metrics.map((metric) => (
              <div key={metric.label} className="rounded-lg border p-3">
                <p className="text-xs text-muted-foreground">{metric.label}</p>
                <p
                  className={cn(
                    "mt-1 text-base font-semibold tabular-nums",
                    metric.className
                  )}
                >
                  {metric.value}
                </p>
                {metric.hint ? (
                  <p className="mt-1 text-[11px] text-muted-foreground">
                    {metric.hint}
                  </p>
                ) : null}
              </div>
            ))}
          </div>
        )}
        {gap ? (
          <p className="mt-3 text-[11px] text-muted-foreground">
            数据缺口：{gap}
          </p>
        ) : null}
      </CardContent>
    </Card>
  );
}
