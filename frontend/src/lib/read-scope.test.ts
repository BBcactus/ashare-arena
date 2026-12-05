import assert from "node:assert/strict";
import { test } from "node:test";

import {
  READ_SCOPE_DEFAULT,
  READ_SCOPE_OWNER,
  READ_SCOPE_SELF,
  readScopeParams,
} from "./read-scope.ts";

test("默认范围是 self，且 self 不进查询参数", () => {
  assert.equal(READ_SCOPE_DEFAULT, READ_SCOPE_SELF);
  // 省略比显式 scope=self 安全：S6 之前的老后端不认这个参数。
  assert.deepEqual(readScopeParams(), {});
  assert.deepEqual(readScopeParams(READ_SCOPE_SELF), {});
});

test("owner 才显式带 scope=owner", () => {
  assert.deepEqual(readScopeParams(READ_SCOPE_OWNER), { scope: "owner" });
});
