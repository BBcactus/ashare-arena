/**
 * 对话显示偏好 / 右活动栏折叠状态的回归测试。
 *
 * 纯函数，用 Node 内置 test runner（`npm test`），不依赖 DOM——localStorage 的读写
 * 留在组件里 try/catch，这里只测「原文 → 结构化状态」这一步。
 */
import assert from "node:assert/strict";
import { test } from "node:test";

import {
  ACTIVITY_RAIL_BREAKPOINT,
  DEFAULT_CHAT_DISPLAY,
  defaultActivityRailExpanded,
  parseActivityRailExpanded,
  parseChatDisplayPrefs,
  serializeChatDisplayPrefs,
  serializeActivityRailExpanded,
} from "./chat-display.ts";

test("没存过：默认全显示（不能把内容藏没了）", () => {
  assert.deepEqual(parseChatDisplayPrefs(null), DEFAULT_CHAT_DISPLAY);
  assert.deepEqual(parseChatDisplayPrefs(undefined), DEFAULT_CHAT_DISPLAY);
  assert.deepEqual(parseChatDisplayPrefs(""), DEFAULT_CHAT_DISPLAY);
});

test("正常存过：按存的读", () => {
  assert.deepEqual(
    parseChatDisplayPrefs('{"showTools":false,"showThinking":true}'),
    { showTools: false, showThinking: true }
  );
});

test("坏数据（非法 JSON / 数组 / 标量）：整份回默认，不抛", () => {
  assert.deepEqual(parseChatDisplayPrefs("{oops"), DEFAULT_CHAT_DISPLAY);
  assert.deepEqual(parseChatDisplayPrefs("[true,false]"), DEFAULT_CHAT_DISPLAY);
  assert.deepEqual(parseChatDisplayPrefs('"x"'), DEFAULT_CHAT_DISPLAY);
  assert.deepEqual(parseChatDisplayPrefs("null"), DEFAULT_CHAT_DISPLAY);
});

test("缺字段 / 字段类型不对：逐字段回默认（旧版本只存过一个键也要能读）", () => {
  assert.deepEqual(parseChatDisplayPrefs('{"showTools":false}'), {
    showTools: false,
    showThinking: true,
  });
  assert.deepEqual(parseChatDisplayPrefs('{"showTools":"no","showThinking":0}'), {
    showTools: true,
    showThinking: true,
  });
});

test("序列化后能原样读回来（往返一致）", () => {
  const prefs = { showTools: false, showThinking: false };
  assert.deepEqual(parseChatDisplayPrefs(serializeChatDisplayPrefs(prefs)), prefs);
});

test("右活动栏：宽屏默认展开、窄屏默认折叠", () => {
  assert.equal(defaultActivityRailExpanded(ACTIVITY_RAIL_BREAKPOINT), true);
  assert.equal(defaultActivityRailExpanded(ACTIVITY_RAIL_BREAKPOINT - 1), false);
  assert.equal(defaultActivityRailExpanded(1920), true);
  assert.equal(defaultActivityRailExpanded(390), false);
});

test("右活动栏：没存过走断点默认，存过就以存的为准", () => {
  assert.equal(parseActivityRailExpanded(null, 390), false);
  assert.equal(parseActivityRailExpanded(null, 1440), true);
  // 用户在窄屏手动展开过：记住它，别再按断点收回去
  assert.equal(parseActivityRailExpanded("1", 390), true);
  // 用户在宽屏手动折叠过：同样记住
  assert.equal(parseActivityRailExpanded("0", 1440), false);
  // 脏值退回断点默认
  assert.equal(parseActivityRailExpanded("yes", 390), false);
  assert.equal(parseActivityRailExpanded("yes", 1440), true);
});

test("右活动栏：序列化往返一致", () => {
  assert.equal(parseActivityRailExpanded(serializeActivityRailExpanded(false), 1440), false);
  assert.equal(parseActivityRailExpanded(serializeActivityRailExpanded(true), 390), true);
});
