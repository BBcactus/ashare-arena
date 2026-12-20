/**
 * 对话时间线里「乐观待确认消息」的落位（纯函数，`chat-timeline-order.test.ts` 覆盖）。
 *
 * 现场（item 564）：连发 Q1、Q2、Q3 后，历史气泡按服务端 id 升序（= 发生顺序）渲染，
 * 而乐观 pending 旧写法无条件追加在所有历史 `items` 之后。若某条 agent 回复在
 * pending 发出后才落库（服务端行 id 更大、created_at 更晚），刷新后它排在 pending
 * **前面**，实时却把 pending 排在最后——两套顺序不一致。
 *
 * 口径：pending 按自己的发送时刻（`createdAt` 毫秒时间戳）插到第一条
 * 「created_at 晚于它」的服务端消息之前；没有 `createdAt` 的旧数据/测试保持
 * 追加在末尾。只用发送时刻与本机乐观时间比较，不做因果猜测（服务端仍按 id 升序）。
 */
import type { ChatMessage } from "./agent-types.ts";

export interface TimedPending {
  /** 本地创建待发项的时刻（毫秒）；旧持久化数据可能没有 */
  createdAt?: number;
}

/** 服务端消息的 created_at（ISO）是否严格晚于本地 pending 的发送时刻。 */
function itemIsAfter(
  item: Pick<ChatMessage, "created_at">,
  pendingAt: number
): boolean {
  const raw = item.created_at;
  if (!raw) return false;
  const at = Date.parse(raw);
  return Number.isFinite(at) && at > pendingAt;
}

/**
 * 返回与 `pending` 等长的插入下标数组：下标 i 表示 `pending[i]` 应插在
 * `items[i]` 之前；等于 `items.length` 表示追加在历史之后。
 * 多条 pending 保持原发送顺序（后面的不会插到前面去）。
 */
export function pendingInsertionIndexes<T extends TimedPending>(
  items: ReadonlyArray<Pick<ChatMessage, "created_at">>,
  pending: ReadonlyArray<T>
): number[] {
  const indexes: number[] = [];
  let start = 0;
  for (const turn of pending) {
    if (typeof turn.createdAt !== "number" || !Number.isFinite(turn.createdAt)) {
      indexes.push(items.length);
      start = items.length;
      continue;
    }
    let index = start;
    while (
      index < items.length &&
      !itemIsAfter(items[index]!, turn.createdAt)
    ) {
      index += 1;
    }
    indexes.push(index);
    start = index;
  }
  return indexes;
}
