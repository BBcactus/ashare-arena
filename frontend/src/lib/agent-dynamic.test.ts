/**
 * 「动态」合流规则的单测（Node 原生 `node:test` + type stripping）。
 *
 * 跑法：`cd frontend && node --test src/lib/agent-dynamic.test.ts`
 * 钉住三件事：一轮 run 一行、被 run 挂过的 note 不重复、日期按北京时间分。
 */
import assert from "node:assert/strict";
import test from "node:test";

import type { AgentActionItem, AgentNoteItem } from "@/lib/user-auth";
import {
  filterDynamicRows,
  groupRowsByDate,
  isAnomaly,
  mergeDynamicRows,
  outputCounts,
  outputSummary,
  runMatchesFilter,
  runTitle,
} from "./agent-dynamic.ts";

function run(overrides: Partial<AgentActionItem> = {}): AgentActionItem {
  return {
    kind: "run",
    category: "system",
    at: "2026-11-23T10:00:00+08:00",
    title: "执行 · acted",
    detail: {
      run_id: 1,
      state: "ok",
      outcome: "acted",
      trigger_title: "开盘",
    },
    event_id: null,
    trace_id: "trace-1",
    severity: null,
    event_type: null,
    subject: { type: "agent", id: "3" },
    related: [],
    outputs: [],
    output_count: 0,
    ...overrides,
  };
}

function note(overrides: Partial<AgentNoteItem> = {}): AgentNoteItem {
  return {
    note_id: 1,
    subject: "判断",
    claim: "今天缩量，不追高。",
    evidence: "成交额 8200 亿",
    confidence: 0.8,
    as_of: "2026-11-23T10:00:00+08:00",
    created_at: "2026-11-23T10:00:00+08:00",
    ...overrides,
  };
}

test("run 与 note 合成倒序流水，被 run 挂过的 note 不单独成行", () => {
  const rows = mergeDynamicRows(
    [
      run({
        detail: { run_id: 1, state: "ok", outcome: "acted" },
        at: "2026-11-23T10:00:00+08:00",
        outputs: [
          { kind: "note", id: 7, title: "判断", at: "2026-11-23T10:00:30+08:00" },
        ],
      }),
      run({
        detail: { run_id: 2, state: "ok", outcome: "noop" },
        at: "2026-11-23T09:00:00+08:00",
      }),
    ],
    [
      note({ note_id: 7, created_at: "2026-11-23T10:00:30+08:00" }),
      note({ note_id: 8, created_at: "2026-11-23T11:00:00+08:00" }),
    ]
  );

  assert.equal(rows.length, 3);
  assert.deepEqual(
    rows.map((row) => (row.kind === "note" ? `note-${row.note.note_id}` : `run-${row.run.detail.run_id}`)),
    ["note-8", "run-1", "run-2"]
  );
});

test("有判断 = 带 note 产出的 run + 独立 note 行", () => {
  const rows = mergeDynamicRows(
    [
      run({
        detail: { run_id: 1, state: "ok", outcome: "acted" },
        outputs: [{ kind: "note", id: 7, title: "判断", at: "2026-11-23T10:00:30+08:00" }],
      }),
      run({
        detail: { run_id: 2, state: "ok", outcome: "noop" },
        at: "2026-11-23T09:00:00+08:00",
      }),
    ],
    [note({ note_id: 9 })]
  );
  const filtered = filterDynamicRows(rows, "notes");
  assert.equal(filtered.length, 2);
  assert.ok(filtered.some((row) => row.kind === "note"));
  assert.ok(
    filtered.every((row) => row.kind === "note" || row.run.detail.run_id === 1)
  );
});

test("有动手 / 有排程 / 异常 只看 run", () => {
  const acted = run({ detail: { run_id: 1, outcome: "acted" } });
  const noop = run({ detail: { run_id: 2, outcome: "noop" } });
  const scheduled = run({
    detail: { run_id: 3, outcome: "acted" },
    outputs: [{ kind: "agenda", id: 5, title: "复盘", at: "2026-11-23T10:00:00+08:00" }],
  });
  const blocked = run({ detail: { run_id: 4, outcome: "blocked" } });
  const failed = run({ detail: { run_id: 5, state: "timeout" } });
  const p0 = run({ detail: { run_id: 6, state: "ok" }, severity: 0 });

  assert.equal(runMatchesFilter(acted, "actions"), true);
  assert.equal(runMatchesFilter(noop, "actions"), false);
  assert.equal(runMatchesFilter(scheduled, "scheduled"), true);
  assert.equal(runMatchesFilter(acted, "scheduled"), false);
  assert.equal(isAnomaly(blocked), true);
  assert.equal(isAnomaly(failed), true);
  assert.equal(isAnomaly(p0), true);
  assert.equal(isAnomaly(acted), false);
});

test("标题优先触发原因，产出摘要按 kind 计数", () => {
  const withTrigger = run({ detail: { state: "ok", trigger_title: "持仓异动" } });
  const withoutTrigger = run({ title: "执行 · noop", detail: { state: "ok", outcome: "noop" } });
  assert.equal(runTitle(withTrigger), "持仓异动");
  assert.equal(runTitle(withoutTrigger), "执行 · noop");

  const counts = outputCounts(
    run({
      outputs: [
        { kind: "note", id: 1, title: "a", at: "2026-11-23T10:00:00+08:00" },
        { kind: "note", id: 2, title: "b", at: "2026-11-23T10:01:00+08:00" },
        { kind: "plan", id: 3, title: "c", at: "2026-11-23T10:02:00+08:00" },
      ],
    })
  );
  assert.deepEqual(counts, { note: 2, plan: 1, agenda: 0 });
  assert.equal(outputSummary(counts), "2 条日记 · 1 个计划");
  assert.equal(outputSummary({ note: 0, plan: 0, agenda: 0 }), "没有产出");
});

test("日期按北京时间分组，跨午夜不串天", () => {
  const rows = mergeDynamicRows(
    [
      run({ at: "2026-11-23T23:30:00+08:00" }),
      run({ at: "2026-11-24T00:10:00+08:00" }),
    ],
    []
  );
  const days = groupRowsByDate(rows);
  assert.deepEqual(
    days.map((day) => day.date),
    ["2026-11-24", "2026-11-23"]
  );
  assert.equal(days[0].rows.length, 1);
  assert.equal(days[1].rows.length, 1);
});
