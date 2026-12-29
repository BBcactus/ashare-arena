import assert from "node:assert/strict";
import test from "node:test";

import type {
  CommitmentOccurrence,
  CommitmentView,
} from "./commitment-api.ts";
import {
  commitmentCadenceText,
  commitmentRequirementsText,
  commitmentScheduleText,
  commitmentStatusVariant,
  occurrenceClaimText,
  occurrenceEvidenceText,
} from "./commitment-display.ts";

function occurrence(
  patch: Partial<CommitmentOccurrence> = {},
): CommitmentOccurrence {
  return {
    agenda_id: 1,
    occurrence_at: "2026-12-16T09:30:00+08:00",
    deadline: "2026-12-16T10:30:00+08:00",
    trigger_event_id: 11,
    delivered_at: null,
    agenda_status: "done",
    status: "fulfilled",
    status_text: "已核验执行",
    verified: true,
    actionable: false,
    replay_allowed: false,
    reasons: ["commitment.fulfilled"],
    reason_text: ["已核验执行"],
    run_ids: [7],
    tool_call_ids: ["call-1"],
    artifact_ids: ["out-1"],
    claims: [],
    next_occurrence_at: null,
    ...patch,
  };
}

function view(patch: Partial<CommitmentView> = {}): CommitmentView {
  return {
    commitment: {
      commitment_id: "cm_1",
      title: "盘前看情绪",
      cadence: "every_trading_day",
      cadence_weekday: null,
      due_at: "2026-12-16T09:30:00+08:00",
      execution_window_seconds: 3600,
      required_tools: ["emotion_get"],
      required_artifacts: ["note"],
      data_window: null,
      source_message_id: 1,
      reply_message_id: 2,
      created_by: "agent",
      created_at: "2026-12-15T20:00:00+08:00",
      canceled_at: null,
      superseded_by: null,
      superseded_at: null,
    },
    scheduled: true,
    scheduling_status: "scheduled",
    scheduling_reasons: [],
    scheduling_reason_text: [],
    next_trigger_at: "2026-12-17T09:30:00+08:00",
    occurrences: [occurrence()],
    source_message: null,
    reply_message: null,
    ...patch,
  };
}

test("fulfilled 最醒目，失败/错过/记录异常是危险色，未证实不冒充通过", () => {
  assert.equal(commitmentStatusVariant("fulfilled"), "default");
  assert.equal(commitmentStatusVariant("failed"), "destructive");
  assert.equal(commitmentStatusVariant("missed"), "destructive");
  assert.equal(commitmentStatusVariant("invalid"), "destructive");
  assert.equal(commitmentStatusVariant("partial"), "secondary");
  assert.equal(commitmentStatusVariant("due"), "secondary");
  assert.equal(commitmentStatusVariant("unproven"), "outline");
  assert.equal(commitmentStatusVariant("declared_done"), "outline");
});

test("承诺节奏文案含周度与周几，缺失/越界不冒充具体周几", () => {
  assert.equal(
    commitmentCadenceText({ cadence: "once", cadence_weekday: null }),
    "一次",
  );
  assert.equal(
    commitmentCadenceText({
      cadence: "every_trading_day",
      cadence_weekday: null,
    }),
    "每个交易日",
  );
  assert.equal(
    commitmentCadenceText({ cadence: "weekly", cadence_weekday: 1 }),
    "每周周一",
  );
  assert.equal(
    commitmentCadenceText({ cadence: "weekly", cadence_weekday: 7 }),
    "每周周日",
  );
  assert.equal(
    commitmentCadenceText({ cadence: "weekly", cadence_weekday: null }),
    "每周",
  );
});

test("取消、替代、未排程都不能显示成还有下一次", () => {
  assert.equal(commitmentScheduleText(view()), "已排程");
  assert.equal(
    commitmentScheduleText(
      view({
        commitment: { ...view().commitment, canceled_at: "2026-12-16T08:00:00+08:00" },
      }),
    ),
    "已取消",
  );
  assert.equal(
    commitmentScheduleText(
      view({
        commitment: { ...view().commitment, superseded_by: "cm_2" },
        scheduled: false,
      }),
    ),
    "已被改期替代",
  );
  assert.equal(
    commitmentScheduleText(view({ scheduled: false, next_trigger_at: null })),
    "未排程",
  );
});

test("证据摘要只列服务端给的 id，没有就显示破折号", () => {
  assert.equal(occurrenceEvidenceText(occurrence()), "run 7 · 工具 call-1 · 产物 out-1");
  assert.equal(
    occurrenceEvidenceText(
      occurrence({ run_ids: [], tool_call_ids: [], artifact_ids: [] }),
    ),
    "—",
  );
});

test("自述与证据分开显示；没有自述不制造一行", () => {
  assert.equal(occurrenceClaimText(occurrence()), "");
  assert.equal(
    occurrenceClaimText(
      occurrence({
        status: "declared_done",
        verified: false,
        claims: ["本轮已执行", "已写入文件"],
      }),
    ),
    "自称：本轮已执行；已写入文件",
  );
});

test("要求行只在承诺真的要求了工具/产物/数据窗时出现", () => {
  assert.equal(
    commitmentRequirementsText(view()),
    "工具 emotion_get · 产物 note",
  );
  assert.equal(
    commitmentRequirementsText(
      view({
        commitment: {
          ...view().commitment,
          required_tools: [],
          required_artifacts: [],
          data_window: {
            start: "2026-12-15T15:00:00+08:00",
            end: "2026-12-16T09:30:00+08:00",
          },
        },
      }),
    ),
    "数据窗 2026-12-15T15:00:00+08:00 至 2026-12-16T09:30:00+08:00",
  );
  assert.equal(
    commitmentRequirementsText(
      view({
        commitment: {
          ...view().commitment,
          required_tools: [],
          required_artifacts: [],
        },
      }),
    ),
    "",
  );
});
