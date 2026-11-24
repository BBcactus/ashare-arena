/**
 * 活动流的筛选与归属口径（item 158）。
 *
 * 聚合视图最容易错的两处：切 agent 时把分类筛选清掉、以及详情面板拿错 agent
 * 去查 trace（`/events/*` 是 agent 通道，查别人的一定 404）。
 */
import assert from "node:assert/strict";
import test from "node:test";

import {
  ALL_AGENTS,
  agentFilterOptions,
  agentFilterValue,
  filterActivity,
  itemAgentId,
  itemAgentLabel,
} from "./activity-feed.ts";
import type { MyActivityItem } from "./activity-feed.ts";

function item(
  at: string,
  overrides: Partial<MyActivityItem> = {},
): MyActivityItem {
  return {
    kind: "note",
    category: "memory",
    at,
    title: `笔记 ${at}`,
    detail: {},
    agent_id: 1,
    agent_name: "稳妥一号",
    ...overrides,
  };
}

const items: MyActivityItem[] = [
  item("2026-11-24T11:00:00+08:00", { agent_id: 2, agent_name: "激进二号" }),
  item("2026-11-24T10:00:00+08:00", {
    agent_id: 1,
    category: "market",
    title: "被唤醒 · 600000 涨停",
  }),
  item("2026-11-24T09:30:00+08:00", { agent_id: 1, category: "trade" }),
];

test("filterActivity 不动顺序，只收窄", () => {
  assert.deepEqual(
    filterActivity(items, { category: "all", agentId: null }).map((entry) => entry.at),
    [
      "2026-11-24T11:00:00+08:00",
      "2026-11-24T10:00:00+08:00",
      "2026-11-24T09:30:00+08:00",
    ],
  );
});

test("filterActivity 按分类筛选", () => {
  assert.deepEqual(
    filterActivity(items, { category: "market" }).map((entry) => entry.title),
    ["被唤醒 · 600000 涨停"],
  );
});

test("filterActivity 按 agent 筛选", () => {
  assert.deepEqual(
    filterActivity(items, { agentId: 1 }).map((entry) => entry.at),
    ["2026-11-24T10:00:00+08:00", "2026-11-24T09:30:00+08:00"],
  );
});

test("filterActivity 两个维度叠加，不互相清空", () => {
  assert.deepEqual(
    filterActivity(items, { category: "trade", agentId: 1 }).map((entry) => entry.at),
    ["2026-11-24T09:30:00+08:00"],
  );
  assert.deepEqual(filterActivity(items, { category: "trade", agentId: 2 }), []);
});

test("itemAgentId 聚合视图用条目自身的 agent", () => {
  assert.equal(itemAgentId({ agent_id: 2 }, null), 2);
  assert.equal(itemAgentId({ agent_id: 2 }, 1), 2);
});

test("itemAgentId 单聊视图回落到面板的 agent", () => {
  assert.equal(itemAgentId({ agent_id: 7 }, null), 7);
  assert.equal(itemAgentId({ agent_id: null }, null), null);
});

test("itemAgentLabel 名字为空时退回 #id", () => {
  assert.equal(itemAgentLabel({ agent_id: 1, agent_name: "稳妥一号" }), "稳妥一号");
  assert.equal(itemAgentLabel({ agent_id: 1, agent_name: "  " }), "#1");
  assert.equal(itemAgentLabel({ agent_id: 1, agent_name: null }), "#1");
  assert.equal(itemAgentLabel({ agent_id: null, agent_name: null }), null);
});

test("agentFilterValue 只认正整数与 all", () => {
  assert.equal(agentFilterValue(ALL_AGENTS), null);
  assert.equal(agentFilterValue("12"), 12);
  assert.equal(agentFilterValue("0"), null);
  assert.equal(agentFilterValue("-3"), null);
  assert.equal(agentFilterValue("1.5"), null);
  assert.equal(agentFilterValue("abc"), null);
});

test("agentFilterOptions 带上每个 agent 的条数，没活动的也列", () => {
  const options = agentFilterOptions(
    [
      { id: 1, name: "稳妥一号" },
      { id: 2, name: "激进二号" },
      { id: 3, name: "空仓三号" },
    ],
    items,
  );
  assert.deepEqual(options, [
    { value: ALL_AGENTS, label: "全部 agent", count: null },
    { value: "1", label: "稳妥一号", count: 2 },
    { value: "2", label: "激进二号", count: 1 },
    { value: "3", label: "空仓三号", count: 0 },
  ]);
});
