import { useEffect, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { ArrowLeft, Loader2 } from "lucide-react";

import { AgentChat, AgentChatSkeleton } from "@/components/chat/agent-chat";
import { ChatHeader } from "@/components/chat/chat-header";
import { InputBar } from "@/components/chat/input-bar";
import { QuickActions } from "@/components/chat/quick-actions";
import { Button } from "@/components/ui/button";
import {
  useAgentChat,
  useAgentMe,
  useCancelTurn,
  useRecallChatMessage,
  useTurnStream,
  useUploadChatAttachment,
} from "@/lib/agent-queries";
import { useAuthStore } from "@/lib/auth-storage";
import type { UploadedAttachment } from "@/lib/room-types";
import { useMarkDmRead } from "@/lib/user-queries";

export interface DmViewProps {
  agentId: number;
  /** 当前登录用户 id：自己发的消息可撤（未登录为 null） */
  userId?: number | null;
  /** 移动端两级导航的返回（桌面端不渲染） */
  onBack?: () => void;
}

/** 与一个 agent 的一对一对话（复用 turn 事件流 + blocks 渲染）。 */
export function DmView({ agentId, userId = null, onBack }: DmViewProps) {
  const qc = useQueryClient();
  const setAgentId = useAuthStore((state) => state.setAgentId);
  const currentAgentId = useAuthStore((state) => state.agentId);
  const me = useAgentMe(agentId);
  const chat = useAgentChat(200, agentId);
  const stream = useTurnStream(chat.activeBatchId, agentId);
  const cancelTurn = useCancelTurn(agentId);
  const upload = useUploadChatAttachment(agentId);
  const markRead = useMarkDmRead();
  const recall = useRecallChatMessage();
  const [draft, setDraft] = useState("");
  const [pendingFiles, setPendingFiles] = useState<UploadedAttachment[]>([]);
  const [uploadError, setUploadError] = useState<string | null>(null);
  const textareaRef = useRef<HTMLTextAreaElement>(null);
  const readSentFor = useRef<string>("");
  const draftKey = `chat:draft:dm:${agentId}`;

  // 切 agent：先切鉴权头（store），再让 agent 域的缓存整体失效
  useEffect(() => {
    if (currentAgentId !== agentId) {
      setAgentId(agentId);
      void qc.invalidateQueries({ queryKey: ["agent"] });
    }
  }, [agentId, currentAgentId, qc, setAgentId]);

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

  return (
    <div className="flex min-h-0 flex-1 flex-col">
      <div className="flex items-center border-b">
        {onBack ? (
          <Button
            type="button"
            variant="ghost"
            size="icon"
            className="ml-1 size-7 md:hidden"
            aria-label="返回会话列表"
            onClick={onBack}
          >
            <ArrowLeft className="size-4" />
          </Button>
        ) : null}
        <div className="min-w-0 flex-1">
          {me.data ? (
            <ChatHeader me={me.data} online={me.data.status === "active"} />
          ) : (
            <div className="px-4 py-3 text-xs text-muted-foreground">
              {me.isError ? (me.error as Error).message : "加载中…"}
            </div>
          )}
        </div>
      </div>

      <div
        data-chat-scroller
        className="min-h-0 flex-1 overflow-y-auto"
        key={`dm-${agentId}`}
      >
        {chat.messages.isPending ? (
          <AgentChatSkeleton />
        ) : chat.messages.isError ? (
          <div className="p-4 text-sm text-destructive">
            {(chat.messages.error as Error).message}
          </div>
        ) : (
          <AgentChat
            items={chat.items}
            pending={chat.pending}
            stream={stream}
            activeBatchId={chat.activeBatchId}
            onRetry={chat.retry}
            retrying={chat.sending}
            cancelling={cancelTurn.isPending}
            onCancel={() => {
              if (chat.activeBatchId) cancelTurn.mutate(chat.activeBatchId);
            }}
            userId={userId}
            ownAgentIds={new Set([agentId])}
            onRecall={(message) => recall.mutate(message.id)}
            recallingId={recall.isPending ? recall.variables ?? null : null}
          />
        )}
      </div>

      <div className="space-y-2 border-t px-3 pt-3">
        <QuickActions
          disabled={chat.sending}
          onPick={(text) => {
            setDraft(text);
            textareaRef.current?.focus();
          }}
        />
      </div>

      <InputBar
        ref={textareaRef}
        value={draft}
        onValueChange={setDraft}
        sending={chat.sending || upload.isPending}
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
          chat.submit(text, files);
          setDraft("");
          setPendingFiles([]);
        }}
      />

      {cancelTurn.isPending ? (
        <div className="flex items-center gap-2 px-3 pb-2 text-[11px] text-muted-foreground">
          <Loader2 className="size-3 animate-spin" />
          正在中断本轮…
        </div>
      ) : null}
    </div>
  );
}
