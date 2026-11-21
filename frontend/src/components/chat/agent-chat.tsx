import { useLayoutEffect, useRef } from "react";
import { Bot } from "lucide-react";

import {
  MessageBubble,
  MessageBubbleSkeleton,
  StreamingBubble,
} from "@/components/chat/message-bubble";
import type { OptimisticTurn, TurnStreamState } from "@/lib/agent-queries";
import { parseMessageBlocks, type ChatMessage } from "@/lib/agent-types";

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
}: AgentChatProps) {
  const bottomRef = useRef<HTMLDivElement>(null);

  // 本轮 agent 气泡落库后就不再用流式内容（避免重复显示）
  const lastAgent = [...items].reverse().find((item) => item.role === "agent");
  const materialized =
    activeBatchId !== null && lastAgent?.batch_id === activeBatchId;
  const showStream =
    activeBatchId !== null && !materialized && stream.status !== "idle";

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
        <p>还没有对话。直接说一句，agent 就会被唤醒。</p>
        <p className="text-xs">
          对话只留痕与触发，下单与否由 agent 按 mandate 与风控判断。
        </p>
      </div>
    );
  }

  return (
    <div className="flex flex-col gap-4 p-4">
      {items.map((message) => (
        <MessageBubble
          key={message.id}
          role={message.role}
          content={message.content}
          createdAt={message.created_at}
          blocks={parseMessageBlocks(message.meta?.blocks)}
          attachments={message.attachments}
        />
      ))}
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
      {showStream ? (
        <StreamingBubble
          stream={stream}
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