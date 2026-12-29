import assert from "node:assert/strict";
import { test } from "node:test";

import { disciplineScopePayload } from "./discipline-scope.ts";

test("新建不会把 legacy strategy 写进 scope", () => {
  assert.equal(
    disciplineScopePayload({ scopeAccount: "", scopeStrategy: "swing" }),
    undefined,
  );
});

test("新建只提交账户作用域", () => {
  assert.deepEqual(
    disciplineScopePayload({ scopeAccount: " acc-1 ", scopeStrategy: "swing" }),
    { account: "acc-1" },
  );
});

test("编辑旧记录且作用域没动时省略 scope，保留 legacy strategy", () => {
  assert.equal(
    disciplineScopePayload(
      { scopeAccount: "acc-1", scopeStrategy: "swing" },
      { scope: { account: "acc-1", strategy: "swing" } },
    ),
    undefined,
  );
});

test("编辑时改账户只提交账户，不把 strategy 回传给后端", () => {
  assert.deepEqual(
    disciplineScopePayload(
      { scopeAccount: "acc-2", scopeStrategy: "swing" },
      { scope: { account: "acc-1", strategy: "swing" } },
    ),
    { account: "acc-2" },
  );
});

test("清空已有账户作用域时显式提交空 scope", () => {
  assert.deepEqual(
    disciplineScopePayload(
      { scopeAccount: "", scopeStrategy: "" },
      { scope: { account: "acc-1" } },
    ),
    {},
  );
});
