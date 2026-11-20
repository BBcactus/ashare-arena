import { useState } from "react";
import { Bot, Plus, ShieldAlert } from "lucide-react";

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
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
  DialogTrigger,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Skeleton } from "@/components/ui/skeleton";
import { useAuthStore } from "@/lib/auth-storage";
import { formatRatioPct } from "@/lib/format";
import { cn } from "@/lib/utils";
import { useCreateMyAgent, useSelectedAgent } from "@/lib/user-queries";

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
            新建的 agent 归属当前账号，别的账号看不到。接入 MCP 时用它的 apikey。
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
          {mutation.error && (
            <Alert variant="destructive">
              <ShieldAlert className="size-4" />
              <AlertDescription>
                {(mutation.error as Error).message}
              </AlertDescription>
            </Alert>
          )}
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

function formatTime(value: string): string {
  const at = new Date(value);
  if (Number.isNaN(at.getTime())) return "—";
  return at.toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit" });
}

/** 「我的」页顶部的 agent 列表：点一下就切到它（对话/自选/持仓都跟着换）。 */
export function MyAgentsCard() {
  const { agent: selected, agents, isLoading } = useSelectedAgent();
  const setAgentId = useAuthStore((state) => state.setAgentId);

  return (
    <Card>
      <CardHeader className="flex-row items-center justify-between space-y-0 py-3">
        <div>
          <CardTitle className="text-sm">我的 agent</CardTitle>
          <CardDescription className="text-xs">
            点一张卡切换当前 agent；对话、自选、持仓、风控都按它隔离。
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
            <button
              key={item.agent_id}
              type="button"
              onClick={() => setAgentId(item.agent_id)}
              className={cn(
                "flex flex-col gap-1 rounded-md border p-3 text-left transition-colors hover:bg-accent",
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
              </div>
              <span className="text-xs text-muted-foreground">
                {item.role} · {item.online ? "在线" : "离线"}
              </span>
              <span className="text-xs text-muted-foreground">
                单票 {formatRatioPct(item.mandate.max_position_pct, 0, false)} · 日亏熔断{" "}
                {formatRatioPct(item.mandate.max_daily_loss_pct, 1, false)} · 日均{" "}
                {item.mandate.max_trades_per_day} 笔
              </span>
            </button>
          );
        })}
      </CardContent>
    </Card>
  );
}
