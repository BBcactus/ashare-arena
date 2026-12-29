/**
 * HTML 转义回归：覆盖 agent 可写内容最常带的五种字符，以及 null/undefined 不炸。
 */
import assert from "node:assert/strict";
import { test } from "node:test";

import { escapeHtml } from "./html-escape.ts";

test("escapeHtml 转义 & < > \" ' 五种字符", () => {
  assert.equal(
    escapeHtml(`<img src=x onerror="alert('1')">&`),
    "&lt;img src=x onerror=&quot;alert(&#39;1&#39;)&quot;&gt;&amp;",
  );
});

test("escapeHtml 先转 & 再转别的，不产生二次转义", () => {
  assert.equal(escapeHtml("&lt;"), "&amp;lt;");
  assert.equal(escapeHtml("<&>"), "&lt;&amp;&gt;");
});

test("escapeHtml 对 null/undefined/数字给字符串结果", () => {
  assert.equal(escapeHtml(null), "");
  assert.equal(escapeHtml(undefined), "");
  assert.equal(escapeHtml(42), "42");
});