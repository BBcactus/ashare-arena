import assert from "node:assert/strict";
import test from "node:test";
import { hasAdminPermission } from "./admin-permissions.ts";

test("管理操作沿用后端精确权限与段级通配", () => {
  assert.equal(hasAdminPermission(["*"], "contest:contest:write"), true);
  assert.equal(hasAdminPermission(["contest:*"], "contest:contest:write"), true);
  assert.equal(hasAdminPermission(["contest:contest:write"], "contest:contest:write"), true);
  assert.equal(hasAdminPermission(["contest:contest:read"], "contest:contest:write"), false);
  assert.equal(hasAdminPermission(["contest:*"], "config:param:write"), false);
  assert.equal(hasAdminPermission(undefined, "contest:contest:write"), false);
});
