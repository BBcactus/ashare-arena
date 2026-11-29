import type { AgentId } from "@/lib/identity-ids";
/**
 * 「给 agent 留一件事」（item 127）：标题 + 正文 + 时间 + 是否到点叫醒。
 *
 * 留完这条会走后端既有的议程派发：`wake=true` 时到点投 `agent.agenda_due`，
 * agent 被真实唤醒；`wake=false` 只占日历，到点静默收掉。
 *
 * 时间用 `<input type="datetime-local">`（北京墙上时间），提交前补 `+08:00`
 * ——换算交给 `calendar-owner-entry.ts`，不用浏览器时区。
 */
import { useState } from "react";
import { Plus } from "lucide-react";

import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Switch } from "@/components/ui/switch";
import { Textarea } from "@/components/ui/textarea";
import {
  OWNER_BODY_MAX,
  OWNER_TITLE_MAX,
  beijingIsoFromLocal,
  defaultOwnerLocal,
  localDay,
  validateOwnerEntry,
} from "@/lib/calendar-owner-entry";
import { useCreateOwnerEntry } from "@/lib/calendar-queries";
import { cn } from "@/lib/utils";

interface OwnerEntryDialogProps {
  /** 我的 agent 列表；固定 agent 的页面只传那一个（不显示选择器） */
  agents: { agent_id: AgentId; name: string }[];
  /** 当前视图选中的 agent（「全部」时为 null）；用作默认值 */
  defaultAgentId: AgentId | null;
  /** 日历上选中的那天 `YYYY-MM-DD`；用作默认日期 */
  day: string | null;
  today: string;
  /** 留完把日历跳到这一天，立刻看得见 */
  onCreated: (day: string) => void;
}

export function OwnerEntryDialog({
  agents,
  defaultAgentId,
  day,
  today,
  onCreated,
}: OwnerEntryDialogProps) {
  const [open, setOpen] = useState(false);

  return (
    <>
      <Button
        type="button"
        size="sm"
        variant="outline"
        onClick={() => setOpen(true)}
        disabled={agents.length === 0}
      >
        <Plus />
        留一件事
      </Button>
      <Dialog open={open} onOpenChange={setOpen}>
        <DialogContent className="max-w-lg">
          {/* 表单在 DialogContent 内：Radix 关闭时卸载，重开自动回到默认值 */}
          <OwnerEntryForm
            agents={agents}
            defaultAgentId={defaultAgentId}
            day={day}
            today={today}
            onCancel={() => setOpen(false)}
            onCreated={(createdDay) => {
              setOpen(false);
              onCreated(createdDay);
            }}
          />
        </DialogContent>
      </Dialog>
    </>
  );
}

function OwnerEntryForm({
  agents,
  defaultAgentId,
  day,
  today,
  onCancel,
  onCreated,
}: OwnerEntryDialogProps & {
  onCancel: () => void;
  onCreated: (day: string) => void;
}) {
  const initialAgent = defaultAgentId ?? agents[0]?.agent_id ?? null;
  const [agentId, setAgentId] = useState<AgentId | null>(initialAgent);
  const [title, setTitle] = useState("");
  const [body, setBody] = useState("");
  const [local, setLocal] = useState(() => defaultOwnerLocal(day, today));
  const [wake, setWake] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const create = useCreateOwnerEntry();

  const submit = () => {
    if (agentId === null) {
      setError("先选一个 agent");
      return;
    }
    const invalid = validateOwnerEntry({ title, body, local });
    if (invalid) {
      setError(invalid);
      return;
    }
    let dueAt: string;
    try {
      dueAt = beijingIsoFromLocal(local);
    } catch (err) {
      setError((err as Error).message);
      return;
    }
    setError(null);
    create.mutate(
      {
        agentId,
        input: {
          title: title.trim(),
          body: body.trim() ? body.trim() : null,
          due_at: dueAt,
          wake,
        },
      },
      {
        onSuccess: () => onCreated(localDay(local)),
        onError: (err) => setError((err as Error).message),
      },
    );
  };

  const singleAgent = agents.length === 1;

  return (
    <>
      <DialogHeader>
        <DialogTitle className="pr-6 text-base">
          {singleAgent ? `留给 ${agents[0]?.name ?? ""}` : "留一件事"}
        </DialogTitle>
      </DialogHeader>

      <div className="space-y-3">
        {singleAgent ? null : (
          <div className="flex flex-wrap gap-1">
            {agents.map((agent) => (
              <Button
                key={agent.agent_id}
                type="button"
                size="sm"
                variant={agentId === agent.agent_id ? "secondary" : "ghost"}
                className="max-w-40 truncate"
                onClick={() => setAgentId(agent.agent_id)}
              >
                {agent.name}
              </Button>
            ))}
          </div>
        )}

        <div className="space-y-1.5">
          <Label htmlFor="owner-entry-title">要它做什么</Label>
          <Input
            id="owner-entry-title"
            value={title}
            maxLength={OWNER_TITLE_MAX}
            placeholder="比如：开盘前看一眼 600000 的竞价"
            onChange={(e) => setTitle(e.target.value)}
          />
        </div>

        <div className="space-y-1.5">
          <Label htmlFor="owner-entry-body">细节</Label>
          <Textarea
            id="owner-entry-body"
            value={body}
            maxLength={OWNER_BODY_MAX}
            rows={4}
            placeholder="留空也行"
            onChange={(e) => setBody(e.target.value)}
          />
        </div>

        <div className="grid grid-cols-[minmax(0,1fr)_auto] items-end gap-3">
          <div className="space-y-1.5">
            <Label htmlFor="owner-entry-due">什么时候</Label>
            <Input
              id="owner-entry-due"
              type="datetime-local"
              value={local}
              onChange={(e) => setLocal(e.target.value)}
            />
          </div>
          <div className="flex h-9 items-center gap-2">
            <Switch
              id="owner-entry-wake"
              checked={wake}
              onCheckedChange={setWake}
              aria-label="到点叫醒它"
            />
            <Label
              htmlFor="owner-entry-wake"
              className={cn("cursor-pointer font-normal", !wake && "text-muted-foreground")}
            >
              到点叫醒它
            </Label>
          </div>
        </div>

        {error ? <p className="text-xs text-destructive">{error}</p> : null}
      </div>

      <DialogFooter>
        <Button type="button" variant="outline" onClick={onCancel}>
          算了
        </Button>
        <Button
          type="button"
          onClick={submit}
          disabled={create.isPending || !title.trim() || agentId === null}
        >
          {create.isPending ? "留着…" : "留"}
        </Button>
      </DialogFooter>
    </>
  );
}
