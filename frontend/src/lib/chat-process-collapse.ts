/**
 * 「结束后隐藏过程」的纯判定（不碰 React / DOM，可直接单测；`docs/chat-ui.md` §4.4）。
 *
 * 目标：开启后，轮次结束后把**思考过程**与**工具调用**折叠成一行紧凑的
 * 「查看过程 / 隐藏过程」按钮，只留正文（最终回答）；运行中不受影响，
 * 仍按「显示思考过程 / 显示工具调用」两个开关实时显示。失败 / 中断 / 没有最终
 * 输出时同样只折叠过程——状态与错误文案由气泡外壳渲染，不在这里接管。
 *
 * 过程折叠只影响「过程」本身：全局显示开关关掉的项不会被折叠按钮重新放出来
 * （没有内容可看就不给按钮）。历史消息（无 turnState）按 `running=false` 走同一规则，
 * 于是刷新/重开页面后当前用户偏好对旧消息一致生效。
 */

export interface ProcessVisibilityInput {
  /** 用户显示偏好：结束后隐藏过程 */
  hideProcessOnEnd: boolean;
  /** 用户显示偏好：显示思考过程 */
  showThinking: boolean;
  /** 用户显示偏好：显示工具调用 */
  showTools: boolean;
  /** 轮次是否仍在运行（streaming / cancelling）；已终态/历史消息为 false */
  running: boolean;
  thinkingText?: string | null;
  thinkingRedacted: boolean;
  toolCount: number;
  /** 当前这一轮的过程是否已被用户手动展开 */
  expanded: boolean;
}

export interface ProcessVisibility {
  /** 按显示开关，这一轮有可展示的思考内容 */
  hasThinking: boolean;
  /** 按显示开关，这一轮有可展示的工具调用 */
  hasTools: boolean;
  /** 至少有一项可展示的过程（思考或工具） */
  hasProcess: boolean;
  /** 是否应该渲染「查看过程 / 隐藏过程」折叠按钮（仅在结束后） */
  collapsible: boolean;
  /** 过程内容当前是否折叠隐藏（不挂载，长工具列表零渲染成本） */
  collapsed: boolean;
  /** 是否渲染思考块（考虑折叠） */
  showThinkingBody: boolean;
  /** 是否渲染工具卡（考虑折叠） */
  showToolBody: boolean;
  /** 折叠按钮文案；不可折叠时为 null */
  toggleLabel: string | null;
  /** 折叠时按钮旁的简短摘要；展开或不可折叠时为 null */
  summary: string | null;
}

export const PROCESS_EXPAND_LABEL = "查看过程";
export const PROCESS_COLLAPSE_LABEL = "隐藏过程";

function summaryOf(input: ProcessVisibilityInput, hasThinking: boolean, hasTools: boolean): string {
  const parts: string[] = [];
  if (hasThinking) {
    parts.push(
      input.thinkingRedacted
        ? "思考已隐藏"
        : `思考 ${(input.thinkingText ?? "").length} 字`
    );
  }
  if (hasTools) parts.push(`${input.toolCount} 个工具调用`);
  return parts.join(" · ");
}

export function resolveProcessVisibility(
  input: ProcessVisibilityInput
): ProcessVisibility {
  const hasThinking =
    input.showThinking &&
    (((input.thinkingText ?? "").trim().length > 0) || input.thinkingRedacted);
  const hasTools = input.showTools && input.toolCount > 0;
  const hasProcess = hasThinking || hasTools;
  // 运行中保持现状；只有结束后（终态 / 历史消息）才允许折叠
  const collapsible = input.hideProcessOnEnd && !input.running && hasProcess;
  const collapsed = collapsible && !input.expanded;
  return {
    hasThinking,
    hasTools,
    hasProcess,
    collapsible,
    collapsed,
    showThinkingBody: hasThinking && !collapsed,
    showToolBody: hasTools && !collapsed,
    toggleLabel: collapsible
      ? collapsed
        ? PROCESS_EXPAND_LABEL
        : PROCESS_COLLAPSE_LABEL
      : null,
    summary: collapsed ? summaryOf(input, hasThinking, hasTools) : null,
  };
}
