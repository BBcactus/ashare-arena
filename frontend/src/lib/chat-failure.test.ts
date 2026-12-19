/**
 * 持久失败消息与显式恢复的安全文案测试（纯函数，不碰 React / fetch）。
 */
import assert from "node:assert/strict";
import test from "node:test";

import {
  failureCategoryLabel,
  failureFromMessageMeta,
  failureRecoveryNotice,
  isModelOverrideInvalid,
  originalPromptForFailure,
  parseMessageFailure,
} from "./chat-failure.ts";

test("parseMessageFailure：保留错误类别、提交后不确定与可重试标记", () => {
  const failure = parseMessageFailure({
    message: "Insufficient Balance: quota exceeded",
    code: "quota",
    retryable: false,
    prompt_submitted: true,
    uncertain: true,
  });
  assert.ok(failure);
  assert.equal(failure.code, "quota");
  assert.equal(failure.reason, "Insufficient Balance: quota exceeded");
  assert.equal(failure.retryable, false);
  assert.equal(failure.prompt_submitted, true);
  assert.equal(failure.uncertain, true);
  assert.equal(failureCategoryLabel(failure.code), "额度不足");
  assert.match(failureRecoveryNotice(failure), /结果不确定/);
  assert.match(failureRecoveryNotice(failure), /不会自动重投/);
  assert.match(failureRecoveryNotice(failure), /可能重复执行/);
});

test("parseMessageFailure：提交前失败不冒充结果不确定；无原因/未知结构返回 null", () => {
  const pre = parseMessageFailure({
    message: "handshake failed",
    code: "protocol",
    prompt_submitted: false,
    uncertain: false,
  });
  assert.ok(pre);
  assert.equal(pre.prompt_submitted, false);
  assert.equal(pre.uncertain, false);
  assert.doesNotMatch(failureRecoveryNotice(pre), /结果不确定/);

  assert.equal(parseMessageFailure({ foo: 1 }), null);
  assert.equal(parseMessageFailure(null), null);
  assert.equal(parseMessageFailure("raw"), null);
  const codeOnly = parseMessageFailure({ message: "  ", code: "quota" });
  assert.equal(codeOnly?.reason, "执行失败");
});

test("model_override_invalid：识别失效覆盖并给可操作分类，不冒充普通协议错误", () => {
  const failure = parseMessageFailure({
    code: "model_override_invalid",
    message: "当前模型覆盖已失效，请在模型选择器重选或恢复跟随本地默认",
    prompt_submitted: false,
    uncertain: false,
  });
  assert.ok(failure);
  assert.equal(failureCategoryLabel(failure.code), "模型覆盖已失效");
  assert.equal(isModelOverrideInvalid(failure), true);
  assert.equal(failureCategoryLabel("protocol"), "协议错误");
  assert.equal(isModelOverrideInvalid(parseMessageFailure({ code: "protocol", message: "x" })), false);
  assert.equal(isModelOverrideInvalid(null), false);
});

test("failureFromMessageMeta：只读 meta.failure，不回退把普通 meta 当失败", () => {
  assert.equal(failureFromMessageMeta({ blocks: [] }), null);
  const failure = failureFromMessageMeta({
    failure: { code: "timeout", reason: "CLI 超时", timed_out: true },
  });
  assert.ok(failure);
  assert.equal(failure.code, "timeout");
  assert.equal(failure.timed_out, true);
  assert.equal(failureCategoryLabel(failure.code), "执行超时");
});

test("originalPromptForFailure：优先同 batch 的用户消息，其次最近前置提问，不重发附件占位", () => {
  const items = [
    { role: "user", content: "第一次提问", batch_id: "a" },
    { role: "agent", content: "本轮执行失败：quota", batch_id: "a" },
    { role: "user", content: "第二次提问", batch_id: "b" },
    { role: "agent", content: "本轮执行失败：quota", batch_id: "b" },
  ];
  assert.equal(originalPromptForFailure(items, 3), "第二次提问");
  assert.equal(originalPromptForFailure(items, 1), "第一次提问");

  const attachmentOnly = [
    { role: "user", content: "[附件]", batch_id: "c" },
    { role: "agent", content: "本轮执行失败：quota", batch_id: "c" },
  ];
  assert.equal(originalPromptForFailure(attachmentOnly, 1), null);
});
