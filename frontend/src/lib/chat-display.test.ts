/**
 * 对话显示偏好 / 左侧栏折叠状态的回归测试。
 *
 * 纯函数，用 Node 内置 test runner（`npm test`），不依赖 DOM——localStorage 的读写
 * 留在组件里 try/catch，这里只测「原文 → 结构化状态」这一步。
 */
import assert from "node:assert/strict";
import { test } from "node:test";

import {
  CHAT_SIDEBAR_BREAKPOINT,
  DEFAULT_CHAT_DISPLAY,
  defaultSidebarExpanded,
  parseChatDisplayPrefs,
  parseSidebarExpanded,
  serializeChatDisplayPrefs,
  serializeSidebarExpanded,
} from "./chat-display.ts";

test("没存过：默认全显示、逐条排队（不能把内容藏没了）", () => {
  assert.deepEqual(parseChatDisplayPrefs(null), DEFAULT_CHAT_DISPLAY);
  assert.deepEqual(parseChatDisplayPrefs(undefined), DEFAULT_CHAT_DISPLAY);
  assert.deepEqual(parseChatDisplayPrefs(""), DEFAULT_CHAT_DISPLAY);
  assert.deepEqual(DEFAULT_CHAT_DISPLAY, {
    showTools: true,
    showThinking: true,
    showTokens: true,
    hideProcessOnEnd: false,
    queueMode: "one-by-one",
  });
});

test("正常存过：按存的读（包含 token 开关、完成后隐藏过程与排队模式）", () => {
  assert.deepEqual(
    parseChatDisplayPrefs(
      '{"showTools":false,"showThinking":true,"showTokens":false,"hideProcessOnEnd":true,"queueMode":"merged"}'
    ),
    {
      showTools: false,
      showThinking: true,
      showTokens: false,
      hideProcessOnEnd: true,
      queueMode: "merged",
    }
  );
});

test("坏数据（非法 JSON / 数组 / 标量）：整份回默认，不抛", () => {
  assert.deepEqual(parseChatDisplayPrefs("{oops"), DEFAULT_CHAT_DISPLAY);
  assert.deepEqual(parseChatDisplayPrefs("[true,false]"), DEFAULT_CHAT_DISPLAY);
  assert.deepEqual(parseChatDisplayPrefs('"x"'), DEFAULT_CHAT_DISPLAY);
  assert.deepEqual(parseChatDisplayPrefs("null"), DEFAULT_CHAT_DISPLAY);
});

test("缺字段 / 字段类型不对：逐字段回默认（旧版本只存过两个键也要能读）", () => {
  assert.deepEqual(parseChatDisplayPrefs('{"showTools":false}'), {
    showTools: false,
    showThinking: true,
    showTokens: true,
    hideProcessOnEnd: false,
    queueMode: "one-by-one",
  });
  assert.deepEqual(
    parseChatDisplayPrefs(
      '{"showTools":"no","showThinking":0,"showTokens":"yes","hideProcessOnEnd":"yes","queueMode":"burst"}'
    ),
    {
      showTools: true,
      showThinking: true,
      showTokens: true,
      hideProcessOnEnd: false,
      queueMode: "one-by-one",
    }
  );
  // 升级前存的数据没有 showTokens/hideProcessOnEnd/queueMode：token 保留可见（同群聊现状），
  // 完成后隐藏过程默认关闭（旧行为），模式默认逐条
  assert.deepEqual(
    parseChatDisplayPrefs('{"showTools":false,"showThinking":false}'),
    {
      showTools: false,
      showThinking: false,
      showTokens: true,
      hideProcessOnEnd: false,
      queueMode: "one-by-one",
    }
  );
});

test("序列化后能原样读回来（往返一致）", () => {
  const prefs = {
    showTools: false,
    showThinking: false,
    showTokens: false,
    hideProcessOnEnd: true,
    queueMode: "merged" as const,
  };
  assert.deepEqual(parseChatDisplayPrefs(serializeChatDisplayPrefs(prefs)), prefs);
});

test("左侧栏：宽屏默认展开、窄屏默认收起", () => {
  assert.equal(defaultSidebarExpanded(CHAT_SIDEBAR_BREAKPOINT), true);
  assert.equal(defaultSidebarExpanded(CHAT_SIDEBAR_BREAKPOINT - 1), false);
  assert.equal(defaultSidebarExpanded(1920), true);
  assert.equal(defaultSidebarExpanded(390), false);
});

test("左侧栏：没存过走断点默认，存过就以存的为准", () => {
  assert.equal(parseSidebarExpanded(null, 390), false);
  assert.equal(parseSidebarExpanded(null, 1440), true);
  // 用户在窄屏手动展开过：记住它，别再按断点收回去
  assert.equal(parseSidebarExpanded("1", 390), true);
  // 用户在宽屏手动收起过：同样记住
  assert.equal(parseSidebarExpanded("0", 1440), false);
  // 脏值退回断点默认
  assert.equal(parseSidebarExpanded("yes", 390), false);
  assert.equal(parseSidebarExpanded("yes", 1440), true);
});

test("左侧栏：序列化往返一致", () => {
  assert.equal(parseSidebarExpanded(serializeSidebarExpanded(false), 1440), false);
  assert.equal(parseSidebarExpanded(serializeSidebarExpanded(true), 390), true);
});
