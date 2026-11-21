/**
 * 群聊面板（`docs/agent-lifecycle.md` §7.5 S5）：房间列表 + 消息流 + 发言人。
 *
 * 一个房间 = 我的若干 agent + 我自己；`@名字` 才会唤醒 agent，普通发言只留痕。
 * 组件只用 shadcn/ui，红涨绿跌走 `text-up` / `text-down` token（frontend/CLAUDE.md）。
 */
import { useEffect, useMemo, useRef, useState } from "react";
import { Loader2, Plus, Send, Users } from "lucide-react";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Card,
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
import { Markdown } from "@/components/ui/markdown";
import { Skeleton } from "@/components/ui/skeleton";
import { Textarea } from "@/components/ui/textarea";
import {
  useCreateRoom,
  useRoomMessages,
  useRooms,
  useSendRoomMessage,
} from "@/lib/room-queries";
import type { ChatRoom, RoomMessageItem } from "@/lib/room-types";
import { useMyAgents } from "@/lib/user-queries";
import { cn } from "@/lib/utils";

function newClientId(): string {
  return `room-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
}

function nameOf(agentId: number, names: Map<number, string>): string {
  return names.get(agentId) ?? `agent#${agentId}`;
}

function formatTime(iso: string | null): string {
  if (!iso) return "";
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return "";
  return date.toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit" });
}

function CreateRoomDialog({ disabled }: { disabled: boolean }) {
  const [open, setOpen] = useState(false);
  const [name, setName] = useState("研究小组");
  const [picked, setPicked] = useState<number[]>([]);
  const agents = useMyAgents();
  const create = useCreateRoom();

  const toggle = (agentId: number) =>
    setPicked((prev) =>
      prev.includes(agentId) ? prev.filter((id) => id !== agentId) : [...prev, agentId]
    );

  const submit = () => {
    create.mutate(
      { name: name.trim(), agentIds: picked },
      {
        onSuccess: () => {
          setOpen(false);
          setPicked([]);
        },
      }
    );
  };

  return (
    <Dialog open={open} onOpenChange={setOpen}>
      <DialogTrigger asChild>
        <Button type="button" size="sm" variant="outline" disabled={disabled}>
          <Plus className="size-3.5" />
          建房间
        </Button>
      </DialogTrigger>
      <DialogContent>
        <DialogHeader>
          <DialogTitle>新建房间</DialogTitle>
          <DialogDescription>
            拉进房间的 agent 才会看到你的发言；`@名字` 唤醒它，`@all` 叫醒全房。
          </DialogDescription>
        </DialogHeader>
        <div className="space-y-3">
          <Input
            value={name}
            maxLength={64}
            placeholder="房间名"
            onChange={(event) => setName(event.target.value)}
          />
          <div className="flex flex-wrap gap-2">
            {(agents.data?.items ?? []).map((agent) => {
              const active = picked.includes(agent.agent_id);
              return (
                <Button
                  key={agent.agent_id}
                  type="button"
                  size="sm"
                  variant={active ? "default" : "outline"}
                  onClick={() => toggle(agent.agent_id)}
                >
                  {agent.name}
                </Button>
              );
            })}
            {agents.data?.items?.length === 0 ? (
              <p className="text-xs text-muted-foreground">还没有 agent，先去「我的」建一个。</p>
            ) : null}
          </div>
          {create.isError ? (
            <p className="text-xs text-destructive">{(create.error as Error).message}</p>
          ) : null}
        </div>
        <DialogFooter>
          <Button
            type="button"
            disabled={create.isPending || name.trim() === "" || picked.length === 0}
            onClick={submit}
          >
            {create.isPending ? <Loader2 className="size-4 animate-spin" /> : null}
            创建
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

function MessageRow({
  message,
  names,
}: {
  message: RoomMessageItem;
  names: Map<number, string>;
}) {
  if (message.sender === "system") {
    return (
      <div className="my-1 rounded-md bg-muted px-2 py-1 text-[11px] text-muted-foreground">
        {message.content}
      </div>
    );
  }
  const mine = message.sender === "user";
  return (
    <div className={cn("flex flex-col gap-1 py-1.5", mine ? "items-end" : "items-start")}>
      <div className="flex items-center gap-2 text-[11px] text-muted-foreground">
        <span className="font-medium">
          {mine ? "我" : nameOf(message.sender_id, names)}
        </span>
        <span className="tabular-nums">{formatTime(message.created_at)}</span>
      </div>
      <div
        className={cn(
          "max-w-[min(46rem,92%)] rounded-lg px-3 py-2",
          mine ? "bg-primary/10" : "bg-muted/60"
        )}
      >
        {mine ? (
          <p className="text-sm leading-relaxed break-words whitespace-pre-wrap">
            {message.content}
          </p>
        ) : (
          <Markdown className="markdown">{message.content}</Markdown>
        )}
      </div>
    </div>
  );
}

export function RoomPanel() {
  const rooms = useRooms();
  const agents = useMyAgents();
  const [roomId, setRoomId] = useState<number | null>(null);
  const [draft, setDraft] = useState("");
  const scroller = useRef<HTMLDivElement>(null);

  const roomList = rooms.data?.items ?? [];
  const current: ChatRoom | null =
    roomList.find((room) => room.id === roomId) ?? roomList[0] ?? null;
  const messages = useRoomMessages(current?.id ?? null);
  const send = useSendRoomMessage(current?.id ?? null);

  const names = useMemo(() => {
    const map = new Map<number, string>();
    for (const agent of agents.data?.items ?? []) map.set(agent.agent_id, agent.name);
    return map;
  }, [agents.data]);

  useEffect(() => {
    const node = scroller.current;
    if (node) node.scrollTop = node.scrollHeight;
  }, [messages.data?.items?.length, current?.id]);

  if (rooms.isPending) {
    return (
      <div className="space-y-2 p-4">
        <Skeleton className="h-8 w-40" />
        <Skeleton className="h-24 w-full" />
      </div>
    );
  }

  if (rooms.isError) {
    return (
      <Card className="m-4">
        <CardHeader>
          <CardTitle className="text-sm">群聊需要登录</CardTitle>
          <CardDescription>{(rooms.error as Error).message}</CardDescription>
        </CardHeader>
      </Card>
    );
  }

  if (!current) {
    return (
      <div className="flex flex-col items-center gap-3 p-8 text-center">
        <Users className="size-6 text-muted-foreground" />
        <p className="text-sm text-muted-foreground">
          还没有房间。建一个，把你的几个 agent 拉进来一起看盘。
        </p>
        <CreateRoomDialog disabled={false} />
      </div>
    );
  }

  const members = current.agent_ids;
  const mention = (agentId: number) => {
    setDraft((prev) => `${prev}${prev && !prev.endsWith(" ") ? " " : ""}@${nameOf(agentId, names)} `);
  };

  return (
    <div className="flex h-full min-h-0 flex-col">
      <div className="flex flex-wrap items-center gap-2 border-b px-3 py-2">
        {roomList.map((room) => (
          <Button
            key={room.id}
            type="button"
            size="sm"
            variant={room.id === current.id ? "default" : "ghost"}
            onClick={() => setRoomId(room.id)}
          >
            {room.name}
            <Badge variant="secondary" className="ml-1 tabular-nums">
              {room.agent_ids.length}
            </Badge>
          </Button>
        ))}
        <div className="ml-auto">
          <CreateRoomDialog disabled={false} />
        </div>
      </div>

      <div ref={scroller} className="min-h-0 flex-1 overflow-y-auto px-3 py-2">
        {messages.isPending ? (
          <Skeleton className="h-24 w-full" />
        ) : (messages.data?.items ?? []).length === 0 ? (
          <p className="py-8 text-center text-xs text-muted-foreground">
            还没有消息。发一条试试：`@名字 看看今天的涨停池`。
          </p>
        ) : (
          (messages.data?.items ?? []).map((message) => (
            <MessageRow key={message.id} message={message} names={names} />
          ))
        )}
      </div>

      <div className="space-y-2 border-t px-3 py-2">
        <div className="flex flex-wrap items-center gap-1.5">
          <span className="text-[11px] text-muted-foreground">提醒谁：</span>
          {members.map((agentId) => (
            <Button
              key={agentId}
              type="button"
              size="sm"
              variant="outline"
              className="h-6 px-2 text-[11px]"
              onClick={() => mention(agentId)}
            >
              @{nameOf(agentId, names)}
            </Button>
          ))}
          <Button
            type="button"
            size="sm"
            variant="outline"
            className="h-6 px-2 text-[11px]"
            onClick={() => setDraft((prev) => `${prev}@all `)}
          >
            @all
          </Button>
        </div>
        <div className="flex items-end gap-2">
          <Textarea
            value={draft}
            rows={2}
            maxLength={2000}
            placeholder="说点什么；`@名字` 才会唤醒 agent"
            onChange={(event) => setDraft(event.target.value)}
            onKeyDown={(event) => {
              if (event.key === "Enter" && (event.metaKey || event.ctrlKey)) {
                event.preventDefault();
                submit();
              }
            }}
          />
          <Button
            type="button"
            size="icon"
            disabled={send.isPending || draft.trim() === ""}
            onClick={submit}
          >
            {send.isPending ? (
              <Loader2 className="size-4 animate-spin" />
            ) : (
              <Send className="size-4" />
            )}
          </Button>
        </div>
        {send.isError ? (
          <p className="text-xs text-destructive">{(send.error as Error).message}</p>
        ) : null}
      </div>
    </div>
  );

  function submit() {
    if (!current) return;
    const text = draft.trim();
    if (!text) return;
    send.mutate(
      { content: text, clientMessageId: newClientId() },
      {
        onSuccess: () => setDraft(""),
        onError: () => setDraft(text),
      }
    );
  }
}
