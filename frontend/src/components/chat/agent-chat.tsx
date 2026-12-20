import type { AgentId, UserId } from "@/lib/identity-ids";
import {
  Fragment,
  useCallback,
  useEffect,
  useLayoutEffect,
  useRef,
} from "react";
import { Bot, Loader2, RotateCcw } from "lucide-react";

import {
  MessageBubble,
  MessageBubbleSkeleton,
  StreamingBubble,
  TurnFailureRow,
} from "@/components/chat/message-bubble";
import { Button } from "@/components/ui/button";
import type { OptimisticTurn, TurnStreamState } from "@/lib/agent-queries";
import {
  parseMessageBlocks,
  type ActiveTurnFact,
  type ChatMessage,
} from "@/lib/agent-types";
import { canRecallMessage } from "@/lib/chat-recall";
import { placeFailedTurn } from "@/lib/chat-failed-turn";
import {
  originalPromptForFailure,
  parseMessageFailure,
  type MessageFailure,
} from "@/lib/chat-failure";
import { shouldLoadOlder } from "@/lib/chat-history";
import { streamTail } from "@/lib/chat-stream-handover";
import { pendingInsertionIndexes } from "@/lib/chat-timeline-order";

export interface AgentChatProps {
  items: ChatMessage[];
  pending: OptimisticTurn[];
  stream: TurnStreamState;
  /** 服务端当前运行轮次：同 batch 命中才算已认领。 */
  activeTurn: ActiveTurnFact | null;
  /** 当前轮 batch：服务端还没物化 agent 气泡时用流式内容顶上 */
  activeBatchId: string | null;
  /**
   * 历史轮次回放（`batch_id → 状态`）：单聊/群聊共用 `/turns/{batch_id}/events`，
   * 已物化的 agent 消息据此渲染思考 / 工具调用 / Token 用量。
   */
  turnStates?: ReadonlyMap<string, TurnStreamState>;
  onRetry: (clientMessageId: string) => void;
  retrying?: boolean;
  /** 显式恢复持久失败的一轮：父层弹确认（结果不确定）后重发原用户输入 */
  onRetryFailure?: (target: {
    content: string;
    batchId: string | null;
    failure: MessageFailure;
  }) => void;
  retryingFailure?: boolean;
  /** 覆盖失效时的一键恢复：清除 selected_value，恢复跟随本地默认。 */
  onResetModelOverride?: () => void;
  resettingModelOverride?: boolean;
  resetModelOverrideError?: string | null;
  /** 当前用户 id：单聊里自己发的消息可撤 */
  userId?: UserId | null;
  /** 本会话 agent id：owner 可撤自己名下 agent 的消息；附件下载也按它取（群聊为 null） */
  ownAgentIds?: ReadonlySet<string>;
  /** 单聊附件属于哪个 agent（群聊不传）：附件下载是 agent 通道 */
  agentId?: AgentId | null;
  onRecall?: (message: ChatMessage) => void;
  recallingId?: number | null;
  /** 更早的消息还有没有（首屏 `has_more` 或上一页的 `has_more`） */
  hasOlder?: boolean;
  /** 上一页正在加载 */
  loadingOlder?: boolean;
  /** 上一页加载失败的原因；有值时顶部给重试入口 */
  olderError?: string | null;
  /** 触发加载上一页（滚到顶部附近时自动调用） */
  onLoadOlder?: () => void;
}

/** 对话列表：服务端历史 + 乐观消息 + 本轮实时事件流（自动滚底、顶部向上翻页）。 */
export function AgentChat({
  items,
  pending,
  stream,
  activeTurn,
  activeBatchId,
  turnStates,
  onRetry,
  retrying = false,
  onRetryFailure,
  retryingFailure = false,
  onResetModelOverride,
  resettingModelOverride = false,
  resetModelOverrideError = null,
  userId,
  ownAgentIds,
  agentId = null,
  onRecall,
  recallingId = null,
  hasOlder = false,
  loadingOlder = false,
  olderError = null,
  onLoadOlder,
}: AgentChatProps) {
  const bottomRef = useRef<HTMLDivElement>(null);
  const scrollerRef = useRef<HTMLElement | null>(null);
  // 向上翻页前的位置锚点：加载完后用 scrollHeight 差值把视口钉在原地
  const anchorRef = useRef<{
    firstId: number | null;
    height: number;
    top: number;
  } | null>(null);

  // 本轮 agent 气泡落库后就不再用流式内容（避免重复显示）
  const lastAgent = [...items].reverse().find((item) => item.role === "agent");
  const materialized =
    activeBatchId !== null && lastAgent?.batch_id === activeBatchId;
  // 流式气泡交棒给落库气泡的时机：**看数据不看状态**（`lib/chat-stream-handover.ts`）。
  // 旧写法在 `done` 那一刻就把气泡摘掉，而正文只存在于 `stream.text`（服务端多数轮次
  // 没有 delta），落库消息又要等 `/chat/messages` 下一跳——中间那段正文会整块消失。
  const tail = streamTail({
    activeBatchId,
    streamBatchId: stream.batchId,
    streamStatus: stream.status,
    hasContent:
      stream.text.trim().length > 0 ||
      stream.thinking.trim().length > 0 ||
      stream.thinkingRedacted ||
      stream.tools.length > 0 ||
      stream.blocks.length > 0 ||
      stream.unknown.length > 0,
    items,
  });
  // 换 batch 的那一帧 effect 还没重跑，stream 里还是上一轮的终态——按 batchId 认领，
  // 否则刚发出新消息会先闪一下旧错误
  const activeStream =
    tail.batchId !== null && tail.batchId === stream.batchId ? stream : null;
  const showStream = tail.visible && activeStream !== null;
  // 轮次已经结束（error）：流式气泡让位，折叠成一行历史 + 可展开的原始错误。
  // 位置按 batch_id 认领（挂在失败那一轮最后一条消息之后 = agent 气泡位），
  // 不再钉在列表末尾——否则失败后发新消息，它会掉到新消息下面。
  // 认领规则与回归用例见 `lib/chat-failed-turn.ts`。
  const failedTurn = placeFailedTurn({
    items,
    activeBatchId,
    streamBatchId: stream.batchId,
    streamStatus: stream.status,
    materialized,
  });
  const liveFailure =
    stream.status === "error"
      ? (stream.failure ??
        parseMessageFailure({
          message: stream.error,
          cancelled: stream.cancelled,
          timed_out: stream.timedOut,
        }))
      : null;
  const livePrompt =
    activeBatchId !== null
      ? (originalPromptForFailure(
          items,
          [...items].findIndex(
            (item) =>
              item.role === "user" && item.batch_id === activeBatchId,
          ),
        ) ?? null)
      : null;
  const requestLiveRetry =
    onRetryFailure && liveFailure && livePrompt
      ? () =>
          onRetryFailure({
            content: livePrompt,
            batchId: activeBatchId,
            failure: liveFailure,
          })
      : undefined;

  // 乐观待确认消息按创建时刻插进历史（而不是一律追加在末尾）：服务端回复若在
  // pending 发出后才落库，刷新后的 id 升序会把它排在 pending 后面，实时必须一致。
  const pendingAt = new Map<number, OptimisticTurn[]>();
  pendingInsertionIndexes(items, pending).forEach((index, turnIndex) => {
    const bucket = pendingAt.get(index);
    if (bucket) bucket.push(pending[turnIndex]!);
    else pendingAt.set(index, [pending[turnIndex]!]);
  });
  const renderPending = (turn: OptimisticTurn) => (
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
  );

  const firstId = items.length > 0 ? items[0]!.id : null;
  const newestId = items.length > 0 ? items[items.length - 1]!.id : null;
  // 用「最新一条 id」而不是 length：向上翻页会在前面插消息，length 一变就会滚到底
  const tailKey = `${newestId}:${pending.length}:${stream.text.length}:${stream.status}`;

  const requestOlder = useCallback(() => {
    if (!onLoadOlder || !hasOlder || loadingOlder) return;
    const scroller = scrollerRef.current;
    if (!scroller) return;
    anchorRef.current = {
      firstId,
      height: scroller.scrollHeight,
      top: scroller.scrollTop,
    };
    onLoadOlder();
  }, [firstId, hasOlder, loadingOlder, onLoadOlder]);

  // 滚动的是外层 TabsContent（列表自己不再开第二个滚动容器，否则滚不到底）
  useLayoutEffect(() => {
    const scroller = bottomRef.current?.closest<HTMLElement>(
      "[data-chat-scroller]",
    );
    if (scroller) scroller.scrollTop = scroller.scrollHeight;
  }, [tailKey]);

  // 历史页插到前面后补回 scrollHeight 差值：视口不动，不会跳回顶部再触发下一 页
  useLayoutEffect(() => {
    const scroller = scrollerRef.current;
    const anchor = anchorRef.current;
    if (!scroller || !anchor) return;
    if (anchor.firstId === firstId) {
      // 这一页没带来新消息（失败 / 去重后为空）：丢掉锚点，等下次再记
      if (!loadingOlder) anchorRef.current = null;
      return;
    }
    const delta = scroller.scrollHeight - anchor.height;
    if (delta > 0) scroller.scrollTop = anchor.top + delta;
    anchorRef.current = null;
  }, [firstId, loadingOlder]);

  // 顶部附近触发加载；滚到底部/中间不触发。失败后不再自动重试（否则每次
  // 失败都会因为 loadingOlder 翻转再触发一次），只留顶部的手动重试。
  useEffect(() => {
    const scroller = bottomRef.current?.closest<HTMLElement>(
      "[data-chat-scroller]",
    );
    if (!scroller) return;
    scrollerRef.current = scroller;
    const handleScroll = () => {
      if (olderError) return;
      if (
        shouldLoadOlder({
          scrollTop: scroller.scrollTop,
          hasOlder,
          loading: loadingOlder,
        })
      ) {
        requestOlder();
      }
    };
    scroller.addEventListener("scroll", handleScroll, { passive: true });
    // 首屏不足一屏（或刚好一屏）时滚不动，scroll 事件永远不会来：挂上就先探一次
    handleScroll();
    return () => scroller.removeEventListener("scroll", handleScroll);
  }, [hasOlder, loadingOlder, olderError, requestOlder]);

  if (
    items.length === 0 &&
    pending.length === 0 &&
    !showStream &&
    !failedTurn.visible
  ) {
    return (
      <div className="flex h-full flex-col items-center justify-center gap-2 px-6 text-center text-sm text-muted-foreground">
        <Bot className="size-8 opacity-40" />
        <p>还没有对话</p>
      </div>
    );
  }

  return (
    <div className="flex min-w-0 max-w-full flex-col gap-4 p-4">
      <div className="flex min-h-6 items-center justify-center text-[11px] text-muted-foreground">
        {loadingOlder ? (
          <span className="flex items-center gap-1.5">
            <Loader2 className="size-3 animate-spin" />
            加载更早的消息…
          </span>
        ) : olderError ? (
          <Button
            type="button"
            variant="ghost"
            size="sm"
            className="h-6 gap-1 px-1.5 text-[11px] font-normal"
            onClick={requestOlder}
          >
            <RotateCcw className="size-3" />
            加载失败，点击重试
          </Button>
        ) : hasOlder ? null : (
          <span>没有更早的消息了</span>
        )}
      </div>
      {items.map((message, index) => {
        const recalled = Boolean(message.recalled_at);
        const batchId = message.batch_id;
        const streamState =
          batchId && stream.batchId === batchId ? stream : null;
        const turnState =
          message.role === "agent"
            ? (streamState ??
              (batchId ? (turnStates?.get(batchId) ?? null) : null))
            : null;
        const failure =
          message.role === "agent"
            ? parseMessageFailure(message.meta?.failure)
            : null;
        const failurePrompt = failure
          ? originalPromptForFailure(items, index)
          : null;
        return (
          // 修复前：失败行不在 items 里，单独渲染在 items + pending 之后 →
          //   {items.map(...)}
          //   {pending.map(...)}
          //   {failedTurn && activeStream ? <TurnFailureRow .../> : null}
          // 修复后：跟着自己那一轮走，插在该轮最后一条消息之后（= agent 气泡位）——
          //   <Fragment key={message.id}>
          //     <MessageBubble .../>
          //     {failedTurn.visible && failedTurn.afterIndex === index ? <TurnFailureRow .../> : null}
          //   </Fragment>
          // Fragment 不产生 DOM，父级 flex gap-4 的间距照旧。
          <Fragment key={message.id}>
            {(pendingAt.get(index) ?? []).map(renderPending)}
            <MessageBubble
              role={message.role}
              content={message.content}
              createdAt={message.created_at}
              partial={message.meta?.partial === true}
              timedOut={message.meta?.timed_out === true}
              failure={failure}
              onRetryFailure={
                failure && failurePrompt && onRetryFailure
                  ? () =>
                      onRetryFailure({
                        content: failurePrompt,
                        batchId: batchId ?? null,
                        failure,
                      })
                  : undefined
              }
              retryingFailure={retryingFailure}
              onResetModelOverride={onResetModelOverride}
              resettingModelOverride={resettingModelOverride}
              resetModelOverrideError={resetModelOverrideError}
              blocks={parseMessageBlocks(message.meta?.blocks)}
              turnState={turnState}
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
                        ? (userId ?? null)
                        : (message.agent_id ?? null),
                    createdAt: message.created_at,
                    recalled,
                  },
                  { userId, ownAgentIds },
                )
              }
              recalling={recallingId === message.id}
              onRecall={onRecall ? () => onRecall(message) : undefined}
            />
            {failedTurn.visible && failedTurn.afterIndex === index ? (
              <TurnFailureRow
                stream={stream}
                failure={liveFailure}
                onRetry={requestLiveRetry}
                retrying={retryingFailure}
                onResetModelOverride={onResetModelOverride}
                resettingModelOverride={resettingModelOverride}
                resetModelOverrideError={resetModelOverrideError}
              />
            ) : null}
          </Fragment>
        );
      })}
      {(pendingAt.get(items.length) ?? []).map(renderPending)}
      {/* 规则唤醒轮（`/chat/active-turn` 派生）没有 user 消息可挂：退回列表末尾，
          这种轮次本来就在最下面，位置是对的 */}
      {failedTurn.visible && failedTurn.afterIndex < 0 ? (
        <TurnFailureRow
          stream={stream}
          failure={liveFailure}
          onRetry={requestLiveRetry}
          retrying={retryingFailure}
          onResetModelOverride={onResetModelOverride}
          resettingModelOverride={resettingModelOverride}
          resetModelOverrideError={resetModelOverrideError}
        />
      ) : null}
      {/* 流式气泡也钉在列表末尾，但不会错位：在线时 `running` 禁用发送
          （`input-bar.tsx` 的 `submit` 直接 return），正在跑的那一轮必然是最后一轮。
          失败行不同——轮次已经结束，用户紧接着就能发新消息，所以只有它按 batch_id
          认领位置（见 `lib/chat-failed-turn.ts`）。 */}
      {showStream && activeStream ? (
        // 按 batchId 重挂载：上一轮展开过的过程状态绝不能串到新一轮/下一个 batch
        <StreamingBubble
          key={activeStream.batchId ?? "active-stream"}
          stream={activeStream}
          activeTurn={activeTurn}
        />
      ) : null}
      <div ref={bottomRef} />
    </div>
  );
}

export function AgentChatSkeleton() {
  return <MessageBubbleSkeleton />;
}
