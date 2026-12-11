/**
 * 自动执行开关的文案断言（Node 原生 `node:test` + type stripping）。
 *
 * 跑法：`cd frontend && node --test src/lib/autoexec.test.ts`
 * 语义（item 478/480 后）：开=平台唤醒与 owner 同权下单，只受账户 mandate 约束，
 * 没有授权档位；关=只提醒，手动指令仍可执行。
 */
import assert from "node:assert/strict";
import test from "node:test";

import {
  AUTOEXEC_OFF_HELP,
  AUTOEXEC_ON_HELP,
  autoexecBadgeLabel,
  autoexecHelpText,
} from "./autoexec.ts";

test("开：平台唤醒与 owner 同权下单，只受账户额度约束", () => {
  assert.equal(autoexecHelpText(true), AUTOEXEC_ON_HELP);
  assert.match(autoexecHelpText(true), /与你的指令同权，只受账户额度约束/);
  assert.doesNotMatch(autoexecHelpText(true), /L1\/L2|档位|每日/);
});

test("关：只提醒不下单，但手动指令仍可执行", () => {
  assert.equal(autoexecHelpText(false), AUTOEXEC_OFF_HELP);
  assert.match(autoexecHelpText(false), /手动让它动手仍可执行/);
});

test("徽章与开关同源，不出现第三种状态", () => {
  assert.equal(autoexecBadgeLabel(true), "开");
  assert.equal(autoexecBadgeLabel(false), "关");
});
