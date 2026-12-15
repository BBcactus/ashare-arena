import assert from "node:assert/strict";
import test from "node:test";

import { resolveTableEdges } from "./table-scroll.ts";

test("不溢出时没有边缘提示，也不需要键盘入口", () => {
  assert.deepEqual(resolveTableEdges(0, 1134, 1134), {
    left: false,
    right: false,
    scrollable: false,
  });
  // 取整误差不算溢出
  assert.deepEqual(resolveTableEdges(0, 1134.6, 1134), {
    left: false,
    right: false,
    scrollable: false,
  });
});

test("起始位置只提示右侧还有列", () => {
  assert.deepEqual(resolveTableEdges(0, 1855, 309), {
    left: false,
    right: true,
    scrollable: true,
  });
});

test("滚到中间两侧都提示，滚到最后只提示左侧", () => {
  assert.deepEqual(resolveTableEdges(700, 1855, 309), {
    left: true,
    right: true,
    scrollable: true,
  });
  assert.deepEqual(resolveTableEdges(1546, 1855, 309), {
    left: true,
    right: false,
    scrollable: true,
  });
});

test("末列可达：scrollLeft 到 max 时右侧提示消失", () => {
  const max = 1855 - 309;
  assert.deepEqual(resolveTableEdges(max - 0.5, 1855, 309), {
    left: true,
    right: false,
    scrollable: true,
  });
  // 越界的 scrollLeft（浏览器回弹/惯性）按 max 处理
  assert.deepEqual(resolveTableEdges(max + 80, 1855, 309), {
    left: true,
    right: false,
    scrollable: true,
  });
});
