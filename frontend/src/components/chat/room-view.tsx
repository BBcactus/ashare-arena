import { useEffect, useMemo, useRef, useState } from "react";
import {
  ArrowLeft,
  Loader2,
  MoreHorizontal,
  PencilLine,
  UserMinus,
  UserPlus,
  Users,
  XCircle,
} from "lucide-react";

import { RoomComposer, type ReplyTarget } from "@/components/chat/room-composer";
import { RoomThread } from "@/components/chat/room-thread";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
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
import { ScrollArea } from "@/components/ui/scroll-area";
import {
  useAddRoomMembers,
  useDissolveRoom,
  useMarkRoomRead,
  useRecallRoomMessage,
  useRemoveRoomMember,
  useRenameRoom,
  useRoomDetail,
  useRoomMessages,
  useSendRoomMessage,
} from "@/lib/room-queries";
import type { MyAgent } from "@/lib/user-auth";
import { engineLabel } from "@/lib/user-auth";

export interface RoomViewProps {
  roomId: number;
  userId: number | null;
  agents: MyAgent[];
  onBack?: () => void;
  onDissolved?: () => void;
}

function newClientMessageId(): string {
  return `room-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 8)}`;
}

/** 群聊详情区：群头 + 消息流 + 输入栏（`docs/chat-ui.md` §3.3–3.4）。 */
export function RoomView({ roomId, userId, agents, onBack, onDissolved }: RoomViewProps) {
  const detail = useRoomDetail(roomId);
  const messages = useRoomMessages(roomId);
  const send = useSendRoomMessage(roomId);
  const recall = useRecallRoomMessage(roomId);
  const markRead = useMarkRoomRead();
  const rename = useRenameRoom(roomId);
  const dissolve = useDissolveRoom();
  const addMembers = useAddRoomMembers(roomId);
  const removeMember = useRemoveRoomMember(roomId);

  const [draft, setDraft] = useState("");
  const [replyTo, setReplyTo] = useState<ReplyTarget | null>(null);
  const [woken, setWoken] = useState<number[]>([]);
  const [manageOpen, setManageOpen] = useState(false);
  const [renameValue, setRenameValue] = useState("");
  const draftKey = `chat:draft:room:${roomId}`;
  const readSentFor = useRef<string>("");

  // 草稿按会话隔离：切换会话不丢，发送成功清空
  useEffect(() => {
    try {
      setDraft(window.localStorage.getItem(draftKey) ?? "");
    } catch {
      setDraft("");
    }
    setReplyTo(null);
    setWoken([]);
  }, [draftKey]);

  useEffect(() => {
    try {
      if (draft) window.localStorage.setItem(draftKey, draft);
      else window.localStorage.removeItem(draftKey);
    } catch {
      /* 隐私模式下写入失败不影响使用 */
    }
  }, [draft, draftKey]);

  const members = detail.data?.members ?? [];
  const names = useMemo(
    () => new Map(members.map((m) => [m.agent_id, m.name])),
    [members],
  );
  const ownAgentIds = useMemo(
    () => new Set(agents.map((a) => a.agent_id)),
    [agents],
  );
  const items = messages.data?.items ?? [];
  const lastReadSeq = messages.data?.last_read_seq ?? 0;

  // 进房 / 新消息到达后推进已读游标（每条房间消息只推一次）
  useEffect(() => {
    const latest = items[items.length - 1];
    if (!latest) return;
    const token = `${roomId}:${latest.id}`;
    if (readSentFor.current === token) return;
    if (latest.id <= lastReadSeq) return;
    readSentFor.current = token;
    markRead.mutate({ roomId, lastReadId: latest.id });
  }, [items, lastReadSeq, markRead, roomId]);

  const submit = () => {
    const text = draft.trim();
    if (!text || send.isPending) return;
    send.mutate(
      {
        content: text,
        client_message_id: newClientMessageId(),
        reply_to_id: replyTo?.id ?? null,
      },
      {
        onSuccess: (fact) => {
          setWoken(fact.woken_agents);
          setDraft("");
          setReplyTo(null);
          window.setTimeout(() => setWoken([]), 8000);
        },
      },
    );
  };

  const room = detail.data;
  const memberCount = (room?.agent_ids.length ?? 0) + 1;

  return (
    <div className="flex min-h-0 flex-1 flex-col">
      {/* 群头 */}
      <div className="flex items-center gap-2 border-b px-3 py-2.5">
        {onBack ? (
          <Button
            type="button"
            variant="ghost"
            size="icon"
            className="size-7 md:hidden"
            aria-label="返回会话列表"
            onClick={onBack}
          >
            <ArrowLeft className="size-4" />
          </Button>
        ) : null}
        <span className="flex size-8 items-center justify-center rounded-full bg-primary/10 text-primary">
          <Users className="size-4" />
        </span>
        <div className="min-w-0 leading-tight">
          <div className="flex items-center gap-2">
            <span className="truncate text-sm font-semibold">
              {room?.name ?? "群聊"}
            </span>
            <Badge variant="outline" className="shrink-0 text-[10px]">
              {room ? `${room.agent_ids.length} 个 agent · ${memberCount} 人` : "…"}
            </Badge>
          </div>
          <div className="truncate text-[11px] text-muted-foreground">
            @ 到谁，才唤醒谁；没被 @ 的只看上下文不发言
          </div>
        </div>

        <div className="ml-auto flex items-center gap-1">
          <Button
            type="button"
            variant="ghost"
            size="sm"
            className="h-7 gap-1 text-xs"
            onClick={() => setManageOpen(true)}
          >
            <UserPlus className="size-3.5" />
            成员
          </Button>
          <DropdownMenu>
            <DropdownMenuTrigger asChild>
              <Button
                type="button"
                variant="ghost"
                size="icon"
                className="size-7"
                aria-label="更多"
              >
                <MoreHorizontal className="size-4" />
              </Button>
            </DropdownMenuTrigger>
            <DropdownMenuContent align="end" className="w-40">
              <DropdownMenuLabel className="text-xs">群管理</DropdownMenuLabel>
              <DropdownMenuItem
                className="gap-2 text-xs"
                onSelect={() => {
                  setRenameValue(room?.name ?? "");
                  setManageOpen(true);
                }}
              >
                <PencilLine className="size-3.5" />
                改群名
              </DropdownMenuItem>
              <DropdownMenuItem className="gap-2 text-xs" onSelect={() => setManageOpen(true)}>
                <UserPlus className="size-3.5" />
                添加 / 移除成员
              </DropdownMenuItem>
              <DropdownMenuSeparator />
              <DropdownMenuItem
                className="gap-2 text-xs text-destructive focus:text-destructive"
                onSelect={() => {
                  dissolve.mutate(roomId, { onSuccess: () => onDissolved?.() });
                }}
              >
                <XCircle className="size-3.5" />
                解散群
              </DropdownMenuItem>
            </DropdownMenuContent>
          </DropdownMenu>
        </div>
      </div>

      <RoomThread
        messages={items}
        names={names}
        lastReadSeq={lastReadSeq}
        ownAgentIds={ownAgentIds}
        userId={userId}
        loading={messages.isPending}
        error={messages.isError ? (messages.error as Error).message : null}
        onReply={(message) =>
          setReplyTo({
            id: message.id,
            senderName:
              message.sender === "user"
                ? "我"
                : names.get(message.sender_id) ?? `agent#${message.sender_id}`,
            content: message.content.slice(0, 120),
          })
        }
        onRecall={(message) => recall.mutate(message.id)}
        recallingId={recall.isPending ? (recall.variables ?? null) : null}
        woken={woken}
      />

      <RoomComposer
        value={draft}
        onValueChange={setDraft}
        members={members}
        replyTo={replyTo}
        onCancelReply={() => setReplyTo(null)}
        onSend={submit}
        sending={send.isPending}
        error={send.isError ? (send.error as Error).message : null}
      />

      <Dialog open={manageOpen} onOpenChange={setManageOpen}>
        <DialogContent className="sm:max-w-md">
          <DialogHeader>
            <DialogTitle>群管理</DialogTitle>
            <DialogDescription>
              只能操作自己名下的 agent；移除成员不影响历史消息。
            </DialogDescription>
          </DialogHeader>

          <div className="space-y-3">
            <div className="space-y-1.5">
              <label className="text-xs font-medium text-muted-foreground" htmlFor="rename-room">
                群名
              </label>
              <div className="flex gap-2">
                <Input
                  id="rename-room"
                  value={renameValue}
                  maxLength={64}
                  placeholder={room?.name ?? ""}
                  onChange={(event) => setRenameValue(event.target.value)}
                />
                <Button
                  type="button"
                  variant="secondary"
                  disabled={!renameValue.trim() || rename.isPending}
                  onClick={() =>
                    rename.mutate(renameValue.trim(), {
                      onSuccess: () => setRenameValue(""),
                    })
                  }
                >
                  改名
                </Button>
              </div>
            </div>

            <div className="space-y-1.5">
              <span className="text-xs font-medium text-muted-foreground">成员</span>
              <ScrollArea className="max-h-56">
                <div className="space-y-1 pr-1">
                  {members.map((member) => (
                    <div
                      key={member.agent_id}
                      className="flex items-center gap-2 rounded-md border px-2.5 py-1.5 text-sm"
                    >
                      <span
                        className={`size-1.5 rounded-full ${
                          member.online ? "bg-emerald-500" : "bg-muted-foreground/40"
                        }`}
                      />
                      <span className="min-w-0 flex-1 truncate">{member.name}</span>
                      <Badge variant="outline" className="text-[10px]">
                        {engineLabel(member.engine)}
                      </Badge>
                      <Button
                        type="button"
                        variant="ghost"
                        size="icon"
                        className="size-6 text-muted-foreground"
                        aria-label={`移除 ${member.name}`}
                        disabled={removeMember.isPending}
                        onClick={() => removeMember.mutate(member.agent_id)}
                      >
                        <UserMinus className="size-3.5" />
                      </Button>
                    </div>
                  ))}
                </div>
              </ScrollArea>
            </div>

            <div className="space-y-1.5">
              <span className="text-xs font-medium text-muted-foreground">可添加</span>
              <div className="flex flex-wrap gap-1.5">
                {agents.filter((a) => !(room?.agent_ids ?? []).includes(a.agent_id)).length === 0 ? (
                  <p className="text-xs text-muted-foreground">名下 agent 都已在群里。</p>
                ) : (
                  agents
                    .filter((a) => !(room?.agent_ids ?? []).includes(a.agent_id))
                    .map((agent) => (
                      <Button
                        key={agent.agent_id}
                        type="button"
                        variant="outline"
                        size="sm"
                        className="h-7 gap-1 text-xs"
                        disabled={addMembers.isPending}
                        onClick={() => addMembers.mutate([agent.agent_id])}
                      >
                        <UserPlus className="size-3" />
                        {agent.name}
                      </Button>
                    ))
                )}
              </div>
            </div>
            {addMembers.isError || removeMember.isError ? (
              <p className="text-xs text-destructive">
                {((addMembers.error ?? removeMember.error) as Error).message}
              </p>
            ) : null}
          </div>

          <DialogFooter>
            <Button type="button" variant="ghost" onClick={() => setManageOpen(false)}>
              {addMembers.isPending || removeMember.isPending ? (
                <Loader2 className="size-4 animate-spin" />
              ) : null}
              完成
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  );
}
