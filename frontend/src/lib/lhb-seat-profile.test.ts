import assert from "node:assert/strict";
import { test } from "node:test";

import { getLhbSeatProfileParts, lhbSeatProfileFallback } from "./lhb-seat-profile.ts";

test("有画像席位保留别名、等级和前两个打法标签", () => {
  const parts = getLhbSeatProfileParts({
    name: "华鑫证券上海分公司",
    alias: "量化一哥",
    grade: "A",
    tags: ["打板", "高胜率", "低吸"],
  });

  assert.equal(parts.name, "华鑫证券上海分公司");
  assert.equal(parts.alias, "量化一哥");
  assert.equal(parts.grade, "A");
  assert.deepEqual(parts.tags, ["打板", "高胜率"]);
  assert.equal(lhbSeatProfileFallback(parts), "");
});

test("无画像席位使用 em dash 占位，不标记为非游资", () => {
  const parts = getLhbSeatProfileParts({
    name: "普通营业部",
    alias: null,
    grade: null,
    tags: [],
  });

  assert.equal(parts.hasProfile, false);
  assert.equal(lhbSeatProfileFallback(parts), "—");
});

