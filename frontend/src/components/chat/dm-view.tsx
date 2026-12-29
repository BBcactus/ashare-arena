import type { AgentId, UserId } from "@/lib/identity-ids";
import { useEffect, useMemo, useRef, useState } from "react";
import { Loader2 } from "lucide-react";
import { toast } from "sonner";

import { AcpSessionPicker } from "@/components/chat/acp-session-picker";
import { AgentChat, AgentChatSkeleton } from "@/components/chat/agent-chat";
import { ChatQueuePanel } from "@/components/chat/chat-queue-panel";
import { ChatRecallSheet } from "@/components/chat/chat-recall-sheet";
import { ChatHeader } from "@/components/chat/chat-header";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Button } from "@/components/ui/button";
import { failureRecoveryNotice, type MessageFailure } from "@/lib/chat-failure";
import { useChatDisplay } from "@/components/chat/chat-display";
import { INITIAL_PAGE_SIZE } from "@/lib/chat-history";
import { InputBar } from "@/components/chat/input-bar";
import {
  mergeServerQueueDisplay,
  type QueueDisplayItem,
} from "@/lib/chat-outbox";
import { readChatCommandResult } from "@/lib/chat-commands";
import { ErrorState } from "@/components/market/data-state";
import {
  useAgentChat,
  useAgentMe,
  useCancelChatQueueItem,
  useCancelTurn,
  useChatQueue,
  useClearModelSelection,
  useEditChatQueueItem,
  usePromoteChatQueueItem,
  useRecallChatMessage,
  useRetryChatQueueItem,
  useRunChatCommand,
  useTurnStream,
  useUploadChatAttachment,
  newClientMessageId,
} from "@/lib/agent-queries";
import { useChatOutbox } from "@/hooks/use-chat-outbox";
import { historyDmTurnTargets } from "@/lib/room-turn-targets";
import { useRoomTurnStreams } from "@/lib/room-turn-stream";
import type { UploadedAttachment } from "@/lib/room-types";
import { fetchAgentSessionSearch } from "@/lib/user-auth";
import { useMarkDmRead } from "@/lib/user-queries";

export interface DmViewProps {
  agentId: AgentId;
  /** 当前登录用户 id：自己发的消息可撤（未登录为 null） */
  userId?: UserId | null;
  listToggle: React.ReactNode;
}

/**
 * 与一个 agent 的一对一对话（复用 turn 事件流 + blocks 渲染）。
 *
 * 这里的所有请求都以 `agentId`（这条会话属于哪个 agent）发 `X-Arena-Agent`；
 * 不再把 agentId 写进全局 store——那是 item 157 拆掉的隐式兜底。
 */
export function DmView({ agentId, userId = null, listToggle }: DmViewProps) {
  const me = useAgentMe(agentId);
  const chat = useAgentChat(INITIAL_PAGE_SIZE, agentId);
  const stream = useTurnStream(chat.activeBatchId, agentId);
  const cancelTurn = useCancelTurn(agentId);
  const upload = useUploadChatAttachment(agentId);
  const markRead = useMarkDmRead();
  const recall = useRecallChatMessage(agentId);
  const runCommand = useRunChatCommand(agentId);
  const clearModelOverride = useClearModelSelection(agentId);
  const resetModelOverrideError =
    clearModelOverride.error instanceof Error
      ? clearModelOverride.error.message
      : clearModelOverride.error
        ? "清除模型覆盖失败"
        : null;
  const [draft, setDraft] = useState("");
  const [pendingFiles, setPendingFiles] = useState<UploadedAttachment[]>([]);
  const [uploadError, setUploadError] = useState<string | null>(null);
  const [sessionPickerOpen, setSessionPickerOpen] = useState(false);
  // 失败轮的「显式恢复」：不在错误到达时自动重投；用户确认结果不确定后才重新发送原输入
  const [recoverFailure, setRecoverFailure] = useState<{
    content: string;
    batchId: string | null;
    failure: MessageFailure;
  } | null>(null);
  const [recoveringFailure, setRecoveringFailure] = useState(false);
  const [commandError, setCommandError] = useState<{
    agentId: AgentId;
    message: string;
    command?: string;
  } | null>(null);
  const textareaRef = useRef<HTMLTextAreaElement>(null);
  const readSentFor = useRef<string>("");
  const draftKey = `chat:draft:dm:${agentId}`;
  const { queueMode } = useChatDisplay();
  // 历史轮次回放（与群聊同一个 `/turns/{batch}/events` 口径）：补历史思考/工具/Token。
  // activeBatchId 与 useTurnStream 当前/保留的 batch 不重复挂流。
  const dmTurnTargets = useMemo(
    () =>
      chat.messages.data !== undefined
        ? historyDmTurnTargets(chat.items, agentId, [
            chat.activeBatchId,
            stream.batchId,
          ])
        : [],
    [agentId, chat.activeBatchId, chat.items, chat.messages.data, stream.batchId]
  );
  const dmTurnStates = useRoomTurnStreams(`dm:${agentId}`, dmTurnTargets);
  const online = me.data?.online === true;
  // 待发队列只信服务端持久队列与本机未投递 outbox；不从历史消息「无回复」反推待发
  // （已 sent 但 run blocked/failed 没回复的消息只属于历史，不是排队项）。
  const serverClientMessageIds = useMemo(() => {
    const ids = new Set<string>();
    for (const message of chat.items) {
      if (message.client_message_id) ids.add(message.client_message_id);
    }
    return ids;
  }, [chat.items]);
  // 本轮 agent 是否还在跑：发送键据此切换成「中断」（沿用流式气泡的 running 口径）。
  // 离线时一律不算「在跑」：没有执行端，等再久也不会有人回，输入框得能继续发（进队列）。
  const turnRunning =
    online &&
    chat.activeBatchId !== null &&
    stream.batchId === chat.activeBatchId &&
    (stream.status === "streaming" || stream.status === "cancelling");
  const serverQueue = useChatQueue(agentId);
  const retryQueueItem = useRetryChatQueueItem(agentId);
  const cancelQueueItem = useCancelChatQueueItem(agentId);
  const editQueueItem = useEditChatQueueItem(agentId);
  const promoteQueueItem = usePromoteChatQueueItem(agentId);
  const outbox = useChatOutbox({
    scope: "dm",
    conversationId: agentId,
    mode: queueMode,
    ready: chat.messages.data !== undefined && !chat.messages.isPending,
    activeTurn: chat.activeTurn !== null || turnRunning,
    serverClientMessageIds,
    serverQueued: true,
    send: async ({ content, clientMessageId, attachments, queueMode: mode }) =>
      chat.sendNow({
        content,
        clientMessageId,
        attachments,
        queueMode: mode ?? queueMode,
      }),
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
      const res = await cancelQueueItem.mutateAsync(Number(match[1]));
      if (res.fact?.cancelled) toast.success("已从队列移除");
      else if (res.fact?.reason === "already_cancelled")
        toast.info("这条消息已从队列移除");
      return;
    }
    outbox.remove(id);
    toast.success("已从队列移除");
  };
  const editQueuedItem = async (
    item: QueueDisplayItem,
    content: string
  ) => {
    const match = /^server:queue:(\d+)$/.exec(item.id);
    if (!match) throw new Error("这条消息尚未进入服务端队列，无法编辑");
    const res = await editQueueItem.mutateAsync({
      itemId: Number(match[1]),
      content,
      expectedVersion: item.version ?? 0,
    });
    if (res.fact?.edited) toast.success("已更新排队消息，原附件与队列位置保持不变");
  };
  const promoteQueuedItem = async (item: QueueDisplayItem) => {
    const match = /^server:queue:(\d+)$/.exec(item.id);
    if (!match) throw new Error("这条消息尚未进入服务端队列，无法立即发送");
    const res = await promoteQueueItem.mutateAsync({
      itemId: Number(match[1]),
      expectedVersion: item.version,
    });
    if (res.fact?.promoted) {
      toast.success(
        res.fact.dispatched
          ? "当前无进行中轮次，已立即发送"
          : "已设为当前轮结束后的优先下一项"
      );
    } else if (res.fact?.reason === "already_priority") {
      toast.info("这条消息已经是优先项");
    }
  };
  const cancelActiveTurn = () => {
    // 中断只停当前轮（cancel 事件）并保留已入队消息；本机 outbox 继续把输入写入
    // 服务端持久队列——不能把「停止当前轮」伪装成 pause/resume 当前模型。
    if (turnRunning && chat.activeBatchId) cancelTurn.mutate(chat.activeBatchId);
  };
  const showCommandError = (message: string, command?: string) => {
    setSessionPickerOpen(false);
    setCommandError({ agentId, message, command });
  };
  /** `/new`、`/resume`：成功用 toast，失败留在输入区供重试。 */
  const sendCommand = (text: string) => {
    setCommandError(null);
    runCommand.mutate(text, {
      onSuccess: (envelope) => {
        const outcome = readChatCommandResult(envelope);
        // 不带参数的 `/resume` 先给列表，选中后由这里再发一次带 id 的指令
        if (outcome.kind === "list") {
          setSessionPickerOpen(true);
          return;
        }
        if (outcome.kind === "applied") {
          setSessionPickerOpen(false);
          toast.success(outcome.result.message || "已切换会话");
          return;
        }
        showCommandError(outcome.message, text);
      },
      onError: (error) => showCommandError((error as Error).message, text),
    });
  };

  useEffect(() => {
    try {
      setDraft(window.localStorage.getItem(draftKey) ?? "");
    } catch {
      setDraft("");
    }
  }, [draftKey]);

  useEffect(() => {
    try {
      if (draft) window.localStorage.setItem(draftKey, draft);
      else window.localStorage.removeItem(draftKey);
    } catch {
      /* 隐私模式下写入失败不影响使用 */
    }
  }, [draft, draftKey]);

  // 打开会话 / 新消息到达后推进 DM 已读游标（每条会话消息只推一次）
  useEffect(() => {
    const latest = chat.items[chat.items.length - 1];
    if (!latest) return;
    const token = `${agentId}:${latest.id}`;
    if (readSentFor.current === token) return;
    readSentFor.current = token;
    markRead.mutate({ agentId, lastReadId: latest.id });
  }, [agentId, chat.items, markRead]);

  const confirmRecoverFailure = async () => {
    if (!recoverFailure || recoveringFailure) return;
    setRecoveringFailure(true);
    try {
      await chat.sendNow({
        content: recoverFailure.content,
        clientMessageId: newClientMessageId(),
        attachments: [],
        queueMode,
      });
      setRecoverFailure(null);
      toast.success("已重新发送");
    } catch (error) {
      toast.error((error as Error).message || "重新发送失败");
    } finally {
      setRecoveringFailure(false);
    }
  };

  return (
    <div className="flex min-h-0 min-w-0 flex-1 flex-col">
      <div className="flex shrink-0 items-center gap-1 border-b pl-1">
        {listToggle}
        <div className="min-w-0 flex-1">
          {me.data ? (
            <ChatHeader me={me.data} online={online} />
          ) : (
            <div className="px-4 py-3 text-xs text-muted-foreground">
              {me.isError ? (me.error as Error).message : "加载中…"}
            </div>
          )}
        </div>
        <ChatRecallSheet
          title="找原话"
          load={(q) => fetchAgentSessionSearch(agentId, { q })}
        />
      </div>

      <div
        data-chat-scroller
        className="min-h-0 flex-1 overflow-y-auto"
        key={`dm-${agentId}`}
      >
        {chat.messages.isPending ? (
          <AgentChatSkeleton />
        ) : chat.messages.isError ? (
          <div className="p-4">
            <ErrorState
              inline
              message={(chat.messages.error as Error).message}
              onRetry={() => void chat.messages.refetch()}
            />
          </div>
        ) : (
          <AgentChat
            items={chat.items}
            pending={chat.pending}
            stream={stream}
            activeTurn={chat.activeTurn}
            activeBatchId={chat.activeBatchId}
            turnStates={dmTurnStates}
            onRetry={chat.retry}
            retrying={chat.sending}
            userId={userId}
            ownAgentIds={new Set([agentId])}
            agentId={agentId}
            onRecall={(message) => recall.mutate(message.id)}
            recallingId={recall.isPending ? recall.variables ?? null : null}
            onRetryFailure={setRecoverFailure}
            retryingFailure={recoveringFailure}
            onResetModelOverride={() => clearModelOverride.mutate()}
            resettingModelOverride={clearModelOverride.isPending}
            resetModelOverrideError={resetModelOverrideError}
            hasOlder={chat.hasOlder}
            loadingOlder={chat.loadingOlder}
            olderError={chat.olderError}
            onLoadOlder={chat.loadOlder}
          />
        )}
      </div>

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
        offline={!online}
        onRetry={retryQueuedItem}
        onRemove={removeQueuedItem}
        onEdit={editQueuedItem}
        onPromote={promoteQueuedItem}
        onRefresh={() => {
          void serverQueue.refetch();
        }}
        onResume={outbox.resume}
      />

      {commandError?.agentId === agentId ? (
        <div className="px-3 pb-2">
          <ErrorState
            inline
            message={commandError.message}
            onRetry={() => {
              if (commandError.command) sendCommand(commandError.command);
              else {
                setCommandError(null);
                textareaRef.current?.focus();
              }
            }}
          />
        </div>
      ) : null}

      <InputBar
        ref={textareaRef}
        value={draft}
        onValueChange={setDraft}
        sending={false}
        running={turnRunning}
        cancelling={cancelTurn.isPending}
        onCancel={cancelActiveTurn}
        disabled={me.data?.status !== "active"}
        attachments={pendingFiles}
        uploading={upload.isPending}
        uploadError={uploadError}
        onRemoveAttachment={(key) =>
          setPendingFiles((prev) => prev.filter((item) => item.storage_key !== key))
        }
        onPickFiles={(files) => {
          setUploadError(null);
          void (async () => {
            for (const file of files) {
              try {
                const item = await upload.mutateAsync(file);
                setPendingFiles((prev) => [...prev, item]);
              } catch (error) {
                setUploadError((error as Error).message);
                break;
              }
            }
          })();
        }}
        onSend={(text, files) => {
          const result = outbox.enqueue(text, files);
          if (!result.ok) {
            toast.error(result.error);
            return;
          }
          setDraft("");
          setPendingFiles([]);
        }}
        onCommand={sendCommand}
        onUnsupported={(name, reason) => showCommandError(reason || `不支持 ${name}`)}
      />

      <AcpSessionPicker
        agentId={agentId}
        open={sessionPickerOpen}
        onOpenChange={setSessionPickerOpen}
        picking={runCommand.isPending}
        onPick={(sessionId) => sendCommand(`/resume ${sessionId}`)}
      />

      {cancelTurn.isPending ? (
        <div className="flex items-center gap-2 px-3 pb-2 text-[11px] text-muted-foreground">
          <Loader2 className="size-3 animate-spin" />
          正在中断本轮…
        </div>
      ) : null}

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
