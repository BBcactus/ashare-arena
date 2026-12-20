import { useQuery } from "@tanstack/react-query";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import {
  getAdminAgentCost,
  type AdminAgentCostDay,
  type AdminAgentTokenBreakdown,
} from "@/lib/admin-api";
import { cacheHitRate } from "@/lib/agent-usage";
import { formatAmountShort, formatRatioPct } from "@/lib/format";
import { qk } from "../../../api/query-keys";
import { AsyncContent } from "../../../ui/async-content";
import { DataTable, type DataTableColumn } from "../../../ui/data-table";
import { KeyValueList } from "../../../ui/key-value-list";
import { KpiCard } from "../../../ui/kpi-card";
import { CardSkeleton } from "../../../ui/states";

const BREAKDOWN_FIELDS: ReadonlyArray<{
  readonly key: keyof AdminAgentTokenBreakdown;
  readonly label: string;
}> = [
  { key: "token_input", label: "输入（不含缓存）" },
  { key: "token_output", label: "输出" },
  { key: "token_cache_read", label: "缓存读取" },
  { key: "token_cache_write", label: "缓存写入" },
];

function rawCountTitle(value: number | null | undefined): string | undefined {
  return value == null ? undefined : value.toLocaleString("zh-CN");
}

/**
 * Token 实测明细（成本与运行账共用同一口径）：
 * 未计量轮次不冒充 0，按「—」显示；命中率 = 缓存读取 ÷（输入 + 缓存读取 + 缓存写入）。
 */
export function TokenBreakdown({
  usage,
  measuredRuns,
}: {
  readonly usage: AdminAgentTokenBreakdown;
  readonly measuredRuns: number;
}) {
  const measured = measuredRuns > 0;
  const hitRate = measured ? cacheHitRate(usage) : null;
  return (
    <div data-slot="token-breakdown" className="space-y-2">
      <div className="grid grid-cols-2 gap-3 sm:grid-cols-3 lg:grid-cols-5">
        {BREAKDOWN_FIELDS.map((field) => {
          const value = usage[field.key];
          return (
            <div key={field.key} className="space-y-1" title={rawCountTitle(value)}>
              <div className="text-xs text-muted-foreground">{field.label}</div>
              <div className="text-lg font-semibold tracking-tight tabular-nums">
                {measured && value != null ? formatAmountShort(value) : "—"}
              </div>
            </div>
          );
        })}
        <div
          className="space-y-1"
          title="缓存读取 ÷（输入 + 缓存读取 + 缓存写入）"
        >
          <div className="text-xs text-muted-foreground">缓存命中率</div>
          <div className="text-lg font-semibold tracking-tight tabular-nums">
            {hitRate != null ? formatRatioPct(hitRate, 1, false) : "—"}
          </div>
        </div>
      </div>
      <p className="text-xs text-muted-foreground">
        仅统计实测用量；命中率 = 缓存读取 ÷（输入 + 缓存读取 + 缓存写入）。
      </p>
    </div>
  );
}

function dayTokenCell(
  day: AdminAgentCostDay,
  key: keyof AdminAgentTokenBreakdown,
) {
  const value = day[key];
  if (day.measured_runs <= 0 || value == null) {
    return <span className="text-muted-foreground">—</span>;
  }
  return (
    <span title={rawCountTitle(value)} className="tabular-nums">
      {formatAmountShort(value)}
    </span>
  );
}

const DAY_COLUMNS: readonly DataTableColumn<AdminAgentCostDay>[] = [
  {
    id: "date",
    header: "日期",
    cell: (day) => <span className="tabular-nums">{day.date}</span>,
  },
  {
    id: "runs",
    header: "运行",
    align: "right",
    cell: (day) => <span className="tabular-nums">{day.runs}</span>,
  },
  {
    id: "unmeasured",
    header: "未计量",
    align: "right",
    cell: (day) => (
      <span className="tabular-nums">{day.runs - day.measured_runs}</span>
    ),
  },
  {
    id: "total",
    header: "合计",
    align: "right",
    cell: (day) => (
      <span title={rawCountTitle(day.total_tokens)} className="tabular-nums">
        {formatAmountShort(day.total_tokens)}
      </span>
    ),
  },
  {
    id: "input",
    header: "输入",
    align: "right",
    cell: (day) => dayTokenCell(day, "token_input"),
  },
  {
    id: "output",
    header: "输出",
    align: "right",
    cell: (day) => dayTokenCell(day, "token_output"),
  },
  {
    id: "cacheRead",
    header: "缓存读取",
    align: "right",
    cell: (day) => dayTokenCell(day, "token_cache_read"),
  },
  {
    id: "cacheWrite",
    header: "缓存写入",
    align: "right",
    cell: (day) => dayTokenCell(day, "token_cache_write"),
  },
  {
    id: "hitRate",
    header: "命中率",
    align: "right",
    cell: (day) => {
      const hit = day.measured_runs > 0 ? cacheHitRate(day) : null;
      return (
        <span className="tabular-nums">
          {hit != null ? formatRatioPct(hit, 1, false) : "—"}
        </span>
      );
    },
  },
];

/**
 * 成本（parity #8）：今日合计 / 剩余 / 实测 / 未计量估算四个读数，实测明细、
 * 限额与按日用量表。口径与后端 `getAdminAgentCost` 一致，前端不重算预算。
 */
export function CostTab({ agentId }: { readonly agentId: string }) {
  const query = useQuery({
    queryKey: qk.agents.cost(agentId),
    queryFn: () => getAdminAgentCost(agentId),
    retry: false,
    refetchOnWindowFocus: true,
  });

  return (
    <AsyncContent
      query={query}
      skeleton={<CardSkeleton cards={4} />}
    >
      {(data) => {
        const { today, limits, remaining, days } = data;
        const limitItems = [
          {
            label: "单日上限",
            value: (
              <span className="tabular-nums">
                {formatAmountShort(limits.max_agent_tokens_per_day)}
                {limits.agent_day_source === "policy" ? "（本 agent 自定）" : ""}
              </span>
            ),
          },
          {
            label: "单次上限",
            value: (
              <span className="tabular-nums">
                {formatAmountShort(limits.max_run_tokens)}
              </span>
            ),
          },
          {
            label: "单房间日上限",
            value: (
              <span className="tabular-nums">
                {formatAmountShort(limits.max_room_tokens_per_day)}
              </span>
            ),
          },
          {
            label: "今日被拦",
            value: <span className="tabular-nums">{today.skipped_wakes} 次</span>,
          },
        ];
        return (
          <div className="space-y-4" data-slot="agent-cost-tab">
            <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
              <KpiCard
                label="今日合计"
                value={formatAmountShort(today.total_tokens)}
                unit="token"
                hint={`${today.runs} 次运行`}
              />
              <KpiCard
                label="今日剩余"
                value={formatAmountShort(remaining.agent_day)}
                unit="token"
              />
              <KpiCard
                label="实测"
                value={formatAmountShort(today.measured_tokens)}
                unit="token"
                hint={`${today.measured_runs} 次`}
              />
              <KpiCard
                label="未计量估算"
                value={formatAmountShort(today.unmeasured_tokens)}
                unit="token"
                hint={`${today.unmeasured_runs} 次`}
              />
            </div>

            <Card>
              <CardHeader>
                <CardTitle>今日实测明细</CardTitle>
              </CardHeader>
              <CardContent className="space-y-3">
                <TokenBreakdown usage={today} measuredRuns={today.measured_runs} />
                {today.unmeasured_runs > 0 ? (
                  <p className="text-xs text-muted-foreground">
                    未计量 = CLI 没报 usage，按每次{" "}
                    {formatAmountShort(limits.unmeasured_run_tokens)} 估算入账
                  </p>
                ) : null}
              </CardContent>
            </Card>

            <Card>
              <CardHeader>
                <CardTitle>限额</CardTitle>
              </CardHeader>
              <CardContent>
                <KeyValueList items={limitItems} />
              </CardContent>
            </Card>

            <Card>
              <CardHeader>
                <CardTitle>按日用量</CardTitle>
              </CardHeader>
              <CardContent>
                <DataTable<AdminAgentCostDay>
                  columns={DAY_COLUMNS}
                  rows={days}
                  rowKey={(day) => day.date}
                  isEmpty={days.length === 0}
                  empty={{ message: "还没有用量记录" }}
                  caption="按日 Token 用量"
                />
              </CardContent>
            </Card>
          </div>
        );
      }}
    </AsyncContent>
  );
}
