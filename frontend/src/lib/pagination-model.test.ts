/**
 * 分页模型与页码窗口的回归测试（I07/I08）。
 *
 * 覆盖 0 页不渲染、空列表范围、首末页禁止越界、页码窗口与省略号。
 */
import assert from "node:assert/strict";
import { test } from "node:test";

import { pageItems, paginationView } from "./pagination-model.ts";

const meta = (page: number, totalPages: number, total = totalPages * 20) => ({
  page,
  page_size: 20,
  total,
  total_pages: totalPages,
});

test("没有分页信息或总页数为 0 时不渲染分页条", () => {
  assert.equal(paginationView(undefined), null);
  assert.equal(paginationView(null), null);
  assert.equal(paginationView(meta(1, 0, 0)), null);
});

test("范围文案：第一页 1–20，末页按 total 收敛", () => {
  const first = paginationView(meta(1, 3, 45));
  assert.deepEqual(first && { from: first.from, to: first.to }, { from: 1, to: 20 });
  const last = paginationView(meta(3, 3, 45));
  assert.deepEqual(last && { from: last.from, to: last.to }, { from: 41, to: 45 });
});

test("空结果：范围是 0–0，不显示 1–0", () => {
  const view = paginationView(meta(1, 1, 0));
  assert.deepEqual(view && { from: view.from, to: view.to }, { from: 0, to: 0 });
});

test("首页不能上一页，末页不能下一页", () => {
  assert.equal(paginationView(meta(1, 3))?.canPrevious, false);
  assert.equal(paginationView(meta(1, 3))?.canNext, true);
  assert.equal(paginationView(meta(3, 3))?.canPrevious, true);
  assert.equal(paginationView(meta(3, 3))?.canNext, false);
});

test("页码窗口 ≤ 7 页时全部展示", () => {
  assert.deepEqual(pageItems(4, 7), [1, 2, 3, 4, 5, 6, 7]);
});

test("页码窗口：首尾常驻，当前页左右各 1 页，缺口用省略号", () => {
  assert.deepEqual(pageItems(1, 10), [1, 2, 3, 4, 5, "gap", 10]);
  assert.deepEqual(pageItems(5, 10), [1, "gap", 4, 5, 6, "gap", 10]);
  assert.deepEqual(pageItems(10, 10), [1, "gap", 6, 7, 8, 9, 10]);
});

test("页码窗口在边界不产生越界页或重复页", () => {
  for (let page = 1; page <= 12; page += 1) {
    const items = pageItems(page, 12).filter((item): item is number => item !== "gap");
    assert.deepEqual(items, [...new Set(items)], `page ${page} 有重复页`);
    assert.equal(items[0], 1, `page ${page} 缺少首页`);
    assert.equal(items[items.length - 1], 12, `page ${page} 缺少末页`);
    assert.ok(items.includes(page), `page ${page} 缺少当前页`);
    assert.ok(items.every((item) => item >= 1 && item <= 12), `page ${page} 页码越界`);
  }
});
