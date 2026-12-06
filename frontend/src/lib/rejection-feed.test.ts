/**
 * 拒单集中视图的提取口径。
 *
 * 两类错最容易漏：把非拒单事件也收进视图（key 冲突、统计虚高），以及
 * `rejection` 兼容段里的 code 被丢掉导致老事件整条消失。
 */
import assert from "node:assert/strict";
import test from "node:test";

import type { MyActivityItem } from "./activity-feed.ts";
import {
  REJECTION_EVENT_TYPE,
  filterRejections,
  rejectionOf,
  scopeCounts,
} from "./rejection-feed.ts";
import { fixtureId } from "./test-identity.ts";

function item(
  overrides: Partial<MyActivityItem> = {},
): MyActivityItem {
  return {
    kind: "event",
    category: "trade",
    at: "2026-12-01T10:00:00+08:00",
    title: "委托被拒",
    detail: {},
    agent_id: fixtureId(1),
    agent_name: "稳妥一号",
    event_id: 11,
    event_type: REJECTION_EVENT_TYPE,
    subject: { type: "stock", id: "600000" },
    ...overrides,
  };
}

function payload(overrides: Record<string, unknown> = {}) {
  return {
    account_id: "acc-1",
    agent_id: fixtureId(1),
    code: "600000",
    side: "buy",
    price: "10.5",
    qty: 100,
    reason_code: "risk.mandate.playbook",
    scope: "platform",
    message: "打法不在账户白名单内",
    origin: "agent",
    ...overrides,
  };
}

test("提取拒单：payload 顶层字段齐时直接映射", () => {
  const row = rejectionOf(item({ detail: { payload: payload() } }));
  assert.ok(row);
  assert.equal(row.reasonCode, "risk.mandate.playbook");
  assert.equal(row.scope, "platform");
  assert.equal(row.stockCode, "600000");
  assert.equal(row.side, "buy");
  assert.equal(row.qty, 100);
  assert.equal(row.price, "10.5");
  assert.equal(row.accountId, "acc-1");
  assert.equal(row.agentName, "稳妥一号");
  assert.equal(row.key, `${11}-${fixtureId(1)}`);
});

test("老事件回落到 payload.rejection 兼容段", () => {
  const row = rejectionOf(
    item({
      event_type: REJECTION_EVENT_TYPE,
      detail: {
        payload: {
          rejection: {
            code: "risk.bad_qty",
            scope: "market",
            message: "数量不是 100 的整数倍",
          },
        },
      },
    }),
  );
  assert.ok(row);
  assert.equal(row.reasonCode, "risk.bad_qty");
  assert.equal(row.scope, "market");
  assert.equal(row.message, "数量不是 100 的整数倍");
  // 缺 message 时显示拒因码，不留空。
});

test("非拒单事件与缺拒因码的事件都不进视图", () => {
  assert.equal(
    rejectionOf(item({ event_type: "trading.order_filled" })),
    null,
  );
  assert.equal(rejectionOf(item({ detail: { payload: {} } })), null);
});

test("缺 message 时用拒因码兜底，未知 scope 归为 unknown", () => {
  const row = rejectionOf(
    item({
      detail: {
        payload: payload({ message: undefined, scope: "weird" }),
      },
    }),
  );
  assert.ok(row);
  assert.equal(row.message, "risk.mandate.playbook");
  assert.equal(row.scope, "unknown");
});

test("筛选：agent 与层级可叠加，只改显示不改顺序", () => {
  const items = [
    item({
      event_id: 1,
      agent_id: fixtureId(1),
      detail: { payload: payload({ scope: "platform" }) },
    }),
    item({
      event_id: 2,
      agent_id: fixtureId(2),
      agent_name: "激进二号",
      detail: { payload: payload({ scope: "market", reason_code: "risk.bad_qty" }) },
    }),
    item({ event_id: 3, event_type: "trading.order_filled" }),
  ];

  assert.deepEqual(
    filterRejections(items).map((row) => row.eventId),
    [1, 2],
  );
  assert.deepEqual(
    filterRejections(items, { agentId: fixtureId(2) }).map((row) => row.eventId),
    [2],
  );
  assert.deepEqual(
    filterRejections(items, { scope: "platform" }).map((row) => row.eventId),
    [1],
  );
  // 两个条件同时命中：agent 2 没有 platform 拒单。
  assert.deepEqual(
    filterRejections(items, { agentId: fixtureId(2), scope: "platform" }),
    [],
  );
});

test("scopeCounts 覆盖四个层级（未知也计数）", () => {
  const rows = filterRejections([
    item({ event_id: 1, detail: { payload: payload({ scope: "platform" }) } }),
    item({ event_id: 2, detail: { payload: payload({ scope: "platform" }) } }),
    item({ event_id: 3, detail: { payload: payload({ scope: "broker" }) } }),
    item({ event_id: 4, detail: { payload: payload({ scope: "market" }) } }),
    item({ event_id: 5, detail: { payload: payload({ scope: undefined }) } }),
  ]);
  assert.deepEqual(scopeCounts(rows), {
    platform: 2,
    broker: 1,
    market: 1,
    unknown: 1,
  });
});
