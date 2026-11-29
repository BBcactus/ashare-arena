import { fixtureId } from "./test-identity.ts";
/**
 * `calendar-cards.ts` 的零依赖单测（Node 原生 `node:test` + type stripping）。
 *
 * 跑法：`cd frontend && node --test src/lib/calendar-cards.test.ts`
 * 项目没有 vitest，这两个函数是纯函数，没必要为此引一套测试框架。
 */
import assert from "node:assert/strict";
import test from "node:test";

import type { CalendarEntry } from "@/lib/calendar-api";
import {
  cardOf,
  groupCalendarEntries,
  summarizeEntryText,
  truncateText,
} from "./calendar-cards.ts";

function entry(
  kind: CalendarEntry["kind"],
  id: string,
  title = "标题",
): CalendarEntry {
  return {
    kind,
    id,
    title,
    at: "2026-11-23T09:00:00+08:00",
    status: null,
    agent_id: fixtureId(1),
    agent_name: "agent",
    source: "test",
    created_by: null,
  };
}

test("cardOf：议程与唤醒只认后端 kind，不按 agenda: 前缀猜", () => {
  // 节律唤醒的 entry_id 也是 agenda:，但 kind 已经是 wake（item 125）。
  assert.equal(cardOf(entry("wake", "agenda:12")), "wake");
  assert.equal(cardOf(entry("wake", "run:9")), "wake");
  assert.equal(cardOf(entry("agenda", "agenda:13")), "agenda");
  assert.equal(cardOf(entry("plan", "plan:2026-11-24-x")), "plan");
  assert.equal(cardOf(entry("note", "note:7")), "note");
});

test("groupCalendarEntries：计划→日记→日程→唤醒→备忘，空组不出现", () => {
  const groups = groupCalendarEntries([
    entry("note", "note:1"),
    entry("wake", "run:2"),
    entry("wake", "agenda:3"),
    entry("agenda", "agenda:4"),
    entry("plan", "plan:a"),
  ]);

  assert.deepEqual(
    groups.map((group) => group.key),
    ["plan", "note", "agenda", "wake"],
  );
  assert.deepEqual(
    groups[2].entries.map((item) => item.id),
    ["agenda:4"],
  );
  // 同组保持后端时间序：run:2 在 agenda:3 前。
  assert.deepEqual(
    groups[3].entries.map((item) => item.id),
    ["run:2", "agenda:3"],
  );
});

test("groupCalendarEntries：同组保持时间序（后端已排序，不再打乱）", () => {
  const groups = groupCalendarEntries([
    entry("note", "note:1"),
    entry("note", "note:2"),
    entry("note", "note:3"),
  ]);
  assert.deepEqual(
    groups[0].entries.map((item) => item.id),
    ["note:1", "note:2", "note:3"],
  );
});

test("truncateText：短文本原样、长文本截断加省略号、压平空白", () => {
  assert.equal(truncateText("abc", 5), "abc");
  assert.equal(truncateText("abcdefgh", 5), "abcde…");
  assert.equal(truncateText("  多行\n文本  测试  ", 50), "多行 文本 测试");
  assert.equal(truncateText("任何内容", 0), "");
});

test("summarizeEntryText：短标题不生成摘要", () => {
  const text = summarizeEntryText("盘面结构");
  assert.deepEqual(text, {
    headline: "盘面结构",
    summary: "",
    hasMore: false,
    full: "盘面结构",
  });
});

test("summarizeEntryText：标题 + 摘要拼接后覆盖全文，不重复", () => {
  const raw = "甲".repeat(100);
  const text = summarizeEntryText(raw);

  assert.equal(text.headline.length, 30);
  assert.equal(text.summary, `${"甲".repeat(70)}`);
  assert.equal(text.headline + text.summary, raw);
  assert.equal(text.hasMore, false);
});

test("summarizeEntryText：超长正文只留 100 字摘要并提示查看全文", () => {
  const raw = "乙".repeat(400);
  const text = summarizeEntryText(raw);

  assert.equal(text.headline.length, 30);
  assert.equal(text.summary.length, 101); // 100 字 + 省略号
  assert.ok(text.summary.endsWith("…"));
  assert.equal(text.hasMore, true);
  assert.equal(text.full.length, 400);
});

test("summarizeEntryText：标题优先切在句读上，full 保留原样", () => {
  const raw =
    "第一句话写得比较长一些讲完了。后面继续补充说明不做停顿也没有标点符号还有更多内容";
  const text = summarizeEntryText(raw);

  assert.equal(text.headline, "第一句话写得比较长一些讲完了。");
  assert.ok(text.summary.startsWith("后面继续补充"));
  assert.equal(text.full, raw);

  const multiline = summarizeEntryText(`第一行内容\n第二行内容${"续".repeat(40)}`);
  assert.ok(multiline.full.includes("\n"));
});
