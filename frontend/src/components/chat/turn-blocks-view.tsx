/**
 * DM / 群聊共用的轮次块解析与渲染段（思考、工具调用、卡片、未知事件、Token 用量）。
 *
 * 两边的外壳（DM 气泡 vs 群聊带头像/作者名/引用/操作条的消息行）可以不同，
 * 但「显示什么、按什么顺序、受哪个显示开关控制」只在这里定义一份：
 * `message.meta.blocks`（后端物化的思考/卡片）与 turn 事件流回放（思考/工具/卡片/用量）
 * 合并规则一致，避免私聊和群聊各写一套逐渐漂移。
 */
import type { MessageBlock } from "@/lib/agent-types";
import type { MessageFailure } from "@/lib/chat-failure";
import type { TurnStreamState } from "@/lib/turn-events";
import { resolveProcessVisibility } from "@/lib/chat-process-visibility";
import { useChatDisplay } from "@/components/chat/chat-display";
import {
  BlockCards,
  splitBlocks,
  ThinkingBlock,
  ToolCards,
  UnknownEventRows,
  UsageLine,
} from "@/components/chat/message-blocks";

export interface ResolvedTurnBlocks {
  thinking: string;
  thinkingRedacted: boolean;
  cards: ReturnType<typeof splitBlocks>["cards"];
  tools: TurnStreamState["tools"];
  unknown: TurnStreamState["unknown"];
  usage: TurnStreamState["usage"];
  running: boolean;
  /**
   * 是否「完整成功收尾」：`status=done`、无失败/中断/超时/部分输出/取消请求，
   * 且有非空最终回答。只有它为 true 时「完成后隐藏过程」偏好才会移除过程。
   */
  completed: boolean;
}

/** 持久化消息上下文：历史消息常常只有 `meta.blocks`，没有 turnState 可回放。 */
export interface TurnBlocksContext {
  /** 持久化正文（手机上刷新后 history 列表里的最终回答） */
  text?: string;
  /** `meta.partial`：超时/被停时保留的部分输出，不算成功收尾 */
  partial?: boolean;
  /** `meta.timed_out`：超时中断 */
  timedOut?: boolean;
  /** `meta.failure`：失败 / 中断 / blocked / 不确定 / 显式恢复都可追溯到这里 */
  failure?: MessageFailure | null;
  /**
   * 历史/已落库消息：完成/失败以持久化正文与 meta 为准，不把回放 turnState 的
   * 瞬态（SSE 重放卡在 streaming / error、旧错误流）当成这一轮的真实结局。
   * 否则切设置或切会话重新回放后，照样成功的老消息会被判 completed=false，
   * 「完成后隐藏过程」就只对最新消息生效（item 563）。
   */
  persisted?: boolean;
}

export function resolveTurnBlocks(
  blocks: readonly MessageBlock[] | null | undefined,
  turnState: TurnStreamState | null | undefined,
  context?: TurnBlocksContext
): ResolvedTurnBlocks {
  const metaSplit = splitBlocks([...(blocks ?? [])]);
  const state = turnState ?? null;
  const stateSplit = state ? splitBlocks(state.blocks) : null;
  const ctx = context ?? {};
  const ctxText = (ctx.text ?? "").trim();
  // 有事件流时以事件流正文为准；流式/终态文本缺失时回退到持久化正文（历史回放可能不全）
  const text = state ? state.text.trim() || ctxText : ctxText;
  const failed =
    ctx.failure != null ||
    (!ctx.persisted &&
      state != null &&
      (state.status === "error" ||
        state.failure != null ||
        state.cancelled ||
        state.timedOut ||
        state.cancelRequested ||
        state.partial));
  const completed =
    !failed &&
    ctx.partial !== true &&
    ctx.timedOut !== true &&
    (ctx.persisted
      ? text.length > 0
      : state
        ? state.status === "done" && text.length > 0
        : text.length > 0);
  return {
    thinking: state?.thinking || stateSplit?.thinking || metaSplit.thinking,
    thinkingRedacted: state?.thinkingRedacted === true,
    cards:
      stateSplit && stateSplit.cards.length > 0
        ? stateSplit.cards
        : metaSplit.cards,
    tools: state?.tools ?? [],
    unknown: state?.unknown ?? [],
    usage: state?.usage ?? null,
    running:
      state?.status === "streaming" || state?.status === "cancelling",
    completed,
  };
}

/** 读当前显示开关 + 本轮解析结果 → 统一过程可见性（DM / 群聊共用）。 */
export function useTurnProcessVisibility(view: ResolvedTurnBlocks) {
  const { hideProcessOnEnd, showThinking, showTools } = useChatDisplay();
  return resolveProcessVisibility({
    hideProcessOnEnd,
    showThinking,
    showTools,
    completed: view.completed,
    thinkingText: view.thinking,
    thinkingRedacted: view.thinkingRedacted,
    toolCount: view.tools.length,
  });
}

/**
 * 正文之前：思考 + 工具调用（各自读取显示开关）。
 *
 * 默认/运行中/非成功终态：直接显示过程（长工具列表实时可见）。仅当
 * `view.completed`（完整成功收尾）且用户开启「完成后隐藏过程」时，过程整块移除：
 * 不渲染思考/工具，也不留任何展开按钮——最终回答与 TurnTrail 由外壳负责。
 * 失败 / blocked / 中断 / 超时 / 空答 / 不确定 / 显式恢复都是 `completed=false`，
 * 偏好不能把它们盖掉。全局「显示思考 / 显示工具」开关始终优先。
 */
export function TurnLead({
  view,
  className,
}: {
  view: ResolvedTurnBlocks;
  className?: string;
}) {
  const { hideProcessOnEnd, showThinking, showTools } = useChatDisplay();
  const visibility = resolveProcessVisibility({
    hideProcessOnEnd,
    showThinking,
    showTools,
    completed: view.completed,
    thinkingText: view.thinking,
    thinkingRedacted: view.thinkingRedacted,
    toolCount: view.tools.length,
  });
  if (!visibility.hasProcess || visibility.hidden) return null;

  return (
    <div className={className}>
      {visibility.showThinkingBody ? (
        <ThinkingBlock
          text={view.thinking}
          streaming={view.running}
          redacted={view.thinkingRedacted}
        />
      ) : null}
      {visibility.showToolBody ? <ToolCards tools={view.tools} /> : null}
    </div>
  );
}

/** 正文之后：可渲染卡片 + 未知事件 + Token 用量（各自读取显示开关）。 */
export function TurnTrail({
  view,
  className,
}: {
  view: ResolvedTurnBlocks;
  className?: string;
}) {
  if (
    view.cards.length === 0 &&
    view.unknown.length === 0 &&
    view.usage === null
  ) {
    return null;
  }
  return (
    <div className={className}>
      <BlockCards blocks={view.cards} />
      <UnknownEventRows events={view.unknown} />
      <UsageLine usage={view.usage} />
    </div>
  );
}
