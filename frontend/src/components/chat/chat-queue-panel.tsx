import { useEffect, useId, useState } from "react";
import { ListOrdered, Paperclip } from "lucide-react";

import { Button } from "@/components/ui/button";
import { useChatDisplay } from "@/components/chat/chat-display";
import { sliceQueue, type QueueDisplayItem } from "@/lib/chat-outbox";
import type { BudgetBlockedInfo } from "@/hooks/use-chat-outbox";

export interface ChatQueuePanelProps {
  items: QueueDisplayItem[];
  paused: boolean;
  busy?: boolean;
  /** 服务端已投递项等待当前轮；离线时不算「等当前轮」 */
  activeTurn?: boolean;
  offline?: boolean;
  budgetBlocked: BudgetBlockedInfo | null;
  onRetry: (clientMessageId: string) => void;
  onRemove: (clientMessageId: string) => void;
  onResume: () => void;
}

function attachmentSummary(item: QueueDisplayItem): string {
  if (item.attachmentNames && item.attachmentNames.length > 0) {
    return item.attachmentNames.join("、");
  }
  return item.attachments.map((file) => file.name).join("、");
}

/**
 * 待发队列面板（DM/群聊共用）。
 *
 * 默认只显示最新 3 条；更多则折叠并给出剩余数，展开最多 10 条、有限高度内滚动。
 * 服务端持久队列（queued/claimed/failed）与本机 outbox 项用文案区分：
 * 服务端排队等当前轮结束（**不是**暂停/插话优先/抢占当前模型轮），本机项是尚未入队的草稿。
 * 中断只停当前轮并取消其进行中执行，已入队消息保留；移除/重试只作用于单条队列项。
 */
export function ChatQueuePanel({
  items,
  paused,
  busy = false,
  activeTurn = false,
  offline = false,
  budgetBlocked,
  onRetry,
  onRemove,
  onResume,
}: ChatQueuePanelProps) {
  const [expanded, setExpanded] = useState(false);
  const listId = useId();
  const { setQueueMode } = useChatDisplay();

  useEffect(() => {
    if (items.length <= 3) setExpanded(false);
  }, [items.length]);

  if (items.length === 0) return null;

  const { visible, hidden, total } = sliceQueue(items, expanded);

  return (
    <section
      className="mx-3 mb-2 rounded-lg border bg-background px-2 py-1.5"
      aria-label="待发队列"
      data-chat-queue
    >
      <div className="flex flex-wrap items-center justify-between gap-x-2 gap-y-1">
        <span className="flex items-center gap-1.5 text-[11px] font-medium text-muted-foreground">
          <ListOrdered className="size-3.5 shrink-0" />
          待发队列 · 共 {total} 条
        </span>
        <div className="flex min-w-0 items-center gap-1">
          {paused ? (
            <Button
              type="button"
              variant="secondary"
              size="sm"
              className="h-6 px-2 text-[11px]"
              onClick={onResume}
            >
              继续发送
            </Button>
          ) : null}
          {total > 3 ? (
            <Button
              type="button"
              variant="ghost"
              size="sm"
              className="h-6 px-1.5 text-[11px]"
              aria-expanded={expanded}
              aria-controls={listId}
              onClick={() => setExpanded((value) => !value)}
            >
              {expanded ? "收起" : `展开 · 另有 ${total - 3} 条`}
            </Button>
          ) : null}
        </div>
      </div>

      {paused ? (
        <p role="status" className="mt-1 text-[11px] text-muted-foreground">
          队列已暂停，已排队消息保留
        </p>
      ) : null}

      {expanded && hidden > 0 ? (
        <p role="status" className="mt-1 text-[11px] text-muted-foreground">
          另有 {hidden} 条未显示
        </p>
      ) : null}

      {budgetBlocked ? (
        <div
          role="status"
          className="mt-1 flex flex-wrap items-center gap-x-2 gap-y-1 text-[11px] text-muted-foreground"
        >
          <span>
            合并批次 {budgetBlocked.wouldBeChars}/{budgetBlocked.maxChars} 字，下一批延后
          </span>
          <Button
            type="button"
            variant="link"
            size="sm"
            className="h-auto p-0 text-[11px]"
            onClick={() => setQueueMode("one-by-one")}
          >
            切回逐条发送
          </Button>
        </div>
      ) : null}

      <ul
        id={listId}
        tabIndex={visible.length > 3 ? 0 : undefined}
        aria-label="队列消息，可滚动"
        className={
          visible.length > 3
            ? "mt-1.5 max-h-44 space-y-1 overflow-y-auto pr-1"
            : "mt-1.5 space-y-1"
        }
      >
        {visible.map((item) => {
          const preview = item.content || `[附件] ${attachmentSummary(item)}`;
          const label =
            item.source === "server" &&
            offline &&
            item.serverState !== "claimed" &&
            item.serverState !== "failed"
              ? "离线待发送"
              : item.label;
          return (
            <li
              key={item.id}
              className="flex min-w-0 items-start gap-2 rounded-md border bg-muted/30 px-2 py-1.5"
            >
              <div className="min-w-0 flex-1">
                <p
                  className="truncate text-xs text-foreground"
                  title={item.content || undefined}
                >
                  {preview}
                </p>
                <p className="mt-0.5 flex flex-wrap items-center gap-x-1.5 gap-y-0.5 text-[10px] text-muted-foreground">
                  <span
                    className={
                      item.status === "failed" ? "text-destructive" : undefined
                    }
                  >
                    {label}
                  </span>
                  {(item.attachmentNames?.length ?? item.attachments.length) > 0 ? (
                    <span className="inline-flex items-center gap-0.5">
                      <Paperclip className="size-2.5" />
                      {item.attachmentNames?.length ?? item.attachments.length}
                    </span>
                  ) : null}
                  {item.source === "server" && item.serverState !== "failed" ? (
                    <span>
                      {item.serverState === "claimed"
                        ? "正在投递指令"
                        : offline
                          ? "上线后处理"
                          : activeTurn
                            ? "等当前轮完成"
                            : "等待处理"}
                    </span>
                  ) : item.source !== "server" &&
                    item.status === "waiting" &&
                    paused ? (
                    <span>已保留</span>
                  ) : item.source !== "server" &&
                    item.status === "waiting" &&
                    activeTurn ? (
                    <span>等当前轮完成</span>
                  ) : null}
                  {item.error ? (
                    <span className="break-all text-destructive">
                      {item.error}
                    </span>
                  ) : null}
                </p>
              </div>
              <div className="flex shrink-0 items-center gap-0.5">
                {item.canRetry ? (
                  <Button
                    type="button"
                    variant="ghost"
                    size="sm"
                    className="h-6 px-1.5 text-[11px]"
                    disabled={busy}
                    aria-label={`重试排队消息：${preview}`}
                    onClick={() => onRetry(item.clientMessageId)}
                  >
                    重试
                  </Button>
                ) : null}
                {item.canRemove ? (
                  <Button
                    type="button"
                    variant="ghost"
                    size="sm"
                    className="h-6 px-1.5 text-[11px]"
                    aria-label={`移除排队消息：${preview}`}
                    onClick={() => onRemove(item.id.replace(/^local:/, ""))}
                  >
                    移除
                  </Button>
                ) : null}
              </div>
            </li>
          );
        })}
      </ul>
    </section>
  );
}
