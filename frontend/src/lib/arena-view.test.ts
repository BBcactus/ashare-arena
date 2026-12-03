import assert from "node:assert/strict";
import test from "node:test";
import {
  contestEntryAction,
  contestRank,
  contestStatusLabel,
  matchesContestFilter,
  matchesContestSearch,
} from "./arena-view.ts";

test("比赛阶段保持独立标签", () => {
  assert.equal(contestStatusLabel("applying"), "报名中");
  assert.equal(contestStatusLabel("settling"), "结算中");
  assert.equal(contestStatusLabel("archived"), "已归档");
});

test("报名入口依比赛阶段和我的状态决定，名次只取我的 agent", () => {
  assert.equal(contestEntryAction("published", null), "join");
  assert.equal(contestEntryAction("running", "active"), "withdraw");
  assert.equal(contestEntryAction("finished", "active"), "result");
  assert.equal(contestEntryAction("applying", "pending"), "pending");
  assert.equal(
    contestRank(
      [{ rank: 4, agent_id: "mine", agent_name: "x" } as never],
      ["mine"],
    ),
    4,
  );
});

test("赛事筛选：报名阶段合并，结算和归档不混入其他标签", () => {
  assert.equal(matchesContestFilter("published", "applying"), true);
  assert.equal(matchesContestFilter("applying", "applying"), true);
  assert.equal(matchesContestFilter("settling", "running"), false);
  assert.equal(matchesContestFilter("settling", "settling"), true);
  assert.equal(matchesContestFilter("archived", "finished"), false);
  assert.equal(matchesContestFilter("archived", "archived"), true);
  assert.equal(matchesContestFilter("cancelled", "finished"), true);
  for (const status of [
    "published",
    "applying",
    "running",
    "settling",
    "finished",
    "archived",
  ] as const)
    assert.equal(matchesContestFilter(status, "all"), true);
});

test("赛事搜索与周期筛选同时生效", () => {
  const contest = { name: "2026 AI 秋季赛", duration: "season_90" } as const;
  assert.equal(matchesContestSearch(contest, "ai 秋季", "season_90"), true);
  assert.equal(matchesContestSearch(contest, "  秋季  ", "all"), true);
  assert.equal(matchesContestSearch(contest, "AI", "week_7"), false);
  assert.equal(matchesContestSearch(contest, "春季", "all"), false);
});
