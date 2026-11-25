/**
 * 对话历史向上翻页的纯函数测试（item 223）。
 *
 * 关注两件事：1) 历史页与实时页合并后不能出现重复气泡、顺序必须按 id 升序；
 * 2) 触发条件在「还有更早 / 正在加载 / 已到顶」组合下只该触发一次。
 */
import assert from "node:assert/strict";
import test from "node:test";

import type { ChatMessage } from "./agent-types.ts";
import {
  LOAD_OLDER_THRESHOLD_PX,
  OLDER_PAGE_SIZE,
  mergeChatHistory,
  oldestMessageId,
  shouldLoadOlder,
} from "./chat-history.ts";

function message(id: number, content = `m${id}`): ChatMessage {
  return {
    id,
    role: "user",
    content,
    trace_id: null,
    meta: {},
    created_at: null,
  };
}

test("没有历史页时直接复用实时页数组（避免无谓重渲染）", () => {
  const live = [message(2), message(3)];
  assert.equal(mergeChatHistory([], live), live);
});

test("向上加载的页按 id 升序拼在实时页前面", () => {
  const merged = mergeChatHistory([message(1), message(2)], [message(3), message(4)]);
  assert.deepEqual(
    merged.map((item) => item.id),
    [1, 2, 3, 4]
  );
});

test("同一 id 只留一条，以实时页（最新服务端数据）为准", () => {
  const merged = mergeChatHistory(
    [message(1, "旧内容"), message(2, "旧内容")],
    [message(2, "新内容"), message(3)]
  );
  assert.deepEqual(
    merged.map((item) => item.id),
    [1, 2, 3]
  );
  assert.equal(merged[1]!.content, "新内容");
});

test("乱序输入也按 id 升序输出", () => {
  const merged = mergeChatHistory([message(4), message(1)], [message(3), message(2)]);
  assert.deepEqual(
    merged.map((item) => item.id),
    [1, 2, 3, 4]
  );
});

test("游标取最早一条服务端消息；空列表返回 null", () => {
  assert.equal(oldestMessageId([]), null);
  assert.equal(oldestMessageId([message(7), message(9)]), 7);
});

test("只有「还有更早 + 不在加载 + 滚到顶部附近」才触发", () => {
  assert.equal(
    shouldLoadOlder({ scrollTop: 0, hasOlder: true, loading: false }),
    true
  );
  assert.equal(
    shouldLoadOlder({
      scrollTop: LOAD_OLDER_THRESHOLD_PX,
      hasOlder: true,
      loading: false,
    }),
    true
  );
  assert.equal(
    shouldLoadOlder({
      scrollTop: LOAD_OLDER_THRESHOLD_PX + 1,
      hasOlder: true,
      loading: false,
    }),
    false
  );
  assert.equal(
    shouldLoadOlder({ scrollTop: 0, hasOlder: false, loading: false }),
    false
  );
  assert.equal(
    shouldLoadOlder({ scrollTop: 0, hasOlder: true, loading: true }),
    false
  );
});

test("每页 30 条，落在任务要求的 25–50 区间", () => {
  assert.equal(OLDER_PAGE_SIZE, 30);
  assert.ok(OLDER_PAGE_SIZE >= 25 && OLDER_PAGE_SIZE <= 50);
});
