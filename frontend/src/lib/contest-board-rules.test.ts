import assert from "node:assert/strict";
import test from "node:test";

import {
  formatContestAllowedBoards,
  toggleContestBoard,
  type ContestAllowedBoards,
} from "./contest-board-rules.ts";

test("板块标签从全部切换单项，并在全选时恢复 all", () => {
  let selected: ContestAllowedBoards = "all";
  selected = toggleContestBoard(selected, "gem");
  assert.deepEqual(selected, ["main", "star", "bse"]);
  selected = toggleContestBoard(selected, "gem");
  assert.equal(selected, "all");
});

test("赛事详情把空数组和全部板块展示为不限制", () => {
  assert.equal(formatContestAllowedBoards([]), "不限制");
  assert.equal(formatContestAllowedBoards("all"), "不限制");
  assert.equal(formatContestAllowedBoards(["main", "gem"]), "主板、创业板");
});
