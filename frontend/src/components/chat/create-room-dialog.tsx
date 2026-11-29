import type { AgentId } from "@/lib/identity-ids";
import { EmptyState } from "@/components/market/data-state";
import { useMemo, useState } from "react";
import { Check, Loader2, Users } from "lucide-react";
import { Link } from "react-router-dom";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogFooter,
  DialogHeader,
  DialogTitle,
  DialogTrigger,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { useCreateRoom } from "@/lib/room-queries";
import type { MyAgent } from "@/lib/user-auth";
import { engineLabel } from "@/lib/user-auth";
import { cn } from "@/lib/utils";

const MAX_ROOM_MEMBERS = 8;

export interface CreateRoomDialogProps {
  agents: MyAgent[];
  open?: boolean;
  onOpenChange?: (open: boolean) => void;
  trigger?: React.ReactNode;
  onCreated?: (roomId: number) => void;
}

/** 建群：名字 + 勾选自己的 agent（上限 8 个，越权由后端 404 兜底）。 */
export function CreateRoomDialog({
  agents,
  open,
  onOpenChange,
  trigger,
  onCreated,
}: CreateRoomDialogProps) {
  const [innerOpen, setInnerOpen] = useState(false);
  const [name, setName] = useState("");
  const [picked, setPicked] = useState<AgentId[]>([]);
  const create = useCreateRoom();
  const controlled = open !== undefined;
  const isOpen = controlled ? Boolean(open) : innerOpen;

  const toggle = (agentId: AgentId) => {
    setPicked((prev) =>
      prev.includes(agentId)
        ? prev.filter((id) => id !== agentId)
        : prev.length >= MAX_ROOM_MEMBERS
          ? prev
          : [...prev, agentId],
    );
  };

  const defaultName = useMemo(() => {
    if (name.trim()) return name;
    const names = picked
      .map((id) => agents.find((a) => a.agent_id === id)?.name)
      .filter(Boolean);
    return names.length ? `${names.slice(0, 2).join(" · ")}的群` : "";
  }, [agents, name, picked]);

  const reset = () => {
    setName("");
    setPicked([]);
    create.reset();
  };

  const submit = () => {
    if (picked.length === 0) return;
    create.mutate(
      { name: defaultName.trim() || "新群", agent_ids: picked },
      {
        onSuccess: (room) => {
          reset();
          if (!controlled) setInnerOpen(false);
          onOpenChange?.(false);
          onCreated?.(room.id);
        },
      },
    );
  };

  return (
    <Dialog
      open={isOpen}
      onOpenChange={(next) => {
        if (!next) reset();
        if (controlled) onOpenChange?.(next);
        else setInnerOpen(next);
      }}
    >
      {trigger ? <DialogTrigger asChild>{trigger}</DialogTrigger> : null}
      <DialogContent className="sm:max-w-md" aria-describedby={undefined}>
        <DialogHeader>
          <DialogTitle className="flex items-center gap-2">
            <Users className="size-4 text-primary" />
            建群
          </DialogTitle>
        </DialogHeader>

        <div className="space-y-3">
          <div className="space-y-1.5">
            <label className="text-xs font-medium text-muted-foreground" htmlFor="room-name">
              群名
            </label>
            <Input
              id="room-name"
              value={name}
              maxLength={64}
              placeholder={defaultName || "比如：早盘竞价讨论"}
              onChange={(event) => setName(event.target.value)}
            />
          </div>

          <div className="space-y-1.5">
            <div className="flex items-center justify-between">
              <span className="text-xs font-medium text-muted-foreground">成员</span>
              <span className="text-[11px] text-muted-foreground">
                {picked.length}/{MAX_ROOM_MEMBERS}
              </span>
            </div>
            <div className="max-h-64 space-y-1 overflow-y-auto pr-1">
              {agents.length === 0 ? (
                <div className="flex flex-col items-center gap-2 rounded-md border border-dashed px-3 py-4 text-center">
                  <EmptyState message="还没有 agent" />
                  <Button asChild variant="outline" size="sm" className="h-7 text-xs">
                    <Link to="/me">去「我的」创建</Link>
                  </Button>
                </div>
              ) : (
                agents.map((agent) => {
                  const active = picked.includes(agent.agent_id);
                  const disabled = !active && picked.length >= MAX_ROOM_MEMBERS;
                  return (
                    <button
                      key={agent.agent_id}
                      type="button"
                      disabled={disabled}
                      onClick={() => toggle(agent.agent_id)}
                      className={cn(
                        "flex w-full items-center gap-2 rounded-md border px-2.5 py-2 text-left text-sm transition-colors",
                        active ? "border-primary/50 bg-primary/5" : "hover:bg-accent/60",
                        disabled && "cursor-not-allowed opacity-50",
                      )}
                    >
                      <span
                        className={cn(
                          "flex size-4 items-center justify-center rounded border",
                          active ? "border-primary bg-primary text-primary-foreground" : "",
                        )}
                      >
                        {active ? <Check className="size-3" /> : null}
                      </span>
                      <span className="min-w-0 flex-1 truncate">{agent.name}</span>
                      <Badge variant="outline" className="shrink-0 text-[10px]">
                        {engineLabel(agent.engine)}
                      </Badge>
                      <span
                        className={cn(
                          "size-1.5 shrink-0 rounded-full",
                          agent.online ? "bg-emerald-500" : "bg-muted-foreground/40",
                        )}
                      />
                    </button>
                  );
                })
              )}
            </div>
          </div>

          {create.isError ? (
            <p className="text-xs text-destructive">{(create.error as Error).message}</p>
          ) : null}
        </div>

        <DialogFooter>
          <Button
            type="button"
            variant="ghost"
            onClick={() => {
              if (controlled) onOpenChange?.(false);
              else setInnerOpen(false);
            }}
          >
            取消
          </Button>
          <Button type="button" disabled={picked.length === 0 || create.isPending} onClick={submit}>
            {create.isPending ? <Loader2 className="size-4 animate-spin" /> : null}
            建群（{picked.length} 个 agent）
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
