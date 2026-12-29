/**
 * 「完成后隐藏过程」纯判定（`docs/chat-ui.md` §4.4）。
 *
 * 口径：默认关闭保留旧行为；仅 `completed=true`（完整成功收尾）且偏好开启时，
 * 过程整块隐藏（无 DOM、无展开按钮）；失败 / blocked / 取消 / 超时 / 空答 /
 * 结果不确定 / 显式恢复等非成功终态 `completed=false`，永远显示过程。
 * 运行中（streaming / cancelling）同样不是 completed，照常实时显示。
 */
import assert from "node:assert/strict";
import { test } from "node:test";

import {
  resolveProcessVisibility,
  type ProcessVisibilityInput,
} from "./chat-process-visibility.ts";

function input(overrides: Partial<ProcessVisibilityInput> = {}): ProcessVisibilityInput {
  return {
    hideProcessOnEnd: true,
    showThinking: true,
    showTools: true,
    completed: true,
    thinkingText: "先看行情再决定",
    thinkingRedacted: false,
    toolCount: 2,
    ...overrides,
  };
}

test("默认关闭：完整成功收尾也照旧显示思考与工具", () => {
  const result = resolveProcessVisibility(input({ hideProcessOnEnd: false }));
  assert.equal(result.hidden, false);
  assert.equal(result.hasProcess, true);
  assert.equal(result.showThinkingBody, true);
  assert.equal(result.showToolBody, true);
});

test("开启 + 完整成功收尾：隐藏全部过程（无展开入口可渲染）", () => {
  const result = resolveProcessVisibility(input());
  assert.equal(result.hidden, true);
  assert.equal(result.hasThinking, true);
  assert.equal(result.hasTools, true);
  assert.equal(result.showThinkingBody, false);
  assert.equal(result.showToolBody, false);
});

test("开启但非成功终态（失败 / blocked / 取消 / 超时 / 空答 / 不确定 / 显式恢复）：过程始终显示", () => {
  // 这些状态在 resolveTurnBlocks 里都归成 completed=false；偏好不能盖掉过程
  const result = resolveProcessVisibility(input({ completed: false }));
  assert.equal(result.hidden, false);
  assert.equal(result.showThinkingBody, true);
  assert.equal(result.showToolBody, true);
});

test("运行中（streaming / cancelling）：completed=false，过程照常实时显示", () => {
  for (const toolCount of [0, 2]) {
    const result = resolveProcessVisibility(
      input({ completed: false, toolCount })
    );
    assert.equal(result.hidden, false);
    assert.equal(result.showThinkingBody, true);
    assert.equal(result.showToolBody, toolCount > 0);
  }
});

test("只有思考 / 只有工具：隐藏时一并移除", () => {
  const thinkingOnly = resolveProcessVisibility(input({ toolCount: 0 }));
  assert.equal(thinkingOnly.hasProcess, true);
  assert.equal(thinkingOnly.hidden, true);
  assert.equal(thinkingOnly.showThinkingBody, false);
  assert.equal(thinkingOnly.showToolBody, false);

  const toolsOnly = resolveProcessVisibility(input({ thinkingText: "   ", toolCount: 3 }));
  assert.equal(toolsOnly.hasProcess, true);
  assert.equal(toolsOnly.hidden, true);
  assert.equal(toolsOnly.showThinkingBody, false);
  assert.equal(toolsOnly.showToolBody, false);
});

test("思考被服务端隐藏（redacted）：算过程，成功后随偏好隐藏，非成功时仍显示条目", () => {
  const hidden = resolveProcessVisibility(
    input({ thinkingText: "", thinkingRedacted: true, toolCount: 0 })
  );
  assert.equal(hidden.hasThinking, true);
  assert.equal(hidden.hidden, true);
  assert.equal(hidden.showThinkingBody, false);

  const visible = resolveProcessVisibility(
    input({
      thinkingText: "",
      thinkingRedacted: true,
      toolCount: 0,
      completed: false,
    })
  );
  assert.equal(visible.hidden, false);
  assert.equal(visible.showThinkingBody, true);
});

test("全局显示开关关掉的项：不算过程，也不能被偏好重新露出", () => {
  const none = resolveProcessVisibility(
    input({ showThinking: false, showTools: false })
  );
  assert.equal(none.hasProcess, false);
  assert.equal(none.hidden, false);
  assert.equal(none.showThinkingBody, false);
  assert.equal(none.showToolBody, false);

  const toolsOff = resolveProcessVisibility(input({ showTools: false }));
  assert.equal(toolsOff.hasTools, false);
  assert.equal(toolsOff.hasThinking, true);
  assert.equal(toolsOff.hidden, true);
  assert.equal(toolsOff.showThinkingBody, false);

  const toolsOffVisible = resolveProcessVisibility(
    input({ showTools: false, completed: false })
  );
  assert.equal(toolsOffVisible.showThinkingBody, true);
  assert.equal(toolsOffVisible.showToolBody, false);

  const thinkingOff = resolveProcessVisibility(input({ showThinking: false }));
  assert.equal(thinkingOff.hasThinking, false);
  assert.equal(thinkingOff.hasTools, true);
});

test("没有过程（纯文本回答 / 用户消息 / 空白思考）：不渲染任何过程区", () => {
  const result = resolveProcessVisibility(
    input({ thinkingText: "", toolCount: 0 })
  );
  assert.equal(result.hasProcess, false);
  assert.equal(result.hidden, false);
  assert.equal(result.showThinkingBody, false);
  assert.equal(result.showToolBody, false);
});
