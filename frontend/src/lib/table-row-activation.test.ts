/**
 * 可点击表格行的键盘等价：Enter / Space 与鼠标点击做同一件事。
 *
 * 行内还有按钮（例如审计行的 trace 链接），从子元素冒泡上来的按键不能触发展开，
 * 否则按一次按钮会连带打开父行。
 */
import assert from "node:assert/strict";
import { test } from "node:test";

import { activatableRowClass, rowActivationKeyDown } from "./table-row-activation.ts";

function keyboardEvent(key: string, fromChild = false) {
  let prevented = false;
  let activated = 0;
  const handler = rowActivationKeyDown(() => {
    activated += 1;
  });
  const target = {};
  const currentTarget = {};
  handler({
    key,
    target: fromChild ? target : currentTarget,
    currentTarget,
    preventDefault() {
      prevented = true;
    },
  } as unknown as Parameters<typeof handler>[0]);
  return { activated, prevented };
}

test("Enter 与 Space 触发行激活并阻止页面滚动", () => {
  for (const key of ["Enter", " "]) {
    const { activated, prevented } = keyboardEvent(key);
    assert.equal(activated, 1, key);
    assert.equal(prevented, true, key);
  }
});

test("其它键不触发，也不阻止默认行为", () => {
  const { activated, prevented } = keyboardEvent("a");
  assert.equal(activated, 0);
  assert.equal(prevented, false);
});

test("子元素里按 Enter / Space 不冒泡成父行激活", () => {
  for (const key of ["Enter", " "]) {
    const { activated, prevented } = keyboardEvent(key, true);
    assert.equal(activated, 0, key);
    assert.equal(prevented, false, key);
  }
});

test("行样式提供可见焦点环", () => {
  assert.match(activatableRowClass, /cursor-pointer/);
  assert.match(activatableRowClass, /focus-visible:ring-2/);
});
