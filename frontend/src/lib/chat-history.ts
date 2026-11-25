/**
 * 对话历史向上翻页的纯函数（item 223）。
 *
 * 首屏只拉最新一页（`INITIAL_PAGE_SIZE`）；滚到顶部才用 `before_id` 往前翻
 * `OLDER_PAGE_SIZE` 条。这里只放「怎么合并、什么时候该拉」，滚动保位与 DOM
 * 相关的逻辑在 `agent-chat.tsx`。
 */
import type { ChatMessage } from "./agent-types.ts";

/** 首屏条数 = 服务端 `/chat/messages` 的 limit 上限（50）。以前拉 200，那是读侧全量拉的场景。 */
export const INITIAL_PAGE_SIZE = 50;

/** 向上翻页每页条数：任务定的 25–50，取中间，和后端默认 30 一致。 */
export const OLDER_PAGE_SIZE = 30;

/** 距离顶部多少像素内触发加载（接近即预取，不用真的滚到 0）。 */
export const LOAD_OLDER_THRESHOLD_PX = 160;

/** 合并历史页与实时页：按 id 升序去重，同一 id 以最新拉到的服务端数据为准。 */
export function mergeChatHistory(
  older: ChatMessage[],
  live: ChatMessage[]
): ChatMessage[] {
  if (older.length === 0) return live;
  const byId = new Map<number, ChatMessage>();
  for (const message of older) byId.set(message.id, message);
  for (const message of live) byId.set(message.id, message);
  return [...byId.values()].sort((left, right) => left.id - right.id);
}

/** 最早一条服务端消息的 id：向上翻页的 `before_id` 游标（乐观消息没有 id，不算）。 */
export function oldestMessageId(items: ChatMessage[]): number | null {
  return items.length > 0 ? items[0]!.id : null;
}

/** 该不该触发向上加载：还有更早的、没有请求在飞、且已经滚到顶部附近。 */
export function shouldLoadOlder(input: {
  scrollTop: number;
  hasOlder: boolean;
  loading: boolean;
}): boolean {
  return (
    input.hasOlder &&
    !input.loading &&
    input.scrollTop <= LOAD_OLDER_THRESHOLD_PX
  );
}
