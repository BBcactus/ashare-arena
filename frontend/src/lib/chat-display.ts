/**
 * 对话页的**显示偏好**（纯函数，不碰 React / DOM，可直接单测）。
 *
 * 两件事：
 * - 工具调用 / 思考过程 显隐：十几个工具卡平铺会把正文挤没，默认合并成一组，
 *   但组本身也得能关掉（`docs/chat-ui.md` §4.4）。
 * - 右侧活动栏的折叠状态：宽屏默认展开、窄屏默认折叠，用户改过就记住。
 *
 * 存储走 localStorage（与 `app-layout.tsx` 的侧栏折叠、`dm-view.tsx` 的草稿同一习惯），
 * 读写都在调用方 try/catch——隐私模式下拿不到就用默认，不能因此白屏。
 */

export interface ChatDisplayPrefs {
  /** 工具调用卡片是否显示 */
  showTools: boolean;
  /** 思考过程是否显示 */
  showThinking: boolean;
}

export const CHAT_DISPLAY_STORAGE_KEY = "ashare.chat.display";

/** 默认全显示：宁可多显示，也不能把内容藏没了自己还不知道。 */
export const DEFAULT_CHAT_DISPLAY: ChatDisplayPrefs = {
  showTools: true,
  showThinking: true,
};

function booleanOr(value: unknown, fallback: boolean): boolean {
  return typeof value === "boolean" ? value : fallback;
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
  };
}

export function serializeChatDisplayPrefs(prefs: ChatDisplayPrefs): string {
  return JSON.stringify({
    showTools: prefs.showTools,
    showThinking: prefs.showThinking,
  });
}

/* ------------------------------------------------------- 右侧活动栏折叠 */

export const ACTIVITY_RAIL_STORAGE_KEY = "ashare.chat.activity-rail";

/** 与 `docs/chat-ui.md` §4.1 的三栏断点一致：≥1024 才三栏常驻。 */
export const ACTIVITY_RAIL_BREAKPOINT = 1024;

/** 没存过时的默认：宽屏展开（右栏常驻），窄屏折叠（把宽度让给正文）。 */
export function defaultActivityRailExpanded(viewportWidth: number): boolean {
  return viewportWidth >= ACTIVITY_RAIL_BREAKPOINT;
}

/**
 * 解析右活动栏折叠状态：`"1"` 展开 / `"0"` 折叠，其余（没存过、脏值）走断点默认。
 */
export function parseActivityRailExpanded(
  raw: string | null | undefined,
  viewportWidth: number
): boolean {
  if (raw === "1") return true;
  if (raw === "0") return false;
  return defaultActivityRailExpanded(viewportWidth);
}

export function serializeActivityRailExpanded(expanded: boolean): string {
  return expanded ? "1" : "0";
}
