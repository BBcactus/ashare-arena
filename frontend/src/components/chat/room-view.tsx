import type { AgentId, UserId } from "@/lib/identity-ids";
import { useEffect, useMemo, useRef, useState } from "react";
import {
  AtSign,
  Loader2,
  MoreHorizontal,
  PencilLine,
  UserMinus,
  UserPlus,
  Users,
  XCircle,
} from "lucide-react";

import { RoomComposer, type ReplyTarget } from "@/components/chat/room-composer";
import { formatBytes } from "@/components/chat/attachments";
import { ChatDisplayToggle } from "@/components/chat/chat-display";
import { ChatQueuePanel } from "@/components/chat/chat-queue-panel";
import { ReplyRuleBadge } from "@/components/chat/reply-rule-badge";
import { ChatRecallSheet } from "@/components/chat/chat-recall-sheet";
import { RoomThread } from "@/components/chat/room-thread";
import { AgentConnectDialog } from "@/components/agents/agent-connect-dialog";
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
import { Switch } from "@/components/ui/switch";
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip";
import { toast } from "sonner";

import { useClearAgentModelSelection } from "@/lib/agent-queries";
import {
  useAddRoomMembers,
  useCancelRoomQueueItem,
  useCancelRoomTurn,
  useDissolveRoom,
  useEditRoomQueueItem,
  useMarkRoomRead,
  usePromoteRoomQueueItem,
  useRecallRoomMessage,
  useRemoveRoomMember,
  useRenameRoom,
  useRetryRoomQueueItem,
  useRoomDetail,
  useRoomMessages,
  useRoomQueue,
  useSendRoomMessage,
  useSetRoomReplyMode,
  useUploadRoomAttachment,
} from "@/lib/room-queries";
import type { UploadedAttachment } from "@/lib/room-types";
import {
  historyRoomTurnTargets,
  liveRoomTurnTargets,
  mergeRoomTurnTargets,
} from "@/lib/room-turn-targets";
import type { RoomTurnTarget } from "@/lib/room-turn-targets";
import { useRoomTurnStreams } from "@/lib/room-turn-stream";
import { failureRecoveryNotice, type MessageFailure } from "@/lib/chat-failure";
import {
  mergeServerQueueDisplay,
  type QueueDisplayItem,
} from "@/lib/chat-outbox";
import { useChatOutbox } from "@/hooks/use-chat-outbox";
import type { MyAgent } from "@/lib/user-auth";
import { engineLabel, searchRoomMessages } from "@/lib/user-auth";

export interface RoomViewProps {
  roomId: number;
  userId: UserId | null;
  agents: MyAgent[];
  listToggle: React.ReactNode;
  onDissolved?: () => void;
}

/** 前端预检：与后端 `ATTACHMENT_MIME_ALLOWLIST` / 大小上限保持一致，省一次往返。 */
const ATTACHMENT_MIME_ALLOWLIST = new Set([
  "image/png",
  "image/jpeg",
  "image/gif",
  "image/webp",
  "application/pdf",
  "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
  "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
  "text/csv",
  "text/plain",
  "text/markdown",
  "application/json",
]);
const MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024;
const MAX_ATTACHMENTS_PER_MESSAGE = 8;

/** 摘要档位：与后端 DIGEST_WINDOW_CHOICES 逐字对齐；档位是房间级配置。 */
const DIGEST_TIERS = [
  { seconds: 600, label: "10 分钟" },
  { seconds: 3600, label: "1 小时" },
] as const;

function newClientMessageId(): string {
  return `room-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 8)}`;
}

/** 群聊详情区：群头 + 消息流 + 输入栏（`docs/chat-ui.md` §3.3–3.4）。 */
export function RoomView({ roomId, userId, agents, listToggle, onDissolved }: RoomViewProps) {
  const detail = useRoomDetail(roomId);
  const messages = useRoomMessages(roomId);
  const send = useSendRoomMessage(roomId);
  const recall = useRecallRoomMessage(roomId);
  const markRead = useMarkRoomRead();
  const rename = useRenameRoom(roomId);
  const setReplyMode = useSetRoomReplyMode(roomId);
  const dissolve = useDissolveRoom();
  const addMembers = useAddRoomMembers(roomId);
  const removeMember = useRemoveRoomMember(roomId);
  const upload = useUploadRoomAttachment(roomId);
  const cancelTurn = useCancelRoomTurn(roomId);
  const serverQueue = useRoomQueue(roomId);
  const retryQueueItem = useRetryRoomQueueItem(roomId);
  const cancelQueueItem = useCancelRoomQueueItem(roomId);
  const editQueueItem = useEditRoomQueueItem(roomId);
  const promoteQueueItem = usePromoteRoomQueueItem(roomId);
  // 群聊模型覆盖是 agent 级：失败行按目标 agent 清除覆盖（恢复跟随本地默认）
  const clearRoomModelOverride = useClearAgentModelSelection();

  const [draft, setDraft] = useState("");
  const [pendingFiles, setPendingFiles] = useState<UploadedAttachment[]>([]);
  const [uploading, setUploading] = useState(0);
  const [uploadError, setUploadError] = useState<string | null>(null);
  const [replyTo, setReplyTo] = useState<ReplyTarget | null>(null);
  const [woken, setWoken] = useState<string[]>([]);
  // 本次会话里「刚 @ 出去、还在跑」的轮次（点对点拼 batch_id，见 lib/room-turn-targets.ts）
  const [liveTurns, setLiveTurns] = useState<RoomTurnTarget[]>([]);
  const [manageOpen, setManageOpen] = useState(false);
  const [addMemberOpen, setAddMemberOpen] = useState(false);
  const [dissolveOpen, setDissolveOpen] = useState(false);
  // 失败轮的显式恢复：用户确认「结果不确定、可能重复执行」后才重新发送原输入
  const [recoverFailure, setRecoverFailure] = useState<{
    content: string;
    batchId: string | null;
    failure: MessageFailure;
  } | null>(null);
  const [recoveringFailure, setRecoveringFailure] = useState(false);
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
    setLiveTurns([]);
    setPendingFiles([]);
    setUploadError(null);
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

  // 群聊里的思考/工具流：历史回复按消息自带的 batch_id 回放，刚发出的一轮按
  // `room{room_id}-{client_message_id}-{agent_id}` 拼（与后端 room_batch_id 同口径）。
  const historyTurns = useMemo(() => historyRoomTurnTargets(items), [items]);
  const turnTargets = useMemo(
    () => mergeRoomTurnTargets(liveTurns, historyTurns),
    [liveTurns, historyTurns],
  );
  const turnStates = useRoomTurnStreams(roomId, turnTargets);
  const turnAgents = useMemo(
    () => new Map(turnTargets.map((target) => [target.batchId, target.agentId])),
    [turnTargets],
  );

  const serverClientMessageIds = useMemo(() => {
    const ids = new Set<string>();
    for (const message of items) {
      const cmid = message.meta?.client_message_id;
      if (typeof cmid === "string" && cmid) ids.add(cmid);
    }
    return ids;
  }, [items]);
  const activeBatchIds = useMemo(() => {
    const ids: string[] = [];
    turnStates.forEach((state, batchId) => {
      if (state.status === "streaming" || state.status === "cancelling") {
        ids.push(batchId);
      }
    });
    return ids;
  }, [turnStates]);
  const turnRunning = activeBatchIds.length > 0;
  // 群聊也走服务端持久队列：每个 @ 到的 agent 一条队列项（逐条，不合并批次）。
  const outbox = useChatOutbox({
    scope: "room",
    conversationId: roomId,
    mode: "one-by-one",
    ready: messages.data !== undefined && !messages.isPending,
    activeTurn: turnRunning,
    serverClientMessageIds,
    serverQueued: true,
    send: async ({ content, clientMessageId, attachments, replyToId }) => {
      const fact = await send.mutateAsync({
        content,
        client_message_id: clientMessageId,
        reply_to_id: replyToId ?? null,
        attachments,
      });
      return { deduped: fact.deduped, fact };
    },
    onSent: (item, result) => {
      const fact = (
        result as
          | {
              fact?: {
                woken_agents?: string[];
                targets?: string[];
                deduped?: boolean;
                dispatched?: boolean;
              };
            }
          | undefined
      )?.fact;
      if (!fact) return;
      setWoken(fact.woken_agents ?? []);
      // 仍在服务端队列等当前轮的消息还没有真正发出，不能先造一个假的流式轮次
      if (!fact.deduped && fact.targets && fact.dispatched !== false) {
        setLiveTurns((prev) =>
          mergeRoomTurnTargets(
            prev,
            liveRoomTurnTargets(roomId, item.id, fact.targets ?? []),
          ),
        );
      }
      window.setTimeout(() => setWoken([]), 8000);
    },
  });
  const queueRows = useMemo(
    () => mergeServerQueueDisplay(outbox.queue, serverQueue.data?.items ?? []),
    [outbox.queue, serverQueue.data?.items]
  );
  const retryQueuedItem = (clientMessageId: string) => {
    const serverItem = (serverQueue.data?.items ?? []).find(
      (item) =>
        (item.client_message_id ?? `queue-item-${item.id}`) === clientMessageId &&
        item.can_retry
    );
    if (serverItem) {
      retryQueueItem.mutate(serverItem.id, {
        onError: (error) => toast.error((error as Error).message),
      });
      return;
    }
    outbox.retry(clientMessageId);
  };
  const removeQueuedItem = async (id: string) => {
    const match = /^server:queue:(\d+)$/.exec(id);
    if (match) {
      const res = (await cancelQueueItem.mutateAsync(Number(match[1]))) as {
        fact?: { cancelled?: boolean; reason?: string };
      };
      if (res.fact?.cancelled) toast.success("已从队列移除");
      else if (res.fact?.reason === "already_cancelled")
        toast.info("这条消息已从队列移除");
      return;
    }
    outbox.remove(id);
    toast.success("已从队列移除");
  };
  const editQueuedItem = async (item: QueueDisplayItem, content: string) => {
    const match = /^server:queue:(\d+)$/.exec(item.id);
    if (!match) throw new Error("这条消息尚未进入服务端队列，无法编辑");
    const res = await editQueueItem.mutateAsync({
      itemId: Number(match[1]),
      content,
      expectedVersion: item.version ?? 0,
    });
    const fact = (res as { fact?: { edited?: boolean } }).fact;
    if (fact?.edited) toast.success("已更新排队消息，原附件与队列位置保持不变");
  };
  const promoteQueuedItem = async (item: QueueDisplayItem) => {
    const match = /^server:queue:(\d+)$/.exec(item.id);
    if (!match) throw new Error("这条消息尚未进入服务端队列，无法立即发送");
    const res = await promoteQueueItem.mutateAsync({
      itemId: Number(match[1]),
      expectedVersion: item.version,
    });
    const fact = (
      res as {
        fact?: { promoted?: boolean; dispatched?: boolean; reason?: string };
      }
    ).fact;
    if (fact?.promoted) {
      toast.success(
        fact.dispatched
          ? "当前无进行中轮次，已立即发送"
          : "已设为当前轮结束后的优先下一项"
      );
    } else if (fact?.reason === "already_priority") {
      toast.info("这条消息已经是优先项");
    }
  };
  const cancelActiveTurn = () => {
    // 中断只发当前轮的 cancel 事件；排队消息留在服务端队列，不丢也不声称 pause/恢复
    if (activeBatchIds.length === 0 || cancelTurn.isPending) return;
    for (const batchId of activeBatchIds) {
      const agentId = turnAgents.get(batchId);
      if (agentId) {
        cancelTurn.mutate({ batchId, agentId });
        break;
      }
    }
  };

  // 回复落库后就不再需要占位气泡（流状态留着给消息行按同一可见性规则渲染过程（失败/空答显示，成功完成按偏好隐藏））
  useEffect(() => {
    const done = new Set(
      items
        .filter((message) => message.sender === "agent" && message.batch_id)
        .map((message) => message.batch_id as string),
    );
    if (done.size === 0) return;
    setLiveTurns((prev) =>
      prev.some((target) => done.has(target.batchId))
        ? prev.filter((target) => !done.has(target.batchId))
        : prev,
    );
  }, [items]);

  // 附件两步式第一步：逐个上传拿 storage_key（串行避免打爆；失败只提示不阻断）
  const pickFiles = (files: FileList) => {
    const incoming = Array.from(files);
    setUploadError(null);
    for (const file of incoming) {
      if (pendingFiles.length + incoming.length > MAX_ATTACHMENTS_PER_MESSAGE) {
        setUploadError(`一条消息最多 ${MAX_ATTACHMENTS_PER_MESSAGE} 个附件`);
        return;
      }
      if (file.size > MAX_ATTACHMENT_BYTES) {
        setUploadError(`${file.name} 超过 ${formatBytes(MAX_ATTACHMENT_BYTES)}`);
        return;
      }
      if (file.type && !ATTACHMENT_MIME_ALLOWLIST.has(file.type)) {
        setUploadError(`${file.name} 的类型不支持`);
        return;
      }
    }
    setUploading((n) => n + incoming.length);
    void incoming.reduce(
      (chain, file) =>
        chain.then(async () => {
          try {
            const item = await upload.mutateAsync(file);
            setPendingFiles((list) =>
              list.length >= MAX_ATTACHMENTS_PER_MESSAGE ? list : [...list, item],
            );
          } catch (err) {
            setUploadError(err instanceof Error ? err.message : "上传失败");
          } finally {
            setUploading((n) => Math.max(0, n - 1));
          }
        }),
      Promise.resolve(),
    );
  };

  const submit = () => {
    const text = draft.trim();
    if ((!text && pendingFiles.length === 0) || uploading > 0) return;
    const result = outbox.enqueue(text, pendingFiles, {
      id: newClientMessageId(),
      replyToId: replyTo?.id,
    });
    if (!result.ok) {
      setUploadError(result.error);
      return;
    }
    setDraft("");
    setReplyTo(null);
    setPendingFiles([]);
  };

  const room = detail.data;
  const memberCount = (room?.agent_ids.length ?? 0) + 1;

  const confirmRecoverFailure = async () => {
    if (!recoverFailure || recoveringFailure) return;
    setRecoveringFailure(true);
    try {
      await send.mutateAsync({
        content: recoverFailure.content,
        client_message_id: newClientMessageId(),
        attachments: [],
      });
      setRecoverFailure(null);
      toast.success("已重新发送");
    } catch (error) {
      toast.error((error as Error).message || "重新发送失败");
    } finally {
      setRecoveringFailure(false);
    }
  };

  const resetRoomModelOverride = (agentId: AgentId) => {
    if (clearRoomModelOverride.isPending) return;
    clearRoomModelOverride.mutate(agentId);
  };
  const resettingModelOverrideAgentId = clearRoomModelOverride.isPending
    ? (clearRoomModelOverride.variables ?? null)
    : null;
  const resetModelOverrideError = clearRoomModelOverride.error
    ? {
        agentId: clearRoomModelOverride.variables ?? "",
        message:
          clearRoomModelOverride.error instanceof Error &&
          clearRoomModelOverride.error.message
            ? clearRoomModelOverride.error.message
            : "清除模型覆盖失败",
      }
    : null;

  return (
    <div className="flex min-h-0 min-w-0 flex-1 flex-col">
      {/* 群头 */}
      <div className="flex shrink-0 items-center gap-1 border-b py-2 pl-1 pr-2 sm:gap-2">
        {listToggle}
        <span className="flex size-8 shrink-0 items-center justify-center rounded-full bg-primary/10 text-primary">
          <Users className="size-4" />
        </span>
        <div className="min-w-0 leading-tight">
          <div className="flex items-center gap-2">
            <span className="truncate text-sm font-semibold">
              {room?.name ?? "群聊"}
            </span>
            <Tooltip>
              <TooltipTrigger asChild>
                <span className="hidden shrink-0 cursor-help sm:inline-flex" tabIndex={0}>
                  <Badge variant="outline" className="text-[10px]">
                    {room ? `${room.agent_ids.length} 个 agent · ${memberCount} 人` : "…"}
                  </Badge>
                </span>
              </TooltipTrigger>
              <TooltipContent>仅 @ 到的 agent 会被唤醒</TooltipContent>
            </Tooltip>
            {room ? (
              <ReplyRuleBadge
                replyMode={room.reply_mode}
                digestWindowSeconds={room.digest_window_seconds}
                onOpenManage={() => setManageOpen(true)}
              />
            ) : null}
          </div>
        </div>

        <div className="ml-auto flex items-center gap-1">
          <ChatRecallSheet
            title="找原话"
            load={(q) => searchRoomMessages(roomId, { q })}
          />
          <ChatDisplayToggle mergeSupported={false} />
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
                onSelect={() => setDissolveOpen(true)}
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
        onRetry={() => void messages.refetch()}
        onReply={(message) =>
          setReplyTo({
            id: message.id,
            senderName:
              message.sender === "user"
                ? "我"
                : (message.sender_id && names.get(message.sender_id)) ?? `agent#${message.sender_id}`,
            content: message.content.slice(0, 120),
          })
        }
        onRecall={(message) => recall.mutate(message.id)}
        recallingId={recall.isPending ? (recall.variables ?? null) : null}
        woken={woken}
        turnStates={turnStates}
        turnAgents={turnAgents}
        onRetryFailure={setRecoverFailure}
        retryingFailure={recoveringFailure}
        onResetModelOverride={resetRoomModelOverride}
        resettingModelOverrideAgentId={resettingModelOverrideAgentId}
        resetModelOverrideError={resetModelOverrideError}
      />

      <ChatQueuePanel
        items={queueRows}
        paused={outbox.paused}
        busy={
          outbox.busy ||
          cancelQueueItem.isPending ||
          retryQueueItem.isPending ||
          editQueueItem.isPending ||
          promoteQueueItem.isPending
        }
        activeTurn={turnRunning}
        onRetry={retryQueuedItem}
        onRemove={removeQueuedItem}
        onEdit={editQueuedItem}
        onPromote={promoteQueuedItem}
        onRefresh={() => {
          void serverQueue.refetch();
        }}
        onResume={outbox.resume}
      />

      <RoomComposer
        value={draft}
        onValueChange={(value) => {
          setDraft(value);
          if (uploadError) setUploadError(null);
        }}
        members={members}
        replyTo={replyTo}
        onCancelReply={() => setReplyTo(null)}
        onSend={submit}
        sending={false}
        running={turnRunning}
        cancelling={cancelTurn.isPending}
        onCancel={cancelActiveTurn}
        attachments={pendingFiles}
        uploading={uploading > 0}
        onPickFiles={pickFiles}
        onRemoveAttachment={(key) =>
          setPendingFiles((list) => list.filter((item) => item.storage_key !== key))
        }
        error={uploadError}
      />

      <Dialog open={manageOpen} onOpenChange={setManageOpen}>
        <DialogContent className="sm:max-w-md" aria-describedby={undefined}>
          <DialogHeader>
            <DialogTitle>群管理</DialogTitle>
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
              <div className="flex items-center justify-between gap-2">
                <span className="flex items-center gap-2 text-xs font-medium text-muted-foreground">
                  <AtSign className="size-3.5" />
                  免 @ 摘要
                </span>
                <Switch
                  checked={room?.reply_mode === "digest"}
                  disabled={!room || setReplyMode.isPending}
                  aria-label="免 @ 摘要"
                  onCheckedChange={(checked) =>
                    setReplyMode.mutate({
                      reply_mode: checked ? "digest" : "mention",
                      digest_window_seconds: room?.digest_window_seconds,
                    })
                  }
                />
              </div>
              {room?.reply_mode === "digest" ? (
                <div className="flex items-center gap-1 pl-5" aria-label="摘要档位">
                  {DIGEST_TIERS.map((tier) => (
                    <Button
                      key={tier.seconds}
                      type="button"
                      size="sm"
                      variant={
                        room.digest_window_seconds === tier.seconds ? "secondary" : "ghost"
                      }
                      className="h-7 px-2 text-xs"
                      disabled={setReplyMode.isPending}
                      onClick={() =>
                        setReplyMode.mutate({
                          reply_mode: "digest",
                          digest_window_seconds: tier.seconds,
                        })
                      }
                    >
                      {tier.label}
                    </Button>
                  ))}
                </div>
              ) : null}
              {setReplyMode.isError ? (
                <p role="alert" className="text-xs text-destructive">
                  {(setReplyMode.error as Error).message}
                </p>
              ) : null}
            </div>

            <div className="space-y-1.5">
              <div className="flex items-center justify-between">
                <span className="text-xs font-medium text-muted-foreground">成员</span>
                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  className="h-7 gap-1 text-xs"
                  onClick={() => setAddMemberOpen(true)}
                >
                  <UserPlus className="size-3" />
                  添加成员
                </Button>
              </div>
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
              <p role="alert" className="text-xs text-destructive">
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

      {/* 「添加成员」快捷入口：选已有 agent 或现场新建，接入凭证与入群一步做完。
          入群走已有的 POST /rooms/{id}/members，不另造接口。 */}
      <AgentConnectDialog
        open={addMemberOpen}
        onOpenChange={setAddMemberOpen}
        agents={agents}
        memberIds={room?.agent_ids ?? []}
        roomName={room?.name}
        initialAgentId={
          agents.find((agent) => !(room?.agent_ids ?? []).includes(agent.agent_id))
            ?.agent_id ??
          agents[0]?.agent_id ??
          null
        }
        onJoinRoom={(agentId) => addMembers.mutateAsync([agentId])}
      />

      <Dialog open={dissolveOpen} onOpenChange={setDissolveOpen}>
        <DialogContent className="sm:max-w-sm" aria-describedby={undefined}>
          <DialogHeader>
            <DialogTitle className="flex items-center gap-2">
              <XCircle className="size-4 text-destructive" />
              解散「{room?.name ?? "群聊"}」
            </DialogTitle>
          </DialogHeader>
          <p className="text-sm text-muted-foreground">
            群会从所有人的列表里消失，历史消息保留但不再可见。
          </p>
          {dissolve.isError ? (
            <p role="alert" className="text-xs text-destructive">{(dissolve.error as Error).message}</p>
          ) : null}
          <DialogFooter>
            <Button type="button" variant="ghost" onClick={() => setDissolveOpen(false)}>
              取消
            </Button>
            <Button
              type="button"
              variant="destructive"
              disabled={dissolve.isPending}
              onClick={() =>
                dissolve.mutate(roomId, {
                  onSuccess: () => {
                    setDissolveOpen(false);
                    onDissolved?.();
                  },
                })
              }
            >
              {dissolve.isPending ? <Loader2 className="size-4 animate-spin" /> : null}
              解散
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <Dialog
        open={recoverFailure !== null}
        onOpenChange={(open) => {
          if (!open && !recoveringFailure) setRecoverFailure(null);
        }}
      >
        <DialogContent className="sm:max-w-md">
          <DialogHeader>
            <DialogTitle>重新发送这条消息？</DialogTitle>
            <DialogDescription>
              {recoverFailure ? failureRecoveryNotice(recoverFailure.failure) : ""}
            </DialogDescription>
          </DialogHeader>
          {recoverFailure ? (
            <div className="max-h-32 overflow-y-auto whitespace-pre-wrap break-words rounded-md bg-muted/50 px-3 py-2 text-sm">
              {recoverFailure.content}
            </div>
          ) : null}
          <DialogFooter>
            <Button
              type="button"
              variant="outline"
              disabled={recoveringFailure}
              onClick={() => setRecoverFailure(null)}
            >
              取消
            </Button>
            <Button
              type="button"
              disabled={recoveringFailure}
              onClick={() => void confirmRecoverFailure()}
            >
              {recoveringFailure ? <Loader2 className="size-4 animate-spin" /> : null}
              确认重新发送
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  );
}
