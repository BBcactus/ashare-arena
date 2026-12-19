import type { UserId } from "@/lib/identity-ids";
import { ErrorState } from "@/components/market/data-state";
import { useEffect, useMemo, useRef, useState } from "react";
import {
  CheckCheck,
  ChevronDown,
  CornerUpLeft,
  Loader2,
  MinusCircle,
  RotateCcw,
  Trash2,
} from "lucide-react";

import { Avatar, AvatarFallback } from "@/components/ui/avatar";
import { Badge, chipClass } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { AttachmentList } from "@/components/chat/attachments";
import { CollapsibleContent } from "@/components/chat/collapsible-content";
import { AgentMessageContent } from "@/components/chat/agent-message-content";
import { TurnFailureRow } from "@/components/chat/message-bubble";
import { useChatDisplay } from "@/components/chat/chat-display";
import {
  BlockCards,
  splitBlocks,
  UnknownEventRows,
  UsageLine,
} from "@/components/chat/message-blocks";
import { resolveTurnBlocks, TurnLead, TurnTrail } from "@/components/chat/turn-blocks-view";
import { parseMessageBlocks } from "@/lib/agent-types";
import { PartialMessageMarker } from "@/components/chat/partial-message-marker";
import { canRecallMessage } from "@/lib/chat-recall";
import {
  failureCategoryLabel,
  failureRecoveryNotice,
  isModelOverrideInvalid,
  originalPromptForFailure,
  parseMessageFailure,
  type MessageFailure,
} from "@/lib/chat-failure";
import {
  roomModelResetProps,
  type RoomModelResetError,
} from "@/lib/room-model-reset";
import { formatMessageTime } from "@/lib/conversation-types";
import {
  materializedBatchIds,
  roomTurnPlaceholders,
  roomTurnSignature,
} from "@/lib/room-turn-targets";
import { formatBeijingTime } from "@/lib/time";
import type { AgentId } from "@/lib/identity-ids";
import type { ReplySnapshot, RoomMessageItem } from "@/lib/room-types";
import { ROOM_DIGEST_ACTIVITY, ROOM_NOOP_ACTIVITY } from "@/lib/room-types";
import type { TurnStreamState } from "@/lib/turn-events";
import { cn } from "@/lib/utils";

export interface RoomThreadProps {
  messages: RoomMessageItem[];
  /** agent_id → 名字（渲染作者名与 @ 高亮） */
  names: Map<string, string>;
  /** 进房时的已读游标快照：第一条 id 更大的消息前画「N 条新消息」 */
  lastReadSeq: number;
  /** 自己的 agent id：只有它们的消息带「你的 agent」徽章 */
  ownAgentIds?: Set<string>;
  /** 当前登录用户 id（决定能否撤回自己的消息） */
  userId?: UserId | null;
  loading?: boolean;
  error?: string | null;
  /** 消息列表拉取失败时的真实重试（重新请求，不是整页刷新） */
  onRetry?: () => void;
  onReply?: (message: RoomMessageItem) => void;
  onRecall?: (message: RoomMessageItem) => void;
  recallingId?: number | null;
  /** 本轮发言被唤醒的 agent（顶部显示「{n} 个 agent 已接收」） */
  woken?: string[];
  /**
   * `batch_id → 轮次状态`：agent 回复的思考/工具/用量（进行中的轮次还会画流式占位气泡）。
   * 与单聊共用 turn 事件流，见 `lib/room-turn-stream.ts`。
   */
  turnStates?: ReadonlyMap<string, TurnStreamState>;
  /** `batch_id → agent_id`：进行中轮次的作者（占位气泡显示头像与名字） */
  turnAgents?: ReadonlyMap<string, AgentId>;
  /** 显式恢复持久失败的一轮：父层弹确认（结果不确定）后重发原用户输入 */
  onRetryFailure?: (target: {
    content: string;
    batchId: string | null;
    failure: MessageFailure;
  }) => void;
  retryingFailure?: boolean;
  /** 覆盖失效时清除指定 agent 的模型覆盖，恢复跟随本地默认（群聊多 agent，按失败行目标传） */
  onResetModelOverride?: (agentId: AgentId) => void;
  /** 正在清除覆盖的 agent id；只有该 agent 的失败行显示「清除中…」并禁用 */
  resettingModelOverrideAgentId?: string | null;
  /** 清除覆盖失败；只有对应 agent 的失败行用 `role=alert` 显示 */
  resetModelOverrideError?: RoomModelResetError | null;
}

const EMPTY_TURN_STATES: ReadonlyMap<string, TurnStreamState> = new Map();
const EMPTY_TURN_AGENTS: ReadonlyMap<string, AgentId> = new Map();

function initials(label: string): string {
  return (label || "?").slice(0, 1);
}

/** 把 `@名字` 渲染成 chip，其余原样（不做 markdown，避免用户消息被格式化）。 */
function MentionText({ text, names }: { text: string; names: Map<string, string> }) {
  const list = useMemo(
    () => [...names.values()].filter(Boolean).sort((a, b) => b.length - a.length),
    [names],
  );
  if (list.length === 0) return <>{text}</>;
  const pattern = new RegExp(
    `(@(?:${[...list, "all", "所有人"].map((n) => n.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")).join("|")}))`,
    "g",
  );
  const parts = text.split(pattern);
  return (
    <>
      {parts.map((part, index) =>
        part.startsWith("@") ? (
          <span
            key={index}
            className="rounded bg-primary-foreground/25 px-1 py-0.5 text-primary-foreground"
          >
            {part}
          </span>
        ) : (
          <span key={index}>{part}</span>
        ),
      )}
    </>
  );
}

function QuoteBlock({
  reply,
  onClick,
}: {
  reply: ReplySnapshot;
  onClick?: () => void;
}) {
  return (
    <button
      type="button"
      onClick={onClick}
      className="mb-1.5 flex w-full max-w-md items-stretch gap-2 rounded-md border-l-2 border-primary/40 bg-muted/50 px-2 py-1 text-left"
    >
      <span className="min-w-0 flex-1">
        <span className="block text-[11px] font-medium text-muted-foreground">
          {reply.sender_name || "原消息"}
        </span>
        <span className="block truncate text-xs text-muted-foreground/90">
          {reply.recalled ? "原消息已撤回" : reply.content}
        </span>
      </span>
    </button>
  );
}

/**
 * digest 投递记录：只展示「这一轮聚合了哪几条」（作者 + 时间 + 可跳转），
 * 正文仍在原消息里，这里不复制。折叠态只留一行计数，避免占聊天流。
 */
function DigestActivity({
  message,
  names,
  byId,
  onJumpTo,
}: {
  message: RoomMessageItem;
  names: Map<string, string>;
  byId: Map<number, RoomMessageItem>;
  onJumpTo: (messageId: number) => void;
}) {
  const [open, setOpen] = useState(false);
  const rawIds = message.meta.message_ids;
  const messageIds = Array.isArray(rawIds)
    ? rawIds.filter((id): id is number => typeof id === "number")
    : [];
  const rawAgents = message.meta.agent_ids;
  const agentCount = Array.isArray(rawAgents) ? rawAgents.length : 0;

  const senderLabel = (item: RoomMessageItem) =>
    item.sender === "user"
      ? "我"
      : (item.sender_id && names.get(item.sender_id)) ?? `agent#${item.sender_id}`;

  return (
    <div className="py-1" data-message-id={message.id}>
      <div className="flex justify-center">
        <button
          type="button"
          className={cn("flex items-center gap-1.5 rounded-full bg-muted text-muted-foreground transition-colors hover:bg-muted/80", chipClass)}
          aria-expanded={open}
          onClick={() => setOpen((value) => !value)}
        >
          <CheckCheck className="size-3" />
          <span>已聚合 {messageIds.length} 条</span>
          <span aria-hidden>·</span>
          <span>{agentCount} 个 agent 已收到</span>
          <ChevronDown
            className={cn("size-3 transition-transform", open && "rotate-180")}
          />
        </button>
      </div>
      {open ? (
        <div className="mx-auto mt-1 w-fit max-w-[min(680px,92%)] space-y-0.5 rounded-md border bg-background/60 px-1.5 py-1">
          {messageIds.map((id, index) => {
            const item = byId.get(id);
            return (
              <Button
                key={id}
                type="button"
                variant="link"
                size="sm"
                className="h-5 gap-1.5 px-1 text-[11px] font-normal text-muted-foreground"
                disabled={!item}
                onClick={() => onJumpTo(id)}
              >
                <span className="w-3 text-right tabular-nums opacity-60">
                  {index + 1}
                </span>
                <span className="text-foreground/70">
                  {item ? senderLabel(item) : `#${id}`}
                </span>
                <span className="tabular-nums">
                  {item
                    ? formatBeijingTime(item.created_at, { seconds: true })
                    : "不在当前页"}
                </span>
              </Button>
            );
          })}
        </div>
      ) : null}
    </div>
  );
}

/** agent 显式 skip：显示「已跳过」而不是让用户以为掉消息了。 */
function NoopActivity({
  message,
  names,
}: {
  message: RoomMessageItem;
  names: Map<string, string>;
}) {
  const rawAgentId = message.meta.agent_id;
  const agentId =
    typeof rawAgentId === "string" ? rawAgentId : message.sender_id;
  const reason = typeof message.meta.reason === "string" ? message.meta.reason : "";
  return (
    <div
      id={`msg-${message.id}`}
      className="flex justify-center py-1"
      data-message-id={message.id}
    >
      <span className={cn("flex max-w-[min(680px,92%)] items-center gap-1.5 rounded-full border border-dashed text-muted-foreground", chipClass)}>
        <MinusCircle className="size-3 shrink-0" />
        <span className="shrink-0">{(agentId && names.get(agentId)) ?? `agent#${agentId}`} 已跳过</span>
        {reason ? (
          <span className="truncate opacity-70">· {reason}</span>
        ) : null}
      </span>
    </div>
  );
}

function MessageRow({
  message,
  names,
  byId,
  ownAgentIds,
  userId,
  highlighted,
  onReply,
  onRecall,
  recalling,
  onJumpTo,
  turnState,
  failure = null,
  onRetryFailure,
  retryingFailure = false,
  onResetModelOverride,
  resettingModelOverrideAgentId = null,
  resetModelOverrideError = null,
}: {
  message: RoomMessageItem;
  names: Map<string, string>;
  byId: Map<number, RoomMessageItem>;
  ownAgentIds: Set<string>;
  userId?: UserId | null;
  highlighted: boolean;
  onReply?: (message: RoomMessageItem) => void;
  onRecall?: (message: RoomMessageItem) => void;
  recalling?: boolean;
  onJumpTo: (messageId: number) => void;
  /** 这一轮的 turn 事件回放（思考 / 工具 / 用量）；没回放完或没有时为 undefined */
  turnState?: TurnStreamState;
  failure?: MessageFailure | null;
  onRetryFailure?: () => void;
  retryingFailure?: boolean;
  onResetModelOverride?: (agentId: AgentId) => void;
  resettingModelOverrideAgentId?: string | null;
  resetModelOverrideError?: RoomModelResetError | null;
}) {
  const isUser = message.sender === "user";
  const isSystem = message.sender === "system";
  const recalled = Boolean(message.recalled_at);
  // 只发附件时正文是占位符「[附件]」，不必再渲染一个空气泡
  const showText = !(
    message.content.trim() === "[附件]" && (message.attachments?.length ?? 0) > 0
  );
  const author =
    message.sender === "user"
      ? "我"
      : (message.sender_id && names.get(message.sender_id)) ?? `agent#${message.sender_id}`;
  // 与单聊同一个解析器：meta.blocks（后端物化）+ turn 事件流回放合并，开关口径一致。
  // 历史/刷新消息没有 turnState 时，用持久化正文与 partial/timed_out/failure 判成功收尾。
  const blocks = isUser || recalled ? [] : parseMessageBlocks(message.meta.blocks);
  const turnView = resolveTurnBlocks(
    blocks,
    !isUser && !recalled ? turnState : null,
    isUser || recalled
      ? undefined
      : {
          text: message.content,
          partial: message.meta.partial === true,
          timedOut: message.meta.timed_out === true,
          failure,
        },
  );

  if (isSystem) {
    if (message.meta.kind === ROOM_DIGEST_ACTIVITY) {
      return (
        <DigestActivity
          message={message}
          names={names}
          byId={byId}
          onJumpTo={onJumpTo}
        />
      );
    }
    if (message.meta.kind === ROOM_NOOP_ACTIVITY) {
      return <NoopActivity message={message} names={names} />;
    }
    return (
      <div
        id={`msg-${message.id}`}
        className="flex justify-center py-1"
        data-message-id={message.id}
      >
        <span className={cn("rounded-full bg-muted text-muted-foreground", chipClass)}>
          {message.content}
        </span>
      </div>
    );
  }

  if (failure) {
    const reset = roomModelResetProps(
      typeof message.sender_id === "string" ? message.sender_id : null,
      onResetModelOverride,
      resettingModelOverrideAgentId,
      resetModelOverrideError,
    );
    return (
      <div
        id={`msg-${message.id}`}
        data-message-id={message.id}
        className="rounded-lg px-2 py-1.5"
      >
        <TurnFailureRow
          failure={failure}
          stream={turnState}
          blocks={blocks}
          authorName={author}
          onRetry={onRetryFailure}
          retrying={retryingFailure}
          onResetModelOverride={reset.onResetModelOverride}
          resettingModelOverride={reset.resettingModelOverride}
          resetModelOverrideError={reset.resetModelOverrideError}
        />
      </div>
    );
  }

  // 撤回只认「自己发的」和「自己名下 agent 发的」；别人和他的 agent 没有入口
  const canRecall = canRecallMessage(
    {
      sender: message.sender,
      senderId: message.sender_id,
      createdAt: message.created_at,
      recalled,
    },
    { userId, ownAgentIds }
  );

  return (
    <div
      id={`msg-${message.id}`}
      data-message-id={message.id}
      className={cn(
        "group flex gap-2.5 rounded-lg px-2 py-1.5 transition-colors",
        isUser && "flex-row-reverse",
        highlighted && "bg-primary/10",
      )}
    >
      <Avatar className="mt-0.5 size-7 shrink-0">
        <AvatarFallback
          className={cn(
            "text-[11px]",
            isUser ? "bg-primary text-primary-foreground" : "bg-muted text-muted-foreground",
          )}
        >
          {initials(author)}
        </AvatarFallback>
      </Avatar>

      <div className={cn("min-w-0 max-w-[min(680px,84%)]", isUser && "items-end text-right tabular-nums")}>
        <div
          className={cn(
            "flex items-center gap-1.5 text-[11px] text-muted-foreground",
            isUser && "justify-end",
          )}
        >
          <span className="font-medium text-foreground/80">{author}</span>
          {message.meta.partial === true ? (
            <PartialMessageMarker timedOut={message.meta.timed_out === true} />
          ) : null}
          {!isUser && message.sender_id != null && ownAgentIds.has(message.sender_id) ? (
            <Badge variant="outline" className="h-4 px-1 text-[10px]">
              你的 agent
            </Badge>
          ) : null}
          <span>{formatMessageTime(message.created_at)}</span>
        </div>

        {message.reply_to ? (
          <div className={cn("mt-1 flex", isUser && "justify-end")}>
            <QuoteBlock
              reply={message.reply_to}
              onClick={() => onJumpTo(message.reply_to!.id)}
            />
          </div>
        ) : null}

        <TurnLead
          view={turnView}
          className="mt-1 flex w-full min-w-0 flex-col gap-1.5"
        />

        {recalled || showText ? (
          <div
            className={cn(
              "mt-1 rounded-xl px-3 py-2 text-sm leading-relaxed",
              isUser
                ? "bg-primary text-primary-foreground"
                : "bg-muted/70 text-foreground",
              recalled && "italic text-muted-foreground",
            )}
          >
            {recalled ? (
              <span className="text-xs">该消息已撤回</span>
            ) : isUser ? (
              <CollapsibleContent
                fadeClassName="from-primary"
                contentClassName="break-words whitespace-pre-wrap"
              >
                <MentionText text={message.content} names={names} />
              </CollapsibleContent>
            ) : (
              <AgentMessageContent content={message.content} fadeClassName="from-muted/70" />
            )}
          </div>
        ) : null}

        {!recalled ? (
          <AttachmentList
            items={message.attachments ?? []}
            className={cn("mt-1", isUser && "justify-end")}
          />
        ) : null}

        <TurnTrail
          view={turnView}
          className="mt-1 flex w-full min-w-0 flex-col gap-1"
        />

        {!recalled ? (
          <div
            className={cn(
              "mt-1 flex items-center gap-1 opacity-0 transition-opacity focus-within:opacity-100 group-hover:opacity-100 max-sm:opacity-100",
              isUser && "justify-end",
            )}
          >
            <Button
              type="button"
              variant="ghost"
              size="sm"
              className="h-6 px-1.5 text-[11px] text-muted-foreground"
              onClick={() => onReply?.(message)}
            >
              <CornerUpLeft className="size-3" />
              回复
            </Button>
            {canRecall ? (
              <Button
                type="button"
                variant="ghost"
                size="sm"
                className="h-6 px-1.5 text-[11px] text-muted-foreground"
                disabled={recalling}
                onClick={() => onRecall?.(message)}
              >
                {recalling ? (
                  <Loader2 className="size-3 animate-spin" />
                ) : (
                  <Trash2 className="size-3" />
                )}
                撤回
              </Button>
            ) : null}
          </div>
        ) : null}
      </div>
    </div>
  );
}

/**
 * 进行中的轮次：还没物化成消息的思考/工具/流式正文。
 *
 * 与 `MessageRow` 同一套视觉（头像 + 作者 + 气泡），但正文走 `AgentMessageContent`
 * 的流式模式；轮次 `done` 且消息落库后这里退场，改由消息行按同一份可见性规则
 * 决定直接显示过程（失败/中断/空答）或成功完成后隐藏过程。
 */
function RoomTurnBubble({
  name,
  agentId,
  stream,
  onResetModelOverride,
  resettingModelOverrideAgentId = null,
  resetModelOverrideError = null,
}: {
  name: string;
  agentId?: string | null;
  stream: TurnStreamState;
  onResetModelOverride?: (agentId: AgentId) => void;
  resettingModelOverrideAgentId?: string | null;
  resetModelOverrideError?: RoomModelResetError | null;
}) {
  const { showTools } = useChatDisplay();
  const { cards } = splitBlocks(stream.blocks);
  const running = stream.status === "streaming" || stream.status === "cancelling";
  const failed = stream.status === "error";
  const overrideInvalid = isModelOverrideInvalid(stream.failure);
  const reset = roomModelResetProps(
    agentId,
    onResetModelOverride,
    resettingModelOverrideAgentId,
    resetModelOverrideError,
  );
  const hasText = stream.text.trim().length > 0;
  const hasThinking = stream.thinking.trim().length > 0 || stream.thinkingRedacted;
  const visibleTools = showTools ? stream.tools.length : 0;
  const statusLabel =
    stream.status === "cancelling" ? "正在中断…" : (stream.progress ?? "正在处理…");

  return (
    <div className="flex gap-2.5 rounded-lg px-2 py-1.5" data-turn-live={stream.batchId ?? undefined}>
      <Avatar className="mt-0.5 size-7 shrink-0">
        <AvatarFallback className="bg-muted text-[11px] text-muted-foreground">
          {initials(name)}
        </AvatarFallback>
      </Avatar>

      <div className="flex min-w-0 max-w-[min(680px,84%)] flex-col items-start gap-1">
        <div className="flex flex-wrap items-center gap-1.5 text-[11px] text-muted-foreground">
          <span className="font-medium text-foreground/80">{name}</span>
          {running ? (
            <span
              className={cn(
                "flex items-center gap-1",
                stream.status === "cancelling" ? "text-amber-600" : "text-emerald-600",
              )}
            >
              <span className="size-1.5 animate-pulse rounded-full bg-current" />
              {statusLabel}
            </span>
          ) : null}
          {failed ? (
            <span className="text-destructive">
              {stream.cancelled ? "已中断" : "失败"}
            </span>
          ) : null}
        </div>

        <TurnLead
          view={resolveTurnBlocks([], stream)}
          className="flex w-full min-w-0 flex-col gap-1"
        />

        {hasText ? (
          <div className="mt-0.5 w-full rounded-xl bg-muted/70 px-3 py-2 text-sm leading-relaxed text-foreground">
            <AgentMessageContent
              content={stream.text}
              collapse={false}
              fadeClassName="from-muted/70"
            />
            {stream.status === "streaming" ? (
              <span className="ml-0.5 inline-block h-4 w-1.5 animate-pulse bg-emerald-500 align-middle" />
            ) : null}
          </div>
        ) : null}
        {failed ? (
          <div className="mt-0.5 flex w-full flex-col gap-1 rounded-xl border border-destructive/40 bg-muted/40 px-3 py-2 text-xs [overflow-wrap:anywhere]">
            <p className="text-destructive">
              {stream.error ?? "执行失败"}
            </p>
            {stream.failure ? (
              <p className="text-muted-foreground">
                错误类别：{failureCategoryLabel(stream.failure.code)}
              </p>
            ) : null}
            {overrideInvalid ? (
              <div className="flex flex-wrap items-center gap-1.5">
                {reset.onResetModelOverride ? (
                  <Button
                    type="button"
                    size="sm"
                    variant="outline"
                    className="h-6 gap-1 px-2 text-[11px]"
                    disabled={reset.resettingModelOverride}
                    onClick={reset.onResetModelOverride}
                  >
                    {reset.resettingModelOverride ? (
                      <Loader2 className="size-3 animate-spin" />
                    ) : (
                      <RotateCcw className="size-3" />
                    )}
                    {reset.resettingModelOverride ? "清除中…" : "恢复跟随本地默认"}
                  </Button>
                ) : null}
                {reset.resetModelOverrideError ? (
                  <span role="alert" className="text-[11px] text-destructive">
                    {reset.resetModelOverrideError}
                  </span>
                ) : null}
              </div>
            ) : stream.failure ? (
              <p className="text-amber-700 dark:text-amber-300">
                {failureRecoveryNotice(stream.failure)}
              </p>
            ) : null}
          </div>
        ) : null}
        {!failed && !hasText && running && !hasThinking && visibleTools === 0 ? (
          <div className="mt-0.5 flex items-center gap-1.5 text-xs text-muted-foreground">
            <span className="size-1.5 animate-pulse rounded-full bg-emerald-500" />
            <span>思考中…</span>
          </div>
        ) : null}

        {cards.length > 0 ? (
          <div className="w-full min-w-0">
            <BlockCards blocks={cards} />
          </div>
        ) : null}
        <UnknownEventRows events={stream.unknown} />
        <UsageLine usage={stream.usage} />
      </div>
    </div>
  );
}

/** 群聊消息流（`docs/chat-ui.md` §3.3）：新消息分隔线、引用块、撤回、悬停操作条。 */
export function RoomThread({
  messages,
  names,
  lastReadSeq,
  ownAgentIds = new Set(),
  userId,
  loading = false,
  error = null,
  onRetry,
  onReply,
  onRecall,
  recallingId,
  woken = [],
  turnStates = EMPTY_TURN_STATES,
  turnAgents = EMPTY_TURN_AGENTS,
  onRetryFailure,
  retryingFailure = false,
  onResetModelOverride,
  resettingModelOverrideAgentId = null,
  resetModelOverrideError = null,
}: RoomThreadProps) {
  const bottomRef = useRef<HTMLDivElement>(null);
  const scrollerRef = useRef<HTMLDivElement>(null);
  const [highlighted, setHighlighted] = useState<number | null>(null);
  // 分隔线位置在进房时定住，后续消息到达不移动
  const dividerId = useMemo(() => {
    const firstNew = messages.find((m) => m.id > lastReadSeq && m.sender !== "user");
    return firstNew?.id ?? null;
  }, [lastReadSeq, messages.length]);
  // digest 活动行按 id 找被聚合的消息（只读作者/时间，不搬正文）
  const byId = useMemo(
    () => new Map(messages.map((message) => [message.id, message])),
    [messages],
  );
  // 进行中的轮次：还没物化成消息（否则由消息行渲染，避免思考块重复出现）
  const materialized = useMemo(() => materializedBatchIds(messages), [messages]);
  const placeholders = useMemo(
    () => roomTurnPlaceholders(turnStates, materialized, turnAgents),
    [turnStates, materialized, turnAgents],
  );
  const streamSignature = useMemo(() => roomTurnSignature(turnStates), [turnStates]);
  const atBottomRef = useRef(true);

  useEffect(() => {
    const el = bottomRef.current;
    if (el) el.scrollIntoView({ block: "end" });
  }, [messages.length]);

  // 流式内容变化时只在「用户本来就在底部」跟着滚，往回翻历史时不抢滚动位置
  useEffect(() => {
    if (!streamSignature || !atBottomRef.current) return;
    bottomRef.current?.scrollIntoView({ block: "end" });
  }, [streamSignature]);

  const jumpTo = (messageId: number) => {
    const el = document.getElementById(`msg-${messageId}`);
    if (!el) return;
    el.scrollIntoView({ behavior: "smooth", block: "center" });
    setHighlighted(messageId);
    window.setTimeout(() => setHighlighted(null), 1500);
  };

  if (loading) {
    return (
      <div className="flex flex-1 items-center justify-center text-muted-foreground">
        <Loader2 className="size-5 animate-spin" />
      </div>
    );
  }

  if (error) {
    return (
      <ErrorState message={error} onRetry={onRetry} />
    );
  }

  if (messages.length === 0) {
    return (
      <div className="flex flex-1 flex-col items-center justify-center gap-1 px-6 text-center">
        <p className="text-sm font-medium">还没说过话</p>
      </div>
    );
  }

  return (
    <div
      ref={scrollerRef}
      className="flex-1 overflow-y-auto px-2 py-3 sm:px-4"
      data-chat-scroller
      onScroll={(event) => {
        const el = event.currentTarget;
        atBottomRef.current = el.scrollHeight - el.scrollTop - el.clientHeight < 80;
      }}
    >
      {woken.length > 0 ? (
        <div className="mb-2 flex justify-center">
          <span className={cn("rounded-full bg-primary/10 text-primary", chipClass)}>
            {woken.length} 个 agent 已接收，正在处理…
          </span>
        </div>
      ) : null}
      <div className="space-y-1">
        {messages.map((message, index) => {
          const failure =
            message.sender === "agent"
              ? parseMessageFailure(message.meta.failure)
              : null;
          const failurePrompt =
            failure && onRetryFailure
              ? originalPromptForFailure(messages, index)
              : null;
          return (
          <div key={message.id}>
            {message.id === dividerId ? (
              <div className="my-3 flex items-center gap-2 px-2">
                <span className="h-px flex-1 bg-border" />
                <span className="text-[11px] text-primary">以下为新消息</span>
                <span className="h-px flex-1 bg-border" />
              </div>
            ) : null}
            <MessageRow
              message={message}
              names={names}
              byId={byId}
              ownAgentIds={ownAgentIds}
              userId={userId}
              highlighted={highlighted === message.id}
              onReply={onReply}
              onRecall={onRecall}
              recalling={recallingId === message.id}
              onJumpTo={jumpTo}
              turnState={
                message.sender === "agent" && message.batch_id
                  ? turnStates.get(message.batch_id)
                  : undefined
              }
              failure={failure}
              onRetryFailure={
                failure && failurePrompt && onRetryFailure
                  ? () =>
                      onRetryFailure({
                        content: failurePrompt,
                        batchId: message.batch_id ?? null,
                        failure,
                      })
                  : undefined
              }
              retryingFailure={retryingFailure}
              onResetModelOverride={onResetModelOverride}
              resettingModelOverrideAgentId={resettingModelOverrideAgentId}
              resetModelOverrideError={resetModelOverrideError}
            />
          </div>
          );
        })}
        {placeholders.map(({ batchId, agentId, stream }) => (
          <RoomTurnBubble
            key={batchId}
            name={agentId ? (names.get(agentId) ?? `agent#${agentId}`) : "agent"}
            agentId={agentId}
            stream={stream}
            onResetModelOverride={onResetModelOverride}
            resettingModelOverrideAgentId={resettingModelOverrideAgentId}
            resetModelOverrideError={resetModelOverrideError}
          />
        ))}
      </div>
      <div ref={bottomRef} className="h-1" />
    </div>
  );
}
