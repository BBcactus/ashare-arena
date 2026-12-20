/**
 * 「完成后隐藏过程」的纯判定（不碰 React / DOM，可直接单测；`docs/chat-ui.md` §4.4）。
 *
 * 只有**完整成功收尾**的一轮（`done`、非失败/中断/超时/部分输出/取消请求，
 * 且有非空最终回答）在偏好开启时把思考过程与工具调用整块隐藏：不渲染任何过程
 * DOM，也不留「查看过程」展开入口，只剩最终回答与 TurnTrail（结构化卡片 / 未知事件 /
 * Token 用量）。运行中（streaming / cancelling）不受偏好影响，照常按全局开关实时显示。
 *
 * 失败 / blocked / 中断 / 超时 / 空答 / 结果不确定 / 显式恢复等非成功终态**永远显示
 * 过程**，偏好不能把它们盖掉（调用方通过 `completed: false` 表达）。
 *
 * 全局「显示思考过程 / 显示工具调用」开关照旧生效：关掉的项不算过程，也不会因偏好
 * 关闭而重新露出。历史消息（无 turnState）由调用方按正文/partial/timedOut/failure
 * 判定 `completed`，跨刷新后同一偏好对旧消息一致生效。
 */

export interface ProcessVisibilityInput {
  /** 用户显示偏好：完成后隐藏过程 */
  hideProcessOnEnd: boolean;
  /** 用户显示偏好：显示思考过程 */
  showThinking: boolean;
  /** 用户显示偏好：显示工具调用 */
  showTools: boolean;
  /** 这一轮是否完整成功收尾（见 `ResolvedTurnBlocks.completed`） */
  completed: boolean;
  thinkingText?: string | null;
  thinkingRedacted: boolean;
  toolCount: number;
}

export interface ProcessVisibility {
  /** 按显示开关，这一轮有可展示的思考内容 */
  hasThinking: boolean;
  /** 按显示开关，这一轮有可展示的工具调用 */
  hasTools: boolean;
  /** 至少有一项可展示的过程（思考或工具） */
  hasProcess: boolean;
  /** 偏好开启、这一轮完整成功收尾且确实有过程：过程整块不渲染（无 DOM、无展开入口） */
  hidden: boolean;
  /** 是否渲染思考块 */
  showThinkingBody: boolean;
  /** 是否渲染工具卡 */
  showToolBody: boolean;
}

export function resolveProcessVisibility(
  input: ProcessVisibilityInput
): ProcessVisibility {
  const hasThinking =
    input.showThinking &&
    (((input.thinkingText ?? "").trim().length > 0) || input.thinkingRedacted);
  const hasTools = input.showTools && input.toolCount > 0;
  const hasProcess = hasThinking || hasTools;
  const hidden = input.hideProcessOnEnd && input.completed && hasProcess;
  return {
    hasThinking,
    hasTools,
    hasProcess,
    hidden,
    showThinkingBody: hasThinking && !hidden,
    showToolBody: hasTools && !hidden,
  };
}

/**
 * 进行中轮次是否显示「空等待」占位（三点 + 文案）。
 *
 * DM `StreamingBubble` 与群聊 `RoomTurnBubble` 共用同一判定：
 * - 没有正文、没失败、没有未知事件，且仍在 running 才考虑；
 * - 过程开关开着且确实有可展示的思考/工具块时，过程块自己就是反馈，不叠占位；
 * - 过程被关掉（或暂时没过程）时必须保留占位，不能让用户对着空气等
 *   （item 563：群聊关掉思考/工具后曾经完全空白）。
 */
export function resolveLiveWaitFeedback(input: {
  running: boolean;
  failed: boolean;
  hasText: boolean;
  unknownCount: number;
  visibility: Pick<
    ProcessVisibility,
    "hasProcess" | "hidden" | "showThinkingBody" | "showToolBody"
  >;
}): boolean {
  const { running, failed, hasText, unknownCount, visibility } = input;
  if (!running || failed || hasText || unknownCount > 0) return false;
  return !(
    visibility.hasProcess &&
    !visibility.hidden &&
    (visibility.showThinkingBody || visibility.showToolBody)
  );
}
