import assert from "node:assert/strict";
import test from "node:test";
import { leaderboardStale } from "./leaderboard-stale.ts";

const HAS_EQUITY = "100000.00";

test("未降级（false/undefined）不显示徽标", () => {
  assert.deepEqual(leaderboardStale({ stale: false, equity: HAS_EQUITY }), {
    show: false,
    label: "估值降级",
    detail: null,
  });
  assert.deepEqual(leaderboardStale({ equity: HAS_EQUITY }), {
    show: false,
    label: "估值降级",
    detail: null,
  });
});

test("严格布尔：非 true 的真值不显示（stale=1 / \"true\"）", () => {
  assert.equal(
    leaderboardStale({ stale: 1 as unknown as boolean, equity: HAS_EQUITY }).show,
    false,
  );
  assert.equal(
    leaderboardStale({ stale: "true" as unknown as boolean, equity: HAS_EQUITY }).show,
    false,
  );
  assert.equal(
    leaderboardStale({ stale: false, stale_codes: ["600000"], equity: HAS_EQUITY }).show,
    false,
  );
});

test("无净值（equity=null）即使 stale=true 也不显示降级徽标", () => {
  assert.deepEqual(leaderboardStale({ stale: true, stale_codes: [], equity: null }), {
    show: false,
    label: "估值降级",
    detail: null,
  });
});

test("有代码时按传入顺序去重列出，不编造顺序", () => {
  const view = leaderboardStale({
    stale: true,
    stale_codes: ["600000", "000001", "600000"],
    equity: HAS_EQUITY,
  });
  assert.equal(view.show, true);
  assert.equal(view.label, "估值降级");
  assert.equal(
    view.detail,
    "以下标的当日无行情，估值按最近价计算：600000、000001",
  );
});

test("代码先 trim 再校验：\" 600000 \" 列为 600000，空串忽略", () => {
  const detail = leaderboardStale({
    stale: true,
    stale_codes: [" 600000 ", "600000", "", "   "],
    equity: HAS_EQUITY,
  }).detail;
  assert.equal(detail, "以下标的当日无行情，估值按最近价计算：600000");
});

test("盘中 stale=true 且代码被可见性闸门收起时，给不含代码的诚实文案", () => {
  const view = leaderboardStale({ stale: true, stale_codes: [], equity: HAS_EQUITY });
  assert.equal(view.show, true);
  assert.match(view.detail ?? "", /暂不可见/);
  assert.doesNotMatch(view.detail ?? "", /\d{6}/);
});

test("stale_codes 缺省与空数组同口径", () => {
  assert.equal(
    leaderboardStale({ stale: true, equity: HAS_EQUITY }).detail,
    leaderboardStale({ stale: true, stale_codes: [], equity: HAS_EQUITY }).detail,
  );
});

test("非 6 位代码不得冒充标的；合法与非法混合只列合法值并说明不可用数量", () => {
  const detail = leaderboardStale({
    stale: true,
    stale_codes: ["12345", "abcdef", "1234567", "行情正常", "600000"],
    equity: HAS_EQUITY,
  }).detail ?? "";
  assert.ok(detail.includes("600000"));
  assert.ok(!detail.includes("12345"));
  assert.ok(!detail.includes("abcdef"));
  assert.ok(!detail.includes("1234567"));
  assert.ok(!detail.includes("行情正常"));
  assert.ok(detail.includes("另 4 个代码不可用"));
});

test("全为非法代码时回落到通用文案，不回显异常值", () => {
  const detail = leaderboardStale({
    stale: true,
    stale_codes: ["12345", "X".repeat(10000)],
    equity: HAS_EQUITY,
  }).detail ?? "";
  assert.match(detail, /代码不可用/);
  assert.ok(detail.includes("2 个代码不可用"));
  assert.doesNotMatch(detail, /\d{6}/);
  assert.ok(!detail.includes("X"));
  assert.ok(detail.length < 100);
});

test("运行时异常形态不崩：null 项 / 纯字符串 / 非字符串数组", () => {
  for (const bad of [
    [null] as unknown as string[],
    "600000" as unknown as string[],
    600000 as unknown as string[],
    ["12345", null, 123456] as unknown as string[],
  ]) {
    const view = leaderboardStale({
      stale: true,
      stale_codes: bad,
      equity: HAS_EQUITY,
    });
    assert.equal(view.show, true);
    assert.doesNotMatch(view.detail ?? "", /\d{6}/);
  }
  // 合法代码夹在异常项里：只列合法值，异常项计数。
  const mixed = leaderboardStale({
    stale: true,
    stale_codes: ["600000", null, 123456] as unknown as string[],
    equity: HAS_EQUITY,
  }).detail ?? "";
  assert.equal(mixed, "以下标的当日无行情，估值按最近价计算：600000；另 2 个代码不可用");
});

test("代码列表超过 12 个截断并标注总数", () => {
  const codes = Array.from({ length: 15 }, (_, i) => String(600000 + i));
  const detail = leaderboardStale({
    stale: true,
    stale_codes: codes,
    equity: HAS_EQUITY,
  }).detail ?? "";
  assert.ok(detail.includes(codes.slice(0, 12).join("、")));
  assert.ok(detail.endsWith("等 15 只"));
  assert.ok(!detail.includes(codes[12]));
});

test("恰好 12 个代码不截断", () => {
  const codes = Array.from({ length: 12 }, (_, i) => `6000${String(i).padStart(2, "0")}`);
  const detail = leaderboardStale({
    stale: true,
    stale_codes: codes,
    equity: HAS_EQUITY,
  }).detail ?? "";
  assert.ok(detail.includes(codes[11]));
  assert.ok(!detail.includes("等 12 只"));
});

test("异常超长数组只扫前 500 条，截断总数按扫描范围计", () => {
  const codes = Array.from({ length: 600 }, (_, i) => String(600000 + i));
  const detail = leaderboardStale({
    stale: true,
    stale_codes: codes,
    equity: HAS_EQUITY,
  }).detail ?? "";
  assert.ok(detail.endsWith("等 500 只"));
  assert.ok(!detail.includes(codes[500]));
});
