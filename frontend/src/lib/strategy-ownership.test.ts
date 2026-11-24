/**
 * 角色 / 打法归属口径的用例（`npm test`）。
 *
 * 钉住三件事：预设优先于 can_edit（管理员可改预设也不等于「他建的」）；
 * 归属只看 can_edit，source=user / agent 都算「我的」；别人的公开条目是「他人」。
 */
import assert from "node:assert/strict";
import { test } from "node:test";

import {
  isOwnStrategy,
  strategyOwnership,
  strategyOwnershipLabel,
} from "./strategy-ownership.ts";

test("预设恒为预设：即便管理员 can_edit=true", () => {
  assert.equal(strategyOwnership({ source: "preset", can_edit: false }), "preset");
  assert.equal(strategyOwnership({ source: "preset", can_edit: true }), "preset");
  assert.equal(strategyOwnershipLabel({ source: "preset", can_edit: true }), "预设");
});

test("归属只看 can_edit：网页建（user）与 agent 建（agent）都是我的", () => {
  for (const source of ["user", "agent"] as const) {
    assert.equal(strategyOwnership({ source, can_edit: true }), "mine");
    assert.equal(strategyOwnershipLabel({ source, can_edit: true }), "我的");
    assert.equal(isOwnStrategy({ source, can_edit: true }), true);
  }
});

test("别人的公开条目：can_edit=false → 他人", () => {
  assert.equal(strategyOwnership({ source: "user", can_edit: false }), "other");
  assert.equal(strategyOwnership({ source: "agent", can_edit: false }), "other");
  assert.equal(strategyOwnershipLabel({ source: "user", can_edit: false }), "他人");
  assert.equal(isOwnStrategy({ source: "user", can_edit: false }), false);
});
