import test from "node:test";
import assert from "node:assert/strict";
import { watchExpired } from "./watchlist-expiry.ts";
test("过期自选按实际时间过滤，永久和未来自选保留", () => {
 const now = Date.parse("2026-12-03T00:00:00+08:00");
 assert.equal(watchExpired(null, now), false);
 assert.equal(watchExpired("2026-12-02T15:00:00+08:00", now), true);
 assert.equal(watchExpired("2026-12-03T00:00:00+08:00", now), true);
 assert.equal(watchExpired("2026-12-04T00:00:00+08:00", now), false);
});
