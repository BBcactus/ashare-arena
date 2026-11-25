import assert from "node:assert/strict";
import test from "node:test";
import { cacheHitRate } from "./agent-usage.ts";

test("缓存命中率包含写缓存输入，输出不参与分母", () => {
  assert.equal(cacheHitRate({ token_input: 300, token_cache_read: 80, token_cache_write: 20 }), 0.2);
});
test("缺明细、无输入时不给虚构的 0%", () => {
  assert.equal(cacheHitRate({}), null);
  assert.equal(cacheHitRate({ token_input: 0, token_cache_read: 0, token_cache_write: 0 }), null);
  assert.equal(cacheHitRate({ token_input: 100, token_cache_read: 0, token_cache_write: 0 }), 0);
});
