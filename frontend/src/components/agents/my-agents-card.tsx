import { useState } from "react";
import {
  Bot,
  Link2,
  MoreHorizontal,
  Pencil,
  Plus,
  ShieldAlert,
  Trash2,
  Unlink,
} from "lucide-react";

import { Alert, AlertDescription } from "@/components/ui/alert";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import { CopyButton } from "@/components/ui/copy-button";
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
  DropdownMenuLabel,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Skeleton } from "@/components/ui/skeleton";
import { useAuthStore } from "@/lib/auth-storage";
import { formatRatioPct } from "@/lib/format";
import { cn } from "@/lib/utils";
import {
  useCreateMyAgent,
  useDeleteMyAgent,
  useIssuePairingCode,
  useSelectedAgent,
  useUnbindMyAgent,
  useUpdateMyAgent,
} from "@/lib/user-queries";
import {
  AGENT_ENGINES,
  engineLabel,
  type AgentEngine,
  type MyAgent,
  type PairingCodeResult,
} from "@/lib/user-auth";

/** 引擎徽章：一眼看出这个 agent 背后跑的是 codex 还是 claude。 */
function EngineBadge({ engine }: { engine?: string | null }) {
  return (
    <Badge
      variant={engine ? "secondary" : "outline"}
      className="text-[10px] font-normal"
      title={engine ? `listener 用 ${engineLabel(engine)} 执行` : "还没配对任何执行端"}
    >
      {engineLabel(engine)}
    </Badge>
  );
}

function ErrorLine({ error }: { error: unknown }) {
  if (!error) return null;
  return (
    <Alert variant="destructive">
      <ShieldAlert className="size-4" />
      <AlertDescription>{(error as Error).message}</AlertDescription>
    </Alert>
  );
}

function CreateAgentDialog() {
  const [open, setOpen] = useState(false);
  const [name, setName] = useState("");
  const [role, setRole] = useState("稳健打板手");
  const mutation = useCreateMyAgent();

  const submit = () => {
    if (!name.trim()) return;
    mutation.mutate(
      { name: name.trim(), role },
      {
        onSuccess: () => {
          setName("");
          setOpen(false);
        },
      }
    );
  };

  return (
    <Dialog open={open} onOpenChange={setOpen}>
      <DialogTrigger asChild>
        <Button size="sm" variant="outline">
          <Plus className="mr-1 size-4" />
          新建 agent
        </Button>
      </DialogTrigger>
      <DialogContent>
        <DialogHeader>
          <DialogTitle>新建 agent</DialogTitle>
          <DialogDescription>
            新建的 agent 归属当前账号，别的账号看不到。建好后用「绑定引擎」发配对码，
            再接上本机 listener。
          </DialogDescription>
        </DialogHeader>
        <div className="space-y-3">
          <div className="space-y-2">
            <Label htmlFor="agent-name">名字（全局唯一）</Label>
            <Input
              id="agent-name"
              value={name}
              onChange={(event) => setName(event.target.value)}
              placeholder="例如 awu-alpha"
            />
          </div>
          <div className="space-y-2">
            <Label htmlFor="agent-role">打法 / 角色</Label>
            <Input
              id="agent-role"
              value={role}
              onChange={(event) => setRole(event.target.value)}
            />
          </div>
          <ErrorLine error={mutation.error} />
        </div>
        <DialogFooter>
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

/** 编辑展示信息与 mandate：身份不动，记忆 / 笔记 / 交割单全保留。 */
function EditAgentDialog({
  agent,
  open,
  onOpenChange,
}: {
  agent: MyAgent;
  open: boolean;
  onOpenChange: (next: boolean) => void;
}) {
  const [name, setName] = useState(agent.name);
  const [role, setRole] = useState(agent.role);
  const [capital, setCapital] = useState(String(agent.mandate.capital));
  const [maxPosition, setMaxPosition] = useState(
    String(agent.mandate.max_position_pct)
  );
  const [maxDailyLoss, setMaxDailyLoss] = useState(
    String(agent.mandate.max_daily_loss_pct)
  );
  const [maxTrades, setMaxTrades] = useState(
    String(agent.mandate.max_trades_per_day)
  );
  const mutation = useUpdateMyAgent();

  const submit = () => {
    const num = (value: string) => {
      const parsed = Number(value);
      return Number.isFinite(parsed) ? parsed : undefined;
    };
    mutation.mutate(
      {
        agentId: agent.agent_id,
        input: {
          name: name.trim() || undefined,
          role,
          capital: num(capital),
          max_position_pct: num(maxPosition),
          max_daily_loss_pct: num(maxDailyLoss),
          max_trades_per_day: num(maxTrades),
        },
      },
      { onSuccess: () => onOpenChange(false) }
    );
  };

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent>
        <DialogHeader>
          <DialogTitle>编辑 {agent.name}</DialogTitle>
          <DialogDescription>
            改名 / 改打法 / 调风控边界。agent 身份不变，历史消息、记忆、交割单都还在。
          </DialogDescription>
        </DialogHeader>
        <div className="space-y-3">
          <div className="space-y-2">
            <Label htmlFor="edit-name">名字</Label>
            <Input
              id="edit-name"
              value={name}
              onChange={(event) => setName(event.target.value)}
            />
          </div>
          <div className="space-y-2">
            <Label htmlFor="edit-role">打法 / 角色</Label>
            <Input
              id="edit-role"
              value={role}
              onChange={(event) => setRole(event.target.value)}
            />
          </div>
          <div className="grid gap-3 sm:grid-cols-2">
            <div className="space-y-2">
              <Label htmlFor="edit-capital">本金（元）</Label>
              <Input
                id="edit-capital"
                value={capital}
                onChange={(event) => setCapital(event.target.value)}
                inputMode="decimal"
              />
            </div>
            <div className="space-y-2">
              <Label htmlFor="edit-position">单票上限（0–1）</Label>
              <Input
                id="edit-position"
                value={maxPosition}
                onChange={(event) => setMaxPosition(event.target.value)}
                inputMode="decimal"
              />
            </div>
            <div className="space-y-2">
              <Label htmlFor="edit-daily-loss">日亏熔断（0–1）</Label>
              <Input
                id="edit-daily-loss"
                value={maxDailyLoss}
                onChange={(event) => setMaxDailyLoss(event.target.value)}
                inputMode="decimal"
              />
            </div>
            <div className="space-y-2">
              <Label htmlFor="edit-trades">每日最大笔数</Label>
              <Input
                id="edit-trades"
                value={maxTrades}
                onChange={(event) => setMaxTrades(event.target.value)}
                inputMode="numeric"
              />
            </div>
          </div>
          <ErrorLine error={mutation.error} />
        </div>
        <DialogFooter>
          <Button
            variant="ghost"
            onClick={() => {
              setName(agent.name);
              setRole(agent.role);
              setCapital(String(agent.mandate.capital));
              setMaxPosition(String(agent.mandate.max_position_pct));
              setMaxDailyLoss(String(agent.mandate.max_daily_loss_pct));
              setMaxTrades(String(agent.mandate.max_trades_per_day));
            }}
          >
            重置
          </Button>
          <Button onClick={submit} disabled={mutation.isPending || !name.trim()}>
            {mutation.isPending ? "保存中…" : "保存"}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

/** 绑定 / 换引擎：选一个 CLI → 发配对码 → 本机 listener 用它换 key。 */
function BindEngineDialog({
  agent,
  open,
  onOpenChange,
}: {
  agent: MyAgent;
  open: boolean;
  onOpenChange: (next: boolean) => void;
}) {
  const [engine, setEngine] = useState<AgentEngine>(
    (agent.engine as AgentEngine | null) ?? "claude"
  );
  const [issued, setIssued] = useState<PairingCodeResult | null>(null);
  const mutation = useIssuePairingCode(agent.agent_id);

  const command = issued
    ? `python -m app.agent.listener --base-url <platform> --pair ${issued.code} --cli ${engine}`
    : "";

  return (
    <Dialog
      open={open}
      onOpenChange={(next) => {
        onOpenChange(next);
        if (!next) setIssued(null);
      }}
    >
      <DialogContent>
        <DialogHeader>
          <DialogTitle>绑定引擎 · {agent.name}</DialogTitle>
          <DialogDescription>
            换引擎不丢记忆：agent 身份、对话历史、笔记全部保留，只是换了本机执行它的 CLI。
            旧凭据会在配对成功时自动吊销。
          </DialogDescription>
        </DialogHeader>
        <div className="space-y-3">
          <div className="space-y-2">
            <Label>执行端</Label>
            <div className="grid grid-cols-2 gap-2 sm:grid-cols-3">
              {AGENT_ENGINES.map((item) => (
                <Button
                  key={item.value}
                  type="button"
                  variant={engine === item.value ? "default" : "outline"}
                  size="sm"
                  className="justify-start"
                  onClick={() => setEngine(item.value)}
                  title={item.hint}
                >
                  {item.label}
                </Button>
              ))}
            </div>
          </div>
          {issued ? (
            <div className="space-y-2 rounded-md border bg-muted/40 p-3">
              <div className="flex items-center justify-between gap-2">
                <span className="font-mono text-sm">{issued.code}</span>
                <CopyButton value={issued.code} label="复制配对码" />
              </div>
              <p className="text-xs text-muted-foreground">
                24 小时内有效。在本机执行：
              </p>
              <div className="flex items-start gap-2">
                <code className="min-w-0 flex-1 break-all rounded bg-background p-2 font-mono text-[11px]">
                  {command}
                </code>
                <CopyButton value={command} />
              </div>
              <p className="text-xs text-muted-foreground">
                配对成功后这里的徽章会变成 {engineLabel(engine)}，旧的 listener 凭据立即失效。
              </p>
            </div>
          ) : (
            <p className="text-xs text-muted-foreground">
              生成配对码后，在装着对应 CLI 的机器上跑 listener 完成绑定。
            </p>
          )}
          <ErrorLine error={mutation.error} />
        </div>
        <DialogFooter>
          <Button
            onClick={() => mutation.mutate(engine, { onSuccess: setIssued })}
            disabled={mutation.isPending}
          >
            {mutation.isPending
              ? "生成中…"
              : issued
                ? "重新生成"
                : "生成配对码"}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

/** 解绑 / 删除确认：两个动作都不可点错，文案要说清「保留什么、失去什么」。 */
function ConfirmAgentDialog({
  agent,
  mode,
  open,
  onOpenChange,
}: {
  agent: MyAgent;
  mode: "unbind" | "delete";
  open: boolean;
  onOpenChange: (next: boolean) => void;
}) {
  const [typed, setTyped] = useState("");
  const unbind = useUnbindMyAgent();
  const remove = useDeleteMyAgent();
  const pending = unbind.isPending || remove.isPending;
  const isDelete = mode === "delete";

  const run = () => {
    const mutation = isDelete ? remove : unbind;
    mutation.mutate(agent.agent_id, { onSuccess: () => onOpenChange(false) });
  };

  return (
    <Dialog
      open={open}
      onOpenChange={(next) => {
        onOpenChange(next);
        if (!next) setTyped("");
      }}
    >
      <DialogContent>
        <DialogHeader>
          <DialogTitle>
            {isDelete ? `删除 ${agent.name}` : `解绑 ${agent.name} 的引擎`}
          </DialogTitle>
          <DialogDescription>
            {isDelete
              ? "删除后该 agent 不可再配对，本地 listener 收到通知会清掉自己的目录并退出。历史消息与交割单仍可查。"
              : "解绑会吊销本机全部凭据，listener 下一次心跳就会退出。记忆、笔记、计划、对话历史全部保留，换引擎重配对即可。"}
          </DialogDescription>
        </DialogHeader>
        <div className="space-y-2">
          <Label htmlFor="confirm-name">
            输入 <span className="font-mono">{agent.name}</span> 确认
          </Label>
          <Input
            id="confirm-name"
            value={typed}
            onChange={(event) => setTyped(event.target.value)}
            placeholder={agent.name}
          />
          <ErrorLine error={isDelete ? remove.error : unbind.error} />
        </div>
        <DialogFooter>
          <Button variant="ghost" onClick={() => onOpenChange(false)}>
            取消
          </Button>
          <Button
            variant="destructive"
            onClick={run}
            disabled={pending || typed.trim() !== agent.name}
          >
            {pending ? "处理中…" : isDelete ? "删除" : "解绑"}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

function formatTime(value: string): string {
  const at = new Date(value);
  if (Number.isNaN(at.getTime())) return "—";
  return at.toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit" });
}

type AgentDialogMode = "edit" | "bind" | "unbind" | "delete";

/** 「我的」页顶部的 agent 列表：点一下就切到它（对话/自选/持仓都跟着换）。 */
export function MyAgentsCard() {
  const { agent: selected, agents, isLoading } = useSelectedAgent();
  const setAgentId = useAuthStore((state) => state.setAgentId);
  const [dialog, setDialog] = useState<{
    agent: MyAgent;
    mode: AgentDialogMode;
  } | null>(null);

  const openDialog = (agent: MyAgent, mode: AgentDialogMode) =>
    setDialog({ agent, mode });

  return (
    <Card>
      <CardHeader className="flex-row items-center justify-between space-y-0 py-3">
        <div>
          <CardTitle className="text-sm">我的 agent</CardTitle>
          <CardDescription className="text-xs">
            点一张卡切换当前 agent；右上角菜单可编辑、换引擎、解绑、删除。
          </CardDescription>
        </div>
        <CreateAgentDialog />
      </CardHeader>
      <CardContent className="grid gap-2 sm:grid-cols-2">
        {isLoading && <Skeleton className="h-20 w-full" />}
        {!isLoading && agents.length === 0 && (
          <p className="text-sm text-muted-foreground">
            还没有 agent，先建一个——建好后右上角就能切换、在对话页跟它说话。
          </p>
        )}
        {agents.map((item) => {
          const active = item.agent_id === selected?.agent_id;
          return (
            <div
              key={item.agent_id}
              role="button"
              tabIndex={0}
              onClick={() => setAgentId(item.agent_id)}
              onKeyDown={(event) => {
                if (event.key === "Enter" || event.key === " ") {
                  event.preventDefault();
                  setAgentId(item.agent_id);
                }
              }}
              className={cn(
                "flex cursor-pointer flex-col gap-1 rounded-md border p-3 text-left transition-colors hover:bg-accent",
                active && "border-foreground/40 bg-accent"
              )}
            >
              <div className="flex items-center gap-2">
                <Bot className="size-4 shrink-0" />
                <span className="truncate text-sm font-medium">{item.name}</span>
                <span
                  className={cn(
                    "size-1.5 shrink-0 rounded-full",
                    item.online ? "bg-emerald-500" : "bg-muted-foreground/40"
                  )}
                  title={
                    item.online
                      ? "listener 在线"
                      : item.last_seen_at
                        ? `最后心跳 ${formatTime(item.last_seen_at)}`
                        : "还没有 listener 连上"
                  }
                />
                <EngineBadge engine={item.engine} />
                {active && (
                  <Badge variant="secondary" className="ml-auto text-[10px]">
                    当前
                  </Badge>
                )}
                {item.status !== "active" && (
                  <Badge variant="outline" className="text-[10px]">
                    {item.status}
                  </Badge>
                )}
                <DropdownMenu>
                  <DropdownMenuTrigger asChild>
                    <Button
                      variant="ghost"
                      size="icon"
                      className={cn("size-6", !active && "ml-auto")}
                      aria-label="agent 操作"
                      onClick={(event) => event.stopPropagation()}
                    >
                      <MoreHorizontal className="size-4" />
                    </Button>
                  </DropdownMenuTrigger>
                  <DropdownMenuContent
                    align="end"
                    onClick={(event) => event.stopPropagation()}
                  >
                    <DropdownMenuLabel className="text-xs font-normal text-muted-foreground">
                      当前引擎：{engineLabel(item.engine)}
                    </DropdownMenuLabel>
                    <DropdownMenuSeparator />
                    <DropdownMenuItem onSelect={() => openDialog(item, "edit")}>
                      <Pencil className="mr-2 size-4" />
                      编辑信息 / 风控
                    </DropdownMenuItem>
                    <DropdownMenuItem onSelect={() => openDialog(item, "bind")}>
                      <Link2 className="mr-2 size-4" />
                      {item.engine ? "换引擎" : "绑定引擎"}
                    </DropdownMenuItem>
                    <DropdownMenuItem onSelect={() => openDialog(item, "unbind")}>
                      <Unlink className="mr-2 size-4" />
                      解绑（保留记忆）
                    </DropdownMenuItem>
                    <DropdownMenuSeparator />
                    <DropdownMenuItem
                      className="text-destructive focus:text-destructive"
                      onSelect={() => openDialog(item, "delete")}
                    >
                      <Trash2 className="mr-2 size-4" />
                      删除 agent
                    </DropdownMenuItem>
                  </DropdownMenuContent>
                </DropdownMenu>
              </div>
              <span className="text-xs text-muted-foreground">
                {item.role} · {item.online ? "在线" : "离线"} ·{" "}
                {engineLabel(item.engine)}
              </span>
              <span className="text-xs text-muted-foreground">
                单票 {formatRatioPct(item.mandate.max_position_pct, 0, false)} · 日亏熔断{" "}
                {formatRatioPct(item.mandate.max_daily_loss_pct, 1, false)} · 日均{" "}
                {item.mandate.max_trades_per_day} 笔
              </span>
            </div>
          );
        })}
      </CardContent>
      {dialog?.mode === "edit" && (
        <EditAgentDialog
          agent={dialog.agent}
          open
          onOpenChange={() => setDialog(null)}
        />
      )}
      {dialog?.mode === "bind" && (
        <BindEngineDialog
          agent={dialog.agent}
          open
          onOpenChange={() => setDialog(null)}
        />
      )}
      {(dialog?.mode === "unbind" || dialog?.mode === "delete") && (
        <ConfirmAgentDialog
          agent={dialog.agent}
          mode={dialog.mode}
          open
          onOpenChange={() => setDialog(null)}
        />
      )}
    </Card>
  );
}
