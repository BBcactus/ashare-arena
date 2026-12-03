import assert from "node:assert/strict";
import test from "node:test";
import { minuteDaySegments } from "./minute-chart.ts";

test("多日分时按交易日分隔，今天只有一根也保留日期", () => {
  const result = minuteDaySegments([
    { index: 0, time: "2026-12-01T09:35:00+08:00" },
    { index: 60, time: "2026-12-01T15:00:00+08:00" },
    { index: 120, time: "2026-12-02T09:35:00+08:00" },
    { index: 180, time: "2026-12-02T15:00:00+08:00" },
    { index: 240, time: "2026-12-03T09:35:00+08:00" },
  ]);
  assert.deepEqual(result.map(({day, boundary, center}) => ({day, boundary, center})), [
    {day: "2026-12-01", boundary: null, center: 30},
    {day: "2026-12-02", boundary: 90, center: 150},
    {day: "2026-12-03", boundary: 210, center: 240},
  ]);
});

test("单日分时不会产生日期分隔线，UTC 时间按北京日期分组", () => {
  assert.deepEqual(minuteDaySegments([]), []);
  const result = minuteDaySegments([
    {index: 0, time: "2026-12-02T01:35:00Z"},
    {index: 240, time: "2026-12-02T07:00:00Z"},
  ]);
  assert.equal(result.length, 1);
  assert.equal(result[0].boundary, null);
  assert.equal(result[0].day, "2026-12-02");
});
