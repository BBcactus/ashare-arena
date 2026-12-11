/**
 * 后台「进入下一状态」的纯函数用例（item 108 P2-07）。
 *
 * 钉住：未结算时不给 finished/archived；结算后照常顺向流转。
 */
import assert from "node:assert/strict";
import test from "node:test";

import { nextTransition } from "./admin-contest-transition.ts";

test("未结算时不提供「已结束/已归档」入口", () => {
  assert.equal(nextTransition("settling", null), null);
  assert.equal(nextTransition("finished", null), null);
  assert.equal(nextTransition("finished", undefined), null);
});

test("结算后照常顺向流转", () => {
  assert.equal(nextTransition("settling", "2026-12-11T15:30:00+08:00"), "finished");
  assert.equal(nextTransition("finished", "2026-12-11T15:30:00+08:00"), "archived");
});

test("与结算无关的流转不受影响", () => {
  assert.equal(nextTransition("draft", null), "published");
  assert.equal(nextTransition("published", null), "applying");
  assert.equal(nextTransition("applying", null), "running");
  assert.equal(nextTransition("running", null), "settling");
  assert.equal(nextTransition("archived", null), null);
  assert.equal(nextTransition("cancelled", null), null);
});
