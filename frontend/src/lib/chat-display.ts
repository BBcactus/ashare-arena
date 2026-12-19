/**
 * 对话页的**显示偏好**（纯函数，不碰 React / DOM，可直接单测）。
 *
 * 两件事：
 * - 工具调用 / 思考过程 显隐：十几个工具卡平铺会把正文挤没，默认合并成一组，
 *   但组本身也得能关掉（`docs/chat-ui.md` §4.4）。
 * - 会话列表的折叠状态：宽屏默认展开、窄屏通过浮层打开，
 *   用户改过就记住。右侧活动栏是浮层，不占宽度，没有持久化状态。
 *
 * 存储走 localStorage（与 `app-layout.tsx` 的侧栏折叠、`dm-view.tsx` 的草稿同一习惯），
 * 读写都在调用方 try/catch——隐私模式下拿不到就用默认，不能因此白屏。
 */

export type QueueMode = "one-by-one" | "merged";

export interface ChatDisplayPrefs {
  /** 工具调用卡片是否显示 */
  showTools: boolean;
  /** 思考过程是否显示 */
  showThinking: boolean;
  /** Token 用量是否显示（默认保留当前群聊可见行为） */
  showTokens: boolean;
  /**
   * 完整成功收尾后隐藏过程（思考 + 工具调用），只留最终回答：
   * 默认关闭（保留旧行为）；运行中仍按思考/工具开关实时显示；失败 / 中断 /
   * blocked / 超时 / 空答 / 不确定等非成功终态永远显示过程，不被偏好掩盖。
   * 仅成功完成时整块移除过程 DOM 与展开入口。历史消息同用这份偏好。
   * 字段名沿用旧存储键，不新增重复开关。
   */
  hideProcessOnEnd: boolean;
  /** 排队模式：逐条（默认，每条独立一轮）/ 合并（单聊待发项合批） */
  queueMode: QueueMode;
}

export const CHAT_DISPLAY_STORAGE_KEY = "ashare.chat.display";

export const DEFAULT_QUEUE_MODE: QueueMode = "one-by-one";

/** 默认全显示：宁可多显示，也不能把内容藏没了自己还不知道。 */
export const DEFAULT_CHAT_DISPLAY: ChatDisplayPrefs = {
  showTools: true,
  showThinking: true,
  showTokens: true,
  hideProcessOnEnd: false,
  queueMode: DEFAULT_QUEUE_MODE,
};

function booleanOr(value: unknown, fallback: boolean): boolean {
  return typeof value === "boolean" ? value : fallback;
}

export function isQueueMode(value: unknown): value is QueueMode {
  return value === "one-by-one" || value === "merged";
}

/**
 * 从 localStorage 原文解析显示偏好。
 *
 * 坏数据（空串、非法 JSON、数组、缺字段）逐字段回默认：旧版本存过的 `{showTools:false}`
 * 也要能读，不能因为多了/少了一个键就整份丢弃。
 */
export function parseChatDisplayPrefs(
  raw: string | null | undefined
): ChatDisplayPrefs {
  if (!raw) return { ...DEFAULT_CHAT_DISPLAY };
  let parsed: unknown;
  try {
    parsed = JSON.parse(raw);
  } catch {
    return { ...DEFAULT_CHAT_DISPLAY };
  }
  if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
    return { ...DEFAULT_CHAT_DISPLAY };
  }
  const record = parsed as Record<string, unknown>;
  return {
    showTools: booleanOr(record.showTools, DEFAULT_CHAT_DISPLAY.showTools),
    showThinking: booleanOr(
      record.showThinking,
      DEFAULT_CHAT_DISPLAY.showThinking
    ),
    showTokens: booleanOr(record.showTokens, DEFAULT_CHAT_DISPLAY.showTokens),
    hideProcessOnEnd: booleanOr(
      record.hideProcessOnEnd,
      DEFAULT_CHAT_DISPLAY.hideProcessOnEnd
    ),
    queueMode: isQueueMode(record.queueMode)
      ? record.queueMode
      : DEFAULT_CHAT_DISPLAY.queueMode,
  };
}

export function serializeChatDisplayPrefs(prefs: ChatDisplayPrefs): string {
  return JSON.stringify({
    showTools: prefs.showTools,
    showThinking: prefs.showThinking,
    showTokens: prefs.showTokens,
    hideProcessOnEnd: prefs.hideProcessOnEnd,
    queueMode: prefs.queueMode,
  });
}

/* --------------------------------------------------------- 左侧栏折叠 */

export const CHAT_SIDEBAR_STORAGE_KEY = "ashare.chat.sidebar";

/** 与 `docs/chat-ui.md` §4.1 的断点一致：≥1024 才三栏常驻。 */
export const CHAT_SIDEBAR_BREAKPOINT = 1024;

/** 没存过时的默认：宽屏展开（三栏常驻），窄屏收起（把宽度让给正文）。 */
export function defaultSidebarExpanded(viewportWidth: number): boolean {
  return viewportWidth >= CHAT_SIDEBAR_BREAKPOINT;
}

/**
 * 解析左侧栏折叠状态：`"1"` 展开 / `"0"` 收起，其余（没存过、脏值）走断点默认。
 */
export function parseSidebarExpanded(
  raw: string | null | undefined,
  viewportWidth: number
): boolean {
  if (raw === "1") return true;
  if (raw === "0") return false;
  return defaultSidebarExpanded(viewportWidth);
}

export function serializeSidebarExpanded(expanded: boolean): string {
  return expanded ? "1" : "0";
}
