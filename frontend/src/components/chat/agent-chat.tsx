import { useLayoutEffect, useRef } from "react";
import { Bot } from "lucide-react";

import {
  MessageBubble,
  MessageBubbleSkeleton,
  StreamingBubble,
  TurnFailureRow,
} from "@/components/chat/message-bubble";
import type { OptimisticTurn, TurnStreamState } from "@/lib/agent-queries";
import { parseMessageBlocks, type ChatMessage } from "@/lib/agent-types";
import { canRecallMessage } from "@/lib/chat-recall";

export interface AgentChatProps {
  items: ChatMessage[];
  pending: OptimisticTurn[];
  stream: TurnStreamState;
  /** 当前轮 batch：服务端还没物化 agent 气泡时用流式内容顶上 */
  activeBatchId: string | null;
  onRetry: (clientMessageId: string) => void;
  retrying?: boolean;
  /** 用户中断当前轮 */
  onCancel?: () => void;
  cancelling?: boolean;
  /** 当前用户 id：单聊里自己发的消息可撤 */
  userId?: number | null;
  /** 本会话 agent id：owner 可撤自己名下 agent 的消息；附件下载也按它取（群聊为 null） */
  ownAgentIds?: ReadonlySet<number>;
  /** 单聊附件属于哪个 agent（群聊不传）：附件下载是 agent 通道 */
  agentId?: number | null;
  onRecall?: (message: ChatMessage) => void;
  recallingId?: number | null;
}

/** 对话列表：服务端历史 + 乐观消息 + 本轮实时事件流（自动滚底）。 */
export function AgentChat({
  items,
  pending,
  stream,
  activeBatchId,
  onRetry,
  retrying = false,
  onCancel,
  cancelling = false,
  userId,
  ownAgentIds,
  agentId = null,
  onRecall,
  recallingId = null,
}: AgentChatProps) {
  const bottomRef = useRef<HTMLDivElement>(null);

  // 本轮 agent 气泡落库后就不再用流式内容（避免重复显示）
  const lastAgent = [...items].reverse().find((item) => item.role === "agent");
  const materialized =
    activeBatchId !== null && lastAgent?.batch_id === activeBatchId;
  // 换 batch 的那一帧 effect 还没重跑，stream 里还是上一轮的终态——按 batchId 认领，
  // 否则刚发出新消息会先闪一下旧错误
  const activeStream =
    activeBatchId !== null && stream.batchId === activeBatchId ? stream : null;
  const streamLive =
    activeStream?.status === "streaming" || activeStream?.status === "cancelling";
  const showStream = activeBatchId !== null && !materialized && streamLive;
  // 轮次已经结束（error）：流式气泡让位，折叠成一行历史 + 可展开的原始错误
  const failedTurn =
    activeBatchId !== null &&
    !materialized &&
    activeStream?.status === "error";

  const tailKey = `${items.length}:${pending.length}:${stream.text.length}:${stream.status}`;

  // 滚动的是外层 TabsContent（列表自己不再开第二个滚动容器，否则滚不到底）
  useLayoutEffect(() => {
    const scroller = bottomRef.current?.closest<HTMLElement>("[data-chat-scroller]");
    if (scroller) scroller.scrollTop = scroller.scrollHeight;
  }, [tailKey]);

  if (items.length === 0 && pending.length === 0 && !showStream) {
    return (
      <div className="flex h-full flex-col items-center justify-center gap-2 px-6 text-center text-sm text-muted-foreground">
        <Bot className="size-8 opacity-40" />
        <p>还没有对话</p>
      </div>
    );
  }

  return (
    <div className="flex flex-col gap-4 p-4">
      {items.map((message) => {
        const recalled = Boolean(message.recalled_at);
        return (
          <MessageBubble
            key={message.id}
            role={message.role}
            content={message.content}
            createdAt={message.created_at}
            blocks={parseMessageBlocks(message.meta?.blocks)}
            attachments={message.attachments}
            agentId={agentId}
            recalled={recalled}
            canRecall={
              onRecall != null &&
              canRecallMessage(
                {
                  sender: message.role,
                  // 单聊是「我 ↔ 这一个 agent」：user 消息的作者就是当前用户，
                  // agent 消息的归属看 agent_id 在不在这条会话的 agent 里
                  senderId:
                    message.role === "user"
                      ? (userId ?? -1)
                      : (message.agent_id ?? -1),
                  createdAt: message.created_at,
                  recalled,
                },
                { userId, ownAgentIds }
              )
            }
            recalling={recallingId === message.id}
            onRecall={onRecall ? () => onRecall(message) : undefined}
          />
        );
      })}
      {pending.map((turn) => (
        <MessageBubble
          key={`pending-${turn.clientMessageId}`}
          role="user"
          content={
            turn.content ||
            `[附件] ${(turn.attachments ?? []).map((item) => item.name).join("、")}`
          }
          failed={turn.status === "failed"}
          error={turn.error}
          retrying={retrying}
          onRetry={() => onRetry(turn.clientMessageId)}
        />
      ))}
      {failedTurn && activeStream ? (
        <TurnFailureRow stream={activeStream} />
      ) : null}
      {showStream && activeStream ? (
        <StreamingBubble
          stream={activeStream}
          onCancel={onCancel}
          cancelling={cancelling}
        />
      ) : null}
      <div ref={bottomRef} />
    </div>
  );
}

export function AgentChatSkeleton() {
  return <MessageBubbleSkeleton />;
}