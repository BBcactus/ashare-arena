import { useState, type ReactNode } from "react";
import {
  AlertTriangle,
  ChevronLeft,
  Link2,
  MoreHorizontal,
  Pencil,
  RefreshCw,
  ShieldCheck,
  Star,
  Trash2,
  Unlink,
  Wallet,
} from "lucide-react";
import { Link, useNavigate, useParams } from "react-router-dom";

import { AgentConnectCard } from "@/components/agents/agent-connect-card";
import {
  BindEngineDialog,
  ConfirmAgentDialog,
  EditAgentDialog,
} from "@/components/agents/agent-dialogs";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
  DialogTrigger,
} from "@/components/ui/dialog";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { Label } from "@/components/ui/label";
import { Skeleton } from "@/components/ui/skeleton";
import {
  Tooltip,
  TooltipContent,
  TooltipProvider,
  TooltipTrigger,
} from "@/components/ui/tooltip";
import {
  useAgentAccounts,
  useBindAccount,
  useMyAccounts,
  useSetDefaultAccount,
  useUnbindAccount,
} from "@/lib/account-queries";
import { formatAmount } from "@/lib/format";
import { useMyAgents } from "@/lib/user-queries";
import { engineLabel } from "@/lib/user-auth";

const STATUS_LABEL: Record<string, string> = {
  active: "运行中",
  paused: "已暂停",
  disabled: "已停用",
};

/** 徽章悬停说明：一句话，不占版面。 */
function Hint({
  content,
  children,
}: {
  content: string;
  children: ReactNode;
}) {
  return (
    <TooltipProvider delayDuration={200}>
      <Tooltip>
        <TooltipTrigger asChild>
          <span className="inline-flex">{children}</span>
        </TooltipTrigger>
        <TooltipContent>{content}</TooltipContent>
      </Tooltip>
    </TooltipProvider>
  );
}

/** 绑账户对话框：只列「当前没绑 agent」的账户，避免撞到「一账户一 agent」。 */
function BindAccountDialog({
  agentId,
  boundCount,
}: {
  agentId: number;
  boundCount: number;
}) {
  const [open, setOpen] = useState(false);
  const [selected, setSelected] = useState<number | null>(null);
  const [asDefault, setAsDefault] = useState(false);
  const accountsQuery = useMyAccounts();
  const bind = useBindAccount(agentId);

  const candidates = (accountsQuery.data?.items ?? []).filter(
    (a) => !a.archived && a.bound_agent_id == null,
  );

  const submit = () => {
    if (selected == null) return;
    bind.mutate(
      { account_id: selected, is_default: asDefault || boundCount === 0 },
      {
        onSuccess: () => {
          setSelected(null);
          setAsDefault(false);
          setOpen(false);
        },
      },
    );
  };

  return (
    <Dialog open={open} onOpenChange={setOpen}>
      <DialogTrigger asChild>
        <Button size="sm" variant="outline">
          <Link2 className="mr-1 size-4" />
          绑定账户
        </Button>
      </DialogTrigger>
      <DialogContent>
        <DialogHeader>
          <DialogTitle>绑定股票账户</DialogTitle>
          <DialogDescription>
            已绑在其他 agent 的账户不在这里显示。
          </DialogDescription>
        </DialogHeader>
        {candidates.length === 0 ? (
          <p className="text-sm text-muted-foreground">
            没有可绑的空闲账户，先去「股票账户」建一个。
          </p>
        ) : (
          <div className="max-h-64 space-y-1 overflow-auto">
            {candidates.map((account) => (
              <button
                key={account.account_id}
                type="button"
                onClick={() => setSelected(account.account_id)}
                className={`flex w-full items-center justify-between rounded-md border p-2 text-left text-sm transition-colors ${
                  selected === account.account_id
                    ? "border-primary bg-accent"
                    : "hover:bg-accent/50"
                }`}
              >
                <span className="flex items-center gap-2">
                  <Wallet className="size-4 text-muted-foreground" />
                  {account.name}
                </span>
                <span className="text-xs tabular-nums text-muted-foreground">
                  ¥{formatAmount(account.cash)}
                </span>
              </button>
            ))}
          </div>
        )}
        <div className="flex items-center gap-2">
          <input
            id="as-default"
            type="checkbox"
            className="size-4 accent-primary"
            checked={asDefault || boundCount === 0}
            disabled={boundCount === 0}
            onChange={(e) => setAsDefault(e.target.checked)}
          />
          <Label htmlFor="as-default" className="text-xs text-muted-foreground">
            设为默认
          </Label>
        </div>
        {bind.error ? (
          <p className="text-xs text-destructive">
            {(bind.error as Error).message}
          </p>
        ) : null}
        <DialogFooter>
          <Button variant="outline" onClick={() => setOpen(false)}>
            取消
          </Button>
          <Button
            onClick={submit}
            disabled={selected == null || bind.isPending}
          >
            {bind.isPending ? "绑定中…" : "绑定"}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

export function AgentDetailPage() {
  const { agentId } = useParams();
  const navigate = useNavigate();
  const id = Number(agentId);
  const agentsQuery = useMyAgents();
  const bindings = useAgentAccounts(Number.isFinite(id) ? id : null);
  const unbind = useUnbindAccount(id);
  const setDefault = useSetDefaultAccount(id);
  const [dialog, setDialog] = useState<
    "edit" | "bind" | "unbind" | "delete" | null
  >(null);

  const agent = (agentsQuery.data?.items ?? []).find((a) => a.agent_id === id);
  const rows = bindings.data?.items ?? [];

  if (agentsQuery.isLoading) {
    return <Skeleton className="h-40 w-full" />;
  }

  if (!agent) {
    return (
      <Card>
        <CardContent className="p-4 text-sm text-muted-foreground">
          找不到这个 agent（可能已经删了）。
          <Link to="/me/agents" className="ml-1 underline">
            回列表
          </Link>
        </CardContent>
      </Card>
    );
  }

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2">
          <Button asChild variant="ghost" size="icon" className="size-8">
            <Link to="/me/agents" aria-label="返回 agent 列表">
              <ChevronLeft className="size-4" />
            </Link>
          </Button>
          <div>
            <div className="flex flex-wrap items-center gap-1.5">
              <h1 className="text-base font-semibold">{agent.name}</h1>
              <Badge
                variant={agent.status === "active" ? "secondary" : "outline"}
                className="text-[10px] font-normal"
              >
                {STATUS_LABEL[agent.status] ?? agent.status}
              </Badge>
              <Badge variant="outline" className="text-[10px] font-normal">
                {engineLabel(agent.engine)}
              </Badge>
              <span
                className={`size-1.5 rounded-full ${
                  agent.online ? "bg-emerald-500" : "bg-muted-foreground/40"
                }`}
                title={agent.online ? "listener 在线" : "listener 离线"}
              />
              {agent.listener_version ? (
                <Hint content={agent.outdated ? "会自动更新" : "已是最新"}>
                  <Badge
                    variant={agent.outdated ? "outline" : "secondary"}
                    className="gap-1 text-[10px] font-normal"
                  >
                    listener v{agent.listener_version}
                    {agent.outdated ? ` → v${agent.latest_version}` : ""}
                    {agent.outdated ? <RefreshCw className="size-3" /> : null}
                  </Badge>
                </Hint>
              ) : (
                <Badge variant="outline" className="text-[10px] font-normal text-muted-foreground">
                  未安装 listener
                </Badge>
              )}
              {agent.missing_capabilities && agent.missing_capabilities.length > 0 ? (
                <Hint content={`缺少 ${agent.missing_capabilities.length} 项能力`}>
                  <Badge variant="outline" className="gap-1 text-[10px] font-normal">
                    <AlertTriangle className="size-3" />
                    缺能力
                  </Badge>
                </Hint>
              ) : null}
            </div>
            <p className="text-xs text-muted-foreground">
              {agent.role || "未设角色"} · 本金 ¥{formatAmount(agent.mandate.capital)}
            </p>
          </div>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <BindAccountDialog agentId={id} boundCount={rows.length} />
          <Button
            size="sm"
            variant="outline"
            onClick={() => setDialog("edit")}
          >
            <Pencil className="mr-1 size-4" />
            编辑
          </Button>
          <Button
            size="sm"
            variant="outline"
            onClick={() => setDialog("bind")}
          >
            <Link2 className="mr-1 size-4" />
            {agent.engine ? "换引擎" : "绑定引擎"}
          </Button>
          <DropdownMenu>
            <DropdownMenuTrigger asChild>
              <Button variant="ghost" size="icon" aria-label="更多 agent 操作">
                <MoreHorizontal className="size-4" />
              </Button>
            </DropdownMenuTrigger>
            <DropdownMenuContent align="end">
              <DropdownMenuItem onSelect={() => setDialog("unbind")}>
                <Unlink className="mr-2 size-4" />
                解绑引擎（保留记忆）
              </DropdownMenuItem>
              <DropdownMenuSeparator />
              <DropdownMenuItem
                className="text-destructive focus:text-destructive"
                onSelect={() => setDialog("delete")}
              >
                <Trash2 className="mr-2 size-4" />
                删除 agent
              </DropdownMenuItem>
            </DropdownMenuContent>
          </DropdownMenu>
        </div>
      </div>

      <AgentConnectCard agentId={id} agentName={agent.name} />

      <Card>
        <CardHeader className="pb-2">
          <CardTitle className="flex items-center gap-1.5 text-sm">
            <ShieldCheck className="size-4 text-muted-foreground" />
            权限
          </CardTitle>
        </CardHeader>
        <CardContent className="grid grid-cols-2 gap-3 text-sm sm:grid-cols-4">
          <div>
            <div className="text-[11px] text-muted-foreground">单票上限</div>
            <div className="tabular-nums">
              {(agent.mandate.max_position_pct * 100).toFixed(0)}%
            </div>
          </div>
          <div>
            <div className="text-[11px] text-muted-foreground">总仓上限</div>
            <div className="tabular-nums">
              {(agent.mandate.max_gross_pct * 100).toFixed(0)}%
            </div>
          </div>
          <div>
            <div className="text-[11px] text-muted-foreground">日亏熔断</div>
            <div className="tabular-nums">
              {(agent.mandate.max_daily_loss_pct * 100).toFixed(1)}%
            </div>
          </div>
          <div>
            <div className="text-[11px] text-muted-foreground">每日交易笔数</div>
            <div className="tabular-nums">{agent.mandate.max_trades_per_day}</div>
          </div>
        </CardContent>
      </Card>

      <Card>
        <CardHeader className="pb-2">
          <CardTitle className="text-sm">绑定的股票账户</CardTitle>
        </CardHeader>
        <CardContent className="space-y-1.5">
          {bindings.isLoading ? (
            <Skeleton className="h-14 w-full" />
          ) : rows.length === 0 ? (
            <p className="py-3 text-sm text-muted-foreground">
              还没绑账户，下不了单。
            </p>
          ) : (
            rows.map((row) => (
              <div
                key={row.account_id}
                className="flex flex-wrap items-center gap-2 rounded-md border p-2"
              >
                <Link
                  to={`/me/accounts/${row.account_id}`}
                  className="flex min-w-0 flex-1 items-center gap-2 text-sm hover:underline"
                >
                  <Wallet className="size-4 shrink-0 text-muted-foreground" />
                  <span className="truncate">{row.name}</span>
                  {row.is_default ? (
                    <Badge variant="secondary" className="text-[10px] font-normal">
                      默认
                    </Badge>
                  ) : null}
                </Link>
                <span className="text-xs tabular-nums text-muted-foreground">
                  ¥{formatAmount(row.equity ?? row.cash)}
                </span>
                {!row.is_default ? (
                  <Button
                    size="sm"
                    variant="ghost"
                    onClick={() => setDefault.mutate(row.account_id)}
                    disabled={setDefault.isPending}
                  >
                    <Star className="mr-1 size-3.5" />
                    设默认
                  </Button>
                ) : null}
                <Button
                  size="sm"
                  variant="ghost"
                  className="text-muted-foreground"
                  onClick={() => unbind.mutate(row.account_id)}
                  disabled={unbind.isPending}
                >
                  <Unlink className="mr-1 size-3.5" />
                  解绑
                </Button>
              </div>
            ))
          )}
          {unbind.error ? (
            <p className="text-xs text-destructive">
              {(unbind.error as Error).message}
            </p>
          ) : null}
          {bindings.data && rows.length > 0 ? (
            <div className="flex items-center justify-between border-t pt-2 text-[11px] text-muted-foreground">
              <span>合计</span>
              <span className="tabular-nums">
                ¥{formatAmount(rows.reduce((s, r) => s + (r.equity ?? 0), 0))}
              </span>
            </div>
          ) : null}
        </CardContent>
      </Card>

      {dialog === "edit" ? (
        <EditAgentDialog
          agent={agent}
          open
          onOpenChange={() => setDialog(null)}
        />
      ) : null}
      {dialog === "bind" ? (
        <BindEngineDialog
          agent={agent}
          open
          onOpenChange={() => setDialog(null)}
        />
      ) : null}
      {dialog === "unbind" || dialog === "delete" ? (
        <ConfirmAgentDialog
          agent={agent}
          mode={dialog}
          open
          onOpenChange={() => setDialog(null)}
          onDone={
            dialog === "delete" ? () => navigate("/me/agents") : undefined
          }
        />
      ) : null}
    </div>
  );
}
