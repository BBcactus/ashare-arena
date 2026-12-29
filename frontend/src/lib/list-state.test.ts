/**
 * 列表四态判定的回归测试（I04/I05）。
 *
 * 覆盖：非法筛选优先、首次加载、无数据失败、有旧数据时失败（局部重试）、
 * 空数据 vs 无匹配。纯逻辑测试，不依赖 DOM。
 */
import assert from "node:assert/strict";
import { test } from "node:test";

import { listStateKind, listStateShowsData, listStateShowsError } from "./list-state.ts";

test("非法筛选优先于一切：即使有旧数据、有错误，也不当作无结果", () => {
  assert.equal(
    listStateKind({ invalidFilter: true, isError: true, rows: 0, hasFilters: true }),
    "invalid-filter"
  );
  assert.equal(
    listStateKind({ invalidFilter: true, isPending: true, rows: 3 }),
    "invalid-filter"
  );
});

test("首次加载：没有可渲染数据且正在请求 → loading", () => {
  assert.equal(listStateKind({ isPending: true }), "loading");
  assert.equal(listStateKind({ isPending: true, hasFilters: true }), "loading");
});

test("已有占位/旧数据时刷新不算 loading，继续展示数据", () => {
  assert.equal(listStateKind({ isPending: true, rows: 5 }), "ready");
});

test("无数据且失败 → 整块 error（不是空态）", () => {
  assert.equal(listStateKind({ isError: true, rows: 0 }), "error");
  assert.equal(listStateKind({ isError: true, rows: 0, hasFilters: true }), "error");
});

test("有旧数据且刷新失败 → stale-error：保留数据，只做局部重试", () => {
  const kind = listStateKind({ isError: true, rows: 4 });
  assert.equal(kind, "stale-error");
  assert.equal(listStateShowsData(kind), true);
  assert.equal(listStateShowsError(kind), true);
});

test("无数据、无筛选 → empty；有筛选 → no-match", () => {
  assert.equal(listStateKind({}), "empty");
  assert.equal(listStateKind({ hasFilters: true }), "no-match");
  assert.equal(listStateShowsData("empty"), false);
  assert.equal(listStateShowsError("empty"), false);
});

test("有数据 → ready，且不展示错误条", () => {
  const kind = listStateKind({ rows: 1 });
  assert.equal(kind, "ready");
  assert.equal(listStateShowsData(kind), true);
  assert.equal(listStateShowsError(kind), false);
});
