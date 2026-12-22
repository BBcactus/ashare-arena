/**
 * 复制兜底的宿主判定（item 620）。
 *
 * 现网事故：弹层里的「复制配对码 / 提示语」把临时 textarea 挂到 document.body，
 * Radix 焦点陷阱立刻把焦点抢回弹层，`execCommand("copy")` 返回 true 但剪贴板没变
 * ——按钮显示「已复制」，用户粘出来是空的。
 *
 * 这里只测纯逻辑（仓库没有 DOM 测试环境，用 Node 内置 test runner + 鸭子类型的假元素）。
 */
import assert from "node:assert/strict";
import { test } from "node:test";

import { resolveCopyHost } from "./clipboard.ts";

const DIALOG = { tag: "dialog" };

test("焦点在弹层内：把临时节点挂进弹层，焦点才不会被执行陷阱抢走", () => {
  const active = { closest: (selector: string) => (selector.includes('role="dialog"') ? DIALOG : null) };
  assert.equal(resolveCopyHost(active), DIALOG);
});

test("焦点在普通页面元素：回落到 document.body（调用方负责兜底）", () => {
  const active = { closest: () => null };
  assert.equal(resolveCopyHost(active), null);
});

test("activeElement 没有 closest（document/body 等）：不炸，返回 null", () => {
  assert.equal(resolveCopyHost(null), null);
  assert.equal(resolveCopyHost({} as { closest?: (s: string) => unknown }), null);
});
