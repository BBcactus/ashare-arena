/**
 * UUID 筛选输入判定（I13）的回归测试。
 *
 * 目标是「非法值不发请求、不伪装无结果」：空白 = 不筛选，合法 UUID = 请求，
 * 其余一律 invalid。合法值允许前后空白（输入框常见），大小写不合法按格式判 invalid。
 */
import assert from "node:assert/strict";
import { test } from "node:test";

import { identityFilterQueries, identityFilterState } from "./identity-filter.ts";

const VALID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee";

test("空值与纯空白 = 不筛选", () => {
  assert.equal(identityFilterState(""), "empty");
  assert.equal(identityFilterState("   "), "empty");
  assert.equal(identityFilterState(undefined), "empty");
  assert.equal(identityFilterState(null), "empty");
  assert.equal(identityFilterQueries(""), true);
});

test("完整 UUID 合法，前后空白会被忽略", () => {
  assert.equal(identityFilterState(VALID), "valid");
  assert.equal(identityFilterState(` ${VALID} `), "valid");
  assert.equal(identityFilterQueries(VALID), true);
});

test("没填完 / 格式不对 → invalid，且不请求", () => {
  const invalids = [
    "aaa",
    "aaaaaaaa-bbbb-cccc-dddd",
    `${VALID}x`,
    "not-a-uuid",
    "AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE",
  ];
  for (const raw of invalids) {
    assert.equal(identityFilterState(raw), "invalid", raw);
    assert.equal(identityFilterQueries(raw), false, raw);
  }
});
