import assert from "node:assert/strict";
import test from "node:test";
import { pendingInsertionIndexes } from "./chat-timeline-order.ts";

const T = (iso: string) => ({ created_at: iso });

test("pending 插在它之后落库的回复之前：实时与刷新后的 id 升序一致", () => {
  // Q1(10:00:00) → A1 在 Q2 发出后(10:00:05)才落库
  const items = [T("2026-12-20T10:00:00+08:00"), T("2026-12-20T10:00:05+08:00")];
  const pending = [{ createdAt: Date.parse("2026-12-20T10:00:02+08:00") }];
  // 插在 idx=1（A1）之前：Q1, Q2(pending), A1
  assert.deepEqual(pendingInsertionIndexes(items, pending), [1]);
});

test("pending 之前的旧历史之后、更早的旧回复之前不会乱序", () => {
  const items = [
    T("2026-12-20T10:00:00+08:00"),
    T("2026-12-20T10:00:01+08:00"),
    T("2026-12-20T10:00:03+08:00"),
  ];
  const pending = [{ createdAt: Date.parse("2026-12-20T10:00:02+08:00") }];
  assert.deepEqual(pendingInsertionIndexes(items, pending), [2]);
});

test("多条 pending 保持发送顺序，并一起排在更晚落库的回复之前", () => {
  const items = [
    T("2026-12-20T10:00:00+08:00"),
    T("2026-12-20T10:00:08+08:00"),
  ];
  const pending = [
    { createdAt: Date.parse("2026-12-20T10:00:02+08:00") },
    { createdAt: Date.parse("2026-12-20T10:00:04+08:00") },
  ];
  // 两条都插在 idx=1 之前，输入顺序即显示顺序：Q1,Q2,Q3,A1
  assert.deepEqual(pendingInsertionIndexes(items, pending), [1, 1]);
});

test("pending 晚于全部历史时追加末尾；缺 createdAt 的旧数据也退回末尾", () => {
  const items = [T("2026-12-20T10:00:00+08:00")];
  assert.deepEqual(
    pendingInsertionIndexes(items, [
      { createdAt: Date.parse("2026-12-20T10:00:10+08:00") },
      {},
    ]),
    [1, 1]
  );
});

test("created_at 缺失/非法时不当成更晚，避免把 pending 顶到旧消息前面", () => {
  const items = [{ created_at: null }, T("not-a-date")] as Array<{
    created_at: string | null;
  }>;
  assert.deepEqual(
    pendingInsertionIndexes(items, [
      { createdAt: Date.parse("2026-12-20T10:00:10+08:00") },
    ]),
    [2]
  );
});
