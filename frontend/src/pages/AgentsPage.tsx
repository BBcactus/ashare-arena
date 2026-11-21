import { useMemo, useState } from "react";
import {
  Bot,
  ChevronLeft,
  ChevronRight,
  Clock,
  Pause,
  Play,
  Plus,
  Wallet,
} from "lucide-react";
import { Link } from "react-router-dom";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
} from "@/components/ui/card";
import {
  Dialog,
  DialogContent,
  DialogFooter,
  DialogHeader,
  DialogTitle,
  DialogTrigger,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Pagination } from "@/components/ui/pagination";
import { Skeleton } from "@/components/ui/skeleton";
import { useMyAccounts } from "@/lib/account-queries";
import { useAuthStore } from "@/lib/auth-storage";
import { formatDate, formatTime } from "@/lib/format";
import { cn } from "@/lib/utils";
import {
  useCreateMyAgent,
  useMyAgents,
  useSelectedAgent,
  useSetAgentStatus,
} from "@/lib/user-queries";
import { engineLabel, type MyAgent } from "@/lib/user-auth";

const STATUS_LABEL: Record<string, string> = {
  active: "运行中",
  paused: "已暂停",
  disabled: "已停用",
};

const AUTO_LEVEL_LABEL: Record<string, string> = {
  L0: "L0 只读",
  L1: "L1 半自动",
  L2: "L2 全自动",
};

function CreateAgentDialog() {
  const [open, setOpen] = useState(false);
  const [name, setName] = useState("");
  const [role, setRole] = useState("稳健打板手");
  const mutation = useCreateMyAgent();

  const submit = () => {
    if (!name.trim()) return;
    mutation.mutate(
      { name: name.trim(), role: role.trim() || "稳健打板手" },
      {
        onSuccess: () => {
          setName("");
          setOpen(false);
        },
      },
    );
  };

  return (
    <Dialog open={open} onOpenChange={setOpen}>
      <DialogTrigger asChild>
        <Button size="sm">
          <Plus className="mr-1 size-4" />
          新建 agent
        </Button>
      </DialogTrigger>
      <DialogContent>
        <DialogHeader>
          <DialogTitle>新建 agent</DialogTitle>
        </DialogHeader>
        <div className="space-y-3">
          <div className="space-y-1.5">
            <Label htmlFor="agent-name">名字</Label>
            <Input
              id="agent-name"
              value={name}
              onChange={(e) => setName(e.target.value)}
              placeholder="比如：小打板"
            />
          </div>
          <div className="space-y-1.5">
            <Label htmlFor="agent-role">角色</Label>
            <Input
              id="agent-role"
              value={role}
              onChange={(e) => setRole(e.target.value)}
              placeholder="稳健打板手"
            />
          </div>
          {mutation.error ? (
            <p className="text-xs text-destructive">
              {(mutation.error as Error).message}
            </p>
          ) : null}
        </div>
        <DialogFooter>
          <Button variant="outline" onClick={() => setOpen(false)}>
            取消
          </Button>
          <Button
            onClick={submit}
            disabled={mutation.isPending || !name.trim()}
          >
            {mutation.isPending ? "创建中…" : "创建"}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

/** 列表页的状态开关：乐观切换，失败自动回滚（图标按钮，卡上不多一行字）。 */
function StatusToggle({ agent }: { agent: MyAgent }) {
  const mutation = useSetAgentStatus(agent.agent_id);
  if (agent.status === "disabled") return null;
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
  isCurrent,
  onSetCurrent,
}: {
  agent: MyAgent;
  accounts: { account_id: number; name: string; equity?: number }[];
  isCurrent: boolean;
  onSetCurrent: () => void;
}) {
  const equity = accounts.reduce((sum, a) => sum + (a.equity ?? 0), 0);
  return (
    <Link to={`/me/agents/${agent.agent_id}`} className="group block">
      <Card className="transition-colors hover:bg-accent/40">
        <CardContent className="flex items-center gap-3 p-3 sm:p-4">
          <span className="rounded-md bg-muted p-2 text-muted-foreground">
            <Bot className="size-4" />
          </span>
          <div className="min-w-0 flex-1">
            <div className="flex flex-wrap items-center gap-1.5">
              <span className="truncate text-sm font-medium">{agent.name}</span>
              {isCurrent ? (
                <Badge variant="secondary" className="text-[10px] font-normal">
                  当前
                </Badge>
              ) : null}
              <Badge
                variant={agent.status === "active" ? "secondary" : "outline"}
                className="text-[10px] font-normal"
              >
                {STATUS_LABEL[agent.status] ?? agent.status}
              </Badge>
              <Badge variant="outline" className="text-[10px] font-normal">
                {AUTO_LEVEL_LABEL[agent.auto_level] ?? agent.auto_level}
              </Badge>
              <Badge variant="outline" className="text-[10px] font-normal">
                {engineLabel(agent.engine)}
              </Badge>
              <span
                className={cn(
                  "size-1.5 rounded-full",
                  agent.online ? "bg-[#0aa869]" : "bg-muted-foreground/40",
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
                  {accounts.map((a) => a.name).join("、")}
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
            className="hidden text-right sm:block"
            title="绑定账户合计权益"
          >
            <div className="text-sm font-medium tabular-nums">
              ¥{equity.toLocaleString("zh-CN", { maximumFractionDigits: 2 })}
            </div>
          </div>
          {!isCurrent ? (
            <Button
              size="sm"
              variant="ghost"
              className="shrink-0"
              onClick={(event) => {
                event.preventDefault();
                event.stopPropagation();
                onSetCurrent();
              }}
            >
              切换
            </Button>
          ) : null}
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
  const agentsQuery = useMyAgents(page, pageSize);
  const accountsQuery = useMyAccounts();
  const { agent: current } = useSelectedAgent();
  const setAgentId = useAuthStore((state) => state.setAgentId);
  const agents = agentsQuery.data?.items ?? [];
  const pagination = agentsQuery.data?.pagination;
  const accounts = accountsQuery.data?.items ?? [];

  const byAgent = useMemo(() => {
    const map = new Map<number, typeof accounts>();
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
      <div className="flex items-center justify-between gap-2">
        <div className="flex items-center gap-2">
          <Button asChild variant="ghost" size="icon" className="size-8">
            <Link to="/me" aria-label="返回我的">
              <ChevronLeft className="size-4" />
            </Link>
          </Button>
          <div>
            <h1 className="text-base font-semibold">Agent 管理</h1>
          </div>
        </div>
        <CreateAgentDialog />
      </div>

      {agentsQuery.isLoading ? (
        <div className="space-y-2">
          <Skeleton className="h-20 w-full" />
          <Skeleton className="h-20 w-full" />
        </div>
      ) : agentsQuery.error ? (
        <Card>
          <CardContent className="p-4 text-sm text-destructive">
            {(agentsQuery.error as Error).message}
          </CardContent>
        </Card>
      ) : agents.length === 0 ? (
        <Card>
          <CardContent className="flex flex-col items-center gap-3 p-8 text-center">
            <Bot className="size-6 text-muted-foreground" />
            <p className="text-sm text-muted-foreground">还没有 agent</p>
            <CreateAgentDialog />
          </CardContent>
        </Card>
      ) : (
        <div className="space-y-2">
          {agents.map((agent) => (
            <AgentRow
              key={agent.agent_id}
              agent={agent}
              accounts={byAgent.get(agent.agent_id) ?? []}
              isCurrent={current?.agent_id === agent.agent_id}
              onSetCurrent={() => setAgentId(agent.agent_id)}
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
