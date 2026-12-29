import test from "node:test";
import assert from "node:assert/strict";
import { nextTableSort } from "./table-sort.ts";
test("表头三态：降序、升序、取消，新列重新从降序开始", () => {
  const first = nextTableSort(null, "change");
  assert.deepEqual(first, { column: "change", direction: "desc" });
  const second = nextTableSort(first, "change");
  assert.deepEqual(second, { column: "change", direction: "asc" });
  assert.equal(nextTableSort(second, "change"), null);
  assert.deepEqual(nextTableSort(second, "amount"), {
    column: "amount",
    direction: "desc",
  });
});
