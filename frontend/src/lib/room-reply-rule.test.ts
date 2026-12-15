/**
 * I28 回归：群头回复规则在手机上也说清「仅 @」/「免 @ + 时长」。
 *
 * 修复前规则 Badge 带 `hidden sm:inline-flex`，375 宽下整段信息消失，
 * 用户不知道 agent 什么时候会被唤醒。
 */
import assert from "node:assert/strict";
import test from "node:test";

import { replyRuleDescription, replyRuleLabel } from "./room-reply-rule.ts";

test("仅 @ 模式：标签就是「仅 @」，说明里点明只唤醒被 @ 的 agent", () => {
  assert.equal(replyRuleLabel("mention", 600), "仅 @");
  assert.match(replyRuleDescription("mention", 600), /仅显式 @/);
});

test("免 @ 模式：标签同时给「免 @」和摘要时长，不只剩一个图标", () => {
  assert.equal(replyRuleLabel("digest", 600), "免 @ · 10 分钟");
  assert.equal(replyRuleLabel("digest", 3600), "免 @ · 1 小时");
});

test("免 @ 说明：保留时长与「显式 @ 仍立即唤醒」两个关键事实", () => {
  const description = replyRuleDescription("digest", 3600);
  assert.match(description, /1 小时/);
  assert.match(description, /显式 @ 仍立即唤醒/);
});

test("未知档位不显示裸秒数以外的空标签", () => {
  assert.equal(replyRuleLabel("digest", 90), "免 @ · 90 秒");
});
