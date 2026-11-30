import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

const source = () => readFile(new URL("./stock-concepts.tsx", import.meta.url), "utf8");

test("概念数据渲染 chips、动态概念使用弱化虚线样式并显示总数", async () => {
  const code = await source();
  assert.match(code, /<Badge[\s\S]*\{concept\.board_name\}/);
  assert.match(code, /concept\.dynamic \? "border-dashed text-muted-foreground"/);
  assert.match(code, /共 \{count\}/);
});

test("无概念时整个概念区块不渲染", async () => {
  const code = await source();
  assert.match(code, /if \(!concepts\?\.length\) return null/);
  assert.match(code, /flex-wrap/);
});
