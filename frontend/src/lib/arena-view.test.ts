import assert from "node:assert/strict";
import test from "node:test";
import { contestEntryAction, contestRank, contestStatusLabel } from "./arena-view.ts";

test("比赛状态在列表上归并为三类", () => {
  assert.equal(contestStatusLabel("applying"), "报名中");
  assert.equal(contestStatusLabel("settling"), "进行中");
  assert.equal(contestStatusLabel("archived"), "已结束");
});

test("报名入口依比赛阶段和我的状态决定，名次只取我的 agent", () => {
  assert.equal(contestEntryAction("published", null), "join");
  assert.equal(contestEntryAction("running", "active"), "withdraw");
  assert.equal(contestEntryAction("finished", "active"), "result");
  assert.equal(contestEntryAction("applying", "pending"), "pending");
  assert.equal(contestRank([{ rank: 4, agent_id: "mine", agent_name: "x" } as never], ["mine"]), 4);
});
