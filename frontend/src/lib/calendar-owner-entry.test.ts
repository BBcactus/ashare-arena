/**
 * `calendar-owner-entry.ts` 的零依赖单测（Node 原生 `node:test` + type stripping）。
 *
 * 跑法：`cd frontend && node --test src/lib/calendar-owner-entry.test.ts`
 */
import assert from "node:assert/strict";
import test from "node:test";

import {
  agendaIdOf,
  beijingIsoFromLocal,
  defaultOwnerLocal,
  isOwnerEntry,
  isWakeMuted,
  localDay,
  nextDay,
  validateOwnerEntry,
} from "./calendar-owner-entry.ts";

test("datetime-local 补 +08:00，不按浏览器时区换算", () => {
  assert.equal(beijingIsoFromLocal("2026-11-24T09:30"), "2026-11-24T09:30:00+08:00");
  assert.equal(localDay("2026-11-24T09:30"), "2026-11-24");
  assert.throws(() => beijingIsoFromLocal("2026-11-24 09:30"), /时间格式/);
  assert.throws(() => localDay(""), /时间格式/);
});

test("默认时间：选中那天 09:30，否则明天 09:30（跨月/跨年不靠系统时区）", () => {
  assert.equal(defaultOwnerLocal("2026-11-30", "2026-11-24"), "2026-11-30T09:30");
  assert.equal(defaultOwnerLocal(null, "2026-11-24"), "2026-11-25T09:30");
  assert.equal(nextDay("2026-11-30"), "2026-12-01");
  assert.equal(nextDay("2026-12-31"), "2027-01-01");
  assert.equal(nextDay("2028-02-28"), "2028-02-29");
});

test("条目 id 只认 agenda: 前缀", () => {
  assert.equal(agendaIdOf("agenda:12"), 12);
  assert.equal(agendaIdOf("plan:p1"), null);
  assert.equal(agendaIdOf("agenda:"), null);
  assert.equal(agendaIdOf("agenda:abc"), null);
});

test("来源判定：只有 owner: 开头的才归我删", () => {
  assert.equal(isOwnerEntry("owner:2"), true);
  assert.equal(isOwnerEntry("owner:2;nowake"), true);
  assert.equal(isOwnerEntry("agent:1"), false);
  assert.equal(isOwnerEntry(null), false);
  assert.equal(isWakeMuted("owner:2"), false);
  assert.equal(isWakeMuted("owner:2;nowake"), true);
  assert.equal(isWakeMuted("agent:1"), null);
});

test("提交前校验与服务端同口径", () => {
  assert.equal(validateOwnerEntry({ title: "  ", local: "2026-11-24T09:30" }), "写一句要它做什么");
  assert.match(
    validateOwnerEntry({ title: "标".repeat(41), local: "2026-11-24T09:30" }) ?? "",
    /最多 40 字/,
  );
  assert.match(
    validateOwnerEntry({
      title: "看竞价",
      body: "文".repeat(2001),
      local: "2026-11-24T09:30",
    }) ?? "",
    /最多 2000 字/,
  );
  assert.equal(validateOwnerEntry({ title: "看竞价", local: "明天" }), "时间格式不对");
  assert.equal(validateOwnerEntry({ title: "看竞价", local: "2026-11-24T09:30" }), null);
});
