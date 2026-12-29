import assert from "node:assert/strict";
import test from "node:test";

import {
  DIGEST_STATUS_LABEL,
  RECALL_REDACTED_TEXT,
  RECALL_ROLE_LABEL,
  recallBody,
  recallLineLabel,
  recallMessageRef,
} from "./session-recall-display.ts";

test("把内部会话线换成用户能懂的标签", () => {
  assert.equal(recallLineLabel(""), "私聊");
  assert.equal(recallLineLabel("room:42"), "群聊（房间 #42）");
  assert.equal(recallLineLabel("alpha"), "会话");
  assert.equal(recallMessageRef(123), "消息 #123");
});

test("撤回消息只给占位，不展示正文", () => {
  assert.equal(recallBody("我答应满仓", true), RECALL_REDACTED_TEXT);
  assert.ok(!recallBody("我答应满仓", true).includes("满仓"));
  assert.equal(recallBody("可见原话", false), "可见原话");
  assert.equal(recallBody(null, false), "");
});

test("双方角色与摘要状态没有内部英文", () => {
  assert.deepEqual(RECALL_ROLE_LABEL, { user: "用户", agent: "它" });
  assert.equal(DIGEST_STATUS_LABEL.superseded, "已被替代");
  assert.ok(DIGEST_STATUS_LABEL.outdated.includes("历史"));
  assert.ok(!Object.values(DIGEST_STATUS_LABEL).join("").match(/active|outdated/));
});
