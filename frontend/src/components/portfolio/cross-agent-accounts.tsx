import type { AgentId } from "@/lib/identity-ids";
import { useMemo, useState } from "react";
import { Bot, ChevronDown, Wallet } from "lucide-react";
import { Link } from "react-router-dom";

import {
  EmptyState,
  ErrorState,
  TableSkeleton,
} from "@/components/market/data-state";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuRadioGroup,
  DropdownMenuRadioItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { useMyAccounts } from "@/lib/account-queries";
import { ApiError } from "@/lib/api-error";
import { formatAmount } from "@/lib/format";
import { READ_SCOPE_OWNER } from "@/lib/read-scope";
import type { PortfolioAccountItem } from "@/lib/types";
import { useMyAgents } from "@/lib/user-queries";
import { useAccounts } from "@/lib/trading-queries";

const UNBOUND = "unbound";
const ALL = "all";

interface OverviewRow {
  item: PortfolioAccountItem;
  agentId: AgentId | null;
  archived: boolean;
}

function total(values: Array<string | null | undefined>): number | null {
  let sum = 0;
  let seen = false;
  for (const value of values) {
    if (value == null) continue;
    const num = Number(value);
    if (!Number.isFinite(num)) continue;
    sum += num;
    seen = true;
  }
  return seen ? sum : null;
}

/**
 * agent 视角的跨 agent 账户总览。
 *
 * `scope=owner` 只会返回「当前 viewer agent 的 owner 名下」账户，所以必须先用一个
 * agent 身份请求（`X-Arena-Agent`）；owner 口径下账户本身不带归属，归属列来自
 * `/my/accounts` 的 `bound_agent_ids`，两者按 account_id 合并。
 *
 * 比赛账户若由平台 agent 持有（`owner_user_id` 为空），不会出现在 owner 范围里，
 * 这是后端口径，不是前端漏取。
 */
export function CrossAgentAccounts({
  includeArchived,
}: {
  includeArchived: boolean;
}) {
  const agentsQuery = useMyAgents(1, 200);
  const myAccounts = useMyAccounts(true);
  const [viewerId, setViewerId] = useState<AgentId | null>(null);
  const [agentFilter, setAgentFilter] = useState<string>(ALL);

  const agents = agentsQuery.data?.items ?? [];
  const attribution = useMemo(() => {
    const map = new Map<
      string,
      { agentId: AgentId | null; archived: boolean }
    >();
    for (const account of myAccounts.data?.items ?? []) {
      map.set(account.account_id, {
        agentId: account.bound_agent_id,
        archived: account.archived,
      });
    }
    return map;
  }, [myAccounts.data]);
  const agentName = (id: AgentId | null) =>
    id === null
      ? null
      : (agents.find((agent) => agent.agent_id === id)?.name ??
        `#${id.slice(0, 8)}`);
  // 默认选中「已绑过账户」的 agent：owner 范围是相对 viewer 解析的，没绑账户的
  // agent 会直接 account.not_bound，切过去只能看到空态。
  const boundAgentIds = useMemo(() => {
    const ids = new Set<string>();
    for (const { agentId } of attribution.values()) {
      if (agentId !== null) ids.add(agentId);
    }
    return ids;
  }, [attribution]);
  const viewer =
    viewerId ??
    agents.find((agent) => boundAgentIds.has(agent.agent_id))?.agent_id ??
    agents[0]?.agent_id ??
    null;
  const ownerQuery = useAccounts(viewer, READ_SCOPE_OWNER);

  const rows = useMemo<OverviewRow[]>(() => {
    const items = ownerQuery.data?.fact ?? [];
    return items
      .map((item) => {
        const owner = attribution.get(item.account_id);
        return {
          item,
          agentId: owner?.agentId ?? null,
          archived: owner?.archived ?? false,
        };
      })
      .filter((row) => includeArchived || !row.archived)
      .sort((a, b) => {
        const byAgent = (agentName(a.agentId) ?? "未绑定").localeCompare(
          agentName(b.agentId) ?? "未绑定",
          "zh",
        );
        return byAgent !== 0
          ? byAgent
          : a.item.name.localeCompare(b.item.name, "zh");
      });
    // agentName 依赖 agents，agents 变化时排序也要重算。
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [ownerQuery.data, attribution, includeArchived, agents]);

  const groups = useMemo(() => {
    const map = new Map<string, { label: string; count: number }>();
    let unbound = 0;
    for (const row of rows) {
      if (row.agentId === null) {
        unbound += 1;
        continue;
      }
      const label = agentName(row.agentId) ?? `#${row.agentId.slice(0, 8)}`;
      const group = map.get(row.agentId) ?? { label, count: 0 };
      group.count += 1;
      map.set(row.agentId, group);
    }
    const list = [...map.entries()]
      .map(([id, group]) => ({ id, ...group }))
      .sort((a, b) => a.label.localeCompare(b.label, "zh"));
    if (unbound > 0) list.push({ id: UNBOUND, label: "未绑定", count: unbound });
    return list;
  }, [rows, agents]); // eslint-disable-line react-hooks/exhaustive-deps

  const visible =
    agentFilter === ALL
      ? rows
      : rows.filter((row) =>
          agentFilter === UNBOUND
            ? row.agentId === null
            : row.agentId === agentFilter,
        );
  const cashTotal = total(visible.map((row) => row.item.cash));
  const equityTotal = total(visible.map((row) => row.item.equity));
  const viewerName = agentName(viewer) ?? "—";
  const unboundError =
    ownerQuery.error instanceof ApiError &&
    ownerQuery.error.code === "account.not_bound";

  if (agentsQuery.isLoading) return <TableSkeleton rows={2} />;
  if (agents.length === 0) {
    return (
      <Card>
        <CardContent className="flex flex-col items-center gap-3 text-center">
          <Bot className="size-6 text-muted-foreground" />
          <EmptyState
            message="还没有 agent"
            action={
              <Button asChild size="sm" variant="outline">
                <Link to="/me/agents">去创建 agent</Link>
              </Button>
            }
          />
        </CardContent>
      </Card>
    );
  }

  return (
    <div className="space-y-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap gap-1.5">
          <Button
            type="button"
            size="sm"
            variant={agentFilter === ALL ? "secondary" : "outline"}
            className="h-7 px-2.5 text-xs"
            onClick={() => setAgentFilter(ALL)}
          >
            全部 {rows.length}
          </Button>
          {groups.map((group) => (
            <Button
              key={group.id}
              type="button"
              size="sm"
              variant={agentFilter === group.id ? "secondary" : "outline"}
              className="h-7 max-w-40 px-2.5 text-xs"
              onClick={() => setAgentFilter(group.id)}
            >
              <span className="truncate">{group.label}</span>
              <span className="ml-1 tabular-nums text-muted-foreground">
                {group.count}
              </span>
            </Button>
          ))}
        </div>
        <DropdownMenu>
          <DropdownMenuTrigger asChild>
            <Button
              variant="outline"
              size="sm"
              className="h-7 gap-1 px-2.5 text-xs font-normal"
              aria-label="切换总览视角 agent"
            >
              <Bot className="size-3 opacity-60" />
              <span className="max-w-32 truncate">{viewerName} 视角</span>
              <ChevronDown className="size-3 opacity-60" />
            </Button>
          </DropdownMenuTrigger>
          <DropdownMenuContent align="end" className="max-h-72 overflow-y-auto">
            <DropdownMenuRadioGroup
              value={viewer ?? ""}
              onValueChange={(next) => {
                setViewerId(next);
                setAgentFilter(ALL);
              }}
            >
              {agents.map((agent) => (
                <DropdownMenuRadioItem
                  key={agent.agent_id}
                  value={agent.agent_id}
                  className="gap-2 text-xs"
                >
                  <span className="max-w-48 truncate">{agent.name}</span>
                  {boundAgentIds.has(agent.agent_id) ? (
                    <span className="ml-auto text-[11px] text-muted-foreground">
                      已绑户
                    </span>
                  ) : null}
                </DropdownMenuRadioItem>
              ))}
            </DropdownMenuRadioGroup>
          </DropdownMenuContent>
        </DropdownMenu>
      </div>

      <Card>
        <CardContent>
          {ownerQuery.isLoading ? (
            <TableSkeleton rows={3} />
          ) : ownerQuery.isError ? (
            unboundError ? (
              <div className="flex flex-col items-center gap-3 text-center">
                <Wallet className="size-6 text-muted-foreground" />
                <EmptyState message="该 agent 还没绑定账户" />
              </div>
            ) : (
              <ErrorState
                message={`读不到跨 agent 账户：${(ownerQuery.error as Error).message}`}
                onRetry={() => void ownerQuery.refetch()}
              />
            )
          ) : visible.length === 0 ? (
            <div className="flex flex-col items-center gap-3 text-center">
              <Wallet className="size-6 text-muted-foreground" />
              <EmptyState
                message={
                  rows.length === 0 ? "没有可见的账户" : "这个 agent 名下没有账户"
                }
              />
            </div>
          ) : (
            <>
              <div className="mb-3 flex flex-wrap gap-x-4 gap-y-1 text-[11px] tabular-nums text-muted-foreground">
                <span>{visible.length} 个账户</span>
                <span>
                  可用 ¥{cashTotal === null ? "—" : formatAmount(cashTotal)}
                </span>
                <span>
                  权益 ¥{equityTotal === null ? "—" : formatAmount(equityTotal)}
                </span>
              </div>
              <div className="-mx-4 -mb-4">
                <Table
                  mobileLayout="cards"
                  className="table-fixed min-w-[680px]"
                >
                  <TableHeader>
                    <TableRow>
                      <TableHead>账户</TableHead>
                      <TableHead className="w-[160px]">归属 agent</TableHead>
                      <TableHead className="w-[130px] text-right">可用</TableHead>
                      <TableHead className="w-[130px] text-right">权益</TableHead>
                      <TableHead className="w-[80px] text-right">持仓</TableHead>
                    </TableRow>
                  </TableHeader>
                  <TableBody>
                    {visible.map((row) => (
                      <TableRow key={row.item.account_id}>
                        <TableCell label="账户" className="min-w-0">
                          <div className="flex flex-wrap items-center gap-1.5">
                            <Link
                              to={`/me/accounts/${row.item.account_id}`}
                              className="truncate text-sm font-medium hover:underline"
                            >
                              {row.item.name}
                            </Link>
                            {row.item.is_default ? (
                              <Badge
                                variant="outline"
                                className="text-[10px] font-normal"
                              >
                                默认
                              </Badge>
                            ) : null}
                            {row.item.contest_id !== null ? (
                              <Badge
                                variant="secondary"
                                className="text-[10px] font-normal"
                              >
                                比赛
                              </Badge>
                            ) : null}
                            {row.archived ? (
                              <Badge
                                variant="outline"
                                className="text-[10px] font-normal"
                              >
                                已归档
                              </Badge>
                            ) : null}
                          </div>
                        </TableCell>
                        <TableCell label="归属 agent">
                          {row.agentId === null ? (
                            <Badge
                              variant="outline"
                              className="text-[10px] font-normal"
                            >
                              未绑定
                            </Badge>
                          ) : (
                            <Badge
                              variant="secondary"
                              className="max-w-full text-[10px] font-normal"
                            >
                              <Bot className="mr-1 size-3 shrink-0" />
                              <span className="truncate">
                                {agentName(row.agentId)}
                              </span>
                            </Badge>
                          )}
                        </TableCell>
                        <TableCell
                          label="可用"
                          className="text-right tabular-nums"
                        >
                          ¥{formatAmount(row.item.cash)}
                        </TableCell>
                        <TableCell
                          label="权益"
                          className="text-right tabular-nums"
                        >
                          ¥{formatAmount(row.item.equity)}
                        </TableCell>
                        <TableCell
                          label="持仓"
                          className="text-right tabular-nums"
                        >
                          {row.item.position_count}
                        </TableCell>
                      </TableRow>
                    ))}
                  </TableBody>
                </Table>
              </div>
            </>
          )}
        </CardContent>
      </Card>
    </div>
  );
}
