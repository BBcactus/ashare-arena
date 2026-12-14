import assert from "node:assert/strict";
import test from "node:test";
import { leaderboardStale } from "./leaderboard-stale.ts";

test("未降级（false/undefined）不显示徽标", () => {
  assert.deepEqual(leaderboardStale({ stale: false }), {
    show: false,
    label: "行情降级",
    detail: null,
  });
  assert.deepEqual(leaderboardStale({}), {
    show: false,
    label: "行情降级",
    detail: null,
  });
});

test("有代码时按传入顺序去重列出，不编造顺序", () => {
  const view = leaderboardStale({
    stale: true,
    stale_codes: ["600000", "000001", "600000"],
  });
  assert.equal(view.show, true);
  assert.equal(
    view.detail,
    "以下标的当日无行情，估值按最近价计算：600000、000001",
  );
});

test("盘中 stale=true 且代码被可见性闸门收起时，给不含代码的诚实文案", () => {
  const view = leaderboardStale({ stale: true, stale_codes: [] });
  assert.equal(view.show, true);
  assert.match(view.detail ?? "", /盘中/);
  assert.match(view.detail ?? "", /不展示/);
  assert.doesNotMatch(view.detail ?? "", /\d{6}/);
});

test("stale_codes 缺省与空数组同口径", () => {
  assert.equal(
    leaderboardStale({ stale: true }).detail,
    leaderboardStale({ stale: true, stale_codes: [] }).detail,
  );
});

test("代码列表超过 12 个截断并标注总数", () => {
  const codes = [
    "600000",
    "600001",
    "600002",
    "600003",
    "600004",
    "600005",
    "600006",
    "600007",
    "600008",
    "600009",
    "600010",
    "600011",
    "600012",
    "600013",
    "600014",
  ];
  const detail = leaderboardStale({ stale: true, stale_codes: codes }).detail ?? "";
  assert.ok(detail.includes(codes.slice(0, 12).join("、")));
  assert.ok(detail.endsWith("等 15 只"));
  assert.ok(!detail.includes(codes[12]));
});

test("恰好 12 个代码不截断", () => {
  const codes = Array.from({ length: 12 }, (_, i) => `6000${String(i).padStart(2, "0")}`);
  const detail = leaderboardStale({ stale: true, stale_codes: codes }).detail ?? "";
  assert.ok(detail.includes(codes[11]));
  assert.ok(!detail.includes("等 12 只"));
});