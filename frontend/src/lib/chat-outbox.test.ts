import assert from "node:assert/strict";
import { test } from "node:test";

import {
  MERGED_SEPARATOR,
  MERGED_MESSAGE_OVERHEAD,
  QUEUE_COLLAPSED_COUNT,
  QUEUE_EXPANDED_MAX,
  addOutboxItem,
  buildQueueDisplay,
  buildServerQueueDisplay,
  decideDispatch,
  hasLocalPending,
  mergeServerQueueDisplay,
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
  type ServerQueueItemFact,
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

test("队列状态：只展示 waiting/sending/failed，sent 终态不进待发队列", () => {
  const rows = buildQueueDisplay([
    item("a", "第一条", { status: "waiting" }),
    item("b", "第二条", { status: "sending" }),
    item("c", "第三条", { status: "failed", error: "发送失败（HTTP 500）" }),
    item("d", "第四条", { status: "sent" }),
  ]);
  assert.deepEqual(
    rows.map((row) => [row.clientMessageId, row.status, row.label]),
    [
      ["a", "waiting", "待发送"],
      ["b", "sending", "发送中"],
      ["c", "failed", "发送失败"],
    ]
  );
  assert.equal(rows[1].canRemove, false);
  assert.equal(rows[2].canRetry, true);
  assert.equal(rows[2].error, "发送失败（HTTP 500）");
});

test("回归：历史未回复消息（sent + blocked 无回复）不会从历史反推成待发队列行", () => {
  // 复现形状：POST 已成功（历史里留下 client_message_id=cm-2164 的用户消息），
  // run blocked/failed 无 agent 回复，服务端持久队列活动项为空，本机 outbox 已让位。
  const historyClientMessageIds = new Set(["cm-2164"]);
  const localAfterReconcile = reconcileOutbox([], historyClientMessageIds);
  assert.deepEqual(
    mergeServerQueueDisplay(
      buildQueueDisplay(localAfterReconcile),
      []
    ),
    []
  );
  // 刷新时本机仍残留同 client_message_id 的旧项：先对账再展示，成帧即让位
  const staleLocal = [item("cm-2164", "嗨", { status: "waiting", createdAt: 1 })];
  const reconciled = reconcileOutbox(staleLocal, historyClientMessageIds);
  assert.deepEqual(reconciled, []);
  assert.deepEqual(
    mergeServerQueueDisplay(buildQueueDisplay(reconciled), []),
    []
  );
});

test("回归：服务端队列为空时，base 中任何非本机来源的行都不泄漏到面板", () => {
  const forged = [
    {
      ...item("ghost", "猜测的待发", { status: "waiting", createdAt: 1 }),
      clientMessageId: "ghost",
      id: "server:ghost",
      source: "server" as const,
      label: "已排队",
      canRetry: false,
      canRemove: false,
    },
  ];
  assert.deepEqual(mergeServerQueueDisplay(forged, []), []);
  // 只有真正未投递的本机项保留
  const local = buildQueueDisplay([item("pending-1", "真正未发", { createdAt: 2 })]);
  const merged = mergeServerQueueDisplay([...forged, ...local], []);
  assert.deepEqual(
    merged.map((row) => [row.id, row.source, row.label]),
    [["local:pending-1", "local", "待发送"]]
  );
});

test("同文不同 client_message_id 不互相吞并：本机与队列各按 ID 保留", () => {
  const localRows = buildQueueDisplay([
    item("cm-a", "同一句话", { createdAt: 1 }),
    item("cm-b", "同一句话", { createdAt: 2 }),
  ]);
  assert.deepEqual(
    localRows.map((row) => [row.clientMessageId, row.content]),
    [
      ["cm-a", "同一句话"],
      ["cm-b", "同一句话"],
    ]
  );
  const merged = mergeServerQueueDisplay(localRows, [
    serverItem(1, { client_message_id: "cm-server-a", content: "同一句话" }),
    serverItem(2, { client_message_id: "cm-server-b", content: "同一句话" }),
  ]);
  assert.deepEqual(
    merged.map((row) => [row.id, row.clientMessageId, row.content]),
    [
      ["server:queue:1", "cm-server-a", "同一句话"],
      ["server:queue:2", "cm-server-b", "同一句话"],
      ["local:cm-a", "cm-a", "同一句话"],
      ["local:cm-b", "cm-b", "同一句话"],
    ]
  );
  // 同 client_message_id 才让位服务端真相，不按正文去重
  const deduped = mergeServerQueueDisplay(
    buildQueueDisplay([item("cm-1", "同一句话", { createdAt: 1 })]),
    [serverItem(1, { client_message_id: "cm-1", content: "同一句话" })]
  );
  assert.deepEqual(
    deduped.map((row) => [row.id, row.source]),
    [["server:queue:1", "server"]]
  );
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

test("逐条模式：有 active turn / 上一条未对账或失败时不投下一条", () => {
  const base = {
    mode: "one-by-one" as const,
    paused: false,
    activeTurn: false,
    maxChars: 4000,
  };
  const waiting = [item("a", "一", { createdAt: 1 }), item("b", "二", { createdAt: 2 })];
  assert.deepEqual(decideDispatch([], base), { kind: "idle", reason: "empty" });
  assert.deepEqual(decideDispatch(waiting, { ...base, paused: true }), { kind: "idle", reason: "paused" });
  assert.deepEqual(decideDispatch(waiting, { ...base, activeTurn: true }), { kind: "idle", reason: "active-turn" });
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
  };
  // 已发送未对账与候选合入同一批：长度按「内容 + 空行分隔」计算
  assert.equal(
    mergedBatchChars(["abc", "de"]),
    3 + MERGED_MESSAGE_OVERHEAD + MERGED_SEPARATOR.length + 2 + MERGED_MESSAGE_OVERHEAD
  );
  const sent = item("a", "12345", { status: "sent", createdAt: 1 });
  const waiting = item("b", "67890", { status: "waiting", createdAt: 2 });
  const blocked = decideDispatch([sent, waiting], base);
  assert.equal(blocked.kind, "budget-blocked");
  if (blocked.kind === "budget-blocked") {
    assert.equal(blocked.item.id, "b");
    const pendingChars = mergedBatchChars(["12345"]);
    const wouldBeChars = mergedBatchChars(["12345", "67890"]);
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

function serverItem(
  id: number,
  patch: Partial<ServerQueueItemFact> = {}
): ServerQueueItemFact {
  return {
    id,
    agent_id: "agent-1",
    scope: "dm",
    room_id: null,
    status: "queued",
    mode: "one-by-one",
    content: `服务端消息 ${id}`,
    client_message_id: `cm-${id}`,
    chat_message_id: id,
    room_message_id: null,
    batch_id: `turn-cm-${id}`,
    dispatch_batch_id: null,
    event_id: null,
    origin: "human:agent-1",
    trace_id: null,
    attachments: [],
    error: null,
    attempts: 0,
    created_at: `2026-12-18T08:00:0${id}+08:00`,
    updated_at: `2026-12-18T08:00:0${id}+08:00`,
    sent_at: null,
    cancelled_at: null,
    claimed_at: null,
    can_cancel: true,
    can_retry: false,
    delivery: { deliverable: false, blocked_reason: "busy" },
    ...patch,
  };
}

test("服务端持久队列：queued/claimed/failed 真实状态与取消/重试能力，终态不占面板", () => {
  const rows = buildServerQueueDisplay([
    serverItem(1),
    serverItem(2, {
      status: "claimed",
      can_cancel: false,
      claimed_at: "2026-12-18T08:00:02+08:00",
    }),
    serverItem(3, {
      status: "failed",
      can_retry: true,
      error: { code: "chat.queue_merged_too_long", message: "合并批次超过上限" },
      attachments: [{ name: "成交明细.csv", kind: "file" }],
    }),
    serverItem(4, { status: "sent", can_cancel: false }),
    serverItem(5, { status: "cancelled", can_cancel: false }),
  ]);
  assert.deepEqual(
    rows.map((row) => [
      row.id,
      row.status,
      row.label,
      row.serverState,
      row.canRetry,
      row.canRemove,
    ]),
    [
      ["server:queue:1", "waiting", "已排队", "queued", false, true],
      ["server:queue:2", "waiting", "派发中", "claimed", false, false],
      ["server:queue:3", "failed", "发送失败", "failed", true, true],
    ]
  );
  // 仅真实 queued 项具备编辑与立即发送，claimed/failed 不提供
  assert.equal(rows[0].canEdit, true);
  assert.equal(rows[0].canPromote, true);
  assert.equal(rows[1].canEdit, false);
  assert.equal(rows[1].canPromote, false);
  assert.equal(rows[2].canEdit, false);
  assert.equal(rows[2].canPromote, false);
  assert.equal(rows[2].error, "合并批次超过上限");
  assert.deepEqual(rows[2].attachmentNames, ["成交明细.csv"]);
  // 不把排队/派发伪装成暂停、恢复或插话当前轮
  for (const row of rows) {
    assert.doesNotMatch(row.label, /暂停|恢复|插话|抢占/);
  }
});

test("队列状态切换：queued→claimed 收回编辑/提升；queued/claimed→sent/cancelled 离开面板；failed 保留错误与重试", () => {
  const queued = buildServerQueueDisplay([serverItem(1)]);
  assert.deepEqual(
    queued.map((row) => [row.serverState, row.canEdit, row.canPromote, row.canRetry]),
    [["queued", true, true, false]]
  );
  const claimed = buildServerQueueDisplay([
    serverItem(1, { status: "claimed", can_edit: false, can_promote: false, can_cancel: false }),
  ]);
  assert.deepEqual(
    claimed.map((row) => [row.serverState, row.canEdit, row.canPromote, row.canRetry, row.canRemove]),
    [["claimed", false, false, false, false]]
  );
  const failed = buildServerQueueDisplay([
    serverItem(1, {
      status: "failed",
      can_retry: true,
      can_cancel: true,
      error: { message: "派发超时" },
    }),
  ]);
  assert.deepEqual(
    failed.map((row) => [row.label, row.serverState, row.canEdit, row.canPromote, row.canRetry, row.error]),
    [["发送失败", "failed", false, false, true, "派发超时"]]
  );
  assert.deepEqual(
    buildServerQueueDisplay([
      serverItem(1, { status: "sent" }),
      serverItem(2, { status: "cancelled" }),
    ]),
    []
  );
  // 服务端显式标记不可编辑/不可提升时，即使 status 仍是 queued 也以服务端能力为准
  const locked = buildServerQueueDisplay([
    serverItem(3, { can_edit: false, can_promote: false }),
  ]);
  assert.equal(locked[0].canEdit, false);
  assert.equal(locked[0].canPromote, false);
  assert.equal(locked[0].status, "waiting");
});

test("逐条发送 + 服务端队列空时决定派发：历史无回复不会阻塞本机真正待发项", () => {
  const waiting = [item("new-1", "新消息", { createdAt: 1 })];
  // 旧逻辑靠 serverPending 猜测阻塞；现在只按本机项与 activeTurn 决策
  assert.deepEqual(
    decideDispatch(waiting, {
      mode: "one-by-one",
      paused: false,
      activeTurn: false,
      maxChars: 4000,
    }),
    { kind: "dispatch", item: waiting[0] }
  );
});

test("服务端队列合并：同 client_message_id 让位服务端真实状态，保留顺序与独立条目", () => {
  const localOnly = item("cm-local", "仅本机", {
    createdAt: Date.parse("2026-12-18T08:00:20+08:00"),
  });
  const localDuplicate = item("cm-1", "重复提交的本地项", { createdAt: 11 });
  const base = buildQueueDisplay([localDuplicate, localOnly]);
  const merged = mergeServerQueueDisplay(base, [
    serverItem(1),
    serverItem(2, { status: "failed", can_retry: true, error: { message: "超时" } }),
  ]);
  assert.deepEqual(
    merged.map((row) => [
      row.id,
      row.clientMessageId,
      row.source,
      row.label,
      row.serverState,
    ]),
    [
      ["server:queue:1", "cm-1", "server", "已排队", "queued"],
      ["server:queue:2", "cm-2", "server", "发送失败", "failed"],
      ["local:cm-local", "cm-local", "local", "待发送", undefined],
    ]
  );
  assert.equal(merged.filter((row) => row.clientMessageId === "cm-1").length, 1);
  assert.equal(merged.find((row) => row.clientMessageId === "cm-local")?.canRemove, true);
});

test("服务端队列合并：保留服务端优先顺序、编辑/提升能力，不按 createdAt 重排", () => {
  const base = buildQueueDisplay([
    item("cm-old", "本机旧项", { createdAt: 1 }),
    item("cm-3", "本地重复", { createdAt: 99 }),
  ]);
  const merged = mergeServerQueueDisplay(base, [
    serverItem(3, {
      content: "已提升",
      version: 4,
      priority_order: 1,
      can_edit: true,
      can_promote: false,
    }),
    serverItem(1, {
      content: "普通",
      version: 2,
      priority_order: null,
      can_edit: true,
      can_promote: true,
    }),
    serverItem(2, {
      content: "已派发",
      status: "claimed",
      priority_order: null,
      can_edit: false,
      can_promote: false,
      can_cancel: false,
    }),
    serverItem(4, {
      content: "已取消",
      status: "cancelled",
      can_cancel: false,
    }),
  ]);
  assert.deepEqual(
    merged.map((row) => [
      row.id,
      row.content,
      row.version,
      row.priorityOrder,
      row.isPriority,
      row.canEdit,
      row.canPromote,
      row.canRemove,
    ]),
    [
      ["server:queue:3", "已提升", 4, 1, true, true, false, true],
      ["server:queue:1", "普通", 2, null, false, true, true, true],
      ["server:queue:2", "已派发", 0, null, false, false, false, false],
      ["local:cm-old", "本机旧项", 0, null, false, true, false, true],
    ]
  );
});

test("服务端队列列表透传真实 delivery 闸门原因，供面板展示真实不可投递状态", () => {
  const rows = buildServerQueueDisplay([
    serverItem(1, {
      delivery: { deliverable: false, blocked_reason: "listener_offline" },
    }),
    serverItem(2, {
      priority_order: 1,
      delivery: { deliverable: false, blocked_reason: "agent_paused" },
    }),
    serverItem(3, {
      delivery: { deliverable: true, blocked_reason: null },
    }),
  ]);
  assert.deepEqual(
    rows.map((row) => row.delivery),
    [
      { deliverable: false, blocked_reason: "listener_offline" },
      { deliverable: false, blocked_reason: "agent_paused" },
      { deliverable: true, blocked_reason: null },
    ]
  );
});
