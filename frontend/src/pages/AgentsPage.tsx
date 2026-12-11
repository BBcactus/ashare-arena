import { accountDailyPnlTotal } from "@/lib/account-status";
import { accountDisplayName } from "@/lib/account-name";
import type { AccountId } from "@/lib/identity-ids";
import { PageHeader } from "@/components/layout/page-header";
import { EmptyState, ErrorState } from "@/components/market/data-state";
import { useMemo, useState } from "react";
import { Bot, ChevronRight, Clock, Pause, Play, Wallet } from "lucide-react";
import { Link } from "react-router-dom";

import { CreateAgentDialog } from "@/components/agent-create-dialog";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import { Pagination } from "@/components/ui/pagination";
import { Skeleton } from "@/components/ui/skeleton";
import { useMyAccounts } from "@/lib/account-queries";
import {
  changeClass,
  formatSignedAmount,
  formatDate,
  formatTime,
} from "@/lib/format";
import { AGENT_DELETED_LABEL, AGENT_STATUS_LABEL, labelOf } from "@/lib/labels";
import { cn } from "@/lib/utils";
import { useMyAgents, useSetAgentStatus } from "@/lib/user-queries";
import { engineLabel, type MyAgent, type MyAgentFilter } from "@/lib/user-auth";

const STATUS_FILTERS: { value: MyAgentFilter; label: string }[] = [
  { value: "all", label: "全部" },
  { value: "active", label: "活跃" },
  { value: "paused", label: "暂停" },
  { value: "disabled", label: "停用" },
  { value: "deleted", label: "已删除" },
];

/**
 * 自动档位自 item 480 起已退役：L0/L1/L2 仍随账户返回，但只作历史展示，
 * 不再约束下单（真实闸门是账户 mandate 与自动执行开关）。徽章带这句 title，
 * 避免被读成「还能靠档位限制交易」。
 */
const AUTO_LEVEL_RETIRED_HINT =
  "自 item 480 起该档位仅展示，不再约束下单；真实闸门是账户 mandate 与自动执行开关";

/** 列表页的状态开关：乐观切换，失败自动回滚（图标按钮，卡上不多一行字）。 */
function StatusToggle({ agent }: { agent: MyAgent }) {
  const mutation = useSetAgentStatus(agent.agent_id);
  if (agent.status === "disabled" || agent.deleted_at) return null;
  const paused = agent.status === "paused";
  return (
    <Button
      size="icon"
      variant="ghost"
      className="size-8 shrink-0"
      title={paused ? "恢复唤醒" : "暂停唤醒"}
      aria-label={paused ? "恢复唤醒" : "暂停唤醒"}
      disabled={mutation.isPending}
      onClick={(event) => {
        event.preventDefault();
        event.stopPropagation();
        mutation.mutate({
          agentId: agent.agent_id,
          status: paused ? "active" : "paused",
        });
      }}
    >
      {paused ? <Play className="size-4" /> : <Pause className="size-4" />}
    </Button>
  );
}

/** 一个 agent 卡：名字/角色/状态 + 绑了几个账户 + 总权益。 */
function AgentRow({
  agent,
  accounts,
}: {
  agent: MyAgent;
  accounts: {
    account_id: AccountId;
    name: string;
    equity?: number;
    today_pnl?: number | null;
    position_count?: number;
  }[];
}) {
  const pnl = accountDailyPnlTotal(accounts);
  return (
    <Link to={`/me/agents/${agent.agent_id}`} className="group block">
      <Card className="transition-colors hover:bg-accent/40">
        <CardContent className="flex items-center gap-3">
          <span className="rounded-md bg-muted p-2 text-muted-foreground">
            <Bot className="size-4" />
          </span>
          <div className="min-w-0 flex-1">
            <div className="flex flex-wrap items-center gap-1.5">
              <span className="truncate text-sm font-medium">{agent.name}</span>
              <Badge
                variant={agent.status === "active" ? "secondary" : "outline"}
                className={cn(
                  "text-[10px] font-normal",
                  agent.status === "disabled" && "text-muted-foreground",
                )}
              >
                {labelOf(AGENT_STATUS_LABEL, agent.status)}
              </Badge>
              {agent.deleted_at ? (
                <Badge
                  variant="outline"
                  className="text-[10px] font-normal text-muted-foreground line-through"
                  title={`删除于 ${formatDate(agent.deleted_at)}`}
                >
                  {AGENT_DELETED_LABEL}
                </Badge>
              ) : null}
              <Badge
                variant="outline"
                className="text-[10px] font-normal"
                title={AUTO_LEVEL_RETIRED_HINT}
              >
                {agent.auto_level}·已退役
              </Badge>
              <Badge variant="outline" className="text-[10px] font-normal">
                {engineLabel(agent.engine)}
              </Badge>
              <span
                role="img"
                aria-label={agent.online ? "listener 在线" : "listener 不在线"}
                className={cn(
                  "size-1.5 rounded-full",
                  agent.online ? "bg-down" : "bg-muted-foreground/40",
                )}
                title={agent.online ? "listener 在线" : "listener 不在线"}
              />
              {agent.outdated ? (
                <Badge
                  variant="outline"
                  className="text-[10px] font-normal"
                  title={`v${agent.listener_version} → v${agent.latest_version}`}
                >
                  可更新
                </Badge>
              ) : null}
            </div>
            <div className="mt-1 flex flex-wrap items-center gap-x-3 text-[11px] text-muted-foreground">
              <span>{agent.role || "未设角色"}</span>
              {accounts.length === 0 ? (
                <span>未绑账户</span>
              ) : (
                <span className="flex items-center gap-1">
                  <Wallet className="size-3" />
                  {accounts.map((a) => accountDisplayName(a)).join("、")}
                </span>
              )}
              <span className="flex items-center gap-1" title="最近一次心跳">
                <Clock className="size-3" />
                {agent.last_seen_at
                  ? `${formatDate(agent.last_seen_at)} ${formatTime(agent.last_seen_at)}`
                  : "从未活跃"}
              </span>
            </div>
          </div>
          <div
            className="hidden text-right tabular-nums sm:block"
            title="绑定账户当日盈亏合计"
          >
            <div className="text-sm font-medium tabular-nums">
              <span className={changeClass(pnl)}>
                {pnl == null ? "—" : `¥${formatSignedAmount(pnl)}`}
              </span>
              <div className="text-[10px] text-muted-foreground">当日盈亏</div>
            </div>
          </div>
          <StatusToggle agent={agent} />
          <ChevronRight className="size-4 shrink-0 text-muted-foreground transition-transform group-hover:translate-x-0.5" />
        </CardContent>
      </Card>
    </Link>
  );
}

export function AgentsPage() {
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(20);
  const [status, setStatus] = useState<MyAgentFilter>("all");
  const agentsQuery = useMyAgents(page, pageSize, status);
  const accountsQuery = useMyAccounts();
  const agents = agentsQuery.data?.items ?? [];
  const pagination = agentsQuery.data?.pagination;
  const accounts = accountsQuery.data?.items ?? [];

  const byAgent = useMemo(() => {
    const map = new Map<string, typeof accounts>();
    for (const account of accounts) {
      if (account.bound_agent_id == null) continue;
      const list = map.get(account.bound_agent_id) ?? [];
      list.push(account);
      map.set(account.bound_agent_id, list);
    }
    return map;
  }, [accounts]);

  return (
    <div className="space-y-4">
      <PageHeader
        title={<>Agent 管理</>}
        back={{ to: "/me", label: "返回我的" }}
        actions={
          <>
            <div className="flex items-center gap-1">
              <CreateAgentDialog />
            </div>
          </>
        }
      />

      <div className="flex flex-wrap items-center gap-1">
        {STATUS_FILTERS.map((item) => (
          <Button
            key={item.value}
            size="sm"
            variant={status === item.value ? "secondary" : "ghost"}
            onClick={() => {
              setStatus(item.value);
              setPage(1);
            }}
          >
            {item.label}
          </Button>
        ))}
      </div>

      {agentsQuery.isLoading ? (
        <div className="space-y-2">
          <Skeleton className="h-20 w-full" />
          <Skeleton className="h-20 w-full" />
        </div>
      ) : agentsQuery.error ? (
        <Card>
          <CardContent>
            <ErrorState
              message={agentsQuery.error?.message}
              onRetry={() => void agentsQuery.refetch()}
            />
          </CardContent>
        </Card>
      ) : agents.length === 0 ? (
        <Card>
          <CardContent>
            <EmptyState
              message={
                status === "all" ? "还没有 agent" : "没有符合条件的 agent"
              }
              action={
                status === "all" ? (
                  <CreateAgentDialog />
                ) : (
                  <Button
                    variant="outline"
                    size="sm"
                    onClick={() => setStatus("all")}
                  >
                    清除筛选
                  </Button>
                )
              }
            />
          </CardContent>
        </Card>
      ) : (
        <div className="space-y-2">
          {agents.map((agent) => (
            <AgentRow
              key={agent.agent_id}
              agent={agent}
              accounts={byAgent.get(agent.agent_id) ?? []}
            />
          ))}
          {pagination && pagination.total > 0 ? (
            <Pagination
              pagination={pagination}
              onChange={setPage}
              onPageSizeChange={(size) => {
                setPageSize(size);
                setPage(1);
              }}
              unit="个"
            />
          ) : null}
        </div>
      )}
    </div>
  );
}
