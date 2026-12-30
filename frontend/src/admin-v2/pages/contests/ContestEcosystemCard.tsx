/**
 * 养蛊生态卡片（Phase 4）：只读展示最近一次生态评估结果。
 *
 * - 数据来自 `GET /api/v1/contests/{id}/ecosystem/latest`（管理员读权限）；
 * - 展示每个 active entry 的 pool（主池/孵化池）、tier、建议资源倍率、探索配额、
 *   风险调整分、区间收益/回撤/波动、成交笔数与原因；
 * - 纯展示：不修改真实资金账户，也不自动执行资源调整。
 */
import { useQuery } from "@tanstack/react-query";
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import {
  getContestEcosystemLatest,
  type ContestEcosystemItem,
} from "@/lib/admin-contest-api";
import { adminErrorMessage } from "@/lib/admin-errors";
import { qk } from "../../api/query-keys";
import { DataTable, type DataTableColumn } from "../../ui/data-table";
import { StatusBadge } from "../../ui/status-badge";

function poolLabel(pool: string): string {
  if (pool === "main") return "主池";
  if (pool === "incubation") return "孵化池";
  return pool;
}

function tierLabel(tier: string): string {
  switch (tier) {
    case "core":
      return "核心";
    case "standard":
      return "标准";
    case "probation":
      return "观察";
    case "relegated":
      return "降级";
    case "incubation":
      return "孵化";
    default:
      return tier;
  }
}

function tierTone(tier: string): "success" | "info" | "warning" | "danger" | "neutral" {
  switch (tier) {
    case "core":
      return "success";
    case "standard":
      return "info";
    case "probation":
      return "warning";
    case "relegated":
      return "danger";
    default:
      return "neutral";
  }
}

function signedPercent(value: string | number): string {
  const n = Number(value);
  if (!Number.isFinite(n)) return String(value ?? "—");
  return `${(n * 100).toFixed(2)}%`;
}

function plainPercent(value: string | number): string {
  const n = Number(value);
  if (!Number.isFinite(n)) return String(value ?? "—");
  return `${(n * 100).toFixed(2)}%`;
}

const COLUMNS: readonly DataTableColumn<ContestEcosystemItem>[] = [
  {
    id: "rank",
    header: "排名",
    cell: (item) => <span className="tabular-nums">#{item.rank}</span>,
  },
  {
    id: "agent",
    header: "Agent",
    cell: (item) => (
      <span className="font-mono text-xs" title={item.agent_id}>
        {item.agent_id.slice(0, 8)}
      </span>
    ),
  },
  {
    id: "pool",
    header: "池",
    cell: (item) => <StatusBadge tone={item.pool === "incubation" ? "info" : "neutral"}>{poolLabel(item.pool)}</StatusBadge>,
  },
  {
    id: "tier",
    header: "层级",
    cell: (item) => (
      <StatusBadge tone={tierTone(item.tier)}>{tierLabel(item.tier)}</StatusBadge>
    ),
  },
  {
    id: "multiplier",
    header: "资源倍率",
    cell: (item) => (
      <span className="tabular-nums">×{Number(item.resource_multiplier).toFixed(2)}</span>
    ),
  },
  {
    id: "exploration",
    header: "探索配额",
    cell: (item) => (item.exploration_quota ? "是" : "—"),
  },
  {
    id: "score",
    header: "风险调整分",
    cell: (item) => (
      <span className="tabular-nums">{Number(item.risk_adjusted_score).toFixed(4)}</span>
    ),
  },
  {
    id: "return",
    header: "区间收益",
    cell: (item) => (
      <span className="tabular-nums">{signedPercent(item.return_pct)}</span>
    ),
  },
  {
    id: "drawdown",
    header: "最大回撤",
    cell: (item) => (
      <span className="tabular-nums">{plainPercent(item.max_drawdown)}</span>
    ),
  },
  {
    id: "volatility",
    header: "波动",
    cell: (item) => (
      <span className="tabular-nums">{plainPercent(item.volatility)}</span>
    ),
  },
  {
    id: "trades",
    header: "成交笔数",
    cell: (item) => <span className="tabular-nums">{item.trades_count}</span>,
  },
  {
    id: "reasons",
    header: "原因",
    cell: (item) => (
      <span className="text-xs text-muted-foreground">
        {item.reasons?.length ? item.reasons.join("；") : "—"}
      </span>
    ),
  },
];

export interface ContestEcosystemCardProps {
  readonly contestId: number;
}

export function ContestEcosystemCard({ contestId }: ContestEcosystemCardProps) {
  const query = useQuery({
    queryKey: qk.contests.ecosystem(contestId),
    queryFn: () => getContestEcosystemLatest(contestId),
  });
  const items = query.data?.items ?? [];

  return (
    <Card data-slot="contest-ecosystem-card">
      <CardHeader>
        <CardTitle className="text-base">
          <span className="flex flex-wrap items-baseline gap-2">
            <span>养蛊生态</span>
            <span className="text-xs font-normal tabular-nums text-muted-foreground">
              {query.data?.trade_date ? `评估日 ${query.data.trade_date}` : "尚无评估"}
              {query.data ? ` · ${query.data.count} 个 Agent` : ""}
            </span>
          </span>
        </CardTitle>
        <CardDescription>
          只读建议：pool / tier / 建议资源倍率 / 探索配额；不修改真实资金账户，空仓与无交易合法。
        </CardDescription>
      </CardHeader>
      <CardContent className="space-y-3">
        <DataTable<ContestEcosystemItem>
          rows={items}
          columns={COLUMNS}
          rowKey={(item) => `${item.agent_id}-${item.trade_date}`}
          isLoading={query.isLoading}
          error={query.error ? adminErrorMessage(query.error) : null}
          onRetry={() => void query.refetch()}
          empty={{ message: "还没有生态快照（管理员执行评估后生成）" }}
          mobileLayout="cards"
        />
      </CardContent>
    </Card>
  );
}
