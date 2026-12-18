/**
 * 「结束后隐藏过程」纯判定（`docs/chat-ui.md` §4.4）。
 *
 * 口径：默认关闭保留旧行为；运行中始终不折叠；结束后（终态 / 历史消息）折叠思考与
 * 工具调用，给单轮「查看过程 / 隐藏过程」按钮；全局显示开关关掉的项不因展开重新露出。
 */
import assert from "node:assert/strict";
import { test } from "node:test";

import {
  PROCESS_COLLAPSE_LABEL,
  PROCESS_EXPAND_LABEL,
  resolveProcessVisibility,
  type ProcessVisibilityInput,
} from "./chat-process-collapse.ts";

function input(overrides: Partial<ProcessVisibilityInput> = {}): ProcessVisibilityInput {
  return {
    hideProcessOnEnd: true,
    showThinking: true,
    showTools: true,
    running: false,
    thinkingText: "先看行情再决定",
    thinkingRedacted: false,
    toolCount: 2,
    expanded: false,
    ...overrides,
  };
}

test("默认关闭：结束态也照旧显示思考与工具，不出折叠按钮", () => {
  const result = resolveProcessVisibility(input({ hideProcessOnEnd: false }));
  assert.equal(result.collapsible, false);
  assert.equal(result.collapsed, false);
  assert.equal(result.toggleLabel, null);
  assert.equal(result.summary, null);
  assert.equal(result.showThinkingBody, true);
  assert.equal(result.showToolBody, true);
});

test("开启且运行中：维持现状实时显示，不折叠也不给按钮", () => {
  const result = resolveProcessVisibility(input({ running: true }));
  assert.equal(result.collapsible, false);
  assert.equal(result.collapsed, false);
  assert.equal(result.toggleLabel, null);
  assert.equal(result.summary, null);
  assert.equal(result.showThinkingBody, true);
  assert.equal(result.showToolBody, true);
});

test("开启且已结束：折叠思考与工具，按钮为查看过程并带简短摘要", () => {
  const result = resolveProcessVisibility(input());
  assert.equal(result.collapsible, true);
  assert.equal(result.collapsed, true);
  assert.equal(result.toggleLabel, PROCESS_EXPAND_LABEL);
  assert.equal(result.toggleLabel, "查看过程");
  assert.equal(result.summary, "思考 7 字 · 2 个工具调用");
  assert.equal(result.showThinkingBody, false);
  assert.equal(result.showToolBody, false);
});

test("展开后：按钮变隐藏过程，过程内容恢复渲染且不再重复摘要", () => {
  const result = resolveProcessVisibility(input({ expanded: true }));
  assert.equal(result.collapsible, true);
  assert.equal(result.collapsed, false);
  assert.equal(result.toggleLabel, PROCESS_COLLAPSE_LABEL);
  assert.equal(result.summary, null);
  assert.equal(result.showThinkingBody, true);
  assert.equal(result.showToolBody, true);
});

test("只有思考 / 只有工具：摘要只列存在的那一项", () => {
  const thinkingOnly = resolveProcessVisibility(input({ toolCount: 0 }));
  assert.equal(thinkingOnly.summary, "思考 7 字");
  assert.equal(thinkingOnly.showToolBody, false);

  const toolsOnly = resolveProcessVisibility(
    input({ thinkingText: "   ", toolCount: 3 })
  );
  assert.equal(toolsOnly.summary, "3 个工具调用");
  assert.equal(toolsOnly.showThinkingBody, false);
  assert.equal(toolsOnly.collapsed, true);
});

test("思考被服务端隐藏（redacted）：仍有可折叠的思考，摘要明说已隐藏", () => {
  const result = resolveProcessVisibility(
    input({ thinkingText: "", thinkingRedacted: true, toolCount: 0 })
  );
  assert.equal(result.hasThinking, true);
  assert.equal(result.collapsible, true);
  assert.equal(result.summary, "思考已隐藏");
});

test("全局显示开关关掉的项：不算过程，也不给折叠按钮（展开不能把它放出来）", () => {
  const none = resolveProcessVisibility(
    input({ showThinking: false, showTools: false })
  );
  assert.equal(none.hasProcess, false);
  assert.equal(none.collapsible, false);
  assert.equal(none.toggleLabel, null);
  assert.equal(none.showThinkingBody, false);
  assert.equal(none.showToolBody, false);

  const toolsOffOnly = resolveProcessVisibility(
    input({ showTools: false, expanded: true })
  );
  assert.equal(toolsOffOnly.summary, null);
  assert.equal(toolsOffOnly.showThinkingBody, true);
  assert.equal(toolsOffOnly.showToolBody, false);

  const thinkingOffCollapsed = resolveProcessVisibility(
    input({ showThinking: false, toolCount: 1 })
  );
  assert.equal(thinkingOffCollapsed.summary, "1 个工具调用");
});

test("没有过程（纯文本回答 / 用户消息 / 空白思考）：不渲染折叠按钮", () => {
  const result = resolveProcessVisibility(
    input({ thinkingText: "", toolCount: 0 })
  );
  assert.equal(result.hasProcess, false);
  assert.equal(result.collapsible, false);
  assert.equal(result.collapsed, false);
  assert.equal(result.toggleLabel, null);
});

test("失败 / 无最终输出只要还有过程：同样折叠过程（错误由外壳显示）", () => {
  // 纯函数不区分成功/失败，只看 running；失败终态 running=false → 折叠过程
  const failed = resolveProcessVisibility(
    input({ thinkingText: "试了下但失败了", toolCount: 1 })
  );
  assert.equal(failed.collapsed, true);
  assert.equal(failed.toggleLabel, "查看过程");
  assert.equal(failed.summary, "思考 7 字 · 1 个工具调用");
});
