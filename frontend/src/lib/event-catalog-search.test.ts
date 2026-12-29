/**
 * 事件类型检索：管理员按中文名 / 说明 / 分组能搜到类型，选中后仍按枚举 type 过滤。
 */
import assert from "node:assert/strict";
import { test } from "node:test";

import {
  EVENT_TYPES,
  eventTypeSearchKeywords,
  type EventTypeOption,
} from "./event-catalog.ts";

const LIMIT_UP: EventTypeOption = EVENT_TYPES.find(
  (option) => option.type === "market.limit_up"
)!;

test("关键词包含中文名、说明、分组与原始枚举", () => {
  const keywords = eventTypeSearchKeywords(LIMIT_UP);
  assert.deepEqual(keywords, [LIMIT_UP.label, LIMIT_UP.description, "market.limit_up", "行情"]);
  assert.ok(keywords.includes("涨停"));
  assert.ok(keywords.includes("行情"));
});

test("每个事件类型都能用中文名搜到", () => {
  for (const option of EVENT_TYPES) {
    const keywords = eventTypeSearchKeywords(option);
    assert.ok(keywords.includes(option.label), option.type);
    assert.ok(keywords.includes(option.description), option.type);
  }
});
