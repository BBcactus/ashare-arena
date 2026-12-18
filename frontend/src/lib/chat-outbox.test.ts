import assert from "node:assert/strict";
import { test } from "node:test";

import {
  MERGED_SEPARATOR,
  MERGED_MESSAGE_OVERHEAD,
  QUEUE_COLLAPSED_COUNT,
  QUEUE_EXPANDED_MAX,
  addOutboxItem,
  buildQueueDisplay,
  decideDispatch,
  hasLocalPending,
  mergedBatchChars,
  newOutboxItem,
  outboxStorageKey,
  parseOutbox,
  reconcileOutbox,
  removeOutboxItem,
  retryOutboxItem,
  serializeOutbox,
  sliceQueue,
  type OutboxItem,
  type ServerPendingItem,
} from "./chat-outbox.ts";

function item(
  id: string,
  content: string,
  patch: Partial<OutboxItem> = {}
): OutboxItem {
  return {
    id,
    content,
    attachments: [],
    createdAt: 1,
    status: "waiting",
    ...patch,
  };
}

test("队列状态：waiting/sending/failed/sent/removed 显式文案", () => {
  const rows = buildQueueDisplay(
    [
      item("a", "第一条", { status: "waiting" }),
      item("b", "第二条", { status: "sending" }),
      item("c", "第三条", { status: "failed", error: "发送失败（HTTP 500）" }),
      item("d", "第四条", { status: "sent" }),
    ],
    []
  );
  assert.deepEqual(
    rows.map((row) => [row.clientMessageId, row.status, row.label]),
    [
      ["a", "waiting", "待发送"],
      ["b", "sending", "发送中"],
      ["c", "failed", "发送失败"],
      ["d", "sent", "已发送"],
    ]
  );
  assert.equal(rows[1].canRemove, false);
  assert.equal(rows[2].canRetry, true);
  assert.equal(rows[2].error, "发送失败（HTTP 500）");
});

test("队列展示：服务端已落库 pending 只读、同 client_message_id 以服务端为准不重复", () => {
  const server: ServerPendingItem[] = [
    { clientMessageId: "a", content: "第一条", createdAt: 2 },
    { clientMessageId: "s", content: "服务端排队", createdAt: 3 },
  ];
  const rows = buildQueueDisplay(
    [item("a", "第一条", { createdAt: 1 }), item("b", "本机", { createdAt: 4 })],
    server
  );
  assert.deepEqual(
    rows.map((row) => [row.clientMessageId, row.source, row.label]),
    [
      ["a", "server", "已排队"],
      ["s", "server", "已排队"],
      ["b", "local", "待发送"],
    ]
  );
  const serverRow = rows.find((row) => row.clientMessageId === "a")!;
  assert.equal(serverRow.canRetry, false);
  assert.equal(serverRow.canRemove, false);
  // 服务端行能定位到原消息，用于移除/重试按钮的 clientMessageId
  const localRow = rows.find((row) => row.source === "local")!;
  assert.equal(localRow.id, "local:b");
});

test("折叠：默认最新 3 条，展开最多 10 条，其余明确计数不丢", () => {
  const items = Array.from({ length: 12 }, (_, index) => item(`q${index}`, `消息 ${index}`, { createdAt: index }));
  const collapsed = sliceQueue(items, false);
  assert.equal(QUEUE_COLLAPSED_COUNT, 3);
  assert.equal(collapsed.total, 12);
  assert.equal(collapsed.hidden, 9);
  assert.deepEqual(collapsed.visible.map((row) => row.id), ["q9", "q10", "q11"]);

  const expanded = sliceQueue(items, true);
  assert.equal(QUEUE_EXPANDED_MAX, 10);
  assert.equal(expanded.total, 12);
  assert.equal(expanded.hidden, 2);
  assert.deepEqual(
    expanded.visible.map((row) => row.id),
    ["q2", "q3", "q4", "q5", "q6", "q7", "q8", "q9", "q10", "q11"]
  );
});

test("入队：同 id 不重复入队；移除 sending 项无效；重试只把 failed 放回 waiting", () => {
  const first = newOutboxItem({ id: "c1", content: "一", createdAt: 1 });
  const added = addOutboxItem([], first);
  assert.equal(addOutboxItem(added, first).length, 1);

  const withSending = addOutboxItem(added, item("c2", "二", { status: "sending", createdAt: 2 }));
  assert.equal(removeOutboxItem(withSending, "c2").length, 2);
  assert.equal(removeOutboxItem(withSending, "c1").length, 1);

  const failed = [item("c1", "一", { status: "failed", error: "失败" })];
  const retried = retryOutboxItem(failed, "c1");
  assert.equal(retried[0].status, "waiting");
  assert.equal(retried[0].error, undefined);
  // sent/sending 不被 retry 重复投递
  assert.equal(retryOutboxItem([item("c2", "二", { status: "sending" })], "c2")[0].status, "sending");
});

test("刷新恢复：sending/sent 归一 waiting 后先对账，failed 与错误提示保留", () => {
  const raw = serializeOutbox({
    paused: true,
    items: [
      item("sending-id", "发送中的", { status: "sending", createdAt: 1 }),
      item("sent-id", "已成功的", { status: "sent", createdAt: 2 }),
      item("failed-id", "失败的", { status: "failed", error: "发送失败（HTTP 500）", createdAt: 3 }),
    ],
  });
  const parsed = parseOutbox(raw, 4000);
  assert.equal(parsed.paused, true);
  assert.deepEqual(
    parsed.items.map((row) => [row.id, row.status, row.error]),
    [
      ["sending-id", "waiting", undefined],
      ["sent-id", "waiting", undefined],
      ["failed-id", "failed", "发送失败（HTTP 500）"],
    ]
  );
  // 对账：服务端已有同 client_message_id 的项让位（服务端幂等，不重复发）
  const reconciled = reconcileOutbox(parsed.items, new Set(["sent-id"]));
  assert.deepEqual(reconciled.map((row) => row.id), ["sending-id", "failed-id"]);
});

test("持久化容错：坏 JSON / 脏项不炸，重复 id 去重，历史超限项标 failed 不静默丢", () => {
  assert.deepEqual(parseOutbox("{oops"), { items: [], paused: false });
  assert.deepEqual(parseOutbox("null"), { items: [], paused: false });
  const parsed = parseOutbox(
    JSON.stringify({
      paused: false,
      items: [
        { id: "dup", content: "一", createdAt: 1, status: "waiting" },
        { id: "dup", content: "重复", createdAt: 2, status: "waiting" },
        null,
        { id: "", content: "无 id", createdAt: 3, status: "waiting" },
        { id: "blank", content: "   ", createdAt: 4, status: "waiting" },
        { id: "long", content: "汉".repeat(11), createdAt: 5, status: "waiting" },
        { id: "attach", content: "", createdAt: 6, status: "failed", error: "失败", attachments: [{ storage_key: "k", name: "a.png", size_bytes: 1, mime: "image/png", kind: "image" }] },
      ],
    }),
    10
  );
  assert.deepEqual(parsed.items.map((row) => row.id), ["dup", "long", "attach"]);
  const long = parsed.items.find((row) => row.id === "long")!;
  assert.equal(long.status, "failed");
  assert.match(long.error ?? "", /已超出 1 字（上限 10 字）/);
});

test("逐条模式：有 active turn / 服务端 pending / 上一条未对账或失败时不投下一条", () => {
  const base = {
    mode: "one-by-one" as const,
    paused: false,
    activeTurn: false,
    maxChars: 4000,
    serverPending: [],
  };
  const waiting = [item("a", "一", { createdAt: 1 }), item("b", "二", { createdAt: 2 })];
  assert.deepEqual(decideDispatch([], base), { kind: "idle", reason: "empty" });
  assert.deepEqual(decideDispatch(waiting, { ...base, paused: true }), { kind: "idle", reason: "paused" });
  assert.deepEqual(decideDispatch(waiting, { ...base, activeTurn: true }), { kind: "idle", reason: "active-turn" });
  assert.deepEqual(
    decideDispatch(waiting, {
      ...base,
      serverPending: [{ clientMessageId: "p", content: "pending", createdAt: 1 }],
    }),
    { kind: "idle", reason: "server-pending" }
  );
  assert.deepEqual(
    decideDispatch([waiting[0], item("b", "二", { status: "sent" })], base),
    { kind: "idle", reason: "awaiting-reconcile" }
  );
  assert.deepEqual(
    decideDispatch([item("a", "一", { status: "failed" }), waiting[1]], base),
    { kind: "idle", reason: "failed-earlier" }
  );
  assert.deepEqual(decideDispatch(waiting, base), { kind: "dispatch", item: waiting[0] });
});

test("逐条模式：超限项标 length-error，不被静默截断也不越过它发后面的", () => {
  const items = [
    item("a", "a".repeat(4001), { createdAt: 1 }),
    item("b", "后面的正常消息", { createdAt: 2 }),
  ];
  const decision = decideDispatch(items, {
    mode: "one-by-one",
    paused: false,
    activeTurn: false,
    maxChars: 4000,
    serverPending: [],
  });
  assert.equal(decision.kind, "length-error");
  if (decision.kind === "length-error") {
    assert.equal(decision.item.id, "a");
    assert.equal(decision.message, "已超出 1 字（上限 4000 字）");
  }
});

test("合并模式：只合并未投递/未答项，预算按字符上限算，超了留队不截断", () => {
  const base = {
    mode: "merged" as const,
    paused: false,
    activeTurn: false,
    maxChars: 10,
    serverPending: [],
  };
  // 已发送未对账与候选合入同一批：长度按「内容 + 空行分隔」计算
  assert.equal(
    mergedBatchChars(["abc", "de"]),
    3 + MERGED_MESSAGE_OVERHEAD + MERGED_SEPARATOR.length + 2 + MERGED_MESSAGE_OVERHEAD
  );
  const sent = item("a", "12345", { status: "sent", createdAt: 1 });
  const waiting = item("b", "67890", { status: "waiting", createdAt: 2 });
  const blocked = decideDispatch([sent, waiting], {
    ...base,
    serverPending: [{ clientMessageId: "p", content: "xyz", createdAt: 1 }],
  });
  assert.equal(blocked.kind, "budget-blocked");
  if (blocked.kind === "budget-blocked") {
    assert.equal(blocked.item.id, "b");
    const pendingChars = mergedBatchChars(["xyz", "12345"]);
    const wouldBeChars = mergedBatchChars(["xyz", "12345", "67890"]);
    assert.equal(blocked.pendingChars, pendingChars);
    assert.equal(blocked.wouldBeChars, wouldBeChars);
  }

  // 预算够：允许在当前轮运行时继续投成同一批（listener 下一轮合并）
  const fits = decideDispatch([waiting], { ...base, activeTurn: true });
  assert.equal(fits.kind, "dispatch");
  if (fits.kind === "dispatch") assert.equal(fits.item.id, "b");

  // failed 仍按提交顺序挡住后面
  assert.deepEqual(
    decideDispatch([item("a", "x", { status: "failed" }), waiting], base),
    { kind: "idle", reason: "failed-earlier" }
  );
  // 群聊调用方强制 one-by-one：合并模式不套用到群聊
  assert.equal(hasLocalPending([waiting, sent]), true);
  assert.equal(hasLocalPending([sent]), false);
});

test("localStorage key 按会话隔离（DM / 群聊互不串）", () => {
  assert.equal(outboxStorageKey("dm", "agent-1"), "ashare.chat.outbox.dm.agent-1");
  assert.equal(outboxStorageKey("room", 42), "ashare.chat.outbox.room.42");
});
